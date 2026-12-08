from __future__ import annotations

from typing import Any

import frappe
from frappe.utils import cint, getdate, now_datetime

from emkan_insights.sap.services.client import SAPB1Client
from emkan_insights.sap.services.fetch import fetch
from emkan_insights.sap.services.mapper import Mapper
from emkan_insights.sap.services.references import SAPReferenceResolver
from emkan_insights.sap.services.staging import StagingWriter
from emkan_insights.sap.services.transforms import clear_lookup_caches


STAGING_COMMIT_BATCH_SIZE = 500


def get_mapped_data(
	mapping_name: str,
	from_date: str | None = None,
	to_date: str | None = None,
	configuration_name: str | None = None,
	row_name: str | None = None,
	only_ids: list[int | str] | None = None,
	cursor_range: tuple[int, int] | None = None,
) -> dict[str, Any]:
	"""Fetch, map and stage SAP records.

	only_ids refetches just those SAP keys. It leaves last_sync and the fetch cursor
	alone, so it can repair rows that failed mapping without a snapshot refetch.
	cursor_range (after, up to) fetches one slice of a cursor mapping, such as journals
	by JdtNum, so a full load never holds a whole company's journals in memory.
	"""
	mapping_doc = frappe.get_doc("SAP Doctype Mapping", mapping_name)
	if not mapping_doc.enabled:
		return {"skipped": True, "reason": "Mapping disabled"}

	configuration = _get_configuration(mapping_name, configuration_name)
	row = _get_mapping_row(configuration.name, mapping_name, row_name)
	clear_lookup_caches()
	window_end = now_datetime()
	automatic_window = not from_date and not to_date and only_ids is None and cursor_range is None
	uses_cursor = (
		bool(getattr(mapping_doc, "cursor_field", None)) and not mapping_doc.full_snapshot_sync
		and only_ids is None
	)
	cursor_after = None
	# Staged rows that failed mapping are fetched again by key with the normal window.
	repair_keys = (
		_repair_keys(mapping_doc, configuration.name)
		if automatic_window and not mapping_doc.full_snapshot_sync else []
	)
	if uses_cursor:
		# An explicit date window is a request for a full refresh, so it skips the cursor.
		cursor_after = (
			_staged_cursor(mapping_doc, configuration.name, pull_back=repair_keys is None)
			if automatic_window else None
		)
		if cursor_range is not None:
			cursor_after = int(cursor_range[0])
	elif automatic_window and repair_keys is None:
		# Failed rows that cannot be fetched by key: fetch the whole history again.
		from_date, to_date = "2000-01-01", getdate(window_end).isoformat()
	elif automatic_window and row and row.last_sync and not mapping_doc.full_snapshot_sync:
		from_date = getdate(row.last_sync).isoformat()
		to_date = getdate(window_end).isoformat()
	if only_ids is None:
		_mark_started(row, window_end)
	client = SAPB1Client.from_configuration(configuration.name)
	if uses_cursor and automatic_window and repair_keys is not None and mapping_doc.sap_doctype in RECHECK_FILTERS:
		# A cursor fetch sees only new documents; these change later only by cancellation.
		repair_keys = sorted(set(repair_keys) | set(_recheck_keys(client, mapping_doc)))
	if only_ids is not None:
		records = fetch(client, mapping_doc, only_ids=only_ids)
	elif uses_cursor:
		records = fetch(
			client, mapping_doc, from_date, to_date, cursor_after=cursor_after,
			cursor_before=int(cursor_range[1]) if cursor_range is not None else None,
		)
	else:
		records = fetch(client, mapping_doc, from_date, to_date)
	if repair_keys:
		records = _with_repaired(records, fetch(client, mapping_doc, only_ids=repair_keys), mapping_doc)
	if mapping_doc.name == "SAP Payment Journal Party Detail":
		covered = []
		records = _lines_on_ledger_accounts(records, configuration.company, configuration.name, covered)
		_remove_covered_journal_rows(mapping_doc, configuration, covered)
	account_parents = (
		{str(record["Code"]): record.get("FatherAccountKey") for record in records if record.get("Code")}
		if mapping_doc.name == "SAP Account" else {}
	)
	account_names = (
		{str(record["Code"]): record.get("Name") for record in records if record.get("Code")}
		if mapping_doc.name == "SAP Account" else {}
	)
	account_party_types = _account_party_types(client) if mapping_doc.name == "SAP Account" else {}
	account_category_sources = _account_category_sources(client) if mapping_doc.name == "SAP Account" else {}
	account_categories = (
		{str(record["Code"]): record.get("Category") for record in records if record.get("Code")}
		if mapping_doc.name == "SAP Account" else {}
	)
	account_children = {}
	for code, parent in account_parents.items():
		if parent:
			account_children.setdefault(str(parent), []).append(code)
	mapper = None if getattr(mapping_doc, "raw_payload", False) else Mapper(
		mapping_doc,
		context={
			"company": configuration.company,
			"configuration_name": configuration.name,
			"company_abbr": frappe.get_cached_value("Company", configuration.company, "abbr"),
			"prefixed_doctypes": frozenset(frappe.get_all(
				"External Site Configuration CT",
				filters={"parent": configuration.name, "abbr_required": 1},
				pluck="ref_doctype",
			)),
			"currency": frappe.db.get_value("Company", configuration.company, "default_currency"),
			"sap_references": SAPReferenceResolver(client),
			"account_parents": account_parents,
			"account_names": account_names,
			"account_party_types": account_party_types,
			"account_category_sources": account_category_sources,
			"account_categories": account_categories,
			"account_children": account_children,
		},
	)
	_prime_references(mapping_doc, mapper, records)
	writer = StagingWriter(
		mapping_doc.external_doctype,
		configuration.name,
	)
	result = {"success": [], "created": [], "updated": [], "unchanged": [], "failed": []}

	for index, sap_record in enumerate(records):
		if index % STAGING_COMMIT_BATCH_SIZE == 0:
			writer.prefetch(_batch_sap_ids(
				mapping_doc, records[index:index + STAGING_COMMIT_BATCH_SIZE]
			))
		_process_record(mapping_doc, mapper, writer, sap_record, index, result)
		if (index + 1) % STAGING_COMMIT_BATCH_SIZE == 0:
			writer.flush()
			frappe.db.commit()
	writer.flush()

	if only_ids is None:
		_mark_completed(row, window_end, result, automatic_window)
	return result


