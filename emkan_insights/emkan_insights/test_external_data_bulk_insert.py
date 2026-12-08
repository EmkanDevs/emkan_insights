from unittest.mock import patch

import frappe
from frappe import _dict
from frappe.tests.utils import FrappeTestCase

from emkan_insights.emkan_insights.external_data_bulk_insert import (
	BulkInsertContext,
	_bulk_insert_records,
	_insert_document_trees,
	_insert_new_document_trees,
	_lock_key,
	_ordered_configuration_rows,
	_partition_document_trees,
	_pending_source_condition,
	_prepare_document_tree,
	_prepare_standard_fields,
	_source_site_condition,
	_summarize_results,
	_update_document_trees,
	add_prefix,
	transform_row,
)
from emkan_insights.emkan_insights.external_data_fetch import is_deferred_naming_pending
from emkan_insights.emkan_insights.import_field_rules import apply_field_rules, parse_field_rules


class TestExternalDataBulkInsert(FrappeTestCase):
	def test_import_field_rules_fill_missing_defaults_and_join_names(self):
		item_rules = parse_field_rules('{"weight_per_unit": {"default": 0}}', "Item")
		self.assertEqual(apply_field_rules({"weight_per_unit": None}, item_rules)["weight_per_unit"], 0)
		self.assertEqual(apply_field_rules({"weight_per_unit": 2}, item_rules)["weight_per_unit"], 2)

		name_rules = parse_field_rules(
			{"full_name": {"join": ["first_name", "last_name"], "separator": " "}},
			"Contact",
		)
		self.assertEqual(
			apply_field_rules({"first_name": "Ada", "last_name": "Lovelace"}, name_rules)["full_name"],
			"Ada Lovelace",
		)
		self.assertNotIn("full_name", apply_field_rules({"first_name": "Ada"}, name_rules))

	def test_import_field_rules_reject_unknown_fields(self):
		with self.assertRaises(frappe.ValidationError):
			parse_field_rules({"weight_per_unit": {"join": ["missing", "stock_uom"]}}, "Item")

	def test_prepare_document_tree_applies_configured_default(self):
		context = BulkInsertContext(
			configuration="Remote Site",
			source_doctype="External Item",
			target_doctype="Item",
			company_abbr="",
			abbr_doctypes=frozenset(),
			requested_by="Administrator",
			field_rules={"weight_per_unit": {"default": 0}},
		)
		result = _prepare_document_tree(context, {"name": "ITEM-1", "weight_per_unit": None})
		self.assertEqual(result["Item"][0]["weight_per_unit"], 0)

	def test_material_request_item_names_survive_resync_and_inherit_docstatus(self):
		context = BulkInsertContext(
			configuration="Remote Site",
			source_doctype="External Material Request",
			target_doctype="Material Request",
			company_abbr="E",
			abbr_doctypes=frozenset({"Material Request"}),
			requested_by="Administrator",
		)
		raw = {"name": "405", "docstatus": 1, "items": [{"item_code": "ITEM-1", "idx": 1}]}
		first = _prepare_document_tree(context, raw)
		second = _prepare_document_tree(context, raw)
		self.assertEqual(first["Material Request Item"][0]["name"], second["Material Request Item"][0]["name"])
		self.assertEqual(first["Material Request Item"][0]["docstatus"], 1)

	def test_temporary_ledger_rows_are_not_ready_for_import(self):
		self.assertTrue(is_deferred_naming_pending("GL Entry", {"to_rename": 1}))
		self.assertTrue(is_deferred_naming_pending("Stock Ledger Entry", {"to_rename": "1"}))
		self.assertFalse(is_deferred_naming_pending("GL Entry", {"to_rename": 0}))
		self.assertFalse(is_deferred_naming_pending("Sales Invoice", {"to_rename": 1}))

	def test_bulk_insert_skips_staged_temporary_ledger_row(self):
		context = BulkInsertContext(
			configuration="Remote Site",
			source_doctype="External GL Entry",
			target_doctype="GL Entry",
			company_abbr="CMP",
			abbr_doctypes=frozenset({"GL Entry"}),
			requested_by="Administrator",
		)
		source_row = _dict(
			name="staging-row",
			remote_id="temporary-hash",
			json='{"name": "temporary-hash", "to_rename": 1}',
		)

		with (
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._validate_source"
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._count_pending_source_rows",
				return_value=1,
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._get_pending_source_rows",
				side_effect=[[source_row], []],
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._partition_document_trees"
			) as partition,
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._mark_source_rows_synced"
			) as mark_synced,
			patch.object(frappe.db, "commit"),
			patch.object(frappe, "log_error"),
		):
			result = _bulk_insert_records(context, "2026-09-10 10:00:00")

		self.assertEqual(result["inserted"], 0)
		self.assertEqual(result["updated"], 0)
		partition.assert_not_called()
		mark_synced.assert_called_once_with("External GL Entry", [source_row])

	def test_configuration_rows_are_processed_in_child_table_order(self):
		configuration = _dict(fetch_data=[
			_dict(idx=3, ref_doctype="Sales Invoice"),
			_dict(idx=1, ref_doctype="Company"),
			_dict(idx=2, ref_doctype="Customer"),
		])

		rows = _ordered_configuration_rows(configuration)

		self.assertEqual([row.ref_doctype for row in rows], ["Company", "Customer", "Sales Invoice"])

	def test_results_are_summarized_across_all_doctypes(self):
		result = _summarize_results("Remote Site", "2026-09-08 10:00:00", [
			{"inserted": 2, "updated": 1},
			{"inserted": 3, "updated": 4},
		])

		self.assertEqual(result["configuration"], "Remote Site")
		self.assertEqual(result["started_at"], "2026-09-08 10:00:00")
		self.assertEqual(result["processed_doctypes"], 2)
		self.assertEqual(result["inserted"], 5)
		self.assertEqual(result["updated"], 5)

	def test_document_trees_are_partitioned_by_existing_parent(self):
		documents = [
			{"Quotation": [{"name": "QTN-0001"}]},
			{"Quotation": [{"name": "QTN-0002"}]},
		]

		with patch.object(frappe, "get_all", return_value=["QTN-0002"]):
			new_documents, existing_documents = _partition_document_trees("Quotation", documents)

		self.assertEqual(new_documents, [documents[0]])
		self.assertEqual(existing_documents, [documents[1]])

	def test_existing_document_tree_updates_parent_and_replaces_children(self):
		documents = [{
			"Quotation": [{"name": "QTN-0001", "title": "Updated", "unknown": "ignored"}],
			"Quotation Item": [{"name": "ITEM-1", "parent": "QTN-0001", "qty": 2}],
		}]

		with (
			patch.object(frappe.db, "get_table_columns", side_effect=[
				["name", "title"],
				["name", "parent", "qty"],
			]),
			patch.object(frappe.db, "bulk_update") as bulk_update,
			patch.object(frappe.db, "delete") as delete,
			patch.object(frappe.db, "bulk_insert") as bulk_insert,
			patch.object(frappe, "get_meta") as get_meta,
		):
			get_meta.return_value.get_table_fields.return_value = [
				_dict(options="Quotation Item")
			]
			updated = _update_document_trees("Quotation", documents)

		self.assertEqual(updated, 1)
		bulk_update.assert_called_once_with(
			"Quotation",
			{"QTN-0001": {"title": "Updated"}},
			chunk_size=500,
			update_modified=False,
		)
		delete.assert_called_once_with(
			"Quotation Item",
			{"parent": ["in", ["QTN-0001"]], "parenttype": "Quotation"},
		)
		bulk_insert.assert_called_once_with(
			"Quotation Item",
			fields=["name", "parent", "qty"],
			values=[("ITEM-1", "QTN-0001", 2)],
			ignore_duplicates=True,
			chunk_size=500,
		)

	def test_pending_source_condition_selects_new_or_modified_rows_from_job_snapshot(self):
		context = BulkInsertContext(
			configuration="Remote Site",
			source_doctype="External Customer",
			target_doctype="Customer",
			company_abbr="CMP",
			abbr_doctypes=frozenset(),
			requested_by="Administrator",
		)
		started_at = "2026-09-08 10:00:00"
		source = frappe.qb.DocType(context.source_doctype)

		with patch.object(
			frappe.db,
			"get_table_columns",
			return_value=["source_site", "json", "last_synced_on", "modified"],
		):
			query = (
				frappe.qb.from_(source)
				.select(source.name)
				.where(_pending_source_condition(source, context, started_at))
			)
		sql = query.get_sql()

		self.assertIn("`last_synced_on` IS NULL", sql)
		self.assertIn("`modified`>`last_synced_on`", sql)
		self.assertIn("`modified`<='2026-09-08 10:00:00'", sql)

	def test_source_condition_matches_legacy_site_url_rows(self):
		context = BulkInsertContext(
			configuration="CPC",
			source_doctype="External Purchase Order",
			target_doctype="Purchase Order",
			company_abbr="CPC",
			abbr_doctypes=frozenset(),
			requested_by="Administrator",
			source_site_url="https://cpc.example.com/",
		)
		source = frappe.qb.DocType(context.source_doctype)

		with patch.object(
			frappe.db,
			"get_table_columns",
			return_value=["source_site", "site_url"],
		):
			condition = _source_site_condition(source, context)

		query = frappe.qb.from_(source).select(source.name).where(condition)
		sql = query.get_sql()
		self.assertIn("`source_site`='CPC'", sql)
		self.assertIn("`site_url` IN ('https://cpc.example.com','https://cpc.example.com/')", sql)

	def test_bulk_insert_uses_the_configuration_pipeline_lock(self):
		self.assertEqual(
			_lock_key("Remote Site"),
			"external_site_pipeline_lock:Remote Site",
		)

	def test_bulk_insert_uses_only_physical_table_columns(self):
		documents = [{
			"Quotation": [{
				"name": "QTN-0001",
				"title": "Quotation",
				"last_scanned_warehouse": "Stores - CMP",
			}],
		}]

		with (
			patch.object(frappe.db, "get_table_columns", return_value=["name", "title"]),
			patch.object(frappe.db, "bulk_insert") as bulk_insert,
		):
			inserted = _insert_document_trees(documents)

		self.assertEqual(inserted, 1)
		bulk_insert.assert_called_once_with(
			"Quotation",
			fields=["name", "title"],
			values=[("QTN-0001", "Quotation")],
			ignore_duplicates=True,
			chunk_size=500,
		)

	def test_bulk_insert_uses_database_default_for_null_non_nullable_field(self):
		documents = [{"Item": [{"name": "ITEM-1", "weight_per_unit": None}]}]
		with (
			patch.object(frappe.db, "get_table_columns", return_value=["name", "weight_per_unit"]),
			patch.object(
				frappe.db, "sql",
				return_value=[_dict(COLUMN_NAME="weight_per_unit", COLUMN_DEFAULT="0.000000000")],
			),
			patch.object(frappe.db, "bulk_insert") as bulk_insert,
		):
			_insert_document_trees(documents)

		self.assertEqual(bulk_insert.call_args.kwargs["values"], [("ITEM-1", "0.000000000")])

	def test_bulk_update_preserves_non_nullable_field_when_source_is_null(self):
		documents = [{"Supplier Quotation": [{
			"name": "SQ-1", "title": "Updated", "additional_discount_percentage": None,
		}]}]
		with (
			patch.object(frappe.db, "get_table_columns", return_value=[
				"name", "title", "additional_discount_percentage",
			]),
			patch.object(frappe.db, "sql", return_value=[_dict(
				COLUMN_NAME="additional_discount_percentage", COLUMN_DEFAULT="0.000000000",
			)]),
			patch.object(frappe.db, "bulk_update") as bulk_update,
			patch.object(frappe, "get_meta") as get_meta,
		):
			get_meta.return_value.get_table_fields.return_value = []
			_update_document_trees("Supplier Quotation", documents)

		bulk_update.assert_called_once_with(
			"Supplier Quotation", {"SQ-1": {"title": "Updated"}},
			chunk_size=500, update_modified=False,
		)

	def test_account_bulk_insert_excludes_nested_set_fields(self):
		documents = [{
			"Account": [{
				"name": "Assets - CMP",
				"parent_account": "",
				"lft": 10,
				"rgt": 20,
				"old_parent": "Old Assets - CMP",
			}],
		}]

		with (
			patch.object(
				frappe.db,
				"get_table_columns",
				return_value=["name", "parent_account", "lft", "rgt", "old_parent"],
			),
			patch.object(frappe.db, "bulk_insert") as bulk_insert,
		):
			inserted = _insert_document_trees(documents)

		self.assertEqual(inserted, 1)
		bulk_insert.assert_called_once_with(
			"Account",
			fields=["name", "parent_account"],
			values=[("Assets - CMP", "")],
			ignore_duplicates=True,
			chunk_size=500,
		)

	def test_account_bulk_update_excludes_nested_set_fields(self):
		documents = [{
			"Account": [{
				"name": "Assets - CMP",
				"parent_account": "",
				"lft": 10,
				"rgt": 20,
				"old_parent": "Old Assets - CMP",
			}],
		}]

		with (
			patch.object(
				frappe.db,
				"get_table_columns",
				return_value=["name", "parent_account", "lft", "rgt", "old_parent"],
			),
			patch.object(frappe.db, "bulk_update") as bulk_update,
			patch.object(frappe, "get_meta") as get_meta,
		):
			get_meta.return_value.get_table_fields.return_value = []
			updated = _update_document_trees("Account", documents)

		self.assertEqual(updated, 1)
		bulk_update.assert_called_once_with(
			"Account",
			{"Assets - CMP": {"parent_account": ""}},
			chunk_size=500,
			update_modified=False,
		)

	def test_account_tree_is_rebuilt_after_bulk_import(self):
		context = BulkInsertContext(
			configuration="Remote Site",
			source_doctype="External Account",
			target_doctype="Account",
			company_abbr="CMP",
			abbr_doctypes=frozenset(),
			requested_by="Administrator",
		)

		with (
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._validate_source"
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._count_pending_source_rows",
				return_value=0,
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._get_pending_source_rows",
				return_value=[],
			),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert.rebuild_tree"
			) as rebuild_tree,
			patch.object(frappe, "log_error"),
		):
			result = _bulk_insert_records(context, "2026-09-08 10:00:00")

		self.assertEqual(result["status"], "complete")
		rebuild_tree.assert_called_once_with("Account", "parent_account")

	def test_add_prefix_is_idempotent(self):
		self.assertEqual(add_prefix("SO-0001", "CMP"), "CMP-SO-0001")
		self.assertEqual(add_prefix("CMP-SO-0001", "CMP"), "CMP-SO-0001")

	def test_transform_row_prefixes_configured_links(self):
		row = {
			"name": "SLE-0001",
			"item_code": "ITEM-1",
			"warehouse": "Stores - CMP",
			"voucher_type": "Stock Entry",
			"voucher_no": "STE-0001",
		}
		link_fields = {
			"item_code": "Item",
			"warehouse": "Warehouse",
			"voucher_no": {"options_field": "voucher_type"},
		}

		result = transform_row(
			"Stock Ledger Entry",
			row,
			"CMP",
			{"Stock Ledger Entry", "Item", "Stock Entry"},
			link_fields=link_fields,
		)

		self.assertEqual(result["name"], "CMP-SLE-0001")
		self.assertEqual(result["item_code"], "CMP-ITEM-1")
		self.assertEqual(result["warehouse"], "Stores - CMP")
		self.assertEqual(result["voucher_no"], "CMP-STE-0001")

	def test_transform_row_keeps_name_when_abbr_is_not_required(self):
		result = transform_row(
			"GL Entry",
			{"name": "GLE-0001", "account": "Debtors - CMP"},
			"CMP",
			set(),
			link_fields={"account": "Account"},
		)

		self.assertEqual(result["name"], "GLE-0001")
		self.assertEqual(result["account"], "Debtors - CMP")

	def test_transform_row_scopes_item_and_group_unique_values(self):
		item = transform_row(
			"Item", {"name": "SR000001", "item_code": "SR000001"},
			"PV", {"Item", "Item Group"}, link_fields={},
		)
		group = transform_row(
			"Item Group", {"name": "216", "item_group_name": "Civil Work"},
			"PV", {"Item", "Item Group"}, link_fields={},
		)
		self.assertEqual((item["name"], item["item_code"]), ("PV-SR000001", "PV-SR000001"))
		self.assertEqual((group["name"], group["item_group_name"]), ("PV-216", "Civil Work - PV"))

	def test_transform_row_keeps_company_account_root_parent(self):
		for root_type in ("Asset", "Liability", "Equity", "Income", "Expense"):
			with self.subTest(root_type=root_type):
				result = transform_row(
					"Account",
					{"name": "Branch", "parent_account": f"{root_type} - S"},
					"S",
					{"Account"},
					link_fields={"parent_account": "Account"},
				)
				self.assertEqual(result["name"], "S-Branch")
				self.assertEqual(result["parent_account"], f"{root_type} - S")

		result = transform_row(
			"Account",
			{"name": "Child", "parent_account": "Branch"},
			"S",
			{"Account"},
			link_fields={"parent_account": "Account"},
		)
		self.assertEqual(result["parent_account"], "S-Branch")

	def test_transform_row_keeps_company_cost_center_root_parent(self):
		result = transform_row(
			"Cost Center",
			{
				"name": "Finance",
				"company": "Samif",
				"parent_cost_center": "Samif - S",
			},
			"S",
			{"Cost Center"},
			link_fields={"parent_cost_center": "Cost Center"},
		)
		self.assertEqual(result["name"], "S-Finance")
		self.assertEqual(result["parent_cost_center"], "Samif - S")

		child = transform_row(
			"Cost Center",
			{"name": "Payroll", "company": "Samif", "parent_cost_center": "Finance"},
			"S",
			{"Cost Center"},
			link_fields={"parent_cost_center": "Cost Center"},
		)
		self.assertEqual(child["parent_cost_center"], "S-Finance")

	def test_standard_field_preparation_preserves_source_timestamps(self):
		row = {
			"creation": "2025-01-02 03:04:05.000001",
			"modified": "2025-06-07 08:09:10.000002",
		}

		result = _prepare_standard_fields(row, "Administrator", "2026-01-01 00:00:00")

		self.assertEqual(result["creation"], row["creation"])
		self.assertEqual(result["modified"], row["modified"])

	def test_case_only_name_twin_is_neither_inserted_nor_updated(self):
		documents = [
			{"UOM": [{"name": "Unit"}]},
			{"UOM": [{"name": "Box"}]},
			{"UOM": [{"name": "BOX"}]},
			{"UOM": [{"name": "Nos"}]},
		]

		with (
			patch.object(frappe, "get_all", return_value=["UNIT", "Nos"]),
			patch.object(frappe, "log_error") as log_error,
		):
			new_documents, existing_documents = _partition_document_trees("UOM", documents)

		self.assertEqual(new_documents, [documents[1]])
		self.assertEqual(existing_documents, [documents[3]])
		message = log_error.call_args.kwargs["message"]
		self.assertIn("Unit (exists as UNIT)", message)
		self.assertIn("BOX (duplicate in this batch)", message)

	def test_parent_dropped_by_unique_clash_is_logged_and_children_skipped(self):
		documents = [
			{"Designation": [{"name": "AC Technician"}], "Designation Skill": [{"name": "c1"}]},
			{"Designation": [{"name": "Driver"}], "Designation Skill": [{"name": "c2"}]},
		]
		inserted_batches = []

		with (
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._insert_document_trees",
				side_effect=lambda trees: inserted_batches.append(trees),
			),
			patch.object(frappe, "get_all", return_value=["Driver"]),
			patch(
				"emkan_insights.emkan_insights.external_data_bulk_insert._describe_unique_clash",
				side_effect=lambda doctype, row: row["name"],
			),
			patch.object(frappe, "log_error") as log_error,
		):
			inserted = _insert_new_document_trees("Designation", documents)

		self.assertEqual(inserted, 1)
		self.assertEqual(inserted_batches[1], [{"Designation Skill": [{"name": "c2"}]}])
		self.assertIn("AC Technician", log_error.call_args.kwargs["message"])


