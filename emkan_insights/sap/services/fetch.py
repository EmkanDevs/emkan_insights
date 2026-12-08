from __future__ import annotations

import re
from datetime import timedelta

import frappe
from frappe.utils import cint, flt, getdate

from emkan_insights.sap.services.client import SAPB1Client


def fetch(
	client: SAPB1Client,
	mapping_doc,
	from_date: str | None = None,
	to_date: str | None = None,
	cursor_after: int | None = None,
	only_ids: list[int | str] | None = None,
	cursor_before: int | None = None,
) -> list[dict]:
	if only_ids is not None:
		return _finish(_fetch_ids(client, mapping_doc, only_ids), mapping_doc)
	params = _query_params(mapping_doc, from_date, to_date, cursor_after, cursor_before)
	limit = cint(getattr(mapping_doc, "fetch_limit", 0))
	if limit:
		params = {**(params or {}), "$top": str(limit)}
		records = client.fetch_all(mapping_doc.sap_doctype, params=params, max_records=limit)
	elif (workers := cint(getattr(mapping_doc, "fetch_workers", 0))) > 1 and (
		order_by := _page_order_field(mapping_doc)
	):
		records = client.fetch_all(
			mapping_doc.sap_doctype, params=params, workers=workers, order_by=order_by,
		)
	else:
		records = client.fetch_all(mapping_doc.sap_doctype, params=params)
	return _finish(records, mapping_doc)


ID_FETCH_CHUNK = 100


def _page_order_field(mapping_doc) -> str | None:
	"""Top-level SAP field that orders the pages of a parallel fetch, or None to fetch sequentially.

	The ID field's first part is that key, except that a nested row's own ID
	(for example a contact's InternalCode) is not a field of the parent record.
	"""
	field = mapping_doc.sap_id_field.split("+")[0].strip().removeprefix("__parent_")
	if mapping_doc.source_array_field and "+" not in mapping_doc.sap_id_field:
		return None
	return field


def _fetch_ids(client: SAPB1Client, mapping_doc, ids: list[int | str]) -> list[dict]:
	"""Fetch only the SAP records whose numeric key is in ids, a chunk per request.

	This repairs staged rows that failed mapping without a full snapshot or cursor refetch.
	The key is the first part of the mapping's ID field, so line-level mappings
	(for example journal lines or payment allocations) refetch the whole parent document.
	"""
	field = mapping_doc.sap_id_field.split("+")[0].strip().removeprefix("__parent_")
	if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field):
		raise frappe.ValidationError(f"Invalid SAP ID field '{field}'.")
	unique = sorted({int(value) for value in ids})
	base = f"({mapping_doc.sap_filter.strip()}) and " if mapping_doc.sap_filter else ""
	select = _select_fields(mapping_doc)
	records: list[dict] = []
	for chunk in _id_chunks(unique, field, base):
		params = {"$filter": base + "(" + " or ".join(f"{field} eq {value}" for value in chunk) + ")"}
		if select:
			params["$select"] = select
		records.extend(client.fetch_all(mapping_doc.sap_doctype, params=params))
	return records



# SAP Service Layer refuses a query string over 2048 characters (error 207). The filter is
# URL-encoded (a space becomes "+", parentheses three characters), so the raw filter is
# kept well under it, leaving room for $select and paging parameters.
ID_FILTER_MAX_LENGTH = 1400


def _id_chunks(ids: list[int], field: str, base: str) -> list[list[int]]:
	"""Split ids into chunks of at most ID_FETCH_CHUNK whose filter fits SAP's limit."""
	chunks: list[list[int]] = []
	chunk: list[int] = []
	length = len(base) + 2
	for value in ids:
		term = len(f"{field} eq {value} or ")
		if chunk and (len(chunk) >= ID_FETCH_CHUNK or length + term > ID_FILTER_MAX_LENGTH):
			chunks.append(chunk)
			chunk, length = [], len(base) + 2
		chunk.append(value)
		length += term
	if chunk:
		chunks.append(chunk)
	return chunks

# Invoice and credit note lines move stock only when they are not copied from the
# document that already moved it (Goods Receipt PO 20, Delivery 15, Return 16,
# Goods Return 21) or from a down payment (A/R 203, A/P 204), which never holds stock.
# Service documents, lines without a warehouse and lines SAP posts without inventory
# movement never move stock.
STOCK_DOCUMENT_LINE_SKIP_BASE_TYPES = {
	"SAP Stock Purchase Invoice Detail": {20, 204},
	"SAP Stock Sales Invoice Detail": {15, 203},
	"SAP Stock Sales Credit Note Detail": {16, 203},
	"SAP Stock Purchase Credit Note Detail": {21, 204},
	"SAP Stock Purchase Return Detail": set(),
}


def _moves_stock(row: dict, skip_base_types: set[int]) -> bool:
	return (
		row.get("__parent_DocType", "dDocument_Items") == "dDocument_Items"
		and bool(row.get("WarehouseCode"))
		and row.get("WithoutInventoryMovement") != "tYES"
		and row.get("BaseType") not in skip_base_types
	)


