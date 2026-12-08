import time
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap import locks
from emkan_insights.sap.locks import MappingLock, RedisLock, mapping_lock_key, wait_for_mapping_lock


class TestMappingLock(FrappeTestCase):
	ROW = "test-mapping-lock-row"

	def setUp(self):
		super().setUp()
		frappe.cache().delete(mapping_lock_key(self.ROW))
		self.addCleanup(frappe.cache().delete, mapping_lock_key(self.ROW))

	def test_second_holder_is_refused_until_release(self):
		first, second = MappingLock(self.ROW), MappingLock(self.ROW)
		self.assertTrue(first.acquire())
		self.assertFalse(second.acquire())
		first.release()
		self.assertTrue(second.acquire())
		second.release()

	def test_release_never_deletes_another_owners_lock(self):
		# The first job's lock expired and a newer job took the mapping.
		stale = MappingLock(self.ROW)
		self.assertTrue(stale.acquire())
		stale._stop.set()
		frappe.cache().delete(stale.key)
		current = MappingLock(self.ROW)
		self.assertTrue(current.acquire())

		stale.release()

		self.assertEqual(frappe.safe_decode(frappe.cache().get(current.key)), current.token)
		current.release()
		self.assertIsNone(frappe.cache().get(current.key))

	def test_lock_is_renewed_while_held_and_expires_after_a_crash(self):
		with patch.object(locks, "MAPPING_LOCK_TTL", 2), patch.object(locks, "MAPPING_LOCK_RENEW_SECONDS", 0.5):
			lock = MappingLock(self.ROW)
			self.assertTrue(lock.acquire())
			time.sleep(3)
			# Renewed past its 2-second TTL.
			self.assertIsNotNone(frappe.cache().get(lock.key))
			# A killed job stops renewing: the key expires by itself.
			lock._stop.set()
			time.sleep(2.5)
			self.assertIsNone(frappe.cache().get(lock.key))

	def test_wait_returns_once_free_and_gives_up_after_timeout(self):
		self.assertTrue(wait_for_mapping_lock(self.ROW, timeout=1, poll=0.1))
		lock = MappingLock(self.ROW)
		lock.acquire()
		self.assertFalse(wait_for_mapping_lock(self.ROW, timeout=0.3, poll=0.1))
		lock.release()

	def test_key_is_raw_so_clear_cache_keeps_it(self):
		lock = MappingLock(self.ROW)
		lock.acquire()
		frappe.clear_cache()
		self.assertIsNotNone(frappe.cache().get(lock.key))
		lock.release()


class TestRedisLockWaiting(FrappeTestCase):
	KEY = "test-redis-lock-waiting"

	def setUp(self):
		super().setUp()
		frappe.cache().delete(self.KEY)
		self.addCleanup(frappe.cache().delete, self.KEY)

	def test_waits_for_the_holder_then_acquires(self):
		holder, waiter = RedisLock(self.KEY), RedisLock(self.KEY)
		self.assertTrue(holder.acquire())
		with patch.object(locks.time, "sleep", side_effect=lambda _: holder.release()):
			self.assertTrue(waiter.acquire_waiting(timeout=60, poll=1))
		self.assertEqual(frappe.safe_decode(frappe.cache().get(self.KEY)), waiter.token)
		waiter.release()

	def test_gives_up_after_timeout(self):
		holder = RedisLock(self.KEY)
		self.assertTrue(holder.acquire())
		self.assertFalse(RedisLock(self.KEY).acquire_waiting(timeout=0, poll=0))
		holder.release()


class TestStockValuationLock(FrappeTestCase):
	def test_value_company_runs_under_the_company_lock(self):
		from emkan_insights.sap import stock_valuation

		key = f"sap_stock_valuation_lock:{frappe.local.site}:Test Co"
		frappe.cache().delete(key)
		seen = []
		with patch.object(stock_valuation, "_value_company", side_effect=lambda *a: seen.append(frappe.cache().get(key)) or {}):
			stock_valuation.value_company("Test Co")
		self.assertIsNotNone(seen[0])
		self.assertIsNone(frappe.cache().get(key))

	def test_value_company_fails_when_the_lock_stays_held(self):
		from emkan_insights.sap import stock_valuation

		key = f"sap_stock_valuation_lock:{frappe.local.site}:Test Co"
		holder = RedisLock(key)
		self.assertTrue(holder.acquire())
		self.addCleanup(holder.release)
		with patch.object(stock_valuation, "JOB_TIMEOUT", 0), patch.object(locks.time, "sleep"), \
			patch.object(stock_valuation, "_value_company") as inner:
			with self.assertRaises(frappe.ValidationError):
				stock_valuation.value_company("Test Co")
		inner.assert_not_called()