def _lines_on_ledger_accounts(
	records: list[dict], company: str, configuration: str | None = None, covered: list | None = None,
) -> list[dict]:
	from emkan_insights.sap.review_mappings import JOURNAL_PARTY_TYPES, JOURNAL_PAYMENT_TYPES

	"""Keep journal lines posted to accounts ERPNext types Payable or Receivable.

	SAP puts the partner on any control account, but ERPNext only keeps a party, and so a
	Payment Ledger Entry, for these two account types (the GL Entry mapping does the same).
	Lines a document mapping already puts in the ledger are left out.
	"""
	codes = set(frappe.get_all(
		"Account",
		filters={"company": company, "account_type": ["in", ["Payable", "Receivable"]], "account_number": ["is", "set"]},
		pluck="account_number", limit_page_length=0,
	))
	records = [record for record in records if str(record.get("AccountCode")) in codes]
	payment_ids = {
		f"{JOURNAL_PAYMENT_TYPES[record['__parent_OriginalJournal']]}{record.get('__parent_Original')}"
		for record in records if record.get("__parent_OriginalJournal") in JOURNAL_PAYMENT_TYPES
	}
	staged = set(frappe.get_all(
		"External Payment Ledger Entry",
		filters={"external_sap_configuration": configuration, "remote_id": ["in", list(payment_ids)]},
		pluck="remote_id", limit_page_length=0,
	)) if payment_ids and configuration else set()
	kept = []
	for record in records:
		journal_type = record.get("__parent_OriginalJournal")
		if journal_type in JOURNAL_PAYMENT_TYPES:
			payment_id = f"{JOURNAL_PAYMENT_TYPES[journal_type]}{record.get('__parent_Original')}"
			if payment_id in staged:
				if covered is not None:
					covered.append(record)
				continue
		elif journal_type is not None and journal_type not in JOURNAL_PARTY_TYPES:
			continue
		kept.append(record)
	return kept


