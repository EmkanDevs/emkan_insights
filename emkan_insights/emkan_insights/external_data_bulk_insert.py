import json
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256

import frappe
from frappe import _
from frappe.query_builder.functions import Count
from frappe.utils import cint, now_datetime
from frappe.utils.nestedset import rebuild_tree

from emkan_insights.emkan_insights.external_data_fetch import is_deferred_naming_pending
from emkan_insights.emkan_insights.import_field_rules import apply_field_rules, parse_field_rules


PAGE_SIZE = 500
BULK_INSERT_LOCK_TTL = 7200
ACCOUNT_EXCLUDED_FIELDS = {"lft", "rgt", "old_parent"}
ACCOUNT_ROOT_TYPES = frozenset({"Asset", "Liability", "Equity", "Income", "Expense"})


@dataclass(frozen=True)
class BulkInsertContext:
	configuration: str
	source_doctype: str
	target_doctype: str
	company_abbr: str
	abbr_doctypes: frozenset[str]
	requested_by: str
	source_site_url: str = ""
	field_rules: dict | None = None
	# Copied ERPNext documents carry the source site's child row names in fields such as
	# so_detail; the SAP sync writes the local row names there itself, so it turns this off.
	prefix_child_references: bool = True


# Fields of a child row that name a row of another document's child table, and the DocType
# that owns that table. Child rows are named with the company prefix when their parent
# DocType is prefixed (see _prepare_document_tree), so these values need the same prefix.
# None: the row's own parent DocType (Packed Item.parent_detail_docname).
CHILD_ROW_REFERENCES = {
	"so_detail": "Sales Order",
	"sales_order_item": "Sales Order",
	"sales_order_packed_item": "Sales Order",
	"dn_detail": "Delivery Note",
	"delivery_note_item": "Delivery Note",
	"si_detail": "Sales Invoice",
	"sales_invoice_item": "Sales Invoice",
	"po_detail": "Purchase Order",
	"purchase_order_item": "Purchase Order",
	"pr_detail": "Purchase Receipt",
	"purchase_receipt_item": "Purchase Receipt",
	"purchase_invoice_item": "Purchase Invoice",
	"material_request_item": "Material Request",
	"quotation_item": "Quotation",
	"supplier_quotation_item": "Supplier Quotation",
	"request_for_quotation_item": "Request for Quotation",
	"ste_detail": "Stock Entry",
	"pick_list_item": "Pick List",
	"pos_invoice_item": "POS Invoice",
	"job_card_item": "Job Card",
	"production_plan_item": "Production Plan",
	"subcontracting_receipt_item": "Subcontracting Receipt",
	"sco_rm_detail": "Subcontracting Order",
	"parent_detail_docname": None,
}

# Key on the prepared parent row listing the child tables the source data carried.
# It is not a column, so inserts and updates never write it.
CHILD_TABLES_KEY = "__child_tables"


def prefix_child_row_references(row: dict, prefix: str, abbr_doctypes) -> dict:
	for fieldname, owner in CHILD_ROW_REFERENCES.items():
		value = row.get(fieldname)
		if not value:
			continue
		owner = owner or row.get("parenttype")
		if owner in abbr_doctypes:
			row[fieldname] = add_prefix(value, prefix)
	return row


@frappe.whitelist(methods=["POST"])
def queue_external_data_bulk_insert(configuration_name: str) -> dict:
	configuration = frappe.get_doc("External Site Configuration", configuration_name)
	frappe.has_permission(
		"External Site Configuration",
		"write",
		doc=configuration.name,
		throw=True,
	)
	rows = _ordered_configuration_rows(configuration)
	if not rows:
		frappe.throw(_("No DocTypes are configured for bulk insert."))

	lock_key = _lock_key(configuration.name)
	if not frappe.cache().set(lock_key, "1", nx=True, ex=BULK_INSERT_LOCK_TTL):
		frappe.throw(_("Another sync or bulk insert is already running for this configuration."))

	try:
		frappe.enqueue(
			"emkan_insights.emkan_insights.external_data_bulk_insert.bulk_insert_external_data",
			queue="long",
			timeout=7200,
			enqueue_after_commit=True,
			job_name=f"external_data_bulk_insert_{configuration.name}",
			configuration_name=configuration.name,
			requested_by=frappe.session.user,
		)
	except Exception:
		frappe.cache().delete(lock_key)
		raise

	return {
		"status": "queued",
		"message": _("Bulk insert queued for {0} DocTypes.").format(len(rows)),
	}


