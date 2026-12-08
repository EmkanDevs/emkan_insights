from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.document_taxes import INPUT_VAT, OUTPUT_VAT, TAX_MAPPINGS
from emkan_insights.sap.services.transforms import sap_sales_tax_rows, sap_tax_total

MODULE = "emkan_insights.sap.services.transforms"


def _rows(source, vat=INPUT_VAT, currency="SAR"):
	with patch(f"{MODULE}.lookup", side_effect=lambda number, rule, context: f"{number} - EX"), \
			patch(f"{MODULE}.frappe.get_cached_value", return_value=currency):
		return sap_sales_tax_rows({"transform_config": vat}, {"source": source, "company": "Example"})


class TestDocumentTaxes(FrappeTestCase):
	def test_purchase_vat_row_per_rate(self):
		rows = _rows({
			"DocCurrency": "SAR", "DocTotal": 1265, "VatSum": 165,
			"DocumentLines": [
				{"TaxTotal": 150, "TaxPercentagePerRow": 15.0},
				{"TaxTotal": 15, "TaxPercentagePerRow": 15.0},
				{"TaxTotal": 0, "TaxPercentagePerRow": 0.0},
			],
		})
		self.assertEqual(len(rows), 1)
		row = rows[0]
		self.assertEqual(row["account_head"], "1155101 - EX")
		self.assertEqual((row["category"], row["add_deduct_tax"], row["charge_type"]), ("Total", "Add", "Actual"))
		self.assertEqual((row["tax_amount"], row["base_tax_amount"]), (165, 165))
		self.assertEqual(row["description"], "Input VAT 15%")
		# The last row's running total is the grand total.
		self.assertEqual((row["total"], row["base_total"]), (1265, 1265))

	def test_header_discount_splits_the_vat_total_by_rate(self):
		# SAP Emkan purchase invoice 39: one 15% line of 675 VAT, 50% header discount, VatSum 337.5.
		rows = _rows({
			"DocCurrency": "SAR", "DocTotal": 2587.5, "VatSum": 337.5,
			"DocumentLines": [
				{"TaxTotal": 675, "TaxPercentagePerRow": 15.0},
				{"TaxTotal": 25, "TaxPercentagePerRow": 5.0},
			],
		})
		amounts = {row["description"]: row["tax_amount"] for row in rows}
		self.assertAlmostEqual(amounts["Input VAT 15%"], 325.446429, places=6)
		self.assertAlmostEqual(sum(amounts.values()), 337.5, places=6)
		self.assertEqual(rows[-1]["total"], 2587.5)

	def test_sales_rows_use_output_vat_without_purchase_fields(self):
		rows = _rows({"DocCurrency": "SAR", "DocTotal": 115, "VatSum": 15,
			"DocumentLines": [{"TaxTotal": 15, "TaxPercentagePerRow": 15.0}]}, vat=OUTPUT_VAT)
		self.assertEqual(rows[0]["account_head"], "2144101 - EX")
		self.assertNotIn("category", rows[0])

	def test_no_vat_gives_no_rows(self):
		self.assertEqual(_rows({"DocTotal": 100, "VatSum": 0, "DocumentLines": [{"TaxTotal": 0}]}), [])

	def test_foreign_currency_document(self):
		source = {"DocCurrency": "USD", "DocTotal": 375, "DocTotalFc": 100, "VatSum": 37.5, "VatSumFc": 10,
			"DocumentLines": [{"TaxTotal": 37.5, "TaxPercentagePerRow": 15.0}]}
		row = _rows(source, vat=OUTPUT_VAT)[0]
		self.assertEqual((row["tax_amount"], row["base_tax_amount"], row["total"], row["base_total"]), (10, 37.5, 100, 375))
		with patch(f"{MODULE}.frappe.get_cached_value", return_value="SAR"):
			context = {"source": source, "company": "Example"}
			self.assertEqual(sap_tax_total({}, context), 10)
			self.assertEqual(sap_tax_total({"transform_config": {"currency": "company"}}, context), 37.5)

	def test_unmapped_rate_fails(self):
		with self.assertRaises(frappe.ValidationError):
			_rows({"DocTotal": 120, "VatSum": 20, "DocumentLines": [{"TaxTotal": 20, "TaxPercentagePerRow": 20.0}]})

	def test_catalog_has_the_tax_rules(self):
		import json
		from pathlib import Path

		path = Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json"))
		catalog = {entry["name"]: entry for entry in json.loads(path.read_text())}
		for mapping, rules in TAX_MAPPINGS.items():
			for field, rule in rules.items():
				with self.subTest(mapping=mapping, field=field):
					self.assertEqual(catalog[mapping]["field_mapping"][field], rule)
