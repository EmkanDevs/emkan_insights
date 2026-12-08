"""One ordered background chain for all syncs of a site.

1. Every External Site Configuration (ERPNext to ERPNext), one at a time:
   fetch, then sync, then deletion reconciliation.
2. Then every External SAP Configuration, one at a time: fetch and sync each mapping in
   order, then value the company's stock.

Each step is its own RQ job on the long queue. When a step ends, passed or failed, it
queues the next one, so nothing runs in parallel and a failed step does not stop the chain.
A step that raises is retried before the chain moves on. A step that finishes with
mapping errors is not retried: its failed mappings are in the Error Log, and rerunning a
whole company would only repeat them. Only one chain runs per site.

A step killed by its RQ timeout or a worker restart never queues the next one; the next
daily start sees no live job and begins a fresh chain. The chain's state is kept by
`bench clear-cache` (hooks ``persistent_cache_keys``).

Start:  bench --site <site> execute emkan_insights.sync_pipeline.enqueue_sync_pipeline
Status: bench --site <site> execute emkan_insights.sync_pipeline.status
Stop:   bench --site <site> execute emkan_insights.sync_pipeline.stop_sync_pipeline
"""

from __future__ import annotations

import time
import traceback as tb

import frappe
from frappe.utils import now_datetime

STEP_RETRIES = 2
RETRY_WAIT_SECONDS = 60
ERP_STEP_TIMEOUT = 12 * 60 * 60
SAP_STEP_TIMEOUT = 24 * 60 * 60
STATE_KEY = "sync_pipeline:state"


# Public entry points ---------------------------------------------------------------


@frappe.whitelist()
def enqueue_sync_pipeline() -> dict:
	"""Start the chain unless one is already running. Also the daily scheduler hook."""
	if getattr(frappe.local, "request", None):
		frappe.only_for("System Manager")
	state = _load()
	if state and state.get("status") == "running":
		if _chain_alive(state):
			return {"status": "already_running", "run_id": state["run_id"]}
		# The worker running the chain died (restart, timeout): start a fresh chain.
		state["status"] = "abandoned"
		_save(state)
		_log("Sync Pipeline Abandoned", f"Run {state['run_id']} had no queued or running step.")

	steps = [{"kind": "erpnext", "name": name} for name in _erpnext_configurations()]
	steps += [{"kind": "sap", "name": name} for name in _sap_configurations()]
	if not steps:
		return {"status": "nothing_to_run"}

	state = {
		"run_id": frappe.generate_hash(length=8),
		"status": "running",
		"started_at": str(now_datetime()),
		"steps": [{**step, "status": "pending"} for step in steps],
	}
	_save(state)
	_log("Sync Pipeline Started", " -> ".join(f"{s['kind']}:{s['name']}" for s in steps))
	_enqueue_step(state, 0)
	return {"status": "queued", "run_id": state["run_id"], "steps": len(steps)}


@frappe.whitelist()
def stop_sync_pipeline() -> dict:
	"""Stop after the step that is running now; queued steps are dropped."""
	frappe.only_for("System Manager")
	state = _load()
	if not state or state.get("status") != "running":
		return {"status": "not_running"}
	state["status"] = "stopped"
	state["ended_at"] = str(now_datetime())
	_save(state)
	from frappe.utils.background_jobs import get_job

	for index in range(len(state["steps"])):
		job = get_job(_job_id(state, index))
		if job and job.get_status() == "queued":
			job.cancel()
	_log("Sync Pipeline Stopped", f"Run {state['run_id']} stopped by {frappe.session.user}.")
	return {"status": "stopped", "run_id": state["run_id"]}


@frappe.whitelist()
def status() -> dict:
	return _load() or {"status": "never_run"}


# Step runner -----------------------------------------------------------------------


