"""Journal entries for the part of an SAP cancellation that does not reverse the original.

SAP cancels a document by adding a cancelling document (see ``document_cancellation``).
For invoices its journal is the exact reverse of the original's. For goods receipts and
deliveries it is not: the stock goes back out at the item's current cost, and SAP posts
the gap to the price difference account. The original and its cancellation then leave a
balance in SAP, for example 1,527.49 on Consumables and Shipping Cost for Petro V GRPO
24000318 / 24000321.

ERPNext cancels both documents and drops their GL rows, which loses that balance. This
module posts it back as one submitted Journal Entry per pair, on the cancellation date,
named ``<abbr>-cancel-diff:<tag>:<DocEntry of the cancelling document>``. Both documents
stay cancelled. The entry is recreated when the pair's GL changes and cancelled when the
pair no longer leaves a balance.

SAP gives the pair: every line of a cancelling document has BaseType/BaseEntry pointing at
the original. Only cancelling documents are read from SAP; the amounts come from the GL
rows already in ERPNext.

Run: ``bench --site <site> execute emkan_insights.sap.cancellation_differences.sync_all``
"""

from __future__ import annotations

from collections import defaultdict

import frappe
from frappe.utils import flt

from emkan_insights.sap.document_cancellation import DOCUMENT_MAPPINGS

# Mapping -> tag in the Journal Entry name. Supplier Quotations post no GL.
PAIR_TAGS = {
	"SAP Purchase Receipt": "grpo",
	"SAP Purchase Invoice": "ap-invoice",
	"SAP Purchase Down Payment": "ap-down-payment",
	"SAP Sales Invoice": "ar-invoice",
	"SAP Delivery Note": "delivery",
}
NAME_PART = "cancel-diff:"
DIMENSIONS = ("party_type", "party", "cost_center", "project", "branch")


def sync_all(configurations: list[str] | None = None) -> dict:
	configurations = configurations or frappe.get_all("External SAP Configuration", pluck="name", order_by="name")
	return {configuration: sync_cancellation_differences(configuration) for configuration in configurations}


def sync_cancellation_differences(configuration: str, client=None) -> dict:
	from emkan_insights.sap.services.client import SAPB1Client

	company = frappe.db.get_value("External SAP Configuration", configuration, "company")
	if not company:
		return {}
	abbr = frappe.get_cached_value("Company", company, "abbr")
	enabled = set(frappe.get_all(
		"External Site Configuration CT", filters={"parent": configuration, "parentfield": "mappings"},
		pluck="sap_mapping",
	))
	mappings = [mapping for mapping in PAIR_TAGS if mapping in enabled]
	if not mappings:
		return {}
	client = client or SAPB1Client.from_configuration(configuration)
	dimensions = [field for field in DIMENSIONS if frappe.db.has_column("GL Entry", field)]
	result = defaultdict(int)
	wanted = {}
	# Pairs this run cannot judge: their existing entries stay as they are.
	keep = set()
	for mapping in mappings:
		entity, doctype, prefix = DOCUMENT_MAPPINGS[mapping]
		cancellations = client.fetch_all(entity, params={
			"$select": "DocEntry,DocNum,DocumentLines",
			"$filter": "CancelStatus eq 'csCancellation'",
		})
		for record in cancellations:
			name = f"{abbr}-{NAME_PART}{PAIR_TAGS[mapping]}:{record['DocEntry']}"
			bases = {
				line.get("BaseEntry") for line in record.get("DocumentLines") or []
				if line.get("BaseEntry") not in (None, -1, 0)
			}
			if len(bases) != 1:
				result["skipped: no single original"] += 1
				keep.add(name)
				continue
			original = f"{abbr}-{prefix}{bases.pop()}"
			cancelling = f"{abbr}-{prefix}{record['DocEntry']}"
			docs = {
				row.name: row for row in frappe.get_all(
					doctype, filters={"name": ["in", [original, cancelling]]}, fields=["name", "docstatus", "posting_date"],
				)
			}
			if len(docs) != 2:
				# Not synced yet, or being refetched: keep any entry until the pair is back.
				result["skipped: pair not in ERPNext"] += 1
				keep.add(name)
				continue
			if any(row.docstatus != 2 for row in docs.values()):
				# Both journals are live, so their GL already holds the balance.
				result["skipped: pair not cancelled in ERPNext"] += 1
				continue
			lines = pair_leftover(company, doctype, [original, cancelling], dimensions)
			if lines is None:
				result["skipped: does not balance"] += 1
				keep.add(name)
				continue
			if not lines:
				result["pairs that net to zero"] += 1
				continue
			wanted[name] = {
				"posting_date": docs[cancelling].posting_date,
				"lines": lines,
				"remark": (
					f"SAP cancellation difference: {doctype} {cancelling} (SAP DocNum {record.get('DocNum')}) "
					f"cancels {original}. SAP took the stock out at current cost; this entry keeps the part "
					"of the two journals that does not reverse, so the ledger matches SAP. Both documents stay cancelled."
				),
			}
	existing = frappe.get_all(
		"Journal Entry",
		filters={"company": company, "name": ["like", f"{abbr}-{NAME_PART}%"], "docstatus": 1},
		pluck="name",
	)
	for name in existing:
		if name in wanted and _same(name, company, wanted[name], dimensions):
			wanted.pop(name)
			result["unchanged"] += 1
			continue
		if name in keep:
			result["kept: pair not computable"] += 1
			continue
		_cancel_and_delete(name)
		result["cancelled"] += 1
	for name, spec in wanted.items():
		if frappe.db.exists("Journal Entry", name):
			_cancel_and_delete(name)
		_create(name, company, spec, dimensions)
		result["created"] += 1
	frappe.db.commit()
	return dict(result)