def _remove_covered_journal_rows(mapping_doc, configuration, records: list[dict]) -> None:
	"""Delete journal party rows staged before the payment behind them was staged.

	A receipt or vendor payment journal line is kept only while its payment is not staged.
	Once the payment arrives the line is dropped, but a row staged earlier would stay: it
	can carry a mapping error that blocks the whole mapping, or put the payment in the
	ledger twice.
	"""
	if not records:
		return
	remote_ids = [
		f"{mapping_doc.sap_id_prefix or ''}{_sap_record_id(record, mapping_doc.sap_id_field)}"
		for record in records
	]
	stale = frappe.get_all(
		mapping_doc.external_doctype,
		filters={"external_sap_configuration": configuration.name, "remote_id": ["in", remote_ids]},
		pluck="remote_id", limit_page_length=0,
	)
	if not stale:
		return
	abbr = frappe.get_cached_value("Company", configuration.company, "abbr")
	frappe.db.delete(
		mapping_doc.external_doctype,
		{"external_sap_configuration": configuration.name, "remote_id": ["in", stale]},
	)
	frappe.db.delete(
		"Payment Ledger Entry",
		{"company": configuration.company, "name": ["in", [*stale, *(f"{abbr}-{remote_id}" for remote_id in stale)]]},
	)


# SAP objects fetched by cursor whose only later change is a cancellation. SAP gives
# payments no update date and never deletes them, so each fetch also refetches the
# cancelled ones (a few hundred at most) instead of every payment.
RECHECK_FILTERS = {
	"IncomingPayments": "Cancelled eq 'tYES'",
	"VendorPayments": "Cancelled eq 'tYES'",
}


def _recheck_keys(client: SAPB1Client, mapping_doc) -> list[int]:
	field = mapping_doc.sap_id_field.split("+")[0].strip().removeprefix("__parent_")
	conditions = [f"({mapping_doc.sap_filter.strip()})"] if mapping_doc.sap_filter else []
	conditions.append(f"({RECHECK_FILTERS[mapping_doc.sap_doctype]})")
	records = client.fetch_all(
		mapping_doc.sap_doctype, params={"$select": field, "$filter": " and ".join(conditions)},
	)
	return sorted({int(record[field]) for record in records if str(record.get(field, "")).isdigit()})


# More failed keys than this are cheaper to fetch with the normal window again.
MAX_REPAIR_KEYS = 5000


def _repair_keys(mapping_doc, configuration_name: str) -> list[int] | None:
	"""SAP keys of this mapping's staged rows that failed mapping.

	[] when there are none. None when they cannot be fetched by key (a key is not numeric,
	or there are more than MAX_REPAIR_KEYS); the caller then widens the fetch instead.
	"""
	if not frappe.db.table_exists(mapping_doc.external_doctype):
		return []
	prefix = getattr(mapping_doc, "sap_id_prefix", None) or ""
	conditions = ["external_sap_configuration = %(config)s", "`json` LIKE %(errors)s"]
	values = {"config": configuration_name, "errors": "%_sap_mapping_errors%", "skip": len(prefix) + 1}
	if prefix:
		conditions.append("remote_id LIKE %(like)s")
		values["like"] = _like_prefix(prefix)
	# Rows of other mappings in the same staging table whose prefix extends this one.
	for index, other in enumerate(_sibling_prefixes(mapping_doc)):
		conditions.append(f"remote_id NOT LIKE %(sibling{index})s")
		values[f"sibling{index}"] = _like_prefix(other)
	keys = frappe.db.sql(
		f"SELECT DISTINCT SUBSTRING_INDEX(SUBSTRING(remote_id, %(skip)s), ':', 1) "
		f"FROM `tab{mapping_doc.external_doctype}` WHERE {' AND '.join(conditions)}",
		values,
	)
	keys = [str(key) for (key,) in keys]
	if len(keys) > MAX_REPAIR_KEYS or not all(key.isdigit() for key in keys):
		return None
	return sorted(int(key) for key in keys)


def _like_prefix(prefix: str) -> str:
	return prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _sibling_prefixes(mapping_doc) -> list[str]:
	prefix = getattr(mapping_doc, "sap_id_prefix", None) or ""
	others = frappe.get_all(
		"SAP Doctype Mapping",
		filters={"external_doctype": mapping_doc.external_doctype, "name": ["!=", mapping_doc.name]},
		pluck="sap_id_prefix",
	)
	return sorted({other for other in others if other and other != prefix and other.startswith(prefix)})


