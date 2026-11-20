from types import SimpleNamespace
from unittest.mock import patch

from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.review_mappings import REVIEW_MAPPINGS
from emkan_insights.sap.services.fetch import _flatten_records
from emkan_insights.sap.services.mapper import Mapper
from emkan_insights.sap.stock_valuation import LedgerRow, replay


def _row(name, qty, *, item="I", warehouse="W1", date="2026-01-01", value=None, cancelled=False):
	voucher, _, line = name.rpartition(":")
	return LedgerRow(
		name=name, item_code=item, warehouse=warehouse, posting_date=date,
		voucher_no=voucher, voucher_detail_no=line, actual_qty=qty,
		sap_value=value or 0.0, has_sap_value=value is not None, is_cancelled=cancelled,
	)


def _map(definition, document):
	row = _flatten_records([document], definition["source_array"], include_parent=True)[0]
	mapping = SimpleNamespace(erp_doctype="Stock Ledger Entry", field_mapping=definition["field_mapping"])
	with patch.object(Mapper, "fill_item_uoms"):
		return Mapper(mapping, context={"company": "Example", "currency": "SAR", "configuration_name": "Example"}).map(row)


class TestStockValueMappings(FrappeTestCase):
	def test_goods_receipt_po_value_is_line_total_less_header_discount(self):
		mapped = _map(REVIEW_MAPPINGS["SAP Stock Purchase Receipt Detail"], {
			"DocEntry": 1309, "DocDate": "2026-01-02", "DiscountPercent": 6.976744,
			"DocumentLines": [{"LineNum": 0, "ItemCode": "T", "WarehouseCode": "01", "Quantity": 4,
				"LineTotal": 1720.0, "DiscountPercent": 0}],
		})
		# SAP posted 1600.00 to inventory for this GRPO.
		self.assertAlmostEqual(mapped["sap_stock_value"], 1600.0, places=2)
		self.assertEqual(mapped["has_sap_stock_value"], 1)
		self.assertNotIn("incoming_rate", mapped)

	def test_purchase_return_value_is_negative(self):
		mapped = _map(REVIEW_MAPPINGS["SAP Stock Purchase Return Detail"], {
			"DocEntry": 5, "DocDate": "2026-01-02", "DiscountPercent": 0, "DocType": "dDocument_Items",
			"DocumentLines": [{"LineNum": 0, "ItemCode": "T", "WarehouseCode": "01", "Quantity": 2, "LineTotal": 50.0}],
		})
		self.assertEqual((mapped["actual_qty"], mapped["sap_stock_value"]), (-2, -50.0))

	def test_opening_and_revaluation_use_posted_values(self):
		opening = _map(REVIEW_MAPPINGS["SAP Stock Opening Balance Detail"], {
			"DocumentEntry": 7, "PostingDate": "2024-08-01",
			"InventoryOpeningBalanceLines": [{"LineNumber": 1, "ItemCode": "C", "WarehouseCode": "01",
				"OpeningBalance": 5, "Price": 6.57, "PostedValueLC": 32.85}],
		})
		self.assertEqual(opening["sap_stock_value"], 32.85)
		revaluation = _map(REVIEW_MAPPINGS["SAP Stock Revaluation Detail"], {
			"DocEntry": 12, "DocDate": "2024-11-09",
			"MaterialRevaluationLines": [{"LineNum": 0, "ItemCode": "C", "WarehouseCode": "01",
				"Price": 1.77, "OnHand": 496, "RevalAmountToStock": -93362.08}],
		})
		self.assertEqual(
			(revaluation["actual_qty"], revaluation["sap_stock_value"], revaluation["voucher_no"]),
			(0, -93362.08, "revaluation:12"),
		)

	def test_goods_issue_and_transfer_are_valued_at_cost_not_line_price(self):
		for name in ("SAP Stock Goods Issue Detail", "SAP Stock Transfer Detail", "SAP Stock Transfer Receipt Detail"):
			rules = REVIEW_MAPPINGS[name]["field_mapping"]
			self.assertEqual(rules["has_sap_stock_value"]["transform_config"]["value"], 0, name)


