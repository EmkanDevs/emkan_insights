"""Give SAP stock ledger rows the time their document was entered in SAP.

The stock mappings took only the posting date, so every row sat at midnight. SAP keeps
the entry time on documents as ``DocTime`` (to the minute). Stock transfers, opening
balances and inventory postings have no time in the Service Layer and stay at midnight.

Rows already imported are updated from a light fetch of DocEntry and DocTime per SAP
entity, rather than refetching every document line.

Run: ``bench --site <site> execute emkan_insights.sap.stock_posting_time.backfill``
"""

from __future__ import annotations

from collections import defaultdict

import frappe

# Stock entities whose Service Layer object has no entry time.
UNTIMED_ENTITIES = ("StockTransfers", "InventoryOpeningBalances", "InventoryPostings")
COMMIT_EVERY = 2000


def timed_mappings() -> list:
	return frappe.get_all(
		"SAP Doctype Mapping",
		filters={"erp_doctype": "Stock Ledger Entry", "enabled": 1, "sap_doctype": ["not in", UNTIMED_ENTITIES]},
		fields=["name", "sap_doctype", "sap_id_prefix"],
	)


def set_mapping_rules() -> None:
	"""Map DocTime to posting_time on every stock ledger mapping whose SAP entity has it."""
	for mapping in timed_mappings():
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", mapping.name, "field_mapping") or "{}")
		if rules and rules.get("posting_time") != "DocTime":
			rules["posting_time"] = "DocTime"
			frappe.db.set_value(
				"SAP Doctype Mapping", mapping.name, "field_mapping", frappe.as_json(rules), update_modified=False
			)


def backfill(configurations: list[str] | None = None) -> dict:
	from emkan_insights.sap.services.client import SAPB1Client

	configurations = configurations or frappe.get_all("External SAP Configuration", pluck="name")
	mappings = timed_mappings()
	result = {}
	for configuration in configurations:
		company = frappe.db.get_value("External SAP Configuration", configuration, "company")
		abbr = frappe.get_cached_value("Company", company, "abbr")
		client = SAPB1Client.from_configuration(configuration)
		# Mappings on the same entity (sales invoice stock and payment rows) share one fetch.
		times_by_entity = {}
		for mapping in mappings:
			if mapping.sap_doctype not in times_by_entity:
				records = client.fetch_all(mapping.sap_doctype, params={"$select": "DocEntry,DocTime"})
				times_by_entity[mapping.sap_doctype] = {
					record["DocEntry"]: record["DocTime"] for record in records if record.get("DocTime")
				}
			updated = _update_rows(f"{abbr}-{mapping.sap_id_prefix}", times_by_entity[mapping.sap_doctype])
			result[f"{configuration}|{mapping.name}"] = updated
			print(configuration, mapping.name, updated, flush=True)
	return result


def _update_rows(name_prefix: str, times: dict) -> int:
	by_time = defaultdict(list)
	for doc_entry, time in times.items():
		by_time[time].append(doc_entry)
	updated = 0
	pending = 0
	for time, doc_entries in by_time.items():
		for doc_entry in doc_entries:
			# Row names are <abbr>-<prefix><DocEntry>:<line>, so a prefix match uses the primary key.
			frappe.db.sql(
				"""update `tabStock Ledger Entry`
				set posting_time = %s, posting_datetime = timestamp(posting_date, %s)
				where name like %s""",
				(time, time, f"{name_prefix}{doc_entry}:%"),
			)
			pending += 1
			if pending >= COMMIT_EVERY:
				frappe.db.commit()
				pending = 0
		updated += len(doc_entries)
	frappe.db.commit()
	return updated
