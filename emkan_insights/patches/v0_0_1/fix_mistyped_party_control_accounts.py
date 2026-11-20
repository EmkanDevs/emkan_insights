"""Reclassify SAP partner control accounts ERPNext mistyped, and re-post their journals.

SAP posts partner (customer/supplier) balances on several control accounts. The journal
GL mapping only attaches a party to a line whose account ERPNext types as Receivable or
Payable (see ``emkan_insights.sap.services._lines_on_ledger_accounts`` and the GL posting,
which drops the party otherwise). Where such a control account is mistyped (e.g. Current
Asset), every partner line on it loses its party: the amount still posts to the GL, but the
party-wise AR/AP reports never see it, so the balance does not reconcile with SAP.

On Petroleum Vision (2026-11-20) this hid 46,585,287.82 of receivables on 1156101
"Accrued Revenue By Sales Price" (7 customers) and 54,810 of V00430 on 1159004 "Other Debit
Balances under Settlement (Suppliers Advances)". On Saad Ali Al-Essa it hid 1,230,859.07
of receivables on 1131106 "Account Receivable Investment" (typed Income Account), and the
credit notes, manual journals and vendor payments on it were missing from the payment ledger.

The same account number means a different account in each company (1156101 is a control
account only in Petroleum Vision), so the accounts are listed per company abbreviation.
SAP marks a control account with ChartOfAccounts.LockManualTransaction = tYES.

This patch, for every company that has an External SAP Configuration:
  1. retypes the listed control accounts to Receivable / Payable when they are mistyped, and
  2. re-posts the journals that touch them so the party attaches to the GL entries already
     posted (``_update_document_trees`` updates by remote_id, so nothing is duplicated).

Re-posting re-fetches those journals from SAP. It is wrapped so a SAP outage cannot abort
the migration: the retype still lands and future syncs post the party correctly; the
re-post can be rerun. The patch runs once per site and is safe to rerun.
"""

import re

import frappe

# company abbreviation -> {account_number: target account_type}. The patch only changes an
# account that exists in that company and is not already of the target type.
CONTROL_ACCOUNTS = {
	"PVCC": {  # Petroleum Vision Contracting Company
		"1156101": "Receivable",  # Accrued Revenue By Sales Price
		"1159004": "Payable",     # Other Debit Balances under Settlement (Suppliers Advances)
	},
	"SAAGfC": {  # Saad Ali Al-Essa Group for Contracting
		"1131106": "Receivable",  # Account Receivable Investment
	},
}
# SAP rejects a journal re-fetch filter with too many IDs (HTTP 400: the journal-type
# filter of the party mapping makes the URL too long at 100 IDs), so re-stage in batches.
RESTAGE_BATCH = 25
# Mappings to re-post per affected journal, each (mapping name, staging remote_id prefix).
# The party must attach on both: the GL entry (trial balance / party GL) and the Payment
# Ledger Entry (which the Accounts Receivable/Payable reports are built from).
REPOST_MAPPINGS = [
	("SAP GL Journal Detail", "journal:{jdt}:%"),
	("SAP Payment Journal Party Detail", "journal-party:{jdt}%"),
]


def execute() -> None:
	configurations = frappe.get_all(
		"External SAP Configuration", fields=["name", "company"], limit_page_length=0
	)
	for configuration in configurations:
		retyped = _retype_accounts(configuration.company)
		if retyped:
			_repost_journals(configuration.name, configuration.company, retyped)


def _retype_accounts(company: str) -> list[str]:
	"""Set the mistyped control accounts to their party type. Returns the account names changed."""
	changed = []
	abbr = frappe.get_cached_value("Company", company, "abbr")
	for number, target_type in CONTROL_ACCOUNTS.get(abbr, {}).items():
		name = frappe.db.get_value(
			"Account", {"company": company, "account_number": number, "is_group": 0}, "name"
		)
		if not name:
			continue
		current = frappe.db.get_value("Account", name, "account_type")
		if current == target_type:
			continue
		frappe.db.set_value("Account", name, "account_type", target_type, update_modified=True)
		changed.append(name)
	if changed:
		frappe.db.commit()
	return changed


def _repost_journals(configuration_name: str, company: str, account_names: list[str]) -> None:
	"""Re-stage and re-post the journals on the retyped accounts so the party attaches.

	Re-stage and post in the same run: the staged party is only derived against the current
	account type, so posting must follow the retype immediately. Both the GL entry and the
	Payment Ledger Entry are re-posted, because the AR/AP reports read the ledger entry.
	"""
	gl_rows = frappe.get_all(
		"GL Entry",
		filters={"account": ["in", account_names], "is_cancelled": 0},
		pluck="name",
		limit_page_length=0,
	)
	jdt_numbers = sorted({
		int(match.group(1))
		for row in gl_rows
		if (match := re.search(r"journal:(\d+):", row))
	})
	if not jdt_numbers:
		return

	try:
		from emkan_insights.sap.services import get_mapped_data
		from emkan_insights.sap.sync import sync_mapping

		for mapping_name, id_pattern in REPOST_MAPPINGS:
			row_name = frappe.db.get_value(
				"External Site Configuration CT",
				{"parent": configuration_name, "sap_mapping": mapping_name},
				"name",
			)
			if not row_name:
				continue
			staging_doctype = frappe.db.get_value("SAP Doctype Mapping", mapping_name, "external_doctype")
			for start in range(0, len(jdt_numbers), RESTAGE_BATCH):
				get_mapped_data(
					mapping_name,
					configuration_name=configuration_name,
					only_ids=jdt_numbers[start:start + RESTAGE_BATCH],
				)
			remote_ids = set()
			for jdt in jdt_numbers:
				remote_ids.update(
					remote_id
					for (remote_id,) in frappe.db.sql(
						f"""SELECT remote_id FROM `tab{staging_doctype}`
						   WHERE external_sap_configuration = %s AND remote_id LIKE %s""",
						(configuration_name, id_pattern.format(jdt=jdt)),
					)
				)
			if not remote_ids:
				continue
			# Re-posting needs these rows pending; a re-stage that found them unchanged leaves them synced.
			frappe.db.sql(
				f"""UPDATE `tab{staging_doctype}` SET last_synced_on = NULL
				   WHERE external_sap_configuration = %s AND remote_id IN %s""",
				(configuration_name, tuple(remote_ids)),
			)
			frappe.db.commit()
			sync_mapping(row_name, remote_ids=remote_ids)
			frappe.db.commit()
	except Exception:
		frappe.db.rollback()
		frappe.log_error(
			title=f"fix_mistyped_party_control_accounts: re-post failed for {company}"[:140],
			message=frappe.get_traceback(with_context=False),
		)