class TestChildRowReferences(FrappeTestCase):
	def _context(self, target, abbr_doctypes, **values):
		return BulkInsertContext(
			configuration="Remote Site", source_doctype=f"External {target}", target_doctype=target,
			company_abbr="CPC", abbr_doctypes=frozenset(abbr_doctypes), requested_by="Administrator", **values,
		)

	def test_copied_receipt_points_at_the_prefixed_order_row(self):
		# The source site's PO row e2snlqf2v6 is stored here as CPC-e2snlqf2v6.
		context = self._context("Purchase Receipt", {"Purchase Receipt", "Purchase Order"})
		tree = _prepare_document_tree(context, {
			"name": "MAT-PRE-1", "docstatus": 1,
			"items": [{"name": "r1", "purchase_order": "PO-1", "purchase_order_item": "e2snlqf2v6"}],
		})
		row = tree["Purchase Receipt Item"][0]
		self.assertEqual(row["name"], "CPC-r1")
		self.assertEqual(row["purchase_order_item"], "CPC-e2snlqf2v6")
		self.assertEqual(row["purchase_order"], "CPC-PO-1")

	def test_reference_to_an_unprefixed_doctype_is_left_alone(self):
		context = self._context("Purchase Receipt", {"Purchase Receipt"})
		tree = _prepare_document_tree(context, {
			"name": "MAT-PRE-1", "items": [{"name": "r1", "purchase_order_item": "e2snlqf2v6"}],
		})
		self.assertEqual(tree["Purchase Receipt Item"][0]["purchase_order_item"], "e2snlqf2v6")

	def test_sap_sync_keeps_the_local_row_names_it_wrote(self):
		context = self._context(
			"Delivery Note", {"Delivery Note", "Sales Order"}, prefix_child_references=False,
		)
		tree = _prepare_document_tree(context, {"name": "DN-1", "items": [{"so_detail": "S-abc123"}]})
		self.assertEqual(tree["Delivery Note Item"][0]["so_detail"], "S-abc123")

	def test_rows_without_a_source_name_keep_their_name_across_syncs(self):
		context = self._context("Sales Order", {"Sales Order"}, prefix_child_references=False)
		raw = {"name": "SO-1", "items": [{"item_code": "A", "idx": 1}, {"item_code": "B", "idx": 2}]}
		first, second = _prepare_document_tree(context, raw), _prepare_document_tree(context, raw)
		names = [row["name"] for row in first["Sales Order Item"]]
		self.assertEqual(names, [row["name"] for row in second["Sales Order Item"]])
		self.assertEqual(len(set(names)), 2)

	def test_update_clears_only_the_tables_the_source_carried(self):
		from emkan_insights.emkan_insights.external_data_bulk_insert import CHILD_TABLES_KEY, _clear_child_rows

		context = self._context("Item", set())
		tree = _prepare_document_tree(context, {"name": "ITEM-1", "barcodes": [{"barcode": "123"}]})
		self.assertEqual(tree["Item"][0][CHILD_TABLES_KEY], ["barcodes"])

		with patch("emkan_insights.emkan_insights.external_data_bulk_insert.frappe.db.delete") as delete:
			_clear_child_rows("Item", ["ITEM-1"], {"ITEM-1": tree["Item"][0][CHILD_TABLES_KEY]})
		self.assertEqual([call.args[0] for call in delete.call_args_list], ["Item Barcode"])

		with patch("emkan_insights.emkan_insights.external_data_bulk_insert.frappe.db.delete") as delete:
			_clear_child_rows("Item", ["ITEM-1"])  # no record of the tables: every table, as before
		self.assertIn("Item Default", [call.args[0] for call in delete.call_args_list])
