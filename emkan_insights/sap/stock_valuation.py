"""Value SAP stock ledger rows the way SAP does.

SAP rows are bulk inserted, so ERPNext never values them. SAP costs items by
moving average, either per item and warehouse or per item across the company,
depending on the company's "manage item cost per warehouse" setting. That setting is
kept on the configuration (``sap_item_cost_per_warehouse``, see
``detect_cost_per_warehouse``). This pass replays each company's ledger in posting order:

- a row that carries SAP's posted value (``has_sap_stock_value``: receipts, opening
  balances, inventory postings, revaluations, returns) moves stock at that value;
- a transfer arrives at the value it left the other warehouse with;
- any other row (goods issues, deliveries, sales invoices) leaves at the
  average at that point, as SAP posts it.

It then fills the running quantity, value and rate ERPNext reports read.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import frappe

JOB_TIMEOUT = 2 * 60 * 60
# bulk_update writes one CASE per field, which grows with the square of the chunk.
WRITE_CHUNK = 500
QTY_EPSILON = 1e-9
VALUE_FIELDS = (
	"stock_value_difference", "incoming_rate", "outgoing_rate",
	"valuation_rate", "qty_after_transaction", "stock_value",
)


@dataclass
class LedgerRow:
	name: str
	item_code: str
	warehouse: str
	posting_date: object
	voucher_no: str
	voucher_detail_no: str
	actual_qty: float
	sap_value: float
	has_sap_value: bool
	is_cancelled: bool
	current: tuple = ()
	# Seconds after midnight that SAP entered the document; 0 when SAP keeps no time.
	posting_seconds: int = 0


def enqueue_company(company: str) -> None:
	"""Queue one valuation run per company; repeated syncs share the queued run."""
	frappe.enqueue(
		"emkan_insights.sap.stock_valuation.value_company",
		queue="long",
		timeout=JOB_TIMEOUT,
		job_id=f"sap_stock_valuation:{frappe.local.site}:{company}",
		deduplicate=True,
		enqueue_after_commit=True,
		company=company,
	)


def value_company(company: str, per_warehouse: bool | None = None) -> dict:
	"""Replay and write the company's stock values, one run per company at a time.

	The queued job, the sync pipeline and a full load can all value a company. Two runs at
	once would read the ledger at different points and the later write could keep stale
	values, so a run waits for the one in progress and then reads the ledger itself.
	"""
	from emkan_insights.sap.locks import RedisLock

	lock = RedisLock(f"sap_stock_valuation_lock:{frappe.local.site}:{company}")
	if not lock.acquire_waiting(JOB_TIMEOUT):
		raise frappe.ValidationError(f"Stock valuation for {company} is still running.")
	try:
		return _value_company(company, per_warehouse)
	finally:
		lock.release()


def _value_company(company: str, per_warehouse: bool | None) -> dict:
	if per_warehouse is None:
		per_warehouse = cost_per_warehouse(company)
	rows = _load_rows(company)
	values = replay(rows, per_warehouse=bool(int(per_warehouse)))
	changed = _write(rows, values)
	frappe.db.commit()
	return {"company": company, "per_warehouse": bool(int(per_warehouse)), "rows": len(rows), "updated": changed}


def cost_per_warehouse(company: str) -> bool:
	return bool(frappe.db.get_value(
		"External SAP Configuration", {"company": company}, "sap_item_cost_per_warehouse"
	))


def detect_cost_per_warehouse(configuration: str, sample: int = 500) -> bool | None:
	"""Read SAP's costing mode from item prices.

	With item cost per warehouse, SAP keeps a price on each warehouse row of an item;
	otherwise it keeps only the item's MovingAveragePrice. Returns None when no stocked
	item has a price to tell by.
	"""
	from emkan_insights.sap.services.client import SAPB1Client

	client = SAPB1Client.from_configuration(configuration)
	items = client.fetch_all(
		"Items",
		{
			"$select": "ItemCode,MovingAveragePrice,ItemWarehouseInfoCollection",
			"$filter": "InventoryItem eq 'tYES' and QuantityOnStock gt 0",
		},
		max_records=sample,
	)
	warehouse_priced = item_priced = 0
	for item in items:
		if any((row.get("InStock") or 0) and (row.get("StandardAveragePrice") or 0)
				for row in item.get("ItemWarehouseInfoCollection") or []):
			warehouse_priced += 1
		elif item.get("MovingAveragePrice"):
			item_priced += 1
	if not warehouse_priced and not item_priced:
		return None
	return warehouse_priced > item_priced


def _is_transfer(row: LedgerRow) -> bool:
	return "transfer:" in row.name or "transfer-in:" in row.name


def sort_key(row: LedgerRow):
	"""Posting date first. Within a day receipts that set the cost come first, then
	revaluations, transfers (out before in), then issues; rows of one kind follow the
	time SAP entered them. Ordering the whole day by entry time matches SAP worse:
	transfers have no time in SAP and would jump ahead of that day's receipts."""
	if _is_transfer(row):
		rank = 2 if row.actual_qty < 0 else 3
	elif row.actual_qty > 0:
		rank = 0
	elif not row.actual_qty:
		rank = 1  # revaluation
	else:
		rank = 4
	entry, _, rest = str(row.voucher_no).rpartition(":")
	try:
		number = int(rest)
	except ValueError:
		number = 0
	try:
		line = int(row.voucher_detail_no or 0)
	except ValueError:
		line = 0
	return (str(row.posting_date), rank, row.posting_seconds, entry, number, line, row.name)