def pair_leftover(company: str, doctype: str, vouchers: list[str], dimensions: list[str]) -> list[dict] | None:
	"""Net of the pair's GL rows per account, rounded to the cent and balanced.

	Returns [] when the pair nets to zero and None when its rows do not balance.

	Rows are netted per account, as SAP and the balance sheet compare them; a receivable or
	payable account is also split by party. Other dimensions (cost center, project, branch)
	are not netted: the two documents may tag them differently while the account nets to
	zero. A leftover line takes them from the pair's largest row on that account.
	"""
	party_account = "acc.account_type in ('Receivable', 'Payable')"
	carried = ", ".join(
		f"substring_index(group_concat(gl.{field} order by abs(gl.debit - gl.credit) desc separator '\\n'), '\\n', 1) as {field}"
		for field in dimensions if field not in ("party_type", "party")
	)
	rows = frappe.db.sql(
		f"""select gl.account,
			if({party_account}, gl.party_type, null) as party_type,
			if({party_account}, gl.party, null) as party,
			{carried + "," if carried else ""}
			sum(gl.debit) - sum(gl.credit) as amount,
			sum(gl.debit_in_account_currency) - sum(gl.credit_in_account_currency) as amount_in_account_currency
		from `tabGL Entry` gl
		join `tabAccount` acc on acc.name = gl.account
		where gl.company = %(company)s and gl.voucher_type = %(doctype)s and gl.voucher_no in %(vouchers)s
		group by gl.account, if({party_account}, gl.party_type, null), if({party_account}, gl.party, null)""",
		{"company": company, "doctype": doctype, "vouchers": vouchers},
		as_dict=True,
	)
	lines = [row for row in rows if abs(flt(row.amount, 2)) >= 0.01]
	for row in lines:
		row.amount = flt(row.amount, 2)
		row.amount_in_account_currency = flt(row.amount_in_account_currency, 2)
	total = flt(sum(row.amount for row in lines), 2)
	if total and lines:
		if abs(total) > 0.05:
			frappe.log_error(
				title="SAP cancellation difference does not balance"[:140],
				message=frappe.as_json({"vouchers": vouchers, "total": total, "lines": lines}),
			)
			return None
		largest = max(lines, key=lambda row: abs(row.amount))
		largest.amount = flt(largest.amount - total, 2)
	return [row for row in lines if row.amount]


def _journal_lines(company: str, spec: dict, dimensions: list[str]) -> list[dict]:
	default_cost_center = frappe.get_cached_value("Company", company, "cost_center")
	company_currency = frappe.get_cached_value("Company", company, "default_currency")
	lines = []
	for row in spec["lines"]:
		currency = frappe.get_cached_value("Account", row.account, "account_currency") or company_currency
		in_account = row.amount if currency == company_currency else (row.amount_in_account_currency or row.amount)
		line = {
			"account": row.account,
			"debit_in_account_currency": in_account if row.amount > 0 else 0,
			"credit_in_account_currency": -in_account if row.amount < 0 else 0,
			"exchange_rate": abs(row.amount / in_account) if in_account else 1,
			"cost_center": _cost_center(row.get("cost_center"), company, default_cost_center),
			"multi_currency": currency != company_currency,
		}
		for field in dimensions:
			if field != "cost_center":
				line[field] = row.get(field) or None
		lines.append(line)
	return lines


def _cost_center(cost_center: str | None, company: str, default: str | None) -> str | None:
	"""The GL row's cost center, or the company's default when that one does not exist.

	Some SAP GL rows carry a prefixed name of the default (``PVCC-Main - PVCC`` for
	``Main - PVCC``) that is not a Cost Center; a Journal Entry cannot link to it.
	"""
	if cost_center and frappe.db.exists("Cost Center", {"name": cost_center, "company": company, "is_group": 0}):
		return cost_center
	abbr = frappe.get_cached_value("Company", company, "abbr")
	unprefixed = (cost_center or "").removeprefix(f"{abbr}-")
	if unprefixed != cost_center and frappe.db.exists("Cost Center", {"name": unprefixed, "company": company, "is_group": 0}):
		return unprefixed
	return default


def _key(line, dimensions: list[str]) -> tuple:
	return (
		line.get("account"), line.get("cost_center"),
		*(line.get(field) or None for field in dimensions if field != "cost_center"),
		flt(flt(line.get("debit_in_account_currency")) - flt(line.get("credit_in_account_currency")), 2),
	)


def _same(name: str, company: str, spec: dict, dimensions: list[str]) -> bool:
	doc = frappe.get_doc("Journal Entry", name)
	if str(doc.posting_date) != str(spec["posting_date"]):
		return False
	have = sorted(_key(row.as_dict(), dimensions) for row in doc.accounts)
	want = sorted(_key(line, dimensions) for line in _journal_lines(company, spec, dimensions))
	return have == want


def _cancel_and_delete(name: str) -> None:
	doc = frappe.get_doc("Journal Entry", name)
	doc.flags.ignore_permissions = True
	if doc.docstatus == 1:
		doc.cancel()
	frappe.delete_doc("Journal Entry", name, ignore_permissions=True, force=True)


def _create(name: str, company: str, spec: dict, dimensions: list[str]) -> None:
	doc = frappe.new_doc("Journal Entry")
	doc.update({
		"voucher_type": "Journal Entry",
		"company": company,
		"posting_date": spec["posting_date"],
		"user_remark": spec["remark"],
		"naming_series": doc.meta.get_field("naming_series").options.split("\n")[0],
	})
	for line in _journal_lines(company, spec, dimensions):
		if line.pop("multi_currency"):
			doc.multi_currency = 1
		doc.append("accounts", {key: value for key, value in line.items() if value is not None})
	doc.flags.ignore_permissions = True
	doc.insert(set_name=name)
	doc.submit()
