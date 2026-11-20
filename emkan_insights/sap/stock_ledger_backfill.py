"""Resumable background backfill of SAP stock ledger rows.

The stock ledger mappings were capped at 20 documents, so most Stock Entries and
Purchase Receipts had no Stock Ledger Entry. This job fetches every enabled
Stock Ledger Entry mapping for every SAP configuration in date windows, so one
fetch never holds a whole company in memory.

Progress is kept in Redis, so a job that dies resumes where it stopped. The
scheduler calls ``ensure_running`` every 10 minutes: when work is left and the
runner has stopped beating, it clears the dead runner's mapping locks and queues
a new job.
"""

from __future__ import annotations

import time
import traceback
from datetime import date, timedelta

import frappe
from frappe.utils import now_datetime

from emkan_insights.sap.tasks import _mapping_lock_key, synchronize_sap_data

JOB_TIMEOUT = 24 * 60 * 60
HEARTBEAT_STALE_SECONDS = 10 * 60
MAX_ATTEMPTS = 3
START_YEAR = 2023
END_DATE = date(2026, 12, 31)
# Configurations whose SAP login cannot be used on this site.
SKIP_CONFIGURATIONS: set[str] = set()


def _key(name: str) -> str:
	return f"stock_ledger_backfill:{frappe.local.site}:{name}"


def windows() -> list[tuple[str, str]]:
	result = []
	for year in range(START_YEAR, END_DATE.year + 1):
		for quarter in range(4):
			start = date(year, quarter * 3 + 1, 1)
			end = (date(year + (quarter == 3), (quarter * 3 + 4 - 1) % 12 + 1, 1)) - timedelta(days=1)
			result.append((start.isoformat(), min(end, END_DATE).isoformat()))
	# Earlier-than-start documents, if any.
	return [("2000-01-01", f"{START_YEAR - 1}-12-31"), *result]


def _rows() -> list[dict]:
	return frappe.db.sql(
		"""select c.name, c.parent, c.sap_mapping
		from `tabExternal Site Configuration CT` c
		join `tabSAP Doctype Mapping` m on m.name = c.sap_mapping
		where c.parentfield = 'mappings' and c.parenttype = 'External SAP Configuration'
			and m.erp_doctype = 'Stock Ledger Entry' and m.enabled = 1
		order by c.parent, c.idx""",
		as_dict=True,
	)


def _tasks() -> list[tuple[str, str, str, str, str]]:
	return [
		(row.name, row.parent, row.sap_mapping, start, end)
		for row in _rows() if row.parent not in SKIP_CONFIGURATIONS
		for start, end in windows()
	]


def _hash(name: str) -> dict[str, int]:
	raw = frappe.cache().hgetall(_key(name)) or {}
	return {(k.decode() if isinstance(k, bytes) else k): v for k, v in raw.items()}


def status() -> dict:
	cache = frappe.cache()
	done = _hash("done")
	attempts = _hash("attempts")
	tasks = _tasks()
	ids = [f"{t[0]}|{t[3]}|{t[4]}" for t in tasks]
	gave_up = [i for i in ids if i not in done and int(attempts.get(i) or 0) >= MAX_ATTEMPTS]
	return {
		"total": len(ids),
		"done": sum(1 for i in ids if i in done),
		"gave_up": gave_up,
		"remaining": sum(1 for i in ids if i not in done and i not in gave_up),
		"heartbeat": cache.get_value(_key("heartbeat")),
	}


def _beat() -> None:
	frappe.cache().set_value(_key("heartbeat"), time.time())


def _heartbeat_stale() -> bool:
	beat = frappe.cache().get_value(_key("heartbeat"))
	return not beat or time.time() - float(beat) > HEARTBEAT_STALE_SECONDS


def _clear_dead_locks() -> None:
	cache = frappe.cache()
	for row in _rows():
		# The fetch lock is a raw Redis key, so it is not touched by make_key.
		cache.delete(_mapping_lock_key(row.name))


def run() -> dict:
	"""Process every window not yet done. Safe to run again after a crash."""
	cache = frappe.cache()
	_clear_dead_locks()
	for row_name, config, mapping, start, end in _tasks():
		task_id = f"{row_name}|{start}|{end}"
		if cache.hget(_key("done"), task_id):
			continue
		if int(cache.hget(_key("attempts"), task_id) or 0) >= MAX_ATTEMPTS:
			continue
		if not cache.get_value(_key("enabled")):
			break
		_beat()
		try:
			result = synchronize_sap_data(row_name, from_date=start, to_date=end)
			if result.get("skipped"):
				# Someone else holds the mapping; try again on the next tick.
				continue
			cache.hset(_key("done"), task_id, 1)
		except Exception:
			frappe.db.rollback()
			cache.hset(_key("attempts"), task_id, int(cache.hget(_key("attempts"), task_id) or 0) + 1)
			frappe.log_error(traceback.format_exc()[-3000:], f"Stock ledger backfill {config} {mapping} {start}")
		frappe.db.commit()
	return status()


def start(reset: bool = False) -> bool:
	"""Queue the job. ``reset`` forgets progress and refetches every window."""
	if reset:
		cache = frappe.cache()
		cache.delete_value(_key("done"))
		cache.delete_value(_key("attempts"))
	frappe.cache().set_value(_key("enabled"), 1)
	_beat()
	job = frappe.enqueue(
		"emkan_insights.sap.stock_ledger_backfill.run",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_id=f"stock_ledger_backfill:{frappe.local.site}:{int(time.time())}",
	)
	return bool(job)


def ensure_running() -> dict:
	"""Scheduler hook: restart the job if work is left and the runner has died."""
	if not frappe.cache().get_value(_key("enabled")):
		return {"action": "disabled"}
	state = status()
	if not state["remaining"]:
		return {"action": "complete", **state}
	if not _heartbeat_stale():
		return {"action": "running", **state}
	start()
	return {"action": "restarted", **state}


def stop() -> None:
	"""Stop the scheduler from restarting the job. A running job ends after its current window."""
	frappe.cache().delete_value(_key("enabled"))
