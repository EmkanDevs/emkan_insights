from datetime import date
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights import sync_pipeline
from emkan_insights.sap.stock_ledger_backfill import OPEN_END, windows


def _state(run_id="RUN1"):
	return {
		"run_id": run_id,
		"status": "running",
		"steps": [
			{"kind": "sap", "name": "Samif", "status": "pending"},
			{"kind": "sap", "name": "Emkan", "status": "pending"},
		],
	}


class TestSyncPipelineStep(FrappeTestCase):
	def setUp(self):
		super().setUp()
		self.saved = {}
		for target, replacement in (
			("_load", lambda: self.saved.get("state")),
			("_save", lambda state: self.saved.__setitem__("state", state)),
			("_log", lambda *args: None),
			("_enqueue_step", lambda state, index: self.saved.setdefault("queued", []).append(index)),
		):
			patcher = patch.object(sync_pipeline, target, side_effect=replacement)
			patcher.start()
			self.addCleanup(patcher.stop)
		sleep = patch.object(sync_pipeline.time, "sleep")
		self.sleep = sleep.start()
		self.addCleanup(sleep.stop)

	def test_step_with_mapping_errors_is_not_rerun(self):
		self.saved["state"] = _state()
		with patch.object(sync_pipeline, "_run_sap", return_value={"status": "complete_with_errors", "failed": {"SAP Item": "x"}}) as run:
			step = sync_pipeline.run_step("RUN1", 0)

		run.assert_called_once_with("Samif")
		self.sleep.assert_not_called()
		self.assertEqual(step["status"], "complete_with_errors")
		self.assertEqual(self.saved["queued"], [1])

	def test_step_that_raises_is_retried_then_chain_moves_on(self):
		self.saved["state"] = _state()
		with patch.object(sync_pipeline, "_run_sap", side_effect=RuntimeError("SAP down")) as run, \
			patch.object(sync_pipeline.frappe, "log_error"):
			step = sync_pipeline.run_step("RUN1", 0)

		self.assertEqual(run.call_count, sync_pipeline.STEP_RETRIES + 1)
		self.assertEqual(step["status"], "failed")
		self.assertEqual(self.saved["queued"], [1])

	def test_step_never_writes_over_a_newer_run(self):
		self.saved["state"] = _state("OLD")

		def new_chain_starts(configuration):
			self.saved["state"] = _state("NEW")
			return {"status": "complete"}

		with patch.object(sync_pipeline, "_run_sap", side_effect=new_chain_starts):
			self.assertIsNone(sync_pipeline.run_step("OLD", 0))

		self.assertEqual(self.saved["state"]["run_id"], "NEW")
		self.assertEqual(self.saved["state"]["steps"][0]["status"], "pending")
		self.assertNotIn("queued", self.saved)


class TestPersistentProgress(FrappeTestCase):
	def test_pipeline_and_backfill_state_survive_clear_cache(self):
		keys = ("sync_pipeline:test-persist", f"stock_ledger_backfill:{frappe.local.site}:test-persist")
		for key in keys:
			frappe.cache().set_value(key, {"kept": 1})
			self.addCleanup(frappe.cache().delete_value, key)
		frappe.cache().set_value("emkan-test-not-persistent", 1)

		frappe.clear_cache()

		for key in keys:
			self.assertEqual(frappe.cache().get_value(key), {"kept": 1})
		self.assertIsNone(frappe.cache().get_value("emkan-test-not-persistent"))


class TestBackfillWindows(FrappeTestCase):
	def test_windows_follow_today_and_end_open(self):
		result = windows(date(2027, 2, 10))

		self.assertEqual(result[0], ("2000-01-01", "2022-12-31"))
		self.assertIn(("2027-01-01", "2027-03-31"), result)
		self.assertNotIn(("2027-04-01", "2027-06-30"), result)
		self.assertEqual(result[-1], ("2027-04-01", OPEN_END))

	def test_windows_cover_every_day_once(self):
		result = windows(date(2026, 12, 8))
		for (_, end), (start, _) in zip(result, result[1:]):
			self.assertEqual(date.fromisoformat(start).toordinal(), date.fromisoformat(end).toordinal() + 1)
		self.assertIn(("2026-10-01", "2026-12-31"), result)
		self.assertEqual(result[-1], ("2027-01-01", OPEN_END))
