"""Resumable background backfill of SAP stock ledger rows.

The stock ledger mappings were capped at 20 documents, so most Stock Entries and
Purchase Receipts had no Stock Ledger Entry. This job fetches every enabled
Stock Ledger Entry mapping for every SAP configuration in date windows, so one
fetch never holds a whole company in memory.

Progress is kept in Redis (kept by ``bench clear-cache``, see hooks
``persistent_cache_keys``), so a job that dies resumes where it stopped. The scheduler
calls ``ensure_running`` every 10 minutes: when work is left and no backfill job is
queued or running, it queues one. There is only ever one job (fixed job id), and it
never touches mapping locks: a mapping held by another run is retried on a later pass,
and a dead job's lock expires by itself (see sap.locks).
"""

from __future__ import annotations

import time
import traceback
from datetime import date, timedelta

import frappe
from frappe.utils import now_datetime

from emkan_insights.sap.tasks import synchronize_sap_data

JOB_TIMEOUT = 24 * 60 * 60
MAX_ATTEMPTS = 3
START_YEAR = 2023
# Documents dated after the current year (SAP allows future posting dates) fall in a
# final open-ended window.
OPEN_END = "2099-12-31"
JOB_ID = "sap_stock_ledger_backfill"
# Configurations whose SAP login cannot be used on this site.
SKIP_CONFIGURATIONS: set[str] = set()


def _key(name: str) -> str:
	return f"stock_ledger_backfill:{frappe.local.site}:{name}"


def windows(today: date | None = None) -> list[tuple[str, str]]:
	"""Quarters from START_YEAR to the current quarter, plus open windows on both ends."""
	today = today or date.today()
	result = []
	for year in range(START_YEAR, today.year + 1):
		for quarter in range(4):
			start = date(year, quarter * 3 + 1, 1)
			if start > today:
				break
			end = (date(year + (quarter == 3), (quarter * 3 + 4 - 1) % 12 + 1, 1)) - timedelta(days=1)
			result.append((start.isoformat(), end.isoformat()))
	last_end = date.fromisoformat(result[-1][1])
	# Earlier-than-start documents, if any, and everything after the current quarter.
	return [
		("2000-01-01", f"{START_YEAR - 1}-12-31"),
		*result,
		((last_end + timedelta(days=1)).isoformat(), OPEN_END),
	]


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


def run() -> dict:
	"""Process every window not yet done. Safe to run again after a crash."""
	cache = frappe.cache()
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
		job_id=JOB_ID,
		deduplicate=True,
	)
	return bool(job)


def ensure_running() -> dict:
	"""Scheduler hook: queue the job if work is left and no backfill job is queued or running.

	The job's own RQ status decides, not the heartbeat: one window can take longer than
	any heartbeat interval, and a second runner would process the same windows.
	"""
	from frappe.utils.background_jobs import is_job_enqueued

	if not frappe.cache().get_value(_key("enabled")):
		return {"action": "disabled"}
	state = status()
	if not state["remaining"]:
		return {"action": "complete", **state}
	if is_job_enqueued(JOB_ID):
		return {"action": "running", **state}
	start()
	return {"action": "restarted", **state}


def stop() -> None:
	"""Stop the scheduler from restarting the job. A running job ends after its current window."""
	frappe.cache().delete_value(_key("enabled"))