def _with_repaired(records: list[dict], repaired: list[dict], mapping_doc) -> list[dict]:
	"""records plus the refetched failed records that the window did not already return."""
	field = mapping_doc.sap_id_field.split("+")[0].strip().removeprefix("__parent_")

	def key(record):
		value = record.get(field)
		return record.get(f"__parent_{field}") if value is None else value

	seen = {key(record) for record in records}
	return records + [record for record in repaired if key(record) not in seen]


def _staged_cursor(mapping_doc, configuration_name: str, pull_back: bool = True) -> int | None:
	"""Key to fetch after: highest staged numeric key minus the overlap.

	With pull_back, staged rows that failed mapping pull the cursor back to the oldest
	failed key, so they are fetched again until they map. Without it they are refetched by
	key (see _repair_keys). Returns None when nothing is staged yet.
	"""
	if not frappe.db.table_exists(mapping_doc.external_doctype):
		return None
	prefix = getattr(mapping_doc, "sap_id_prefix", None) or ""
	key = "CAST(SUBSTRING_INDEX(SUBSTRING(remote_id, %(skip)s), ':', 1) AS UNSIGNED)"
	where = (
		"external_sap_configuration = %(config)s AND remote_id LIKE %(like)s "
		"AND SUBSTRING_INDEX(SUBSTRING(remote_id, %(skip)s), ':', 1) REGEXP '^[0-9]+$'"
	)
	values = {
		"config": configuration_name, "skip": len(prefix) + 1,
		"like": prefix.replace("%", "\\%").replace("_", "\\_") + "%", "errors": "%_sap_mapping_errors%",
	}
	table = f"`tab{mapping_doc.external_doctype}`"
	highest = frappe.db.sql(f"SELECT MAX({key}) FROM {table} WHERE {where}", values)[0][0]
	if highest is None:
		return None
	if not pull_back:
		return max(int(highest) - cint(getattr(mapping_doc, "cursor_overlap", 0)), 0)
	oldest_failed = frappe.db.sql(
		f"SELECT MIN({key}) FROM {table} WHERE {where} AND `json` LIKE %(errors)s", values
	)[0][0]
	cursor = int(highest) - cint(getattr(mapping_doc, "cursor_overlap", 0))
	if oldest_failed is not None:
		cursor = min(cursor, int(oldest_failed) - 1)
	return max(cursor, 0)


def _prime_references(mapping_doc, mapper, records: list[dict]) -> None:
	resolver = mapper.context.get("sap_references") if mapper is not None and hasattr(mapper, "context") else None
	if resolver is None:
		return
	if mapping_doc.name == "SAP Purchase Order":
		resolver.prime_purchase_order_sources(records)
	elif mapping_doc.name == "SAP Purchase Invoice":
		resolver.prime_purchase_invoice_receipts(records)
	base_types = PRIMED_BASE_TYPES.get(mapping_doc.name)
	if base_types:
		resolver.prime_base_documents(records, base_types, PRIMED_LINES.get(mapping_doc.name, "DocumentLines"))


# SAP BaseTypes whose documents each mapping reads to link its lines (see document_links).
PRIMED_BASE_TYPES = {
	"SAP Purchase Order": {540000006},
	"SAP Purchase Receipt": {22},
	"SAP Purchase Invoice": {20, 22},
	"SAP Purchase Down Payment": {22},
	"SAP Sales Order": {23},
	"SAP Delivery Note": {17},
	"SAP Sales Invoice": {15, 17},
	"SAP Stock Entry Transfer": {1250000001},
}
PRIMED_LINES = {"SAP Stock Entry Transfer": "StockTransferLines"}


def _batch_sap_ids(mapping_doc, records: list[dict]) -> list[str]:
	prefix = getattr(mapping_doc, "sap_id_prefix", "") or ""
	ids = (_sap_record_id(record, mapping_doc.sap_id_field) for record in records)
	return [f"{prefix}{raw_id}" for raw_id in ids if raw_id not in (None, "")]


