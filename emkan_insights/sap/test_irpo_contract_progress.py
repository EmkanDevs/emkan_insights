import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from frappe.utils import getdate

from emkan_insights.sap.services import _sap_record_id
from emkan_insights.sap.services.client import SAPB1Client
from emkan_insights.sap.services.mapper import Mapper

CATALOG = Path(__file__).with_name("mapping_catalog.json")

IRPO_ROW = {
	"ContractNo": "ASC-WTR-SUB-045", "ContractEntry": 761,
	"ContractName": "Miscellaneous Light Steel Structure SA & SWCC", "ContractArea": "Abqaiq",
	"ProjectCode": "SUB-0048", "CardCode": "C0078", "CardName": "AL SHARIF GROUP",
	"RPOEntry": 4159, "RPONo": "R-84716-MISC", "RPOSalesOrderNo": 24000355, "RPODate": "2024-05-13",
	"RPOValue": 517500.0, "IRPOEntry": 2190, "IRPONo": 91000897, "IRPOTitle": "Miscellaneous Light Steel Stru",
	"IRPOStatus": "I", "IRPOValue": 450000.0, "IRPOUnbilledAmount": 328448.728, "IRPOProgressAmount": 0.0,
	"IRPOLastProgressYear": None, "RPOProgressAmount": 328448.728, "RPOLastProgressDate": "2024-07-16",
	"FinalJVAmount": 328448.728, "JVCount": 2, "LastJEEntry": 152978, "PendingJVAmount": 0.0,
	"ReversedJVAmount": 0.0,
}


def catalog_mapping(name):
	entry = next(m for m in json.loads(CATALOG.read_text()) if m["name"] == name)
	return type("Mapping", (), {**entry, "field_mapping": json.dumps(entry["field_mapping"])})()


class TestIRPOContractProgress(TestCase):
	def test_sml_view_next_link_resolves_under_sml_svc(self):
		client = SAPB1Client("https://sap.example.com", "company", "user", "secret")
		pages = iter([
			{"value": [{"IRPOEntry": 1}], "@odata.nextLink": "ERPNContractProgressQuery?$skip=1"},
			{"value": [{"IRPOEntry": 2}]},
		])
		endpoints = []

		def get_page(endpoint, params=None):
			endpoints.append(endpoint)
			return next(pages)

		with patch.object(client, "get", side_effect=get_page):
			records = client.fetch_all("sml.svc/ERPNContractProgressQuery")
		self.assertEqual([r["IRPOEntry"] for r in records], [1, 2])
		self.assertEqual(
			endpoints[1],
			"https://sap.example.com/b1s/v2/sml.svc/ERPNContractProgressQuery?$skip=1",
		)

	def test_entity_set_next_link_is_unchanged(self):
		client = SAPB1Client("https://sap.example.com", "company", "user", "secret")
		pages = iter([{"value": [], "@odata.nextLink": "Items?$skip=1"}, {"value": []}])
		endpoints = []

		def get_page(endpoint, params=None):
			endpoints.append(endpoint)
			return next(pages)

		with patch.object(client, "get", side_effect=get_page):
			client.fetch_all("Items")
		self.assertEqual(endpoints[1], "https://sap.example.com/b1s/v2/Items?$skip=1")

	def test_every_view_row_has_one_key(self):
		irpo = catalog_mapping("SAP IRPO Contract Progress")
		rpo = catalog_mapping("SAP RPO Contract Progress")
		self.assertEqual(irpo.sap_filter, "IRPOEntry ne null")
		self.assertEqual(rpo.sap_filter, "IRPOEntry eq null")
		self.assertEqual(f"{irpo.sap_id_prefix}{_sap_record_id(IRPO_ROW, irpo.sap_id_field)}", "irpo:2190")
		rpo_only = {**IRPO_ROW, "IRPOEntry": None}
		self.assertEqual(f"{rpo.sap_id_prefix}{_sap_record_id(rpo_only, rpo.sap_id_field)}", "rpo:4159")
		for mapping in (irpo, rpo):
			self.assertTrue(mapping.full_snapshot_sync)
			self.assertTrue(mapping.abbr_required)

	def test_irpo_row_maps_codes_links_and_amounts(self):
		mapper = Mapper(
			catalog_mapping("SAP IRPO Contract Progress"),
			context={"company": "Test Company", "currency": "SAR"},
		)
		with patch("emkan_insights.sap.services.mapper.Mapper.fill_item_uoms"):
			doc = mapper.map(IRPO_ROW)
		self.assertNotIn("_sap_mapping_errors", doc)
		self.assertEqual(doc["doctype"], "IRPO Contract Progress")
		self.assertEqual(doc["row_type"], "IRPO")
		self.assertEqual(doc["company"], "Test Company")
		# Link values are raw SAP keys; sync adds the company prefix.
		self.assertEqual(
			(doc["sales_order"], doc["project"], doc["customer"], doc["last_journal_entry"]),
			(4159, "SUB-0048", "C0078", 152978),
		)
		self.assertEqual(getdate(doc["rpo_date"]), getdate("2024-05-13"))
		self.assertEqual(doc["irpo_value"], 450000.0)
		self.assertEqual(doc["final_jv_amount"], 328448.728)
		self.assertEqual(doc["irpo_status"], "I")
