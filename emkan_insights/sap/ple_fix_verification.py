"""Read-only check that Payment Ledger Entry matches SAP's A/P and A/R control accounts.

	bench --site <site> execute emkan_insights.sap.ple_fix_verification.run \
		--kwargs "{'configuration': 'Petroleum Vision Contracting Company'}"

For every control account it compares SAP's balance with the Payment Ledger Entry net. The only
SAP postings Payment Ledger Entry may legitimately miss are manual journal lines posted to a
customer or supplier before the "SAP Payment Journal Party Detail" mapping has been fetched, so
those are shown separately and the "unexplained" column must be 0.00.

It also lists SAP documents whose Payment Ledger Entry is wrong or missing:
  - cancelling invoices (CancelStatus csCancellation) that are not delinked
  - purchase credit notes without an entry
"""

from __future__ import annotations

import json
from collections import defaultdict

import frappe
from frappe.utils import flt

from emkan_insights.sap.services.client import SAPB1Client

CONTROL_ACCOUNTS = {"AP": ("2131101", "2131102", "2131201"), "AR": ("1131101",)}
INVOICE_PREFIX = "purchase-invoice:"
CREDIT_NOTE_PREFIX = "purchase-credit-note:"
JOURNAL_PREFIX = "journal-party:"


class _ReadOnlyClient(SAPB1Client):
	"""Logs in without saving the session id, so the check never writes to the configuration."""

	def _save_session_id(self, session_id: str) -> None:
		return None


def run(configuration: str) -> dict:
	config = frappe.get_doc("External SAP Configuration", configuration)
	company = config.company
	abbr = frappe.db.get_value("Company", company, "abbr")
	client = _ReadOnlyClient(
		config.base_url, config.company_db, config.username, config.get_password("password"),
		session_timeout_minutes=config.session_timeout_minutes or 25,
		configuration_name=config.name,
	)

	journals = _fetch_journals(client)
	report = {
		"cancelling_invoices_not_delinked": _undelinked_cancellations(client, company, abbr),
		"credit_notes_without_entry": _credit_notes_without_entry(client, company, abbr),
		"accounts": _account_report(client, company, journals),
	}
	print(json.dumps(report, indent=1, default=str))
	return report


def _fetch_journals(client: SAPB1Client) -> list[dict]:
	"""Only the lines this check needs: the control accounts."""
	control = {code for codes in CONTROL_ACCOUNTS.values() for code in codes}
	rows = client.fetch_all("JournalEntries", {
		"$select": "JdtNum,OriginalJournal,JournalEntryLines",
		"$orderby": "JdtNum",
	})
	return [
		{
			"type": row.get("OriginalJournal"),
			"lines": [
				{key: line.get(key) for key in ("AccountCode", "ShortName", "Debit", "Credit")}
				for line in row.get("JournalEntryLines") or []
				if line.get("AccountCode") in control
			],
		}
		for row in rows
	]


def _undelinked_cancellations(client, company: str, abbr: str) -> list[str]:
	cancelling = client.fetch_all("PurchaseInvoices", {
		"$select": "DocEntry", "$filter": "CancelStatus eq 'csCancellation'", "$orderby": "DocEntry",
	})
	names = [f"{abbr}-{INVOICE_PREFIX}{doc['DocEntry']}" for doc in cancelling]
	if not names:
		return []
	active = frappe.get_all(
		"Payment Ledger Entry",
		filters={"company": company, "name": ["in", names], "delinked": 0},
		pluck="name", limit_page_length=0,
	)
	missing = set(names) - set(frappe.get_all(
		"Payment Ledger Entry", filters={"name": ["in", names]}, pluck="name", limit_page_length=0,
	))
	return sorted(set(active) | missing)


def _credit_notes_without_entry(client, company: str, abbr: str) -> list[str]:
	notes = client.fetch_all("PurchaseCreditNotes", {"$select": "DocEntry", "$orderby": "DocEntry"})
	names = [f"{abbr}-{CREDIT_NOTE_PREFIX}{note['DocEntry']}" for note in notes]
	have = set(frappe.get_all(
		"Payment Ledger Entry", filters={"company": company, "name": ["in", names]},
		pluck="name", limit_page_length=0,
	)) if names else set()
	return [name for name in names if name not in have]


def _account_report(client, company: str, journals: list[dict]) -> list[dict]:
	manual = defaultdict(float)
	for journal in journals:
		if journal["type"] == "ttJournalEntry":
			for line in journal["lines"]:
				# Lines without a partner (ShortName == account) are not ledger entries.
				if line["ShortName"] and line["ShortName"] != line["AccountCode"]:
					manual[line["AccountCode"]] += flt(line["Credit"]) - flt(line["Debit"])

	accounts = []
	for kind, codes in CONTROL_ACCOUNTS.items():
		sign = 1 if kind == "AP" else -1  # PLE grows with credits on payables, debits on receivables
		for code in codes:
			name = frappe.db.get_value("Account", {"company": company, "account_number": code}, "name")
			if not name:
				continue
			balance = client.get(f"ChartOfAccounts('{code}')", {"$select": "Balance"})["Balance"]
			sap_credit = -flt(balance)
			ple_credit = sign * flt(frappe.db.sql(
				"select sum(amount) from `tabPayment Ledger Entry` where account=%s and delinked=0", name,
			)[0][0])
			journal_in_ple = sign * flt(frappe.db.sql(
				"""select sum(amount) from `tabPayment Ledger Entry`
				where account=%s and delinked=0 and name like %s""",
				(name, f"%-{JOURNAL_PREFIX}%"),
			)[0][0])
			manual_missing = manual.get(code, 0.0) - journal_in_ple
			accounts.append({
				"account": name,
				"sap_credit_balance": round(sap_credit, 2),
				"ple_credit_net": round(ple_credit, 2),
				"manual_journals_not_in_ple": round(manual_missing, 2),
				"unexplained": round(sap_credit - ple_credit - manual_missing, 2),
			})
	return accounts