def bulk_insert_external_data(
	configuration_name: str,
	requested_by: str | None = None,
	*,
	release_lock: bool = True,
) -> dict:
	try:
		configuration = frappe.get_doc("External Site Configuration", configuration_name)
		requested_by = requested_by or frappe.session.user
		bulk_insert_started_at = now_datetime()
		results = []
		for row in _ordered_configuration_rows(configuration):
			if cint(row.get("remote_doctype_missing")):
				results.append(_skipped_result(row))
				continue
			context = _get_context(row.name, requested_by=requested_by)
			results.append(_bulk_insert_records(context, bulk_insert_started_at))

		result = _summarize_results(configuration.name, bulk_insert_started_at, results)
		frappe.logger("external_data_bulk_insert").info("External data bulk insert complete: %s", result)
		frappe.publish_realtime(
			"external_data_bulk_insert_complete",
			result,
			user=requested_by,
			after_commit=True,
		)
	finally:
		if release_lock:
			frappe.cache().delete(_lock_key(configuration_name))

	if release_lock:
		from emkan_insights.emkan_insights.external_data_deletion import (
			enqueue_external_data_deletion_reconciliation,
		)

		result["deletion_reconciliation"] = enqueue_external_data_deletion_reconciliation(
			configuration_name,
		)
	return result


def _ordered_configuration_rows(configuration) -> list:
	return sorted(
		configuration.fetch_data or [],
		key=lambda row: (row.idx or 0, row.ref_doctype or ""),
	)


def _skipped_result(row) -> dict:
	return {
		"status": "skipped",
		"reason": "remote_doctype_missing",
		"source_doctype": row.exported_doctype,
		"target_doctype": row.ref_doctype,
		"inserted": 0,
		"updated": 0,
	}


def _summarize_results(configuration_name: str, started_at, results: list[dict]) -> dict:
	return {
		"status": "complete",
		"configuration": configuration_name,
		"started_at": started_at,
		"processed_doctypes": len(results),
		"inserted": sum(result["inserted"] for result in results),
		"updated": sum(result["updated"] for result in results),
		"results": results,
	}


def transform_row(
	doctype: str,
	row: dict,
	prefix: str,
	abbr_doctypes: set[str] | frozenset[str],
	*,
	prefix_name: bool | None = None,
	link_fields: dict | None = None,
) -> dict:
	result = dict(row)
	link_fields = link_fields if link_fields is not None else get_link_fields(doctype)
	should_prefix_name = doctype in abbr_doctypes if prefix_name is None else prefix_name

	if should_prefix_name:
		result["name"] = add_prefix(result.get("name"), prefix)
		if doctype == "Item":
			result["item_code"] = add_prefix(result.get("item_code"), prefix)
		elif doctype == "Item Group" and result.get("item_group_name"):
			name = result["item_group_name"]
			result["item_group_name"] = name if name.endswith(f" - {prefix}") else f"{name} - {prefix}"

	# ERPNext keys Item by item_code, so a source item whose item_code was edited away from
	# its name would collide with the item that really owns that code.
	if doctype == "Item" and result.get("name"):
		result["item_code"] = result["name"]

	if row.get("parenttype") in abbr_doctypes:
		result["parent"] = add_prefix(result.get("parent"), prefix)

	for fieldname, linked in link_fields.items():
		value = result.get(fieldname)
		if not value:
			continue

		linked_doctype = row.get(linked["options_field"]) if isinstance(linked, dict) else linked
		if linked_doctype in abbr_doctypes:
			if _is_company_tree_root_link(doctype, fieldname, value, prefix, row):
				continue
			result[fieldname] = add_prefix(value, prefix)

	return result


def add_prefix(value, prefix: str):
	if value in (None, "") or not prefix:
		return value

	value = str(value)
	return value if value.startswith(f"{prefix}-") else f"{prefix}-{value}"


def _is_company_tree_root_link(doctype, fieldname, value, prefix, row):
	if doctype == "Account" and fieldname == "parent_account":
		return value in {f"{root_type} - {prefix}" for root_type in ACCOUNT_ROOT_TYPES}
	if doctype == "Cost Center" and fieldname == "parent_cost_center":
		return bool(row.get("company")) and value == f"{row['company']} - {prefix}"
	return False


