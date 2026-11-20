"""Put every SAP partner posting in the Payment Ledger.

- Suppliers of a configuration whose Supplier mapping requires the company prefix, but
  that were imported before it did (Emkan, Samif), are renamed to the prefixed name the
  ledger mappings look up. Without this every ledger row of those companies failed.
- The journal party mapping now also takes A/R credit notes, A/R down payments, and
  the partner lines of payments that no payment mapping covers (see
  ``review_mappings.JOURNAL_PARTY_TYPES``). Its JdtNum cursor only reaches newer
  journals, so older journals of these types need one run with a date window, which
  skips the cursor.
- Payment Ledger Entries synced before the company prefix (named ``outgoing:12``, not
  ``S-outgoing:12``) are renamed, or deleted where a resync already made the prefixed
  row, so a partner's balance is not counted twice.
- Payment allocations can point at receipts, payment advices, down payments, and
  credit notes through their SAP journal.
"""

import frappe

from emkan_insights.sap.review_mappings import REVIEW_MAPPINGS

JOURNAL_PARTY = "SAP Payment Journal Party Detail"
ALLOCATIONS = ("SAP Payment Incoming Allocation Detail", "SAP Payment Outgoing Allocation Detail")
REFERENCE_FIELDS = ("against_voucher_type", "against_voucher_no")


def execute():
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	prefix_imported_suppliers()
	prefix_legacy_ledger_rows()
	update_mappings()


def prefix_imported_suppliers():
	from emkan_insights.sap.prefix_rename import prefix_names

	for configuration, company in frappe.get_all(
		"External SAP Configuration", fields=["name", "company"], as_list=True
	):
		if not frappe.db.exists("External Site Configuration CT", {
			"parent": configuration, "parentfield": "mappings",
			"ref_doctype": "Supplier", "abbr_required": 1,
		}):
			continue
		abbr = frappe.get_cached_value("Company", company, "abbr")
		codes = [str(code) for code in frappe.get_all(
			"External Supplier", filters={"external_sap_configuration": configuration},
			pluck="remote_id", limit_page_length=0,
		)]
		# The unprefixed record is shared when another configuration imports suppliers unprefixed.
		unprefixed_configurations = [
			other for other in frappe.get_all("External SAP Configuration", pluck="name")
			if other != configuration and not frappe.db.exists("External Site Configuration CT", {
				"parent": other, "parentfield": "mappings", "ref_doctype": "Supplier", "abbr_required": 1,
			})
		]
		shared = set(frappe.get_all(
			"External Supplier",
			filters={"remote_id": ["in", codes], "external_sap_configuration": ["in", unprefixed_configurations]},
			pluck="remote_id", limit_page_length=0,
		)) if codes and unprefixed_configurations else set()
		prefix_names("Supplier", [code for code in codes if code not in shared], f"{abbr}-")


def prefix_legacy_ledger_rows():
	for configuration, company in frappe.get_all(
		"External SAP Configuration", fields=["name", "company"], as_list=True
	):
		if not frappe.db.exists("External Site Configuration CT", {
			"parent": configuration, "parentfield": "mappings",
			"ref_doctype": "Payment Ledger Entry", "abbr_required": 1,
		}):
			continue
		prefix = f"{frappe.get_cached_value('Company', company, 'abbr')}-"
		frappe.db.sql(
			"""delete legacy from `tabPayment Ledger Entry` legacy
			join `tabPayment Ledger Entry` current on current.name = concat(%(prefix)s, legacy.name)
			where legacy.company = %(company)s and legacy.name not like %(like)s""",
			{"prefix": prefix, "company": company, "like": f"{prefix}%"},
		)
		frappe.db.sql(
			"""update `tabPayment Ledger Entry` set name = concat(%(prefix)s, name)
			where company = %(company)s and name not like %(like)s""",
			{"prefix": prefix, "company": company, "like": f"{prefix}%"},
		)


def update_mappings():
	if frappe.db.exists("SAP Doctype Mapping", JOURNAL_PARTY):
		frappe.db.set_value(
			"SAP Doctype Mapping", JOURNAL_PARTY, "sap_filter",
			REVIEW_MAPPINGS[JOURNAL_PARTY]["sap_filter"], update_modified=False,
		)
	for name in ALLOCATIONS:
		if not frappe.db.exists("SAP Doctype Mapping", name):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping") or "{}")
		definition = REVIEW_MAPPINGS[name]["field_mapping"]
		for field in REFERENCE_FIELDS:
			rules[field] = definition[field]
		frappe.db.set_value(
			"SAP Doctype Mapping", name, "field_mapping", frappe.as_json(rules), update_modified=False
		)
