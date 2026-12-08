import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.emkan_insights.external_data_bulk_insert import BulkInsertContext
from emkan_insights.sap.services.transforms import apply_transform
from emkan_insights.sap.services.mapper import Mapper
from emkan_insights.sap.sync import (
	_log,
	_get_target_names_by_remote_id,
	_count_pending_rows,
	_prepare_source_row,
	_skip_conflicting_unique_values,
	_skip_duplicate_item_groups,
	sync_mapping,
)


class TestSAPSync(FrappeTestCase):
	def setUp(self):
		super().setUp()
		# Held-document lookup reads staging; see test_mapping_error_rows for its behaviour.
		patcher = patch("emkan_insights.sap.sync._documents_with_mapping_errors", return_value=set())
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_empty_snapshot_has_no_pending_rows(self):
		context = SimpleNamespace(
			source_doctype="External Item", configuration="SAP Test",
			sap_id_prefix="", excluded_prefixes=(),
		)
		self.assertEqual(_count_pending_rows(context, frappe.utils.now_datetime(), set()), 0)

	def test_raw_journal_response_cannot_sync(self):
		context = SimpleNamespace(target_doctype="Journal Entry")
		source = SimpleNamespace(
			name="STAGE-1", remote_id="42",
			json={"sap_mapping": "SAP Journal Entry", "record": {"JdtNum": 42}},
		)
		with self.assertRaisesRegex(frappe.ValidationError, "raw SAP record"):
			_prepare_source_row(context, source)

	@patch(
		"emkan_insights.sap.sync._prepare_document_tree",
		side_effect=lambda target_doctype, raw: {target_doctype: [raw]},
	)
	def test_submitted_accounting_and_stock_rows_use_direct_import(self, _prepare_document_tree):
		for doctype in ("Journal Entry", "Purchase Invoice", "Stock Entry", "Purchase Receipt"):
			with self.subTest(doctype=doctype):
				context = SimpleNamespace(
					bulk=doctype, erp_sap_id_fieldname=None, target_doctype=doctype,
				)
				source = SimpleNamespace(name="STAGE-1", remote_id="42", json={"docstatus": 1})
				self.assertEqual(_prepare_source_row(context, source)[doctype][0]["docstatus"], 1)

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: {"Purchase Invoice": [raw]})
	def test_draft_accounting_row_can_remain_staged_for_validation(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname=None, target_doctype="Purchase Invoice")
		source = SimpleNamespace(name="STAGE-1", remote_id="42", json={"docstatus": 0})
		result = _prepare_source_row(context, source)
		self.assertEqual(result["Purchase Invoice"][0]["docstatus"], 0)

	@patch("emkan_insights.sap.sync._prepare_document_tree", return_value={"Purchase Invoice": [{"docstatus": 1}]})
	def test_site_rule_can_set_submitted_status_for_direct_import(self, _prepare_document_tree):
		context = SimpleNamespace(
			bulk=object(), erp_sap_id_fieldname=None, target_doctype="Purchase Invoice",
		)
		source = SimpleNamespace(name="STAGE-1", remote_id="42", json={"docstatus": 0})
		self.assertEqual(_prepare_source_row(context, source)["Purchase Invoice"][0]["docstatus"], 1)

	def test_staged_mapping_errors_cannot_be_direct_imported(self):
		context = SimpleNamespace(target_doctype="GL Entry")
		source = SimpleNamespace(
			name="STAGE-1", remote_id="journal:42:1",
			json={"_sap_mapping_errors": [{"field": "account", "message": "Account missing"}]},
		)
		with self.assertRaisesRegex(frappe.ValidationError, "SAP mapping errors in STAGE-1"):
			_prepare_source_row(context, source)

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: raw)
	def test_new_account_id_matches_mapped_account_name(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname=None, target_doctype="Account")
		source = SimpleNamespace(
			name="STAGE-1",
			remote_id="1000",
			json={"account_name": "Cash - 1000", "account_number": "1000"},
		)

		result = _prepare_source_row(context, source)

		self.assertEqual(result["name"], result["account_name"])
		self.assertEqual(result["name"], "Cash - 1000")

	@patch("emkan_insights.sap.sync.frappe.get_all")
	def test_existing_account_with_legacy_id_is_reused(self, get_all):
		get_all.return_value = ["1000"]
		context = SimpleNamespace(
			configuration="CONFIG", target_doctype="Account", erp_sap_id_fieldname=None,
			bulk=SimpleNamespace(company_abbr="", abbr_doctypes=frozenset()),
		)
		source = SimpleNamespace(remote_id="1000")

		with patch("emkan_insights.sap.sync.frappe.db.get_value", return_value="Samif"):
			self.assertEqual(_get_target_names_by_remote_id(context, [source]), {"1000": "1000"})
		get_all.assert_called_once_with(
			"Account", filters={"name": ["in", ["1000"]], "company": "Samif"},
			pluck="name", limit_page_length=0,
		)

	@patch("emkan_insights.sap.sync.frappe.db.get_value", return_value="Samif")
	@patch("emkan_insights.sap.sync.frappe.get_all", return_value=["01"])
	def test_existing_warehouse_is_matched_within_company(self, get_all, _get_value):
		context = SimpleNamespace(
			configuration="Samif", target_doctype="Warehouse", erp_sap_id_fieldname=None,
			bulk=SimpleNamespace(company_abbr="S"),
		)
		source = SimpleNamespace(remote_id="01")

		self.assertEqual(_get_target_names_by_remote_id(context, [source]), {"01": "01"})
		get_all.assert_called_once_with(
			"Warehouse",
			filters={"company": "Samif", "name": ["in", ["01", "S-01"]]},
			pluck="name", limit_page_length=0,
		)

	@patch("emkan_insights.sap.sync.frappe.db.get_value", return_value="Samif")
	@patch("emkan_insights.sap.sync.frappe.get_all", return_value=["01", "S-01"])
	def test_warehouse_match_rejects_duplicate_names(self, _get_all, _get_value):
		context = SimpleNamespace(
			configuration="Samif", target_doctype="Warehouse", erp_sap_id_fieldname=None,
			bulk=SimpleNamespace(company_abbr="S"),
		)
		with self.assertRaisesRegex(frappe.ValidationError, "both prefixed and unprefixed"):
			_get_target_names_by_remote_id(context, [SimpleNamespace(remote_id="01")])

	def test_warehouse_resync_preserves_existing_name(self):
		context = SimpleNamespace(
			bulk=BulkInsertContext(
				configuration="Samif", source_doctype="External Warehouse",
				target_doctype="Warehouse", company_abbr="S",
				abbr_doctypes=frozenset({"Warehouse"}), requested_by="Administrator",
			),
			erp_sap_id_fieldname=None, target_doctype="Warehouse",
		)
		source = SimpleNamespace(name="stage-01", remote_id="01", json={"company": "Samif"})

		existing = _prepare_source_row(context, source, target_name="01")
		new = _prepare_source_row(context, source)

		self.assertEqual(existing["Warehouse"][0]["name"], "01")
		self.assertEqual(new["Warehouse"][0]["name"], "S-01")

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.get_all")
	@patch("emkan_insights.sap.sync.frappe.get_meta")
	def test_skips_only_manufacturer_with_conflicting_short_name(self, get_meta, get_all, log):
		get_meta.return_value.fields = [SimpleNamespace(fieldname="short_name", unique=1)]
		get_all.return_value = [frappe._dict(name="Audi", short_name="Audi")]
		context = SimpleNamespace(target_doctype="Manufacturer")
		rows = [
			SimpleNamespace(name="STAGE-1", remote_id="-1"),
			SimpleNamespace(name="STAGE-2", remote_id="2"),
		]
		documents = [
			{"Manufacturer": [{"name": "-1", "short_name": "Audi"}]},
			{"Manufacturer": [{"name": "2", "short_name": "TOYOTA"}]},
		]

		accepted_rows, accepted, skipped = _skip_conflicting_unique_values(context, rows, documents)

		self.assertEqual(accepted_rows, [rows[1]])
		self.assertEqual(accepted, [documents[1]])
		self.assertEqual(skipped, 1)
		self.assertEqual(log.call_args.kwargs["existing_document"], "Audi")
		self.assertEqual(log.call_args.kwargs["remote_id"], "-1")

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.get_all", return_value=[])
	@patch("emkan_insights.sap.sync.frappe.get_meta")
	def test_skips_second_unique_value_in_same_batch(self, get_meta, _get_all, log):
		get_meta.return_value.fields = [SimpleNamespace(fieldname="short_name", unique=1)]
		context = SimpleNamespace(target_doctype="Manufacturer")
		rows = [
			SimpleNamespace(name="STAGE-1", remote_id="1"),
			SimpleNamespace(name="STAGE-2", remote_id="2"),
		]
		documents = [
			{"Manufacturer": [{"name": "1", "short_name": "Audi"}]},
			{"Manufacturer": [{"name": "2", "short_name": "audi"}]},
		]

		accepted_rows, accepted, skipped = _skip_conflicting_unique_values(context, rows, documents)

		self.assertEqual(accepted_rows, [rows[0]])
		self.assertEqual(accepted, [documents[0]])
		self.assertEqual(skipped, 1)
		self.assertEqual(log.call_args.kwargs["existing_document"], "1")

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.db.exists", return_value=False)
	@patch("emkan_insights.sap.sync.frappe.get_all")
	@patch("emkan_insights.sap.sync.frappe.get_meta")
	def test_duplicate_project_name_gets_sap_code(self, get_meta, get_all, _exists, log):
		get_meta.return_value.fields = [SimpleNamespace(fieldname="project_name", unique=1)]
		get_all.return_value = [frappe._dict(name="S-PO-0053", project_name="PURGER")]
		context = SimpleNamespace(target_doctype="Project")
		rows = [SimpleNamespace(name="STAGE-1", remote_id="PO-0073")]
		documents = [{"Project": [{"name": "S-PO-0073", "project_name": "PURGER"}]}]

		accepted_rows, accepted, skipped = _skip_conflicting_unique_values(context, rows, documents)

		self.assertEqual(accepted_rows, rows)
		self.assertEqual(accepted[0]["Project"][0]["project_name"], "PURGER (PO-0073)")
		self.assertEqual(skipped, 0)
		log.assert_not_called()

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.db.exists")
	@patch("emkan_insights.sap.sync.frappe.get_all")
	@patch("emkan_insights.sap.sync.frappe.get_meta")
	def test_project_code_used_by_another_company_gets_prefixed_name(self, get_meta, get_all, exists, log):
		get_meta.return_value.fields = [SimpleNamespace(fieldname="project_name", unique=1)]
		get_all.return_value = [frappe._dict(name="S-G&A", project_name="General expenses")]
		exists.side_effect = lambda doctype, filters: filters["project_name"] == "General expenses (G&A)"
		context = SimpleNamespace(target_doctype="Project")
		rows = [SimpleNamespace(name="STAGE-1", remote_id="G&A")]
		documents = [{"Project": [{"name": "SAAGfC-G&A", "project_name": "General expenses"}]}]

		accepted_rows, accepted, skipped = _skip_conflicting_unique_values(context, rows, documents)

		self.assertEqual(accepted_rows, rows)
		self.assertEqual(accepted[0]["Project"][0]["project_name"], "General expenses (SAAGfC-G&A)")
		self.assertEqual(skipped, 0)
		log.assert_not_called()

	def test_item_name_keeps_full_sap_value(self):
		catalog = json.loads(Path(__file__).with_name("mapping_catalog.json").read_text())
		mapping = next(row for row in catalog if row["name"] == "SAP Item")
		fields = mapping["field_mapping"]
		mapper = Mapper(SimpleNamespace(
			erp_doctype="Item",
			field_mapping={field: fields[field] for field in ("item_name", "custom_sap_full_item_name", "description")},
		))
		full_name = "N" * 200

		result = mapper.map({"ItemName": full_name, "User_Text": "SAP description"})

		self.assertEqual(result["item_name"], full_name[:140])
		self.assertEqual(result["custom_sap_full_item_name"], full_name)
		self.assertEqual(result["description"], "SAP description")

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: raw)
	def test_existing_staged_item_name_is_shortened_without_losing_full_name(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname=None, target_doctype="Item")
		full_name = "N" * 200
		source = SimpleNamespace(
			name="STAGE-1", remote_id="ITEM-1", json={"item_name": full_name, "description": "SAP description"}
		)

		result = _prepare_source_row(context, source)

		self.assertEqual(result["item_name"], full_name[:140])
		self.assertEqual(result["custom_sap_full_item_name"], full_name)
		self.assertEqual(result["description"], "SAP description")

	def test_item_weight_defaults_to_zero_when_sap_omits_it(self):
		catalog = json.loads(Path(__file__).with_name("mapping_catalog.json").read_text())
		mapping = next(row for row in catalog if row["name"] == "SAP Item")
		rule = mapping["field_mapping"]["weight_per_unit"]
		self.assertEqual(rule, {"fieldname": "InventoryWeight", "default": 0})
		mapper = Mapper(SimpleNamespace(erp_doctype="Item", field_mapping={"weight_per_unit": rule}))
		self.assertEqual(mapper.map({"InventoryWeight": None})["weight_per_unit"], 0)
		self.assertEqual(mapper.map({"InventoryWeight": 1.5})["weight_per_unit"], 1.5)

	def test_staged_item_weight_uses_default_during_sync(self):
		bulk = BulkInsertContext(
			configuration="SAP Test",
			source_doctype="External Item",
			target_doctype="Item",
			company_abbr="",
			abbr_doctypes=frozenset(),
			requested_by="Administrator",
			field_rules={"weight_per_unit": {"default": 0}},
		)
		context = SimpleNamespace(bulk=bulk, erp_sap_id_fieldname=None, target_doctype="Item")
		source = SimpleNamespace(name="STAGE-1", remote_id="ITEM-1", json={"weight_per_unit": None})
		result = _prepare_source_row(context, source)
		self.assertEqual(result["Item"][0]["weight_per_unit"], 0)

	@patch("emkan_insights.sap.sync.frappe.get_traceback", return_value="insert failed")
	@patch("emkan_insights.sap.sync.frappe.db.rollback")
	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync._insert_document_trees", side_effect=ValueError("bad row"))
	@patch("emkan_insights.sap.sync._update_document_trees", return_value=0)
	@patch("emkan_insights.sap.sync._partition_document_trees", return_value=([{}], []))
	@patch("emkan_insights.sap.sync._prepare_source_row", return_value={"Item": [{"name": "ITEM-1"}]})
	@patch("emkan_insights.sap.sync._get_target_names_by_remote_id", return_value={})
	@patch("emkan_insights.sap.sync._get_pending_rows")
	@patch("emkan_insights.sap.sync._count_pending_rows", return_value=1)
	@patch("emkan_insights.sap.sync._validate_source")
	@patch("emkan_insights.sap.sync.get_sync_context")
	def test_failed_batch_log_identifies_source_ids(
		self, get_context, _validate, _count, pending_rows, _names, _prepare, _partition,
		_update, _insert, log, rollback, _traceback,
	):
		get_context.return_value = SimpleNamespace(
			source_doctype="External Item", target_doctype="Item", mapping_name="SAP Item"
		)
		pending_rows.return_value = [SimpleNamespace(name="STAGE-1", remote_id="ITEM-1")]
		with self.assertRaisesRegex(ValueError, "bad row"):
			sync_mapping("ROW")
		rollback.assert_called_once()
		self.assertEqual(log.call_args.args[1], "Failed")
		self.assertEqual(log.call_args.kwargs["remote_ids"], ["ITEM-1"])

	def test_item_lead_time_defaults_to_zero_when_sap_omits_it(self):
		catalog = json.loads(Path(__file__).with_name("mapping_catalog.json").read_text())
		mapping = next(row for row in catalog if row["name"] == "SAP Item")
		rule = mapping["field_mapping"]["lead_time_days"]

		self.assertEqual(apply_transform(None, rule), 0)
		self.assertEqual(apply_transform(5, rule), 5)

	@patch("emkan_insights.sap.sync.frappe.get_meta")
	@patch("emkan_insights.sap.sync.frappe.db.commit")
	@patch("emkan_insights.sap.sync._mark_rows_synced")
	@patch("emkan_insights.sap.sync._prepare_source_row")
	@patch("emkan_insights.sap.sync._get_target_names_by_remote_id", return_value={})
	@patch("emkan_insights.sap.sync._get_pending_rows")
	@patch("emkan_insights.sap.sync._count_pending_rows", return_value=1)
	@patch("emkan_insights.sap.sync._validate_source")
	@patch("emkan_insights.sap.sync.get_sync_context")
	def test_updates_existing_documents_before_inserting_new_ones(
		self, get_context, _validate, _count, pending_rows, _target_names,
		prepare_row, _mark_synced, _commit, get_meta,
	):
		get_context.return_value = SimpleNamespace(
			source_doctype="External Item Group", target_doctype="Item Group", mapping_name="SAP Item Group"
		)
		pending_rows.side_effect = [[SimpleNamespace(remote_id="104")], []]
		prepare_row.return_value = {"Item Group": [{"name": "104"}]}
		get_meta.return_value.is_tree = False
		events = []
		with (
			patch("emkan_insights.sap.sync._recover_missing_target"),
			patch("emkan_insights.sap.sync._partition_document_trees", return_value=([{}], [{}])),
			patch("emkan_insights.sap.sync._update_document_trees", side_effect=lambda *_: events.append("update") or 1),
			patch("emkan_insights.sap.sync._insert_document_trees", side_effect=lambda *_: events.append("insert") or 1),
			patch("emkan_insights.sap.sync._log") as log,
		):
			sync_mapping("ROW")

		self.assertEqual(events, ["update", "insert"])
		self.assertEqual(log.call_args.args[1], "DocType Creation Completed")
		self.assertEqual(log.call_args.kwargs, {"inserted": 1, "updated": 1, "skipped": 0, "held": 0})

	@patch("emkan_insights.sap.sync.frappe.get_meta")
	@patch("emkan_insights.sap.sync.frappe.db.commit")
	@patch("emkan_insights.sap.sync._mark_rows_synced")
	@patch("emkan_insights.sap.sync._insert_document_trees")
	@patch("emkan_insights.sap.sync._update_document_trees")
	@patch("emkan_insights.sap.sync._prepare_source_row")
	@patch("emkan_insights.sap.sync._get_target_names_by_remote_id", return_value={})
	@patch("emkan_insights.sap.sync._get_pending_rows")
	@patch("emkan_insights.sap.sync._count_pending_rows", return_value=1)
	@patch("emkan_insights.sap.sync._validate_source")
	@patch("emkan_insights.sap.sync.get_sync_context")
	def test_duplicate_item_group_is_marked_processed_without_writing_document(
		self, get_context, _validate, _count, pending_rows, _target_names,
		prepare_row, update, insert, mark_synced, _commit, get_meta,
	):
		get_context.return_value = SimpleNamespace(
			source_doctype="External Item Group", target_doctype="Item Group", mapping_name="SAP Item Group"
		)
		source = SimpleNamespace(name="STAGE-1", remote_id="104")
		pending_rows.side_effect = [[source], []]
		prepare_row.return_value = {
			"Item Group": [{"name": "SAP-104", "item_group_name": "CONSUMABLES"}]
		}
		get_meta.return_value.is_tree = False
		with (
			patch("emkan_insights.sap.sync._recover_missing_target"),
			patch("emkan_insights.sap.sync.frappe.get_all", return_value=[
				SimpleNamespace(name="EXISTING", item_group_name="CONSUMABLES")
			]),
			patch("emkan_insights.sap.sync._log"),
		):
			result = sync_mapping("ROW")

		self.assertEqual(result["skipped"], 1)
		update.assert_not_called()
		insert.assert_not_called()
		mark_synced.assert_called_once_with("External Item Group", [source])

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.get_all")
	def test_skips_item_group_name_owned_by_another_document(self, get_all, log):
		context = SimpleNamespace(target_doctype="Item Group")
		source_rows = [SimpleNamespace(name="STAGE-1"), SimpleNamespace(name="STAGE-2")]
		documents = [
			{"Item Group": [{"name": "105", "item_group_name": "SERVICES"}]},
			{"Item Group": [{"name": "SAP-2", "item_group_name": "SUPPLIES"}]},
		]
		get_all.return_value = [SimpleNamespace(name="102", item_group_name="Services")]

		accepted, skipped = _skip_duplicate_item_groups(context, source_rows, documents)

		self.assertEqual(accepted, [documents[1]])
		self.assertEqual(skipped, 1)
		self.assertEqual(log.call_args.args[1], "Skipped Duplicate Item Group")
		self.assertEqual(log.call_args.kwargs["existing_item_group"], "102")
		get_all.assert_called_once()

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.get_all", return_value=[])
	def test_skips_second_item_group_with_same_name_in_batch(self, _get_all, log):
		context = SimpleNamespace(target_doctype="Item Group")
		source_rows = [SimpleNamespace(name="STAGE-1"), SimpleNamespace(name="STAGE-2")]
		documents = [
			{"Item Group": [{"name": "SAP-1", "item_group_name": "CONSUMABLES"}]},
			{"Item Group": [{"name": "SAP-2", "item_group_name": "Consumables"}]},
		]

		accepted, skipped = _skip_duplicate_item_groups(context, source_rows, documents)

		self.assertEqual(accepted, [documents[0]])
		self.assertEqual(skipped, 1)
		self.assertEqual(log.call_args.kwargs["source_row"], "STAGE-2")

	@patch("emkan_insights.sap.sync._log")
	@patch("emkan_insights.sap.sync.frappe.get_all")
	def test_allows_item_group_to_update_its_own_name(self, get_all, log):
		context = SimpleNamespace(target_doctype="Item Group")
		documents = [{"Item Group": [{"name": "EXISTING", "item_group_name": "CONSUMABLES"}]}]
		get_all.return_value = [SimpleNamespace(name="EXISTING", item_group_name="CONSUMABLES")]

		accepted, skipped = _skip_duplicate_item_groups(
			context, [SimpleNamespace(name="STAGE-1")], documents
		)

		self.assertEqual(accepted, documents)
		self.assertEqual(skipped, 0)
		log.assert_not_called()

	@patch("emkan_insights.sap.sync.frappe.log_error")
	def test_creation_completion_writes_configuration_error_log(self, log_error):
		context = SimpleNamespace(
			configuration="SAP - Company",
			mapping_name="SAP Item",
			source_doctype="External Item",
			target_doctype="Item",
		)

		_log(context, "DocType Creation Completed", inserted=3, updated=2)

		log_error.assert_called_once()
		entry = log_error.call_args.kwargs
		self.assertEqual(entry["title"], "SAP DocType Creation Completed: Item")
		self.assertIn("Inserted: 3", entry["message"])
		self.assertIn("Updated: 2", entry["message"])
		self.assertEqual(entry["reference_doctype"], "External SAP Configuration")
		self.assertEqual(entry["reference_name"], "SAP - Company")

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: raw)
	def test_prepares_stable_remote_name_and_sap_id(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname="custom_sap_id", target_doctype="Item")
		source = SimpleNamespace(
			name="STAGE-1",
			remote_id=42,
			json='{"item_name":"Example"}',
		)

		result = _prepare_source_row(context, source)

		self.assertEqual(result["name"], "42")
		self.assertEqual(result["custom_sap_id"], "42")

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: raw)
	def test_existing_target_name_is_preserved(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname="custom_sap_id", target_doctype="Item")
		source = SimpleNamespace(name="STAGE-1", remote_id="42", json={"item_name": "Example"})

		result = _prepare_source_row(context, source, target_name="EXISTING-TARGET")

		self.assertEqual(result["name"], "EXISTING-TARGET")

	@patch("emkan_insights.sap.sync._prepare_document_tree", side_effect=lambda _context, raw: raw)
	def test_fills_item_uom_in_existing_staged_payload(self, _prepare_document_tree):
		context = SimpleNamespace(bulk=object(), erp_sap_id_fieldname=None, target_doctype="Sales Order")
		source = SimpleNamespace(
			name="STAGE-1",
			remote_id="42",
			json={"items": [{"item_code": "ITEM-1", "qty": 2}]},
		)
		original_get_all = frappe.get_all
		with patch("emkan_insights.sap.services.mapper.frappe.get_all") as get_all:
			get_all.side_effect = lambda doctype, **kwargs: (
				[SimpleNamespace(item_code="ITEM-1", stock_uom="Nos")]
				if doctype == "Item" else original_get_all(doctype, **kwargs)
			)
			result = _prepare_source_row(context, source)

		self.assertEqual(result["items"], [
			{"item_code": "ITEM-1", "qty": 2, "uom": "Nos", "stock_uom": "Nos"}
		])