def _account_category_sources(client: SAPB1Client) -> dict[str, str]:
	return {
		str(row["CategoryCode"]): row.get("CategorySource")
		for row in client.fetch_all("AccountCategory", {"$select": "CategoryCode,CategorySource"})
	}


def _account_party_types(client: SAPB1Client) -> dict[str, str]:
	types = {}
	for partner in client.fetch_all("BusinessPartners", {
		"$select": "CardType,DebitorAccount",
	}):
		account = partner.get("DebitorAccount")
		account_type = {"cCustomer": "Receivable", "cSupplier": "Payable"}.get(partner.get("CardType"))
		if not account or not account_type:
			continue
		if account in types and types[account] != account_type:
			raise frappe.ValidationError(
				f"SAP account {account} is used by both customers and suppliers."
			)
		types[account] = account_type
	return types


def _get_mapping_row(configuration_name: str, mapping_name: str, row_name: str | None):
	filters = {
		"parent": configuration_name,
		"parenttype": "External SAP Configuration",
		"parentfield": "mappings",
		"sap_mapping": mapping_name,
	}
	if row_name:
		filters["name"] = row_name
	row = frappe.db.get_value(
		"External Site Configuration CT",
		filters,
		["name", "last_sync"],
		as_dict=True,
	)
	if row_name and not row:
		raise frappe.ValidationError("The SAP mapping row does not belong to this configuration.")
	return row


def _mark_started(row, window_end) -> None:
	if not row:
		return
	frappe.db.set_value(
		"External Site Configuration CT",
		row.name,
		{"fetch_started_at": window_end, "fetch_completed_at": None},
		update_modified=False,
	)
	frappe.db.commit()


def _mark_completed(row, window_end, result: dict[str, Any], automatic_window: bool) -> None:
	if not row:
		return
	values = {"fetch_completed_at": now_datetime()}
	if automatic_window and not result["failed"]:
		values["last_sync"] = window_end
	frappe.db.set_value(
		"External Site Configuration CT",
		row.name,
		values,
		update_modified=False,
	)
	result["last_sync"] = values.get("last_sync")


def _get_configuration(mapping_name: str, configuration_name: str | None):
	if configuration_name:
		return frappe.get_doc("External SAP Configuration", configuration_name)

	configuration_name = frappe.db.get_value(
		"External Site Configuration CT",
		{
			"sap_mapping": mapping_name,
			"parenttype": "External SAP Configuration",
			"parentfield": "mappings",
		},
		"parent",
	)
	if not configuration_name:
		raise frappe.ValidationError(f"No External SAP Configuration contains mapping '{mapping_name}'.")
	return frappe.get_doc("External SAP Configuration", configuration_name)


def _process_record(
	mapping_doc,
	mapper: Mapper | None,
	writer: StagingWriter,
	sap_record: dict,
	index: int,
	result: dict,
) -> None:
	raw_id = _sap_record_id(sap_record, mapping_doc.sap_id_field)
	if raw_id in (None, ""):
		raise frappe.ValidationError(
			f"SAP record #{index + 1} for {mapping_doc.name} has no {mapping_doc.sap_id_field}."
		)
	sap_id = f"{getattr(mapping_doc, 'sap_id_prefix', '') or ''}{raw_id}"

	savepoint = f"sap_sync_{index}"
	frappe.db.savepoint(savepoint)
	try:
		if getattr(mapping_doc, "raw_payload", False):
			payload = {
				"sap_mapping": mapping_doc.name,
				"source_endpoint": mapping_doc.sap_doctype,
				"record": sap_record,
			}
		else:
			payload = mapper.map(sap_record)
		action, _staging_name = writer.upsert(sap_id, payload)
		result["success"].append(sap_id)
		result[action].append(sap_id)
	except Exception as exc:
		frappe.db.rollback(save_point=savepoint)
		result["failed"].append(sap_id)
		frappe.log_error(
			title=f"SAP Fetch Record Failed: {mapping_doc.name} #{sap_id}"[:140],
			message=f"{exc}\n\n{frappe.get_traceback(with_context=False)}",
			defer_insert=True,
		)
		raise


def _sap_record_id(record: dict, id_field: str) -> str | None:
	parts = [record.get(field.strip()) for field in id_field.split("+")]
	if any(part in (None, "") for part in parts):
		return None
	return ":".join(str(part) for part in parts)