def get_local_table_fields(doctype: str) -> list:
	"""Table fields whose child DocType exists on this site.

	A custom field can point at a child DocType from an app that only the source site has
	(Task.employees -> Employee Item from the CPC sites' Planner app). Those rows have no
	table to go to here, so they are left out instead of failing the whole sync.
	"""
	return [
		field
		for field in frappe.get_meta(doctype).get_table_fields()
		if _doctype_exists(field.options)
	]


def _doctype_exists(doctype: str) -> bool:
	cache = getattr(frappe.local, "external_sync_doctype_exists", None)
	if cache is None:
		cache = frappe.local.external_sync_doctype_exists = {}
	if doctype not in cache:
		cache[doctype] = bool(doctype) and bool(frappe.db.exists("DocType", doctype))
		if not cache[doctype]:
			frappe.logger("external_data_bulk_insert").warning(
				"Skipping child table rows for missing DocType %s", doctype
			)
	return cache[doctype]


@lru_cache(maxsize=128)
def get_link_fields(doctype: str) -> dict:
	link_fields = {}
	for field in frappe.get_meta(doctype).fields:
		if field.fieldtype == "Link":
			link_fields[field.fieldname] = field.options
		elif field.fieldtype == "Dynamic Link":
			link_fields[field.fieldname] = {"options_field": field.options}
	return link_fields


def _get_context(child_docname: str, requested_by: str | None = None) -> BulkInsertContext:
	row = frappe.db.get_value(
		"External Site Configuration CT",
		child_docname,
		["parent", "ref_doctype", "exported_doctype", "field_rules"],
		as_dict=True,
	)
	if not row:
		frappe.throw(_("External Site Configuration row {0} was not found.").format(child_docname))

	for doctype in (row.ref_doctype, row.exported_doctype):
		if not doctype or not frappe.db.exists("DocType", doctype):
			frappe.throw(_("DocType {0} is not available.").format(doctype or ""))

	configuration = frappe.get_doc("External Site Configuration", row.parent)
	abbr_doctypes = frozenset(
		frappe.get_all(
			"External Site Configuration CT",
			filters={"parent": configuration.name, "abbr_required": 1},
			pluck="ref_doctype",
		)
	)
	company_abbr = ""
	if abbr_doctypes:
		company_abbr = frappe.db.get_value("Company", configuration.company, "abbr") or ""
		if not company_abbr:
			frappe.throw(_("Company {0} has no abbreviation.").format(configuration.company))

	return BulkInsertContext(
		configuration=configuration.name,
		source_doctype=row.exported_doctype,
		target_doctype=row.ref_doctype,
		company_abbr=company_abbr,
		abbr_doctypes=abbr_doctypes,
		requested_by=requested_by or frappe.session.user,
		source_site_url=configuration.site_url or "",
		field_rules=parse_field_rules(row.field_rules, row.ref_doctype),
	)


def _bulk_insert_records(context: BulkInsertContext, started_at) -> dict:
	_validate_source(context.source_doctype)
	inserted = 0
	updated = 0
	frappe.log_error(
		message=_("Starting bulk insert for {0}. Records: {1}").format(
			context.target_doctype,
			_count_pending_source_rows(context, started_at),
		),
		title=f"External Data Bulk Insert: {context.target_doctype}",
	)
	while True:
		source_rows = _get_pending_source_rows(context, started_at)
		if not source_rows:
			break

		prepared = []
		for source_row in source_rows:
			raw = _parse_json(source_row.json, source_row.name)
			if is_deferred_naming_pending(context.target_doctype, raw):
				continue
			raw.setdefault("name", source_row.remote_id or source_row.name)
			prepared.append(_prepare_document_tree(context, raw))

		if prepared:
			new_documents, existing_documents = _partition_document_trees(
				context.target_doctype,
				prepared,
			)
			inserted += _insert_new_document_trees(context.target_doctype, new_documents)
			updated += _update_document_trees(context.target_doctype, existing_documents)
		_mark_source_rows_synced(context.source_doctype, source_rows)
		frappe.db.commit()
	if context.target_doctype == "Account":
		rebuild_tree("Account", "parent_account")
	frappe.log_error(
		message=_("Bulk insert complete for {0}. Inserted: {1}, Updated: {2}").format(
			context.target_doctype, inserted, updated
		),
		title=f"External Data Bulk Insert: {context.target_doctype}",
	)
	return {
		"status": "complete",
		"source_doctype": context.source_doctype,
		"target_doctype": context.target_doctype,
		"inserted": inserted,
		"updated": updated,
	}


