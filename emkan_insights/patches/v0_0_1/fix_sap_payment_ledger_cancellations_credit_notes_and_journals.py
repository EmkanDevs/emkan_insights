"""Fix Payment Ledger Entry gaps found reconciling Petro V against SAP's A/P and A/R accounts.

1. SAP cancels an invoice by posting a second invoice (CancelStatus csCancellation). It was loaded
   as an active positive invoice; it is now delinked together with the invoice it cancels.
2. Purchase credit notes had no Payment Ledger Entry source.
3. Manual journal lines posted to a customer or supplier had no Payment Ledger Entry source.

The staged rows hold already-mapped values, so after this patch refetch these mappings once:
synchronize_sap_doctype("Payment Ledger Entry", <configuration>, from_date="2000-01-01", to_date=today)
"""

import json
from pathlib import Path

import frappe

from emkan_insights.sap.review_mappings import REVIEW_MAPPINGS

INVOICE_MAPPINGS = (
	"SAP Payment Purchase Invoice Detail",
	"SAP Payment Purchase Down Payment Detail",
	"SAP Payment Sales Invoice Detail",
)
NEW_MAPPINGS = (
	"SAP Payment Purchase Credit Note Detail",
	"SAP Payment Journal Party Detail",
)


def execute():
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	for name in INVOICE_MAPPINGS:
		if not frappe.db.exists("SAP Doctype Mapping", name):
			continue
		doc = frappe.get_doc("SAP Doctype Mapping", name)
		mapping = frappe.parse_json(doc.field_mapping or "{}")
		mapping["delinked"] = REVIEW_MAPPINGS[name]["field_mapping"]["delinked"]
		doc.field_mapping = json.dumps(mapping, ensure_ascii=False, indent=2)
		doc.save(ignore_permissions=True)

	catalog = {
		entry["name"]: entry
		for entry in json.loads(Path(frappe.get_app_path("emkan_insights", "sap", "mapping_catalog.json")).read_text())
	}
	for name in NEW_MAPPINGS:
		entry = {**catalog[name], "field_mapping": json.dumps(catalog[name]["field_mapping"], ensure_ascii=False, indent=2)}
		if frappe.db.exists("SAP Doctype Mapping", name):
			doc = frappe.get_doc("SAP Doctype Mapping", name)
			doc.update(entry)
			doc.save(ignore_permissions=True)
		else:
			doc = frappe.get_doc({"doctype": "SAP Doctype Mapping", **entry})
			doc.flags.ignore_validate = True
			doc.insert(ignore_permissions=True)

	# Saving a configuration adds rows for mappings it does not list yet.
	for name in frappe.get_all("External SAP Configuration", pluck="name"):
		frappe.get_doc("External SAP Configuration", name).save(ignore_permissions=True)