def _finish(records: list[dict], mapping_doc) -> list[dict]:
	records = _with_cheque_totals(records)
	flattened = _flatten_records(
		records, mapping_doc.source_array_field,
		include_parent="+" in mapping_doc.sap_id_field,
	)
	if mapping_doc.name == "SAP GL Journal Detail":
		return [row for row in flattened if flt(row.get("Debit")) or flt(row.get("Credit"))]
	if (skip := STOCK_DOCUMENT_LINE_SKIP_BASE_TYPES.get(mapping_doc.name)) is not None:
		return [row for row in flattened if _moves_stock(row, skip)]
	if mapping_doc.name == "SAP Payment Journal Party Detail":
		# Only lines posted to a customer or supplier: their ShortName is the partner, not the account.
		return [
			row for row in flattened
			if (flt(row.get("Debit")) or flt(row.get("Credit")))
			and row.get("ShortName") and row.get("ShortName") != row.get("AccountCode")
		]
	return flattened


def _with_cheque_totals(records: list[dict]) -> list[dict]:
	"""SAP payments made by cheque carry the money in PaymentChecks, not in a header sum."""
	for record in records:
		checks = record.get("PaymentChecks")
		if not checks or not isinstance(checks, list) or record.get("CheckSum"):
			continue
		same_currency = [
			line for line in checks
			if isinstance(line, dict) and line.get("Currency") == record.get("DocCurrency")
		]
		if len(same_currency) != len(checks):
			continue
		record["CheckSum"] = sum(flt(line.get("CheckSum")) for line in checks)
		accounts = {line.get("CheckAccount") for line in checks}
		if len(accounts) == 1 and None not in accounts and "" not in accounts:
			record["CheckAccount"] = accounts.pop()
	return records


def _query_params(
	mapping_doc, from_date: str | None, to_date: str | None, cursor_after: int | None = None,
	cursor_before: int | None = None,
) -> dict[str, str] | None:
	filters = []
	if mapping_doc.sap_filter:
		filters.append(f"({mapping_doc.sap_filter.strip()})")

	date_params = None
	cursor_field = getattr(mapping_doc, "cursor_field", None)
	if cursor_field and not getattr(mapping_doc, "full_snapshot_sync", False):
		if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", cursor_field):
			raise frappe.ValidationError(f"Invalid SAP cursor field '{cursor_field}'.")
		# Without a cursor (first run, or a forced refresh) every record is fetched.
		if cursor_after is not None:
			filters.append(f"({cursor_field} gt {int(cursor_after)})")
		if cursor_before is not None:
			filters.append(f"({cursor_field} le {int(cursor_before)})")
	elif not getattr(mapping_doc, "full_snapshot_sync", False):
		creation_field = getattr(mapping_doc, "creation_date_filter_field", None)
		update_field = mapping_doc.date_filter_field
		if not (creation_field or update_field):
			raise frappe.ValidationError(
				"Incremental sync requires a SAP creation or update date field."
			)
		date_params = _date_filter(
			creation_field,
			update_field,
			from_date,
			to_date,
		)
	if date_params:
		filters.append(f"({date_params['$filter']})")

	params = {"$filter": " and ".join(filters)} if filters else {}
	if cursor_field and not getattr(mapping_doc, "full_snapshot_sync", False):
		# The cursor moves to the highest key seen; pages (and a $top limit) must come in
		# key order or a batch can skip lower keys it never fetched.
		params["$orderby"] = cursor_field
	if select := _select_fields(mapping_doc):
		params["$select"] = select
	return params or None


def _select_fields(mapping_doc) -> str | None:
	raw = getattr(mapping_doc, "sap_select_fields", None)
	fields = [field.strip() for field in (raw or "").replace("\n", ",").split(",") if field.strip()]
	if not fields:
		return None
	for field in fields:
		if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", field):
			raise frappe.ValidationError(f"Invalid SAP select field '{field}'.")
	return ",".join(dict.fromkeys(fields))


def _flatten_records(
	records: list[dict], source_array_field: str | None, include_parent: bool = False
) -> list[dict]:
	if not source_array_field:
		return records

	flattened = []
	for record in records:
		rows = record.get(source_array_field) or []
		if not isinstance(rows, list):
			raise frappe.ValidationError(f"SAP field '{source_array_field}' must contain an array.")
		parent_fields = {key: value for key, value in record.items() if key != source_array_field}
		parent_context = {f"__parent_{key}": value for key, value in record.items()}
		for index, row in enumerate(rows):
			if not isinstance(row, dict):
				raise frappe.ValidationError(f"SAP field '{source_array_field}' must contain JSON objects.")
			flattened.append(
				{
					**parent_context,
					**parent_fields,
					**row,
					"__line_index": index,
				} if include_parent else row
			)
	return flattened


def _date_filter(
	creation_field: str | None,
	update_field: str | None,
	from_date: str | None,
	to_date: str | None,
) -> dict[str, str] | None:
	fields = list(dict.fromkeys(field for field in (creation_field, update_field) if field))
	if not fields:
		return None
	if not from_date and not to_date:
		return None
	if not from_date or not to_date:
		raise frappe.ValidationError("From Date and To Date are required for this mapping.")

	start = getdate(from_date)
	end = getdate(to_date)
	if start > end:
		raise frappe.ValidationError("From Date cannot be after To Date.")
	next_day = end + timedelta(days=1)

	conditions = [
		f"({field} ge '{start.isoformat()}' and {field} lt '{next_day.isoformat()}')"
		for field in fields
	]
	return {"$filter": conditions[0][1:-1] if len(conditions) == 1 else " or ".join(conditions)}