def _get_pending_source_rows(context: BulkInsertContext, started_at) -> list:
	source = frappe.qb.DocType(context.source_doctype)
	return (
		frappe.qb.from_(source)
		.select(source.name, source.remote_id, source.json, source.modified)
		.where(_pending_source_condition(source, context, started_at))
		.orderby(source.creation, source.name)
		.limit(PAGE_SIZE)
	).run(as_dict=True)


def _count_pending_source_rows(context: BulkInsertContext, started_at) -> int:
	source = frappe.qb.DocType(context.source_doctype)
	result = (
		frappe.qb.from_(source)
		.select(Count(source.name))
		.where(_pending_source_condition(source, context, started_at))
	).run()
	return result[0][0] if result else 0


def _pending_source_condition(source, context: BulkInsertContext, started_at):
	return (
		_source_site_condition(source, context)
		& (source.json != "")
		& (source.modified <= started_at)
		& (
			source.last_synced_on.isnull()
			| (source.last_synced_on == "")
			| (source.modified > source.last_synced_on)
		)
	)


def _source_site_condition(source, context: BulkInsertContext):
	columns = set(frappe.db.get_table_columns(context.source_doctype))
	condition = None
	if "source_site" in columns:
		condition = source.source_site == context.configuration

	if "site_url" in columns and context.source_site_url:
		clean_url = context.source_site_url.rstrip("/")
		url_condition = source.site_url.isin((clean_url, f"{clean_url}/"))
		condition = condition | url_condition if condition is not None else url_condition

	if condition is None:
		frappe.throw(
			_("{0} must have a source_site or site_url column. Run bench migrate.").format(
				context.source_doctype
			)
		)
	return condition


def _mark_source_rows_synced(source_doctype: str, source_rows: list) -> None:
	names = [row.name for row in source_rows]
	if not names:
		return

	source = frappe.qb.DocType(source_doctype)
	(
		frappe.qb.update(source)
		.set(source.last_synced_on, source.modified)
		.where(source.name.isin(names))
	).run()


def _prepare_document_tree(
	context: BulkInsertContext, raw: dict, *, prefix_name: bool | None = None
) -> dict[str, list[dict]]:
	now = now_datetime()
	parent = _prepare_standard_fields(raw, context.requested_by, now)
	parent = transform_row(
		context.target_doctype,
		apply_field_rules(parent, context.field_rules or {}),
		context.company_abbr,
		context.abbr_doctypes,
		prefix_name=prefix_name,
	)
	rows_by_doctype = {context.target_doctype: [parent]}
	table_fields = get_local_table_fields(context.target_doctype)
	# An update replaces only these tables; others keep their rows (see _update_document_trees).
	parent[CHILD_TABLES_KEY] = [field.fieldname for field in table_fields if field.fieldname in raw]

	for table_field in table_fields:
		child_rows = raw.get(table_field.fieldname) or []
		for index, child in enumerate(child_rows, start=1):
			if not isinstance(child, dict):
				continue
			child = _prepare_standard_fields(child, context.requested_by, now)
			# A row without a source name gets the same name on every sync, so links to it
			# (so_detail, po_detail...) survive the delete and reinsert of an update.
			stable_key = f"{parent['name']}:{table_field.fieldname}:{child.get('idx') or index}"
			child.setdefault("name", sha256(stable_key.encode()).hexdigest()[:10])
			child.update({
				"parent": parent["name"],
				"parenttype": context.target_doctype,
				"parentfield": table_field.fieldname,
				"idx": child.get("idx") or index,
				"docstatus": parent["docstatus"],
			})
			child = transform_row(
				table_field.options,
				child,
				context.company_abbr,
				context.abbr_doctypes,
				prefix_name=context.target_doctype in context.abbr_doctypes,
			)
			if context.prefix_child_references:
				child = prefix_child_row_references(child, context.company_abbr, context.abbr_doctypes)
			rows_by_doctype.setdefault(table_field.options, []).append(child)

	return rows_by_doctype


