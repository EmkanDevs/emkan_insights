from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.deletion import (
	SAPDeletionError,
	_deletion_blocked,
	_fetch_remote_ids,
	_get_target_names,
	_reconcile_batch,
	_validate_snapshot,
	reconcile_mapping_deletions,
)


class TestSAPDeletion(FrappeTestCase):
	@patch("emkan_insights.sap.deletion._log_result")
	@patch("emkan_insights.sap.deletion._get_staging_rows", return_value={})
	@patch("emkan_insights.sap.deletion.SAPB1Client.from_configuration")
	@patch("emkan_insights.sap.deletion.get_sync_context")
	@patch("emkan_insights.sap.deletion.frappe.get_doc")
	def test_reconciliation_uses_supplied_snapshot_without_fetching_again(
		self, get_doc, get_sync_context, client_factory, _get_staging_rows, _log_result
	):
		get_sync_context.return_value = SimpleNamespace(mapping_name="SAP Account")
		get_doc.return_value = SimpleNamespace()

		result = reconcile_mapping_deletions("ROW-1", remote_ids={"100"})

		self.assertEqual(result["remote"], 1)
		client_factory.assert_not_called()

	@patch("emkan_insights.sap.deletion._company_filter", return_value={"company": "Emkan"})
	@patch("emkan_insights.sap.deletion.frappe.get_all")
	def test_account_deletion_finds_name_based_target(self, get_all, _company):
		get_all.side_effect = [
			[SimpleNamespace(remote_id="1000", json='{"account_name": "Cash - 1000"}')],
			["Cash - 1000"],
		]
		context = SimpleNamespace(
			erp_sap_id_fieldname=None,
			target_doctype="Account",
			source_doctype="External Account",
			configuration="Emkan",
			bulk=SimpleNamespace(abbr_doctypes=frozenset(), company_abbr=""),
		)

		self.assertEqual(_get_target_names(context, ["1000"]), ["Cash - 1000"])
		self.assertEqual(
			get_all.call_args.kwargs["filters"],
			{"name": ["in", ["1000", "Cash - 1000"]], "company": "Emkan"},
		)

	def test_full_snapshot_uses_mapping_filter_and_nested_rows(self):
		client = Mock()
		client.fetch_all.return_value = [
			{
				"CardCode": "C-1",
				"ContactEmployees": [{"InternalCode": 10}, {"InternalCode": 11}],
			}
		]
		mapping = SimpleNamespace(
			name="SAP Customer Contact",
			sap_doctype="BusinessPartners",
			sap_filter="CardType eq 'cCustomer'",
			date_filter_field="UpdateDate",
			source_array_field="ContactEmployees",
			sap_id_field="InternalCode",
		)

		self.assertEqual(_fetch_remote_ids(client, mapping), {"10", "11"})
		client.fetch_all.assert_called_once_with(
			"BusinessPartners",
			params={"$filter": "(CardType eq 'cCustomer')"},
		)

	def test_remote_ids_include_mapping_prefix(self):
		client = Mock()
		client.fetch_all.return_value = [{"DocEntry": 7}]
		mapping = SimpleNamespace(
			name="SAP Payment Incoming Detail",
			sap_doctype="IncomingPayments",
			sap_filter=None,
			date_filter_field=None,
			full_snapshot_sync=1,
			source_array_field=None,
			sap_id_field="DocEntry",
			sap_id_prefix="incoming:",
		)

		self.assertEqual(_fetch_remote_ids(client, mapping), {"incoming:7"})

	def test_remote_ids_use_composite_journal_line_key(self):
		client = Mock()
		client.fetch_all.return_value = [{
			"JdtNum": 280,
			"JournalEntryLines": [{"JdtNum": 280, "Line_ID": 0, "Debit": 10}],
		}]
		mapping = SimpleNamespace(
			name="SAP GL Journal Detail",
			sap_doctype="JournalEntries",
			sap_filter=None,
			date_filter_field=None,
			full_snapshot_sync=1,
			source_array_field="JournalEntryLines",
			sap_id_field="JdtNum+Line_ID",
			sap_id_prefix="journal:",
		)

		self.assertEqual(_fetch_remote_ids(client, mapping), {"journal:280:0"})

	def test_empty_snapshot_cannot_delete_existing_staging(self):
		context = SimpleNamespace(mapping_name="SAP Item")
		with self.assertRaises(SAPDeletionError):
			_validate_snapshot(context, set(), {"ITEM-1": ["STAGE-1"]})

	def _context(self, target_doctype, abbr_doctypes=frozenset(), erp_sap_id_fieldname=None):
		return SimpleNamespace(
			mapping_name=f"SAP {target_doctype}",
			configuration="Samif",
			target_doctype=target_doctype,
			source_doctype=f"External {target_doctype}",
			erp_sap_id_fieldname=erp_sap_id_fieldname,
			bulk=SimpleNamespace(abbr_doctypes=frozenset(abbr_doctypes), company_abbr="S"),
		)

	@patch("emkan_insights.sap.deletion.frappe.db.commit")
	@patch("emkan_insights.sap.deletion.frappe.db.savepoint")
	@patch("emkan_insights.sap.deletion._delete_rows_with_children")
	@patch("emkan_insights.sap.deletion._get_target_names")
	def test_shared_master_keeps_erpnext_record_and_drops_only_staging(
		self, get_target_names, delete_rows, _savepoint, _commit
	):
		# UOM has no company field and no company prefix: Emkan's SAP may still use "BOX".
		result = {"deleted": 0, "already_missing": 0, "kept_shared": 0, "failed": 0, "errors": []}

		_reconcile_batch(self._context("UOM"), ["BOX"], {"BOX": ["STAGE-BOX"]}, result)

		get_target_names.assert_not_called()
		self.assertEqual(delete_rows.call_args_list[0].args, ("UOM", []))
		self.assertEqual(delete_rows.call_args_list[1].args, ("External UOM", ["STAGE-BOX"]))
		self.assertEqual((result["deleted"], result["kept_shared"], result["already_missing"]), (0, 1, 0))

	@patch("emkan_insights.sap.deletion.frappe.db.commit")
	@patch("emkan_insights.sap.deletion.frappe.db.savepoint")
	@patch("emkan_insights.sap.deletion._delete_rows_with_children")
	@patch("emkan_insights.sap.deletion._get_target_names", return_value=["S-WH9"])
	def test_company_prefixed_master_is_still_deleted(self, _names, delete_rows, _savepoint, _commit):
		result = {"deleted": 0, "already_missing": 0, "kept_shared": 0, "failed": 0, "errors": []}

		# Warehouse has a company field, so the record belongs to this company.
		_reconcile_batch(self._context("Warehouse"), ["WH9"], {"WH9": ["STAGE-WH9"]}, result)

		self.assertEqual(delete_rows.call_args_list[0].args, ("Warehouse", ["S-WH9"]))
		self.assertEqual((result["deleted"], result["kept_shared"]), (1, 0))

	@patch("emkan_insights.sap.deletion._company_filter", return_value={"company": "Samif"})
	@patch("emkan_insights.sap.deletion.frappe.get_all", return_value=[])
	def test_sap_id_targets_are_matched_only_in_this_company(self, get_all, _company):
		# DocEntry 42 exists in Emkan's SAP too; only Samif's document may be deleted.
		_get_target_names(self._context("Payment Entry", erp_sap_id_fieldname="custom_sap_id"), ["42"])

		self.assertEqual(
			get_all.call_args.kwargs["filters"],
			{"custom_sap_id": ["in", ["42"]], "company": "Samif"},
		)

	def test_company_filter_applies_only_to_company_doctypes(self):
		from emkan_insights.sap.deletion import _company_filter

		with patch("emkan_insights.sap.deletion.frappe.get_meta") as get_meta, \
			patch("emkan_insights.sap.deletion.frappe.db.get_value", return_value="Samif"):
			get_meta.return_value.has_field.side_effect = lambda field: field == "company"
			self.assertEqual(_company_filter(self._context("Payment Entry")), {"company": "Samif"})
		self.assertTrue(frappe.get_meta("Payment Entry").has_field("company"))
		self.assertEqual(_company_filter(self._context("UOM")), {})

	def test_deletion_limit(self):
		self.assertFalse(_deletion_blocked(3, 10))  # a handful of rows on a small table
		self.assertFalse(_deletion_blocked(9, 20))  # under the 10-row floor for the share rule
		self.assertTrue(_deletion_blocked(10, 100))  # 10% of the staged rows
		self.assertFalse(_deletion_blocked(40, 10000))  # 0.4%
		self.assertTrue(_deletion_blocked(51, 100000))  # over the absolute row limit

	@patch("emkan_insights.sap.deletion._reconcile_batch")
	@patch("emkan_insights.sap.deletion.frappe.log_error")
	@patch("emkan_insights.sap.deletion._get_staging_rows")
	@patch("emkan_insights.sap.deletion.get_sync_context")
	@patch("emkan_insights.sap.deletion.frappe.get_doc")
	def test_blocked_snapshot_deletes_nothing_unless_forced(
		self, get_doc, get_sync_context, get_staging_rows, log_error, reconcile_batch
	):
		get_sync_context.return_value = self._context("Item")
		get_doc.return_value = SimpleNamespace()
		get_staging_rows.return_value = {f"ITEM-{n}": [f"S-{n}"] for n in range(100)}
		snapshot = {f"ITEM-{n}" for n in range(30)}  # 70 of 100 items gone from SAP

		result = reconcile_mapping_deletions("ROW-1", remote_ids=snapshot)

		self.assertEqual(result["status"], "blocked")
		reconcile_batch.assert_not_called()
		self.assertIn("SAP Deletion Blocked", log_error.call_args.kwargs["title"])

		with patch("emkan_insights.sap.deletion._order_missing_ids", side_effect=lambda c, ids: sorted(ids)), \
			patch("emkan_insights.sap.deletion._rebuild_tree"), patch("emkan_insights.sap.deletion.frappe.db.commit"):
			forced = reconcile_mapping_deletions("ROW-1", remote_ids=snapshot, force=True)

		self.assertEqual(forced["status"], "complete")
		reconcile_batch.assert_called()
