"""Resumable full load of every SAP mapping for every configuration.

A first load (or a reload after clearing a site) must fetch everything, not just what
changed since ``last_sync``. Big mappings are fetched in slices so one fetch never holds
a whole company in memory: date mappings by quarter, journal mappings by JdtNum range.

Progress is saved after each slice, so a run that stops can be started again and skips
what is done. A slice that fails is retried; a slice whose SAP data does not map (a
validation error that would fail the same way again) is recorded for review instead.
Stock is valued once per company at the end, not after every stock ledger sync.

Run: ``bench --site <site> execute emkan_insights.sap.full_load.run``
"""

from __future__ import annotations

import json
import os
import time
import traceback

import frappe
from frappe.utils import cint, now_datetime

from emkan_insights.sap.mapping_order import mapping_sort_key
from emkan_insights.sap.stock_ledger_backfill import windows
from emkan_insights.sap.locks import wait_for_mapping_lock
from emkan_insights.sap.tasks import _ensure_company_cost_centers, synchronize_sap_data

RETRIES = 3
JOURNAL_SLICE = 20000
# Mappings with up to this many SAP records are fetched in one piece.
SINGLE_FETCH_LIMIT = 5000
# Validation errors from SAP data fail the same way on every attempt.
NOT_RETRIED = ("SAP mapping errors in", "ValidationError")


def _state_path() -> str:
	return frappe.get_site_path("private", "sap_full_load.json")


def load_state() -> dict:
	try:
		with open(_state_path()) as handle:
			return json.load(handle)
	except (FileNotFoundError, ValueError):
		return {"done": {}, "failed": {}, "companies_valued": [], "started_at": str(now_datetime())}


def _save(state: dict) -> None:
	path = _state_path()
	with open(f"{path}.tmp", "w") as handle:
		json.dump(state, handle, indent=1, default=str)
	os.replace(f"{path}.tmp", path)


def reset() -> None:
	"""Forget progress so the next run loads everything again."""
	if os.path.exists(_state_path()):
		os.remove(_state_path())


def status() -> dict:
	state = load_state()
	return {
		"done": len(state["done"]),
		"failed": {key: value["error"][-300:] for key, value in state["failed"].items()},
		"companies_valued": state["companies_valued"],
		"current": state.get("current"),
	}


def run(configurations: list[str] | None = None, retry_failed: bool = True) -> dict:
	state = load_state()
	if retry_failed:
		state["failed"] = {}
	configurations = configurations or frappe.get_all(
		"External SAP Configuration", pluck="name", order_by="creation asc"
	)
	frappe.flags.skip_sap_stock_valuation = True
	_ensure_company_cost_centers()
	frappe.db.commit()
	try:
		for configuration in configurations:
			for row in _mapping_rows(configuration):
				pieces = _slices(row, configuration)
				for piece in pieces:
					_run_slice(state, configuration, row, piece)
				if all(_slice_key(configuration, row, piece) in state["done"] for piece in pieces):
					_mark_fetched(row.name, state)
			company = frappe.db.get_value("External SAP Configuration", configuration, "company")
			if company not in state["companies_valued"]:
				_value_stock(state, company)
	finally:
		frappe.flags.skip_sap_stock_valuation = False
		state["current"] = None
		_save(state)
	return status()


def _mapping_rows(configuration: str) -> list:
	enabled = {
		row.name for row in frappe.get_all(
			"SAP Doctype Mapping", filters={"enabled": 1}, fields=["name", "fetch_only"]
		) if not cint(row.fetch_only)
	}
	rows = frappe.get_all(
		"External Site Configuration CT",
		filters={"parent": configuration, "parenttype": "External SAP Configuration", "parentfield": "mappings"},
		fields=["name", "sap_mapping"], order_by="idx asc", limit_page_length=0,
	)
	rows = [row for row in rows if row.sap_mapping in enabled]
	ordered = sorted(enumerate(rows), key=lambda pair: mapping_sort_key(pair[1].sap_mapping, pair[0]))
	return [row for _, row in ordered]