def _prepare_standard_fields(row: dict, user: str, fallback_time) -> dict:
	result = dict(row)
	result["creation"] = row.get("creation") or fallback_time
	result["modified"] = row.get("modified") or result["creation"]
	result["owner"] = row.get("owner") or user
	result["modified_by"] = row.get("modified_by") or user
	result["docstatus"] = cint(row.get("docstatus", 0))
	return result


def _partition_document_trees(doctype: str, documents: list[dict]) -> tuple[list[dict], list[dict]]:
	"""Split trees into new and existing ones, comparing names the way MariaDB does.

	MariaDB treats 'Unit' and 'UNIT' as the same name. A tree whose name only matches
	another record by letter case is neither inserted (INSERT IGNORE would drop it) nor
	used to overwrite that record, which usually belongs to another company. It is logged.
	"""
	names = [tree[doctype][0]["name"] for tree in documents]
	existing = set(
		frappe.get_all(doctype, filters={"name": ["in", names]}, pluck="name", limit_page_length=0)
	)
	existing_by_key = {name.casefold(): name for name in existing}
	new_documents, existing_documents, case_twins = [], [], []
	new_keys = set()
	for tree in documents:
		name = tree[doctype][0]["name"]
		key = str(name).casefold()
		if name in existing:
			existing_documents.append(tree)
		elif key in existing_by_key:
			case_twins.append(f"{name} (exists as {existing_by_key[key]})")
		elif key in new_keys:
			case_twins.append(f"{name} (duplicate in this batch)")
		else:
			new_keys.add(key)
			new_documents.append(tree)
	if case_twins:
		_log_skipped_records(
			doctype,
			_("Skipped because a record with the same name in different letter case already exists"),
			case_twins,
		)
	return new_documents, existing_documents


def _insert_new_document_trees(doctype: str, documents: list[dict]) -> int:
	"""Insert parent rows first, then child rows only for parents the database kept.

	INSERT IGNORE silently drops a parent that clashes with a unique column of another
	record (for example Designation.designation_name). Those parents are logged with the
	clashing record, and their child rows are not inserted.
	"""
	if not documents:
		return 0
	_insert_document_trees([{doctype: tree[doctype]} for tree in documents])
	names = [tree[doctype][0]["name"] for tree in documents]
	kept = set(
		frappe.get_all(doctype, filters={"name": ["in", names]}, pluck="name", limit_page_length=0)
	)
	kept_documents = [tree for tree in documents if tree[doctype][0]["name"] in kept]
	dropped = [tree[doctype][0] for tree in documents if tree[doctype][0]["name"] not in kept]
	if dropped:
		_log_skipped_records(
			doctype,
			_("Skipped because a unique field matches another record"),
			[_describe_unique_clash(doctype, row) for row in dropped],
		)
	_insert_document_trees([
		{child_doctype: rows for child_doctype, rows in tree.items() if child_doctype != doctype}
		for tree in kept_documents
	])
	return len(kept_documents)


def _describe_unique_clash(doctype: str, row: dict) -> str:
	for field in frappe.get_meta(doctype).fields:
		value = row.get(field.fieldname)
		if not field.unique or value in (None, ""):
			continue
		other = frappe.db.get_value(doctype, {field.fieldname: value}, "name")
		if other and other != row["name"]:
			return f"{row['name']} ({field.fieldname} '{value}' is used by {other})"
	return f"{row['name']} (unique index clash)"


def _log_skipped_records(doctype: str, reason: str, records: list[str]) -> None:
	frappe.log_error(
		message=_("{0}: {1} record(s)\n{2}").format(reason, len(records), "\n".join(records)),
		title=f"External Data Bulk Insert: {doctype} skipped records",
	)


def _update_document_trees(parent_doctype: str, documents: list[dict]) -> int:
	if not documents:
		return 0

	parent_columns = set(_get_import_columns(parent_doctype))
	non_nullable_defaults = _get_non_nullable_defaults(parent_doctype)
	updates = {}
	parent_names = []
	for tree in documents:
		parent = tree[parent_doctype][0]
		parent_names.append(parent["name"])
		updates[parent["name"]] = {
			fieldname: value
			for fieldname, value in parent.items()
			if fieldname != "name" and fieldname in parent_columns
			and not (value is None and fieldname in non_nullable_defaults)
		}

	frappe.db.bulk_update(
		parent_doctype,
		updates,
		chunk_size=PAGE_SIZE,
		update_modified=False,
	)
	_clear_child_rows(parent_doctype, parent_names, {
		tree[parent_doctype][0]["name"]: tree[parent_doctype][0].get(CHILD_TABLES_KEY)
		for tree in documents
	})
	_insert_document_trees([
		{doctype: rows for doctype, rows in tree.items() if doctype != parent_doctype}
		for tree in documents
	])
	return len(documents)