class TestStockValuationReplay(FrappeTestCase):
	def test_issue_leaves_at_moving_average(self):
		values = replay([
			_row("grpo:1:0", 10, value=100.0, date="2026-01-01"),
			_row("grpo:2:0", 10, value=300.0, date="2026-01-02"),
			_row("goods-out:3:0", -5, date="2026-01-03"),
		])
		svd, incoming, outgoing, rate, qty_after, stock_value = values["goods-out:3:0"]
		self.assertEqual((svd, outgoing, rate, qty_after, stock_value), (-100.0, 20.0, 20.0, 15.0, 300.0))
		self.assertEqual(values["grpo:2:0"][1], 30.0)

	def test_receipts_come_before_issues_on_the_same_day(self):
		values = replay([
			_row("goods-out:3:0", -5, date="2026-01-02"),
			_row("grpo:1:0", 10, value=100.0, date="2026-01-01"),
			_row("grpo:2:0", 10, value=300.0, date="2026-01-02"),
		])
		self.assertEqual(values["goods-out:3:0"][0], -100.0)

	def test_transfer_carries_its_value_between_warehouses(self):
		values = replay([
			_row("grpo:1:0", 10, value=100.0, warehouse="A"),
			_row("grpo:2:0", 10, value=500.0, warehouse="B"),
			_row("transfer:5:0", -4, warehouse="A", date="2026-01-02"),
			_row("transfer-in:5:0", 4, warehouse="B", date="2026-01-02"),
		])
		self.assertEqual(values["transfer:5:0"][0], -40.0)
		self.assertEqual(values["transfer-in:5:0"][0], 40.0)
		self.assertEqual(values["transfer-in:5:0"][5], 540.0)

	def test_company_average_spans_warehouses(self):
		values = replay([
			_row("grpo:1:0", 10, value=100.0, warehouse="A"),
			_row("grpo:2:0", 10, value=300.0, warehouse="B"),
			_row("goods-out:3:0", -5, warehouse="A", date="2026-01-02"),
		], per_warehouse=False)
		self.assertEqual(values["goods-out:3:0"][0], -100.0)

	def test_revaluation_changes_value_without_quantity(self):
		values = replay([
			_row("opening:7:89", 496, value=94240.0),
			_row("revaluation:12:0", 0, value=-93362.08, date="2026-01-02"),
			_row("goods-out:98:9", -400, date="2026-01-03"),
		])
		self.assertAlmostEqual(values["goods-out:98:9"][0], -708.0, places=2)

	def test_zero_stock_keeps_no_value(self):
		values = replay([
			_row("grpo:1:0", 3, value=10.0),
			_row("goods-out:2:0", -3, date="2026-01-02"),
		])
		self.assertEqual(values["goods-out:2:0"][5], 0.0)

	def test_receipt_into_negative_stock_keeps_only_the_remainder(self):
		values = replay([
			_row("goods-out:1:0", -6, date="2026-01-01"),
			_row("goods-in:2:0", 10, value=500.0, date="2026-01-02"),
		])
		self.assertEqual(values["goods-in:2:0"][4:], (4.0, 200.0))

	def test_cancelled_rows_carry_no_value(self):
		values = replay([
			_row("grpo:1:0", 10, value=100.0, cancelled=True),
			_row("grpo:2:0", 10, value=200.0),
		])
		self.assertEqual(values["grpo:1:0"], (0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
		self.assertEqual(values["grpo:2:0"][5], 200.0)


class TestPostingTimeOrder(FrappeTestCase):
	def test_issues_follow_sap_entry_time_within_a_day(self):
		from emkan_insights.sap.stock_valuation import sort_key

		early = _row("issue:9:0", -1)
		early.posting_seconds = 9 * 3600
		late = _row("issue:1:0", -1)
		late.posting_seconds = 10 * 3600
		self.assertEqual(sorted([late, early], key=sort_key), [early, late])

	def test_rows_without_time_keep_receipts_first(self):
		from emkan_insights.sap.stock_valuation import sort_key

		issue, receipt = _row("issue:1:0", -1), _row("receipt:2:0", 1)
		self.assertEqual(sorted([issue, receipt], key=sort_key), [receipt, issue])
