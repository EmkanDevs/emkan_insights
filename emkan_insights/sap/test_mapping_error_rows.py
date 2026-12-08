"""Rows that failed SAP mapping: held back at sync, refetched by key at fetch."""

from types import SimpleNamespace
from unittest.mock import patch

from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap import services
from emkan_insights.sap import sync as sync_module
from emkan_insights.sap.sync import _document_key


def _staged(name, remote_id):
	return SimpleNamespace(name=name, remote_id=remote_id, json="{}", creation=name, modified=name)


class TestDocumentKey(FrappeTestCase):
	def test_line_rows_share_their_document_key(self):
		self.assertEqual(_document_key("journal:42:1", "journal:"), "journal:42")
		self.assertEqual(_document_key("journal:42:7", "journal:"), "journal:42")
		self.assertEqual(_document_key("grpo:9:0", "grpo:"), "grpo:9")

	def test_unprefixed_and_header_rows(self):
		self.assertEqual(_document_key("42"), "42")
		self.assertEqual(_document_key("42:3"), "42")
		self.assertEqual(_document_key("incoming:5", "incoming:"), "incoming:5")


class TestSyncHoldsDocumentsWithErrors(FrappeTestCase):
	def _sync(self, pages, held_keys):
		context = SimpleNamespace(
			target_doctype="GL Entry", source_doctype="External GL Entry", configuration="C",
			mapping_name="SAP GL Journal Detail", sap_id_prefix="journal:", excluded_prefixes=(),
		)
		synced, prepared, logs = [], [], []
		page_iter = iter(pages + [[]])
		with patch.object(sync_module, "get_sync_context", return_value=context), \
			patch.object(sync_module, "_validate_source"), \
			patch.object(sync_module, "_recover_missing_target"), \
			patch.object(sync_module, "_recover_mislinked_gl_entries"), \
			patch.object(sync_module, "_count_pending_rows", return_value=0), \
			patch.object(sync_module, "_get_pending_rows", side_effect=lambda *a: next(page_iter)), \
			patch.object(sync_module, "_documents_with_mapping_errors", return_value=held_keys), \
			patch.object(sync_module, "_get_target_names_by_remote_id", return_value={}), \
			patch.object(sync_module, "_prepare_source_row", side_effect=lambda c, row, t: prepared.append(row.remote_id) or {}), \
			patch.object(sync_module, "_skip_conflicting_unique_values", side_effect=lambda c, rows, docs: (rows, docs, 0)), \
			patch.object(sync_module, "_skip_duplicate_item_groups", side_effect=lambda c, rows, docs: (docs, 0)), \
			patch.object(sync_module, "resolve_account_links"), \
			patch.object(sync_module, "_partition_document_trees", return_value=([], [])), \
			patch.object(sync_module, "_update_document_trees", return_value=0), \
			patch.object(sync_module, "_insert_document_trees", return_value=0), \
			patch.object(sync_module, "_material_request_names", return_value=set()), \
			patch.object(sync_module, "_mark_rows_synced", side_effect=lambda d, rows: synced.extend(r.remote_id for r in rows)), \
			patch.object(sync_module, "_log", side_effect=lambda c, status, **kw: logs.append((status, kw))), \
			patch.object(sync_module.frappe.db, "commit"), \
			patch.object(sync_module.frappe, "get_meta", return_value=SimpleNamespace(is_tree=False)):
			result = sync_module.sync_mapping("ROW")
		return result, synced, prepared, logs

	def test_every_line_of_a_failed_document_waits(self):
		page = [
			_staged("1", "journal:41:0"), _staged("2", "journal:42:0"),
			_staged("3", "journal:42:1"), _staged("4", "journal:43:0"),
		]
		result, synced, prepared, logs = self._sync([page], {"journal:42"})
		self.assertEqual(prepared, ["journal:41:0", "journal:43:0"])
		# Held rows stay pending, so they sync once a refetch maps them.
		self.assertEqual(synced, ["journal:41:0", "journal:43:0"])
		self.assertEqual(result["status"], "complete_with_errors")
		self.assertEqual(result["held_for_mapping_errors"], 2)
		self.assertIn("Rows Held For Mapping Errors", [status for status, _ in logs])

	def test_page_of_only_held_rows_moves_on(self):
		pages = [[_staged("1", "journal:42:0")], [_staged("2", "journal:43:0")]]
		result, synced, *_ = self._sync(pages, {"journal:42"})
		self.assertEqual(synced, ["journal:43:0"])
		self.assertEqual(result["held_for_mapping_errors"], 1)

	def test_no_errors_is_complete(self):
		result, synced, *_ = self._sync([[_staged("1", "journal:41:0")]], set())
		self.assertEqual(result["status"], "complete")
		self.assertEqual(synced, ["journal:41:0"])