def run_step(run_id: str, index: int) -> dict | None:
	state = _load()
	if not state or state.get("run_id") != run_id or state.get("status") != "running":
		_log("Sync Pipeline Step Not Run", f"Run {run_id} step {index + 1}: {_describe(state)}.")
		return None

	step = state["steps"][index]
	step.update({"status": "running", "started_at": str(now_datetime()), "attempts": 0})
	_save(state)
	_log(f"Sync Pipeline Step Started: {step['kind']} {step['name']}", f"Step {index + 1} of {len(state['steps'])}")

	result, error = None, None
	for attempt in range(1, STEP_RETRIES + 2):
		step["attempts"] = attempt
		_save(state)
		try:
			result = _run_erpnext(step["name"]) if step["kind"] == "erpnext" else _run_sap(step["name"])
			frappe.db.commit()
			error = None
			# complete_with_errors is a finished run with failures already logged per mapping.
			break
		except Exception:
			frappe.db.rollback()
			error = tb.format_exc()
			result = None
		if attempt <= STEP_RETRIES:
			time.sleep(RETRY_WAIT_SECONDS)

	# A stop request may have arrived meanwhile; never write over another run's state.
	latest = _load()
	if latest and latest.get("run_id") != run_id:
		_log("Sync Pipeline Step Orphaned", f"Run {run_id} step {index + 1} ended; {_describe(latest)}.")
		return None
	state = latest or state
	step = state["steps"][index]
	step["ended_at"] = str(now_datetime())
	if error:
		step["status"] = "failed"
		step["error"] = error[-2000:]
		frappe.log_error(title=f"Sync Pipeline Step Failed: {step['kind']} {step['name']}"[:140], message=error)
	else:
		step["status"] = result.get("status", "complete")
		step["result"] = _short(result)
		if step["status"] != "complete":
			_log(f"Sync Pipeline Step With Errors: {step['kind']} {step['name']}", frappe.as_json(step["result"]))
	_save(state)

	if state.get("status") == "running" and index + 1 < len(state["steps"]):
		_enqueue_step(state, index + 1)
	elif state.get("status") == "running":
		state["status"] = "complete" if all(s["status"] == "complete" for s in state["steps"]) else "complete_with_errors"
		state["ended_at"] = str(now_datetime())
		_save(state)
		_log("Sync Pipeline Finished", frappe.as_json({s["kind"] + ":" + s["name"]: s["status"] for s in state["steps"]}))
	return step


def _run_erpnext(configuration: str) -> dict:
	from emkan_insights.emkan_insights.external_data_deletion import reconcile_external_data_deletion_batch
	from emkan_insights.emkan_insights.scheduler import (
		fetch_external_site_configuration_sequence_job,
		sync_external_site_configuration_sequence_job,
	)

	fetch = fetch_external_site_configuration_sequence_job(configuration)
	if fetch.get("status") != "complete":
		raise RuntimeError(f"Fetch did not complete for {configuration}: {fetch.get('message')}")
	frappe.db.commit()
	sync = sync_external_site_configuration_sequence_job(configuration, enqueue_deletion=False)
	if sync.get("status") != "complete":
		raise RuntimeError(f"Sync did not complete for {configuration}: {sync.get('message')}")
	frappe.db.commit()
	deletion = reconcile_external_data_deletion_batch([configuration])
	return {
		"status": "complete" if deletion.get("status") == "complete" else "complete_with_errors",
		"inserted": sync.get("inserted"),
		"updated": sync.get("updated"),
		"deletion": deletion.get("status"),
	}