def _clear_child_rows(
	parent_doctype: str, parent_names: list[str], tables_by_parent: dict | None = None,
) -> None:
	"""Delete the child rows an update replaces.

	tables_by_parent lists, per parent, the tables its source data carried; a table the
	data did not carry (an SAP mapping without Item Defaults, say) keeps its rows. A parent
	without that list has every table cleared.
	"""
	tables_by_parent = tables_by_parent or {}
	table_fields = get_local_table_fields(parent_doctype)
	shared = {field.options for field in table_fields if sum(f.options == field.options for f in table_fields) > 1}
	for table_field in table_fields:
		names = [
			name for name in parent_names
			if tables_by_parent.get(name) is None or table_field.fieldname in tables_by_parent[name]
		]
		if not names:
			continue
		filters = {"parent": ["in", names], "parenttype": parent_doctype}
		if table_field.options in shared:
			# Two tables of one DocType (e.g. two lists of the same child rows): clear only this one.
			filters["parentfield"] = table_field.fieldname
		frappe.db.delete(table_field.options, filters)


def _insert_document_trees(documents: list[dict]) -> int:
	rows_by_doctype = {}
	for tree in documents:
		for doctype, rows in tree.items():
			rows_by_doctype.setdefault(doctype, []).extend(rows)

	for doctype, rows in rows_by_doctype.items():
		insert_columns = _get_import_columns(doctype)
		defaults = _get_non_nullable_defaults(doctype)
		values = [
			tuple(row.get(fieldname) if row.get(fieldname) is not None else defaults.get(fieldname)
				for fieldname in insert_columns)
			for row in rows
		]
		frappe.db.bulk_insert(
			doctype,
			fields=insert_columns,
			values=values,
			ignore_duplicates=True,
			chunk_size=PAGE_SIZE,
		)

	return len(documents)


def _get_import_columns(doctype: str) -> list[str]:
	columns = frappe.db.get_table_columns(doctype)
	if doctype == "Account":
		return [fieldname for fieldname in columns if fieldname not in ACCOUNT_EXCLUDED_FIELDS]
	return columns


def _get_non_nullable_defaults(doctype: str) -> dict[str, str]:
	rows = frappe.db.sql(
		"""SELECT COLUMN_NAME, COLUMN_DEFAULT
		FROM information_schema.COLUMNS
		WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
		AND IS_NULLABLE = 'NO' AND COLUMN_DEFAULT IS NOT NULL""",
		(f"tab{doctype}",),
		as_dict=True,
	)
	return {row.COLUMN_NAME: row.COLUMN_DEFAULT for row in rows}


def _parse_json(value, source_name: str) -> dict:
	try:
		parsed = json.loads(value) if isinstance(value, str) else value
	except (TypeError, ValueError):
		frappe.throw(_("Invalid JSON in {0}.").format(source_name))
	if not isinstance(parsed, dict):
		frappe.throw(_("JSON in {0} must contain a document object.").format(source_name))
	return parsed


def _validate_source(source_doctype: str) -> None:
	meta = frappe.get_meta(source_doctype)
	columns = set(frappe.db.get_table_columns(source_doctype))
	for fieldname in ("remote_id", "json", "last_synced_on"):
		if not meta.has_field(fieldname):
			frappe.throw(_("{0} must have a {1} field.").format(source_doctype, fieldname))
		if fieldname not in columns:
			frappe.throw(
				_("{0} is missing the {1} database column. Run bench migrate.").format(
					source_doctype,
					fieldname,
				)
			)

	if not columns.intersection({"source_site", "site_url"}):
		frappe.throw(
			_("{0} must have a source_site or site_url column. Run bench migrate.").format(
				source_doctype
			)
		)


def _lock_key(configuration_name: str) -> str:
	return f"external_site_pipeline_lock:{configuration_name}"
