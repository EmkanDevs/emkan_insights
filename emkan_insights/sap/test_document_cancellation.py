import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.document_cancellation import DOCUMENT_MAPPINGS, DOCSTATUS_RULE, sync_gl_cancellation
from emkan_insights.sap.services.mapper import Mapper


class TestDocumentCancellation(FrappeTestCase):
	def _docstatus(self, record):
		return Mapper(SimpleNamespace(erp_doctype="Purchase Invoice", field_mapping={"docstatus": DOCSTATUS_RULE})).map(record)["docstatus"]

	def test_posted_invoice_is_submitted_whatever_the_submitted_flag(self):
		# SAP's Submitted flag is not about posting: open invoices with Submitted tNO are posted.
		self.assertEqual(self._docstatus({"Cancelled": "tNO", "CancelStatus": "csNo", "Submitted": "tNO", "DocumentStatus": "bost_Open"}), 1)
		self.assertEqual(self._docstatus({"Cancelled": "tNO", "CancelStatus": "csNo", "DocumentStatus": "bost_Close"}), 1)

	def test_cancelled_original_and_cancelling_document_are_both_cancelled(self):
		self.assertEqual(self._docstatus({"Cancelled": "tYES", "CancelStatus": "csYes"}), 2)
		self.assertEqual(self._docstatus({"Cancelled": "tNO", "CancelStatus": "csCancellation"}), 2)

	def test_catalog_uses_the_rule_for_every_document_mapping(self):
		path = Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json"))
		catalog = {entry["name"]: entry for entry in json.loads(path.read_text())}
		for mapping in DOCUMENT_MAPPINGS:
			with self.subTest(mapping=mapping):
				self.assertEqual(catalog[mapping]["field_mapping"]["docstatus"], DOCSTATUS_RULE)

	def test_gl_rows_follow_document_docstatus(self):
		with patch("emkan_insights.sap.document_cancellation.frappe.db.sql", return_value=[[0]]) as sql:
			sync_gl_cancellation(["Example"])
		delete, _, update = sql.call_args_list[:3]
		# A draft has no GL rows: they are deleted, not marked cancelled.
		self.assertIn("delete gl from `tabGL Entry` gl", delete.args[0])
		self.assertIn("doc.docstatus = 0", delete.args[0])
		self.assertEqual(delete.args[1]["companies"], ["Example"])
		# A cancelled document's rows are ticked, a submitted one's are live.
		self.assertIn("set gl.is_cancelled = if(doc.docstatus = 2, 1, 0)", update.args[0])
		self.assertIn("doc.docstatus in (1, 2)", update.args[0])
		self.assertEqual(update.args[1]["companies"], ["Example"])

	def test_gl_sync_resyncs_staged_rows_with_no_gl_entry(self):
		from emkan_insights.sap.sync import _recover_mislinked_gl_entries

		context = SimpleNamespace(
			bulk=SimpleNamespace(company_abbr="EX", abbr_doctypes={"GL Entry"}), configuration="Config",
			source_doctype="External GL Entry",
		)
		with patch("emkan_insights.sap.sync.frappe.db.sql") as sql, patch("emkan_insights.sap.sync.frappe.db.commit"):
			_recover_mislinked_gl_entries(context)
		query = " ".join(sql.call_args.args[0].split())
		# Rows deleted for a draft come back once the GL sync runs after it is submitted.
		self.assertIn("UPDATE `tabExternal GL Entry` staged", query)
		self.assertIn("LEFT JOIN `tabGL Entry` entry", query)
		self.assertIn("entry.name IS NULL", query)
		self.assertEqual(sql.call_args.args[1], ("EX-", "Config"))

	def test_no_sap_company_changes_nothing(self):
		with patch("emkan_insights.sap.document_cancellation.sap_companies", return_value=[]), \
				patch("emkan_insights.sap.document_cancellation.frappe.db.sql") as sql:
			self.assertEqual(sync_gl_cancellation(), {})
		sql.assert_not_called()

	def test_gl_rows_on_journal_move_to_the_imported_posting_document(self):
		from emkan_insights.sap.document_cancellation import relink_gl_to_documents

		client = SimpleNamespace(fetch_all=lambda entity, params: [{"JdtNum": 7, "Original": 12}, {"JdtNum": 8, "Original": 99}])
		statements = []

		def sql(query, values=None, *args, **kwargs):
			statements.append((" ".join(query.split()), values))
			if "distinct json_unquote" in query:
				self.assertIn("`tabExternal GL Entry` staged", query)
				return [("ttVendorPayment",)]
			return [[1]]

		module = "emkan_insights.sap.document_cancellation.frappe"
		with patch(f"{module}.db.get_value", return_value="Example"), \
				patch(f"{module}.get_cached_value", return_value="EX"), \
				patch(f"{module}.get_all", side_effect=[["Payment Entry", "GL Entry"], ["EX-outgoing:12"]]), \
				patch(f"{module}.db.sql", side_effect=sql), patch(f"{module}.db.commit"):
			result = relink_gl_to_documents("Config", client)
		updates = [values for query, values in statements if query.startswith("update `tabGL Entry`")]
		# Journal 8 posted payment 99, which is not imported: its rows stay on the journal.
		self.assertEqual(updates, [("Payment Entry", "EX-outgoing:12", "EX-journal:7:%", "Example")])
		self.assertEqual(result, {"ttVendorPayment": 1})

	def test_gl_voucher_subtype_follows_erpnext(self):
		from emkan_insights.sap.document_cancellation import sync_gl_voucher_subtype

		with patch("emkan_insights.sap.document_cancellation.frappe.db.sql", return_value=[[0]]) as sql:
			sync_gl_voucher_subtype(["Example"])
		updates = {
			call.args[1]["voucher_type"]: " ".join(call.args[0].split())
			for call in sql.call_args_list if call.args[0].lstrip().startswith("update")
		}
		# The subtype ERPNext's AccountsController.get_voucher_subtype writes, not SAP's ttAPInvoice.
		self.assertIn("set gl.voucher_subtype = if(doc.is_return, 'Debit Note', 'Purchase Invoice')", updates["Purchase Invoice"])
		self.assertIn("if(doc.is_debit_note, 'Debit Note', 'Sales Invoice')", updates["Sales Invoice"])
		self.assertIn("set gl.voucher_subtype = doc.payment_type", updates["Payment Entry"])
		self.assertIn("set gl.voucher_subtype = doc.stock_entry_type", updates["Stock Entry"])
		self.assertIn("set gl.voucher_subtype = doc.voucher_type", updates["Journal Entry"])
		self.assertIn("gl.company in %(companies)s", updates["Journal Entry"])


class TestScopedGlPasses(FrappeTestCase):
	def _voucher_types(self, function, voucher_types):
		with patch("emkan_insights.sap.document_cancellation.frappe.db.sql", return_value=[[0]]) as sql:
			function(["Example"], voucher_types)
		return {
			call.args[1]["voucher_type"] for call in sql.call_args_list
			if isinstance(call.args[1] if len(call.args) > 1 else None, dict)
		}

	def test_document_sync_touches_only_its_own_vouchers(self):
		from emkan_insights.sap.document_cancellation import sync_gl_voucher_subtype

		self.assertEqual(self._voucher_types(sync_gl_cancellation, ["Purchase Invoice"]), {"Purchase Invoice"})
		self.assertEqual(self._voucher_types(sync_gl_voucher_subtype, ["Delivery Note"]), {"Delivery Note"})

	def test_gl_sync_touches_every_voucher_type(self):
		from emkan_insights.sap.document_cancellation import GL_VOUCHER_TYPES

		self.assertEqual(self._voucher_types(sync_gl_cancellation, None), set(GL_VOUCHER_TYPES))

	def test_unknown_voucher_type_does_nothing(self):
		self.assertEqual(self._voucher_types(sync_gl_cancellation, ["Asset"]), set())
