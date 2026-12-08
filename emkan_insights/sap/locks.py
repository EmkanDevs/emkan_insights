"""Per-mapping lock for SAP fetch and sync jobs.

The lock is a raw Redis key (not site-prefixed by make_key, so `bench clear-cache` leaves
it alone) whose value is a random owner token:

- only the owner can renew or release it, so a job whose lock has expired cannot
  delete the lock a newer job now holds;
- a background thread renews it while the job runs, so a fetch that runs for hours keeps
  it, while a job killed by an RQ timeout or a worker restart loses it within
  MAPPING_LOCK_TTL. Nothing needs to clear locks by hand after a crash.
"""

from __future__ import annotations

import threading
import time
from uuid import uuid4

import frappe

MAPPING_LOCK_TTL = 15 * 60
MAPPING_LOCK_RENEW_SECONDS = 5 * 60

_RENEW = (
	"if redis.call('get', KEYS[1]) == ARGV[1] then "
	"return redis.call('expire', KEYS[1], ARGV[2]) else return 0 end"
)
_RELEASE = (
	"if redis.call('get', KEYS[1]) == ARGV[1] then "
	"return redis.call('del', KEYS[1]) else return 0 end"
)


def mapping_lock_key(row_name: str) -> str:
	# Sites in one bench share Redis and can hold identically named mapping rows.
	return f"sap_master_sync:{frappe.local.site}:{row_name}"


class RedisLock:
	"""Owner-token lock on a raw Redis key, renewed while held (see the module docstring)."""

	def __init__(self, key: str):
		self.key = key
		self.token = uuid4().hex
		self._client = frappe.cache()
		self._stop = threading.Event()
		self._thread: threading.Thread | None = None

	def acquire(self) -> bool:
		if not self._client.set(self.key, self.token, nx=True, ex=MAPPING_LOCK_TTL):
			return False
		self._thread = threading.Thread(target=self._renew, name=f"lock:{self.key}", daemon=True)
		self._thread.start()
		return True

	def release(self) -> None:
		self._stop.set()
		try:
			self._client.eval(_RELEASE, 1, self.key, self.token)
		except Exception:
			# The key expires by itself; a failed release must not hide the job's own error.
			pass

	def _renew(self) -> None:
		while not self._stop.wait(MAPPING_LOCK_RENEW_SECONDS):
			try:
				if not self._client.eval(_RENEW, 1, self.key, self.token, MAPPING_LOCK_TTL):
					return  # lost the lock (expired and taken, or cleared by stop)
			except Exception:
				continue

	def __enter__(self) -> bool:
		return self.acquire()

	def __exit__(self, *exc) -> None:
		self.release()

	def acquire_waiting(self, timeout: int, poll: int = 10) -> bool:
		"""Acquire, waiting up to timeout seconds for the current holder to finish."""
		deadline = time.monotonic() + timeout
		while not self.acquire():
			if time.monotonic() >= deadline:
				return False
			time.sleep(poll)
		return True


class MappingLock(RedisLock):
	def __init__(self, row_name: str):
		super().__init__(mapping_lock_key(row_name))


def wait_for_mapping_lock(row_name: str, timeout: int = MAPPING_LOCK_TTL + 60, poll: int = 15) -> bool:
	"""Wait until no job holds the mapping's lock. True when it is free."""
	client = frappe.cache()
	key = mapping_lock_key(row_name)
	deadline = time.monotonic() + timeout
	# RedisWrapper.exists() site-prefixes its key; the lock key is raw, so read it with get().
	while client.get(key) is not None:
		if time.monotonic() >= deadline:
			return False
		time.sleep(poll)
	return True
