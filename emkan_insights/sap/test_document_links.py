import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.document_links import LINK_MAPPINGS, update_purchase_status
from emkan_insights.sap.services import transforms
from emkan_insights.sap.services.references import SAPReferenceResolver
from emkan_insights.sap.services.references import SAPReferenceError

ORDERS = {7: [{"LineNum": 0, "ItemCode": "A"}, {"LineNum": 2, "ItemCode": "B"}]}
RECEIPTS = {5: [{"LineNum": 0, "ItemCode": "B", "BaseType": 22, "BaseEntry": 7, "BaseLine": 2}]}


class FakeClient:
	def __init__(self):
		self.calls = []

	def get(self, entity, params):
		self.calls.append(entity)
		document_id = int(params["$filter"].split(" eq ")[1])
		documents = {"PurchaseOrders": ORDERS, "PurchaseDeliveryNotes": RECEIPTS}[entity]
		return {"value": [{"DocumentLines": documents[document_id]}]}

	def fetch_all(self, entity, params):
		self.calls.append(("batch", entity))
		documents = {"PurchaseOrders": ORDERS, "PurchaseDeliveryNotes": RECEIPTS}[entity]
		ids = [int(part.split(" eq ")[1]) for part in params["$filter"].split(" or ")]
		return [{"DocEntry": i, "DocumentLines": documents[i]} for i in ids if i in documents]


