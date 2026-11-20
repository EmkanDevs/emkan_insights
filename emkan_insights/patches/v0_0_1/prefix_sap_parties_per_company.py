"""Name SAP customers and suppliers per company.

Each SAP company database numbers its partners from C0001 and V00001, so the same code
is a different partner in each company (Samif's C0001 is not Saad Ali's C0001). Where
partners were imported without the company prefix, the first company to sync a code
owned the record and every other company's documents and ledgers pointed at it.

Both partner mappings now require the prefix. A partner that only one configuration
staged is renamed to the prefixed name with its links. A code that several
configurations staged is one record holding several companies' data; it is left alone
and listed in the Error Log: resyncing each company's documents points them at that
company's prefixed partner, after which the shared record can be removed.
"""

import frappe

from emkan_insights.sap.prefix_rename import prefix_names

PARTY_MAPPINGS = {
	"SAP Customer": ("Customer", "External Customer"),
	"SAP Supplier": ("Supplier", "External Supplier"),
}


def execute():
	for mapping, (doctype, staging) in PARTY_MAPPINGS.items():
		if frappe.db.exists("SAP Doctype Mapping", mapping):
			prefix_parties(mapping, doctype, staging)


def prefix_parties(mapping: str, doctype: str, staging: str) -> None:
	frappe.db.set_value("SAP Doctype Mapping", mapping, "abbr_required", 1, update_modified=False)
	frappe.db.set_value(
		"External Site Configuration CT", {"sap_mapping": mapping}, "abbr_required", 1, update_modified=False
	)
	staged_by = {}
	for code, configuration in frappe.get_all(
		staging, fields=["remote_id", "external_sap_configuration"], as_list=True, limit_page_length=0,
	):
		staged_by.setdefault(str(code), set()).add(configuration)
	shared = sorted(
		code for code, configurations in staged_by.items()
		if len(configurations) > 1 and frappe.db.exists(doctype, code)
	)
	for configuration, company in frappe.get_all(
		"External SAP Configuration", fields=["name", "company"], as_list=True
	):
		codes = [code for code, configurations in staged_by.items() if configurations == {configuration}]
		prefix_names(doctype, codes, f"{frappe.get_cached_value('Company', company, 'abbr')}-")
	if shared:
		frappe.log_error(
			title=f"SAP {doctype.lower()}s shared by several companies",
			message=f"These {doctype} codes were staged by more than one SAP company and still name "
			"one shared record. Resync each company's documents so they point at the prefixed "
			f"{doctype}, then remove the shared record:\n" + ", ".join(shared),
		)