class TestRepairKeys(FrappeTestCase):
	MAPPING = SimpleNamespace(
		name="SAP GL Journal Detail", external_doctype="External GL Entry", sap_id_prefix="journal:",
		sap_id_field="JdtNum+Line_ID", cursor_overlap=0,
	)

	def _keys(self, rows, siblings=()):
		with patch.object(services.frappe.db, "table_exists", return_value=True), \
			patch.object(services.frappe.db, "sql", return_value=[(key,) for key in rows]) as sql, \
			patch.object(services, "_sibling_prefixes", return_value=list(siblings)):
			return services._repair_keys(self.MAPPING, "C"), sql

	def test_numeric_keys_are_refetched(self):
		keys, sql = self._keys(["42", "7"])
		self.assertEqual(keys, [7, 42])
		self.assertEqual(sql.call_args.args[1]["like"], "journal:%")

	def test_sibling_prefixes_are_excluded(self):
		_keys, sql = self._keys(["1"], siblings=["journal:x:"])
		self.assertIn("remote_id NOT LIKE %(sibling0)s", sql.call_args.args[0])
		self.assertEqual(sql.call_args.args[1]["sibling0"], "journal:x:%")

	def test_non_numeric_or_too_many_keys_cannot_be_fetched_by_key(self):
		self.assertIsNone(self._keys(["ITEM-1"])[0])
		with patch.object(services, "MAX_REPAIR_KEYS", 2):
			self.assertIsNone(self._keys(["1", "2", "3"])[0])

	def test_none_failed(self):
		self.assertEqual(self._keys([])[0], [])

	def test_sibling_prefixes_extend_this_one(self):
		mapping = SimpleNamespace(name="A", external_doctype="External Payment Ledger Entry", sap_id_prefix="incoming")
		with patch.object(services.frappe, "get_all", return_value=["incoming", "incoming-allocation:", "outgoing:", None]):
			self.assertEqual(services._sibling_prefixes(mapping), ["incoming-allocation:"])

	def test_repaired_records_skip_those_the_window_returned(self):
		window = [{"JdtNum": 42, "Line_ID": 0}]
		repaired = [{"JdtNum": 42, "Line_ID": 0}, {"JdtNum": 7, "Line_ID": 0}, {"JdtNum": 7, "Line_ID": 1}]
		self.assertEqual(
			services._with_repaired(window, repaired, self.MAPPING),
			window + repaired[1:],
		)

	def test_repaired_line_records_use_the_parent_key(self):
		mapping = SimpleNamespace(sap_id_field="__parent_DocEntry+__line_index")
		window = [{"__parent_DocEntry": 5}]
		repaired = [{"__parent_DocEntry": 5}, {"__parent_DocEntry": 6}]
		self.assertEqual(services._with_repaired(window, repaired, mapping), window + [repaired[1]])

	def test_cursor_is_not_pulled_back_when_failed_rows_are_refetched(self):
		with patch.object(services.frappe.db, "table_exists", return_value=True), \
			patch.object(services.frappe.db, "sql", side_effect=[[(900,)], [(10,)]]) as sql:
			self.assertEqual(services._staged_cursor(self.MAPPING, "C", pull_back=False), 900)
		self.assertEqual(sql.call_count, 1)
		with patch.object(services.frappe.db, "table_exists", return_value=True), \
			patch.object(services.frappe.db, "sql", side_effect=[[(900,)], [(10,)]]):
			self.assertEqual(services._staged_cursor(self.MAPPING, "C"), 9)