class TestDocumentLinks(FrappeTestCase):
	def test_line_copied_from_an_order(self):
		resolver = SAPReferenceResolver(FakeClient())
		# BaseLine is SAP's LineNum; the ERPNext row is its position (LineNum 2 is row 2).
		self.assertEqual(resolver.base_line({"BaseType": 22, "BaseEntry": 7, "BaseLine": 2, "ItemCode": "B"}, 22), ("7", 2))

	def test_invoice_line_reaches_the_order_through_its_receipt(self):
		resolver = SAPReferenceResolver(FakeClient())
		line = {"BaseType": "20", "BaseEntry": 5, "BaseLine": 0, "ItemCode": "B"}
		self.assertEqual(resolver.base_line(line, 22, through=(20,)), ("7", 2))
		self.assertIsNone(resolver.base_line(line, 22))

	def test_line_without_that_base_has_no_link(self):
		resolver = SAPReferenceResolver(FakeClient())
		self.assertIsNone(resolver.base_line({"BaseType": -1, "BaseEntry": None}, 22, through=(20,)))
		self.assertIsNone(resolver.base_line({"BaseType": 1470000113, "BaseEntry": 1, "BaseLine": 0}, 22))

	def test_different_item_is_not_linked(self):
		resolver = SAPReferenceResolver(FakeClient())
		with self.assertRaises(frappe.ValidationError):
			resolver.base_line({"BaseType": 22, "BaseEntry": 7, "BaseLine": 0, "ItemCode": "Z"}, 22)

	def test_priming_follows_receipts_to_their_orders(self):
		client = FakeClient()
		resolver = SAPReferenceResolver(client)
		resolver.prime_base_documents([{"DocumentLines": [{"BaseType": 20, "BaseEntry": 5, "BaseLine": 0}]}], {20, 22})
		self.assertEqual(client.calls, [("batch", "PurchaseDeliveryNotes"), ("batch", "PurchaseOrders")])
		resolver.base_line({"BaseType": 20, "BaseEntry": 5, "BaseLine": 0, "ItemCode": "B"}, 22, through=(20,))
		self.assertEqual(len(client.calls), 2)

	def _link(self, part, found=("7", 2), exists=True, item=None, error=None):
		resolver = SimpleNamespace(base_line=lambda *args: (_ for _ in ()).throw(error) if error else found)
		rule = LINK_MAPPINGS["SAP Purchase Invoice"]["purchase_order" if part == "document" else "po_detail"]
		context = {
			"source": {"ItemCode": "B"}, "sap_references": resolver, "company": "Example",
			"company_abbr": "EX", "prefixed_doctypes": ("Purchase Order", "Item"),
		}
		with patch.object(transforms, "_linked_document_exists", return_value=exists), \
				patch.object(transforms.frappe.db, "get_value", return_value=item):
			return transforms.sap_base_document_link(rule, context)

	def test_transform_links_document_and_row(self):
		self.assertEqual(self._link("document"), "EX-7")
		item = frappe._dict(name="row-2", item_code="EX-B")
		self.assertEqual(self._link("row", item=item), "row-2")

	def test_transform_leaves_link_empty_instead_of_failing(self):
		self.assertIsNone(self._link("document", exists=False))
		self.assertIsNone(self._link("document", found=None))
		self.assertIsNone(self._link("document", error=SAPReferenceError("gone")))
		self.assertIsNone(self._link("row", item=frappe._dict(name="row-2", item_code="EX-OTHER")))

	def test_catalog_has_the_link_rules(self):
		path = Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json"))
		catalog = {entry["name"]: entry for entry in json.loads(path.read_text())}
		for mapping, rules in LINK_MAPPINGS.items():
			for field, rule in rules.items():
				with self.subTest(mapping=mapping, field=field):
					self.assertEqual(catalog[mapping]["field_mapping"]["items"]["mapping"][field], rule)

	def test_status_counts_only_submitted_documents_of_sap_companies(self):
		with patch("emkan_insights.sap.document_links.frappe.db.sql", return_value=[[0]]) as sql:
			update_purchase_status(["Example"])
		updates = [call.args for call in sql.call_args_list if call.args[0].lstrip().startswith("update")]
		self.assertEqual(len(updates), 7)
		self.assertTrue(all(args[1] == {"companies": ["Example"]} for args in updates))
		self.assertIn("pr.docstatus = 1", updates[0][0])
		self.assertIn("sum(pri.qty * if(ifnull(pri.conversion_factor, 0) = 0, 1, pri.conversion_factor))", updates[0][0])
		self.assertIn("pi.docstatus = 1", updates[1][0])

	def test_id_refetch_stays_under_sap_query_length(self):
		import importlib
		from urllib.parse import urlencode

		fetch = importlib.import_module("emkan_insights.sap.services.fetch")
		ids = list(range(10000, 13000))
		chunks = fetch._id_chunks(ids, "DocEntry", "")
		self.assertEqual([value for chunk in chunks for value in chunk], ids)
		for chunk in chunks:
			query = urlencode({"$filter": "(" + " or ".join(f"DocEntry eq {v}" for v in chunk) + ")", "$select": "DocEntry,CardCode"})
			# SAP error 207: query string exceeds the maximum length 2048.
			self.assertLess(len(query), 2048 - 100)
			self.assertLessEqual(len(chunk), fetch.ID_FETCH_CHUNK)

	def test_sales_chain_rules(self):
		invoice = LINK_MAPPINGS["SAP Sales Invoice"]
		# An invoice line copied from a delivery reaches the order through it.
		self.assertEqual(invoice["so_detail"]["transform_config"]["through"], [15])
		self.assertEqual(invoice["dn_detail"]["transform_config"]["base_type"], 15)
		self.assertEqual(LINK_MAPPINGS["SAP Delivery Note"]["so_detail"]["transform_config"]["item_doctype"], "Sales Order Item")
		self.assertEqual(LINK_MAPPINGS["SAP Sales Order"]["quotation_item"]["transform_config"]["base_type"], 23)
		self.assertEqual(SAPReferenceResolver.BASE_ENTITIES[17], "Orders")

	def test_sales_status_counts_only_submitted_documents(self):
		from emkan_insights.sap.document_links import update_sales_status

		with patch("emkan_insights.sap.document_links.frappe.db.sql", return_value=[[0]]) as sql:
			update_sales_status(["Example"])
		updates = [call.args for call in sql.call_args_list if call.args[0].lstrip().startswith("update")]
		self.assertEqual(len(updates), 7)
		self.assertIn("dn.docstatus = 1", updates[0][0])
		self.assertIn("si.docstatus = 1", updates[1][0])
		self.assertIn("so.billing_status", updates[5][0])
		# Invoice lines not copied from a delivery count as delivered; service-only orders skip delivery.
		self.assertIn("ifnull(sii.dn_detail, '') = ''", updates[0][0])
		self.assertIn("skip_delivery_note", updates[3][0])
		self.assertIn("'Not Applicable'", updates[5][0])

	def test_stock_transfer_line_names_its_transfer_request(self):
		requests = {12438: [{"LineNum": 0, "ItemCode": "MA1"}]}

		class StockClient:
			def get(self, entity, params):
				self.request = (entity, params["$select"])
				return {"value": [{"StockTransferLines": requests[int(params["$filter"].split(" eq ")[1])]}]}

		client = StockClient()
		resolver = SAPReferenceResolver(client)
		line = {"BaseType": "InventoryTransferRequest", "BaseEntry": 12438, "BaseLine": 0, "ItemCode": "MA1"}
		self.assertEqual(resolver.base_line(line, 1250000001), ("12438", 1))
		self.assertEqual(client.request, ("InventoryTransferRequests", "StockTransferLines"))
		self.assertIsNone(resolver.base_line({"BaseType": "Default", "BaseEntry": None}, 1250000001))

	def test_transfer_request_name_carries_its_staging_prefix(self):
		rule = LINK_MAPPINGS["SAP Stock Entry Transfer"]["material_request"]
		resolver = SimpleNamespace(base_line=lambda *args: ("12438", 1))
		context = {
			"source": {"ItemCode": "MA1"}, "sap_references": resolver, "company": "Example",
			"company_abbr": "EX", "prefixed_doctypes": ("Material Request",),
		}
		with patch.object(transforms, "_linked_document_exists", return_value=True):
			self.assertEqual(transforms.sap_base_document_link(rule, context), "EX-transfer_request:12438")

	def test_material_request_status_counts_orders_transfers_and_receipts(self):
		from emkan_insights.sap.document_links import update_material_request_status

		with patch("emkan_insights.sap.document_links.frappe.db.sql", return_value=[[0]]) as sql:
			update_material_request_status(["Example"])
		updates = [call.args for call in sql.call_args_list if call.args[0].lstrip().startswith("update")]
		self.assertEqual(len(updates), 4)
		self.assertIn("`tabStock Entry Detail`", updates[0][0])
		self.assertIn("po.docstatus = 1", updates[0][0])
		self.assertIn("pri.purchase_order_item", updates[1][0])
		self.assertIn("'Transferred'", updates[3][0])