def replay(rows: list[LedgerRow], per_warehouse: bool = True) -> dict[str, tuple]:
	"""Return {name: (svd, incoming_rate, outgoing_rate, valuation_rate, qty_after, stock_value)}.

	``per_warehouse`` keeps one moving average per item and warehouse (SAP "manage item
	cost per warehouse"); otherwise one average per item covers every warehouse.
	"""
	cost_qty: dict = defaultdict(float)
	cost_value: dict = defaultdict(float)
	last_rate: dict = {}
	item_rate: dict[str, float] = {}
	bin_qty: dict[tuple, float] = defaultdict(float)
	bin_value: dict[tuple, float] = defaultdict(float)
	transfer_out: dict[str, float] = {}
	result = {}

	for row in sorted(rows, key=sort_key):
		if row.is_cancelled:
			result[row.name] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
			continue
		qty = row.actual_qty
		key = (row.item_code, row.warehouse)
		cost_key = key if per_warehouse else row.item_code
		transfer_line = _transfer_line(row)
		fallback = last_rate.get(cost_key) or item_rate.get(row.item_code, 0.0)
		if row.has_sap_value:
			value = row.sap_value
		elif transfer_line and qty > 0 and transfer_line in transfer_out:
			# Stock arrives at the value it left the other warehouse with.
			value = transfer_out.pop(transfer_line)
		else:
			value = qty * _average(cost_qty[cost_key], cost_value[cost_key], fallback)
		if abs(cost_qty[cost_key] + qty) <= QTY_EPSILON:
			# SAP keeps no value on zero stock; the rest goes to its stock variance.
			value = -cost_value[cost_key]
		elif qty > 0 and cost_qty[cost_key] < -QTY_EPSILON:
			# A receipt into negative stock: only what is left above zero stays on stock, at the
			# receipt's rate (SAP books the rest to its negative stock variance).
			value = max(cost_qty[cost_key] + qty, 0.0) * (value / qty) - cost_value[cost_key]
		if transfer_line and qty < 0:
			transfer_out[transfer_line] = -value
		cost_qty[cost_key] += qty
		cost_value[cost_key] += value
		if abs(cost_qty[cost_key]) <= QTY_EPSILON:
			cost_qty[cost_key] = 0.0
		if qty and value:
			last_rate[cost_key] = item_rate[row.item_code] = abs(value / qty)
		bin_qty[key] += qty
		bin_value[key] += value
		after = _average(cost_qty[cost_key], cost_value[cost_key], last_rate.get(cost_key) or fallback)
		valuation_rate = bin_value[key] / bin_qty[key] if bin_qty[key] > QTY_EPSILON else after
		result[row.name] = (
			_round(value),
			_round(value / qty) if qty > 0 else 0.0,
			_round(value / qty) if qty < 0 else 0.0,
			_round(valuation_rate),
			_round(bin_qty[key]),
			_round(bin_value[key]),
		)
	return result


def _transfer_line(row: LedgerRow) -> str | None:
	"""``PV-transfer:275:7`` and ``PV-transfer-in:275:7`` are the two sides of one line."""
	for marker in ("transfer-in:", "transfer:"):
		if marker in row.name:
			return row.name.split(marker, 1)[1]
	return None


def _average(qty: float, value: float, fallback: float) -> float:
	return value / qty if qty > QTY_EPSILON else fallback


def _round(value: float) -> float:
	return round(value, 6) + 0.0


def _load_rows(company: str) -> list[LedgerRow]:
	data = frappe.db.sql(
		"""select name, item_code, warehouse, posting_date, voucher_no, voucher_detail_no,
			actual_qty, ifnull(sap_stock_value, 0), ifnull(has_sap_stock_value, 0), is_cancelled,
			stock_value_difference, incoming_rate, outgoing_rate, valuation_rate,
			qty_after_transaction, stock_value, time_to_sec(ifnull(posting_time, 0))
		from `tabStock Ledger Entry` where company = %s""",
		company,
	)
	rows = []
	for record in data:
		rows.append(LedgerRow(
			record[0], record[1], record[2], record[3], record[4] or "", record[5] or "",
			float(record[6] or 0), float(record[7] or 0), bool(record[8]), bool(record[9]),
			tuple(_round(float(value or 0)) for value in record[10:16]),
			int(record[16] or 0),
		))
	return rows


def _write(rows: list[LedgerRow], values: dict[str, tuple]) -> int:
	changed = [
		(row.name, *values[row.name]) for row in rows
		if any(abs(a - b) > 1e-6 for a, b in zip(values[row.name], row.current))
	]
	if not changed:
		return 0
	frappe.db.bulk_update(
		"Stock Ledger Entry",
		{record[0]: dict(zip(VALUE_FIELDS, record[1:])) for record in changed},
		chunk_size=WRITE_CHUNK,
		update_modified=False,
	)
	return len(changed)
