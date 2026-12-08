from unittest.mock import patch

from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap import document_totals
from emkan_insights.sap.document_totals import statements_for


def _sql(statements: dict, label: str) -> str:
	return " ".join(statements[label].split())


class TestDocumentTotals(FrappeTestCase):
	def test_invoice_keeps_sap_discount_and_vat_and_records_down_payment(self):
		# SAP PVCC invoice 2000: rows 171300, VAT 25695, DocTotal 24955 after 172040 of down
		# payments drawn. Net stays 171300; the drawn amount is the invoice's advance.
		statements = statements_for("Purchase Invoice")
		totals = _sql(statements, "Purchase Invoice: totals")
		self.assertIn("p.net_total = t.amount - ifnull(p.discount_amount, 0)", totals)
		self.assertNotIn("p.discount_amount = ", totals)
		self.assertNotIn("Purchase Invoice: taxes without rows", statements)
		advance = _sql(statements, "Purchase Invoice: advance")
		self.assertIn("p.total_advance = if(p.net_total + ifnull(p.total_taxes_and_charges, 0) - p.grand_total > 0.01", advance)

	def test_order_without_vat_total_keeps_its_discount(self):
		totals = _sql(statements_for("Purchase Order"), "Purchase Order: totals")
		self.assertIn("p.net_total = t.amount - ifnull(p.discount_amount, 0)", totals)
		self.assertNotIn("p.discount_amount = ", totals)
		taxes = _sql(statements_for("Purchase Order"), "Purchase Order: taxes without rows")
		self.assertIn("greatest(ifnull(p.grand_total, 0) - p.net_total, 0)", taxes)
		self.assertIn("not exists (select 1 from `tabPurchase Taxes and Charges`", taxes)

	def test_rows_get_net_and_base_amounts(self):
		items = _sql(statements_for("Sales Invoice"), "Sales Invoice: item amounts")
		self.assertIn("c.net_amount = c.amount * if(ifnull(p.total, 0) = 0, 1, p.net_total / p.total)", items)
		self.assertIn("c.base_amount = c.amount * if(ifnull(p.conversion_rate, 0) = 0, 1, p.conversion_rate)", items)
		quantities = _sql(statements_for("Sales Invoice"), "Sales Invoice: item quantities")
		self.assertIn("c.stock_qty = c.qty * if(ifnull(c.conversion_factor, 0) = 0, 1, c.conversion_factor)", quantities)

	def test_invoice_outstanding_comes_from_sap(self):
		from emkan_insights.sap.services.transforms import sap_outstanding

		# SAP Saad Ali invoice 2100 was settled without a payment in the Payment Ledger.
		with patch("emkan_insights.sap.services.transforms.frappe.get_cached_value", return_value="SAR"):
			self.assertEqual(sap_outstanding({"source": {"DocCurrency": "SAR", "DocTotal": 4398.75, "PaidToDate": 4398.75}, "company": "X"}), 0)
			self.assertEqual(sap_outstanding({"source": {"DocCurrency": "SAR", "DocTotal": 100, "PaidToDate": 40}, "company": "X"}), 60)
			self.assertEqual(sap_outstanding({"source": {"DocCurrency": "USD", "DocTotal": 375, "DocTotalFc": 100, "PaidToDateFC": 25}, "company": "X"}), 75)
		statements = statements_for("Sales Invoice")
		self.assertNotIn("Sales Invoice: outstanding", statements)
		status = _sql(statements, "Sales Invoice: status")
		self.assertIn("then 'Overdue'", status)
		# Overdue moves with the date: the status covers every invoice, not just new ones.
		self.assertNotIn("since", _sql(statements_for("Sales Invoice", since="2026-11-24"), "Sales Invoice: status"))

	def test_catalog_has_the_outstanding_rule(self):
		import json
		from pathlib import Path

		import frappe

		catalog = {e["name"]: e for e in json.loads(Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json")).read_text())}
		for mapping in document_totals.OUTSTANDING_MAPPINGS:
			self.assertEqual(catalog[mapping]["field_mapping"]["outstanding_amount"], document_totals.OUTSTANDING_RULE)

	def test_stock_entry_values_come_from_the_stock_ledger(self):
		values = _sql(statements_for("Stock Entry"), "Stock Entry: item values")
		self.assertIn("sle.voucher_detail_no = cast(c.idx - 1 as char)", values)
		self.assertIn("sle.item_code = c.item_code", values)
		self.assertIn("p.value_difference = t.incoming - t.outgoing", _sql(statements_for("Stock Entry"), "Stock Entry: totals"))

	def test_since_limits_to_documents_written_by_the_sync(self):
		self.assertIn("p.modified >= %(since)s", _sql(statements_for("Purchase Order", since="2026-11-24"), "Purchase Order: totals"))
		self.assertNotIn("since", _sql(statements_for("Purchase Order"), "Purchase Order: totals"))

	def test_after_sync_runs_what_the_doctype_affects(self):
		module = "emkan_insights.sap.document_totals"
		with patch(f"{module}.update_document_totals", return_value={}) as totals, \
				patch("emkan_insights.sap.document_links.update_purchase_status", return_value={}) as purchase, \
				patch("emkan_insights.sap.document_links.update_sales_status", return_value={}) as sales, \
				patch("emkan_insights.sap.document_links.update_material_request_status", return_value={}) as requests:
			document_totals.after_sync("Purchase Receipt", "Example", "2026-11-24 00:00:00")
			totals.assert_called_once_with(["Example"], ["Purchase Receipt"], since="2026-11-24 00:00:00")
			purchase.assert_called_once_with(["Example"])
			requests.assert_called_once_with(["Example"])
			sales.assert_not_called()
