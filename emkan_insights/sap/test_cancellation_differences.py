from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap import cancellation_differences as module

DIMENSIONS = ["party_type", "party", "cost_center"]


def _row(account, amount, **dims):
	return frappe._dict(account=account, amount=amount, amount_in_account_currency=amount, **dims)


class TestCancellationDifferences(FrappeTestCase):
	def test_pair_that_reverses_exactly_posts_nothing(self):
		rows = [_row("2161102 - X", 0), _row("1141101 - X", 0)]
		with patch.object(module.frappe.db, "sql", return_value=rows):
			self.assertEqual(module.pair_leftover("C", "Purchase Receipt", ["X-1", "X-2"], DIMENSIONS), [])

	def test_stock_cancellation_at_other_cost_keeps_the_leftover(self):
		# Petro V GRPO 24000318 / 24000321: 1,936.00 in, 408.51 out, 1,527.49 to Shipping Cost.
		rows = [_row("2161102 - X", 0), _row("1141101 - X", 1527.49), _row("5112301 - X", -1527.49)]
		with patch.object(module.frappe.db, "sql", return_value=rows) as sql:
			lines = module.pair_leftover("C", "Purchase Receipt", ["X-424", "X-436"], DIMENSIONS)
		self.assertEqual([(row.account, row.amount) for row in lines], [("1141101 - X", 1527.49), ("5112301 - X", -1527.49)])
		self.assertEqual(sql.call_args.args[1]["vouchers"], ["X-424", "X-436"])
		query = sql.call_args.args[0]
		# Netted per account (and party on receivable/payable), not per cost center.
		self.assertIn("group by gl.account, if(acc.account_type in ('Receivable', 'Payable'), gl.party_type, null)", query)
		self.assertNotIn("group by gl.account, gl.cost_center", query)
		self.assertIn("as cost_center", query)

	def test_cent_rounding_is_balanced_on_the_largest_line(self):
		rows = [_row("A", 100.004), _row("B", -40.003), _row("C", -59.996)]
		with patch.object(module.frappe.db, "sql", return_value=rows):
			lines = module.pair_leftover("C", "Purchase Receipt", ["1", "2"], DIMENSIONS)
		self.assertEqual(round(sum(row.amount for row in lines), 2), 0)

	def test_unbalanced_pair_is_logged_and_skipped(self):
		rows = [_row("A", 100), _row("B", -90)]
		with patch.object(module.frappe.db, "sql", return_value=rows), patch.object(module.frappe, "log_error") as log:
			self.assertIsNone(module.pair_leftover("C", "Purchase Receipt", ["1", "2"], DIMENSIONS))
		log.assert_called_once()

	def _run(self, cancellations, docs, leftover, existing=()):
		client = MagicMock()
		client.fetch_all.return_value = cancellations

		def get_all(doctype, filters=None, **kwargs):
			if doctype == "External Site Configuration CT":
				return ["SAP Purchase Receipt"]
			if doctype == "Journal Entry":
				return list(existing)
			return docs

		created, removed = [], []
		with patch.object(module.frappe.db, "get_value", return_value="Petro"), \
			patch.object(module.frappe, "get_cached_value", return_value="PVCC"), \
			patch.object(module.frappe, "get_all", side_effect=get_all), \
			patch.object(module.frappe.db, "has_column", return_value=True), \
			patch.object(module.frappe.db, "exists", return_value=False), \
			patch.object(module.frappe.db, "commit"), \
			patch.object(module, "pair_leftover", return_value=leftover) as pair, \
			patch.object(module, "_same", return_value=False), \
			patch.object(module, "_create", side_effect=lambda name, *a: created.append(name)), \
			patch.object(module, "_cancel_and_delete", side_effect=removed.append):
			result = module.sync_cancellation_differences("Petro", client=client)
		return result, created, removed, pair, client

	def test_pair_comes_from_sap_base_entry(self):
		cancellations = [{"DocEntry": 436, "DocNum": 24000321, "DocumentLines": [{"BaseType": 20, "BaseEntry": 424}]}]
		docs = [
			SimpleNamespace(name="PVCC-424", docstatus=2, posting_date="2024-11-21"),
			SimpleNamespace(name="PVCC-436", docstatus=2, posting_date="2024-11-21"),
		]
		result, created, removed, pair, client = self._run(cancellations, docs, [_row("A", 1), _row("B", -1)])
		self.assertEqual(created, ["PVCC-cancel-diff:grpo:436"])
		self.assertEqual(pair.call_args.args[2], ["PVCC-424", "PVCC-436"])
		self.assertEqual(client.fetch_all.call_args.kwargs["params"]["$filter"], "CancelStatus eq 'csCancellation'")
		self.assertEqual(result["created"], 1)

	def test_pair_missing_in_erpnext_keeps_its_entry(self):
		cancellations = [{"DocEntry": 436, "DocumentLines": [{"BaseEntry": 424}]}]
		docs = [SimpleNamespace(name="PVCC-436", docstatus=2, posting_date="2024-11-21")]
		result, created, removed, *_ = self._run(
			cancellations, docs, [_row("A", 1), _row("B", -1)], existing=["PVCC-cancel-diff:grpo:436"],
		)
		self.assertEqual((created, removed), ([], []))
		self.assertEqual(result["skipped: pair not in ERPNext"], 1)
		self.assertEqual(result["kept: pair not computable"], 1)

	def test_pair_not_cancelled_in_erpnext_drops_its_entry(self):
		cancellations = [{"DocEntry": 436, "DocumentLines": [{"BaseEntry": 424}]}]
		docs = [
			SimpleNamespace(name="PVCC-424", docstatus=1, posting_date="2024-11-21"),
			SimpleNamespace(name="PVCC-436", docstatus=2, posting_date="2024-11-21"),
		]
		result, created, removed, *_ = self._run(
			cancellations, docs, [_row("A", 1), _row("B", -1)], existing=["PVCC-cancel-diff:grpo:436"],
		)
		self.assertEqual(created, [])
		self.assertEqual(removed, ["PVCC-cancel-diff:grpo:436"])
		self.assertEqual(result["skipped: pair not cancelled in ERPNext"], 1)

	def test_unbalanced_pair_keeps_its_entry(self):
		cancellations = [{"DocEntry": 436, "DocumentLines": [{"BaseEntry": 424}]}]
		docs = [
			SimpleNamespace(name="PVCC-424", docstatus=2, posting_date="2024-11-21"),
			SimpleNamespace(name="PVCC-436", docstatus=2, posting_date="2024-11-21"),
		]
		result, created, removed, *_ = self._run(cancellations, docs, None, existing=["PVCC-cancel-diff:grpo:436"])
		self.assertEqual((created, removed), ([], []))
		self.assertEqual(result["skipped: does not balance"], 1)

	def test_cancellation_without_single_original_keeps_its_entry(self):
		cancellations = [{"DocEntry": 436, "DocumentLines": [{"BaseEntry": 424}, {"BaseEntry": 425}]}]
		result, created, removed, *_ = self._run(cancellations, [], None, existing=["PVCC-cancel-diff:grpo:436"])
		self.assertEqual((created, removed), ([], []))

	def test_entry_for_a_pair_gone_from_sap_is_cancelled(self):
		result, created, removed, *_ = self._run([], [], None, existing=["PVCC-cancel-diff:grpo:436"])
		self.assertEqual(removed, ["PVCC-cancel-diff:grpo:436"])

	def test_entry_for_a_pair_that_now_nets_to_zero_is_cancelled(self):
		cancellations = [{"DocEntry": 436, "DocumentLines": [{"BaseEntry": 424}]}]
		docs = [
			SimpleNamespace(name="PVCC-424", docstatus=2, posting_date="2024-11-21"),
			SimpleNamespace(name="PVCC-436", docstatus=2, posting_date="2024-11-21"),
		]
		result, created, removed, *_ = self._run(cancellations, docs, [], existing=["PVCC-cancel-diff:grpo:436"])
		self.assertEqual(created, [])
		self.assertEqual(removed, ["PVCC-cancel-diff:grpo:436"])