def _run_sap(configuration: str) -> dict:
	from emkan_insights.sap.stock_valuation import value_company
	from emkan_insights.sap.tasks import (
		_ensure_company_cost_centers,
		_log_configuration_started,
		_ordered_mapping_rows,
		synchronize_sap_data,
	)

	_log_configuration_started(configuration, "Synchronization")
	_ensure_company_cost_centers()
	frappe.db.commit()
	enabled = set(frappe.get_all("SAP Doctype Mapping", filters={"enabled": 1}, pluck="name"))
	rows = frappe.get_all(
		"External Site Configuration CT",
		filters={
			"parent": configuration,
			"parenttype": "External SAP Configuration",
			"parentfield": "mappings",
			"sap_mapping": ["is", "set"],
		},
		fields=["name", "sap_mapping"],
		order_by="idx asc",
		limit_page_length=0,
	)
	failed = {}
	done = 0
	# Stock is valued once at the end of the configuration, not after every ledger sync.
	frappe.flags.skip_sap_stock_valuation = True
	try:
		for row in _ordered_mapping_rows(rows):
			if row.sap_mapping not in enabled:
				continue
			try:
				result = synchronize_sap_data(row.name, continue_on_sync_error=True)
				frappe.db.commit()
				if result.get("skipped"):
					failed[row.sap_mapping] = result.get("reason") or "skipped"
				elif (result.get("sync") or {}).get("status") == "failed":
					failed[row.sap_mapping] = "sync failed, see Error Log"
				else:
					done += 1
			except Exception:
				frappe.db.rollback()
				failed[row.sap_mapping] = tb.format_exc().strip().splitlines()[-1][:300]
	finally:
		frappe.flags.skip_sap_stock_valuation = False

	company = frappe.db.get_value("External SAP Configuration", configuration, "company")
	valuation = None
	if company:
		try:
			valuation = value_company(company)
		except Exception:
			frappe.db.rollback()
			failed["stock valuation"] = tb.format_exc().strip().splitlines()[-1][:300]
	return {
		"status": "complete_with_errors" if failed else "complete",
		"mappings_done": done,
		"failed": failed,
		"valuation": valuation,
	}


# Helpers ---------------------------------------------------------------------------


def _erpnext_configurations() -> list[str]:
	configured = set(frappe.get_all(
		"External Site Configuration CT",
		filters={"parenttype": "External Site Configuration", "parentfield": "fetch_data"},
		pluck="parent",
		limit_page_length=0,
	))
	names = frappe.get_all("External Site Configuration", pluck="name", order_by="creation asc, name asc")
	return [name for name in names if name in configured]


def _sap_configurations() -> list[str]:
	enabled = set(frappe.get_all("SAP Doctype Mapping", filters={"enabled": 1}, pluck="name"))
	rows = frappe.get_all(
		"External Site Configuration CT",
		filters={"parenttype": "External SAP Configuration", "parentfield": "mappings"},
		fields=["parent", "sap_mapping"],
		limit_page_length=0,
	)
	configured = {row.parent for row in rows if row.sap_mapping in enabled}
	names = frappe.get_all("External SAP Configuration", pluck="name", order_by="creation asc, name asc")
	return [name for name in names if name in configured]


def _enqueue_step(state: dict, index: int) -> None:
	step = state["steps"][index]
	frappe.enqueue(
		"emkan_insights.sync_pipeline.run_step",
		queue="long",
		timeout=ERP_STEP_TIMEOUT if step["kind"] == "erpnext" else SAP_STEP_TIMEOUT,
		job_id=_job_id(state, index),
		deduplicate=True,
		enqueue_after_commit=False,
		run_id=state["run_id"],
		index=index,
	)


def _job_id(state: dict, index: int) -> str:
	step = state["steps"][index]
	return f"sync_pipeline:{state['run_id']}:{index + 1}:{step['kind']}:{step['name']}"


def _chain_alive(state: dict) -> bool:
	from frappe.utils.background_jobs import get_job

	for index, step in enumerate(state["steps"]):
		if step["status"] in ("pending", "running"):
			job = get_job(_job_id(state, index))
			return bool(job and job.get_status() in ("queued", "started", "deferred", "scheduled"))
	return False


def _describe(state: dict | None) -> str:
	if not state:
		return "no pipeline state (cleared or evicted)"
	return f"current run {state.get('run_id')} is {state.get('status')}"


def _short(result: dict | None) -> dict:
	if not result:
		return {}
	return {key: value for key, value in result.items() if key != "valuation"} | (
		{"valuation": {k: result["valuation"].get(k) for k in ("rows", "updated")}}
		if isinstance(result.get("valuation"), dict) else {}
	)


def _load() -> dict | None:
	return frappe.cache().get_value(STATE_KEY)


def _save(state: dict) -> None:
	frappe.cache().set_value(STATE_KEY, state)


def _log(title: str, message: str) -> None:
	frappe.logger("sync_pipeline").info("%s: %s", title, message)
	frappe.log_error(title=title[:140], message=message)
	frappe.db.commit()