class TestSAPCursorFetch(FrappeTestCase):
	def _mapping(self, **values):
		from types import SimpleNamespace
		return SimpleNamespace(**{
			"sap_filter": None, "full_snapshot_sync": 0, "creation_date_filter_field": None,
			"date_filter_field": None, "cursor_field": "JdtNum", "sap_select_fields": None, **values,
		})

	def test_cursor_filter_requests_only_newer_keys(self):
		from emkan_insights.sap.services.fetch import _query_params
		params = _query_params(self._mapping(sap_filter="OriginalJournal eq 'ttJournalEntry'"), None, None, 1200)
		self.assertEqual(params["$filter"], "(OriginalJournal eq 'ttJournalEntry') and (JdtNum gt 1200)")
		self.assertEqual(params["$orderby"], "JdtNum")

	def test_no_cursor_fetches_everything(self):
		from emkan_insights.sap.services.fetch import _query_params
		self.assertEqual(_query_params(self._mapping(), "2000-01-01", "2026-11-12", None), {"$orderby": "JdtNum"})

	def test_full_snapshot_is_not_ordered_by_cursor(self):
		from emkan_insights.sap.services.fetch import _query_params
		self.assertIsNone(_query_params(self._mapping(full_snapshot_sync=1), None, None, None))

	def test_cursor_field_must_be_an_identifier(self):
		import frappe
		from emkan_insights.sap.services.fetch import _query_params
		with self.assertRaises(frappe.ValidationError):
			_query_params(self._mapping(cursor_field="JdtNum gt 0 or 1 eq 1"), None, None, 5)


class TestLedgerFields(FrappeTestCase):
	def test_stock_ledger_rows_are_submitted_with_posting_datetime(self):
		from emkan_insights.sap.sync import _fill_ledger_fields

		raw = {"posting_date": "2026-10-25"}
		_fill_ledger_fields("Stock Ledger Entry", raw)
		self.assertEqual(
			(raw["docstatus"], raw["posting_time"], raw["posting_datetime"]),
			(1, "00:00:00", "2026-10-25 00:00:00"),
		)

	def test_payment_ledger_rows_are_submitted(self):
		from emkan_insights.sap.sync import _fill_ledger_fields

		raw = {"posting_date": "2026-10-25"}
		_fill_ledger_fields("Payment Ledger Entry", raw)
		self.assertEqual(raw["docstatus"], 1)
		self.assertNotIn("posting_datetime", raw)

	def test_stock_ledger_keeps_sap_entry_time(self):
		from emkan_insights.sap.sync import _fill_ledger_fields

		raw = {"posting_date": "2026-10-25", "posting_time": "06:27:00"}
		_fill_ledger_fields("Stock Ledger Entry", raw)
		self.assertEqual(raw["posting_datetime"], "2026-10-25 06:27:00")