class TestRefetchScope(FrappeTestCase):
	def test_error_keys_use_only_this_mappings_prefix(self):
		from emkan_insights.sap import refetch

		mapping = SimpleNamespace(
			name="SAP Payment Incoming Detail", sap_id_prefix="incoming:",
			external_doctype="External Payment Ledger Entry",
		)
		with patch.object(refetch.frappe, "get_doc", return_value=mapping), \
			patch.object(refetch, "_sibling_prefixes", return_value=["incoming:x:"]), \
			patch.object(refetch.frappe.db, "sql", return_value=[("12",), ("abc",)]) as sql:
			self.assertEqual(refetch.staged_error_ids(mapping.name, "C"), [12])
		query, values = sql.call_args.args
		self.assertIn("remote_id LIKE %(like)s", query)
		self.assertIn("remote_id NOT LIKE %(sibling0)s", query)
		self.assertEqual((values["like"], values["skip"], values["config"]), ("incoming:%", 10, "C"))

	def test_refetch_waits_for_the_mapping_lock(self):
		from emkan_insights.sap import refetch

		lock = SimpleNamespace(acquire_waiting=lambda timeout: False, release=lambda: None)
		with patch.object(refetch, "_row_name", return_value="ROW"), \
			patch.object(refetch, "MappingLock", return_value=lock), \
			patch.object(refetch, "get_mapped_data") as fetch:
			with self.assertRaisesRegex(Exception, "busy"):
				refetch.refetch("C", "SAP GL Journal Detail", [1])
		fetch.assert_not_called()

	def test_refetch_releases_the_lock(self):
		from emkan_insights.sap import refetch

		released = []
		lock = SimpleNamespace(acquire_waiting=lambda timeout: True, release=lambda: released.append(1))
		result = {"success": [], "created": [], "updated": [], "unchanged": []}
		with patch.object(refetch, "_row_name", return_value="ROW"), \
			patch.object(refetch, "MappingLock", return_value=lock), \
			patch.object(refetch, "get_mapped_data", return_value=result) as fetch, \
			patch.object(refetch.frappe.db, "commit"):
			refetch.refetch("C", "SAP GL Journal Detail", [1])
		self.assertEqual(fetch.call_args.kwargs["row_name"], "ROW")
		self.assertEqual(released, [1])


class TestPaymentCancellationRecheck(FrappeTestCase):
	def test_cancelled_payments_are_listed_by_key(self):
		from unittest.mock import MagicMock

		client = MagicMock()
		client.fetch_all.return_value = [{"DocEntry": 9}, {"DocEntry": 3}, {"DocEntry": None}]
		mapping = SimpleNamespace(
			sap_doctype="VendorPayments", sap_id_field="__parent_DocEntry+__line_index",
			sap_filter="DocType eq 'rSupplier'",
		)
		self.assertEqual(services._recheck_keys(client, mapping), [3, 9])
		params = client.fetch_all.call_args.kwargs["params"]
		self.assertEqual(params["$select"], "DocEntry")
		self.assertEqual(params["$filter"], "(DocType eq 'rSupplier') and (Cancelled eq 'tYES')")

	def test_payment_mappings_fetch_by_cursor_in_the_catalog(self):
		import json
		from pathlib import Path

		import frappe

		from emkan_insights.patches.v0_0_1.use_docentry_cursor_for_sap_payments import PAYMENT_MAPPINGS

		path = Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json"))
		catalog = {entry["name"]: entry for entry in json.loads(path.read_text())}
		for name in PAYMENT_MAPPINGS:
			with self.subTest(name=name):
				self.assertEqual(catalog[name]["full_snapshot_sync"], 0)
				self.assertEqual(catalog[name]["cursor_field"], "DocEntry")
				self.assertIn(catalog[name]["sap_doctype"], services.RECHECK_FILTERS)