def _slices(row, configuration: str) -> list[dict]:
	mapping = frappe.get_cached_doc("SAP Doctype Mapping", row.sap_mapping)
	if cint(mapping.full_snapshot_sync):
		return [{}]
	if getattr(mapping, "cursor_field", None):
		# SAP's $count is unreliable for journals, so the highest JdtNum sizes the slices.
		highest = _highest_cursor(mapping, configuration)
		return [
			{"cursor_range": (start, start + JOURNAL_SLICE)}
			for start in range(0, highest + 1, JOURNAL_SLICE)
		] or [{}]
	count = _record_count(mapping, configuration)
	if mapping.creation_date_filter_field or mapping.date_filter_field:
		if count is not None and count <= SINGLE_FETCH_LIMIT:
			return [{"from_date": "2000-01-01", "to_date": "2099-12-31"}]
		return [{"from_date": start, "to_date": end} for start, end in windows()]
	return [{}]


def _record_count(mapping, configuration: str) -> int | None:
	from emkan_insights.sap.services.client import SAPB1Client

	client = SAPB1Client.from_configuration(configuration)
	client._ensure_session()
	params = {"$filter": mapping.sap_filter} if mapping.sap_filter else None
	response = client.session.get(
		client._url(f"{mapping.sap_doctype}/$count"), params=params, timeout=client.read_timeout
	)
	if not response.ok:
		return None
	try:
		return int(response.text.strip().lstrip("\ufeff"))
	except ValueError:
		return None


def _highest_cursor(mapping, configuration: str) -> int:
	from emkan_insights.sap.services.client import SAPB1Client

	client = SAPB1Client.from_configuration(configuration)
	params = {"$select": mapping.cursor_field, "$orderby": f"{mapping.cursor_field} desc", "$top": 1}
	if mapping.sap_filter:
		params["$filter"] = mapping.sap_filter
	rows = client.get(mapping.sap_doctype, params=params).get("value") or []
	return cint(rows[0].get(mapping.cursor_field)) if rows else 0


def _slice_key(configuration: str, row, piece: dict) -> str:
	return f"{configuration}|{row.sap_mapping}|{json.dumps(piece, sort_keys=True)}"


def _mark_fetched(row_name: str, state: dict) -> None:
	"""Move ``last_sync`` up to the load's start once every slice of a mapping is in.

	Sliced fetches do not advance ``last_sync``, and a mapping left without one is fetched
	whole by the next incremental sync, which runs out of memory on large companies.
	"""
	started_at = state.get("started_at")
	if not started_at:
		return
	frappe.db.sql(
		"""update `tabExternal Site Configuration CT` set last_sync = %s
		where name = %s and (last_sync is null or last_sync < %s)""",
		(started_at, row_name, started_at),
	)
	frappe.db.commit()


def _run_slice(state: dict, configuration: str, row, piece: dict) -> None:
	key = _slice_key(configuration, row, piece)
	if key in state["done"]:
		return
	state["current"] = key
	_save(state)
	error = None
	for attempt in range(1, RETRIES + 1):
		started = time.monotonic()
		try:
			# Wait for a run that holds the mapping (the daily pipeline, a manual sync) instead
			# of taking its lock: two jobs on one mapping write the same rows.
			wait_for_mapping_lock(row.name)
			result = synchronize_sap_data(row.name, **piece)
			frappe.db.commit()
			if result.get("skipped"):
				raise RuntimeError(result.get("reason") or "Synchronization skipped.")
			sync = result.get("sync") or {}
			state["done"][key] = {
				"at": str(now_datetime()), "seconds": round(time.monotonic() - started),
				"fetched": len(result.get("success") or []), "failed": len(result.get("failed") or []),
				"inserted": sync.get("inserted"), "updated": sync.get("updated"),
			}
			state["failed"].pop(key, None)
			_save(state)
			print(f"done {key} {state['done'][key]}", flush=True)
			return
		except Exception:
			frappe.db.rollback()
			error = traceback.format_exc()
			print(f"attempt {attempt} failed {key}: {error.strip().splitlines()[-1][:300]}", flush=True)
			if any(marker in error.strip().splitlines()[-1] for marker in NOT_RETRIED):
				break
			time.sleep(30 * attempt)
	state["failed"][key] = {"at": str(now_datetime()), "error": error}
	_save(state)


def _value_stock(state: dict, company: str) -> None:
	from emkan_insights.sap.stock_valuation import value_company

	try:
		result = value_company(company)
		state["companies_valued"].append(company)
		print(f"valued {result}", flush=True)
	except Exception:
		frappe.db.rollback()
		state["failed"][f"stock valuation|{company}"] = {"at": str(now_datetime()), "error": traceback.format_exc()}
	_save(state)
