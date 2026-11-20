"""Name SAP sales stages by their stage name.

Each SAP company numbers its sales stages from 1, and Sales Stage has no company, so
naming them by SAP's SequenceNo made every company overwrite stages 1, 2 and 3 with its
own. Emkan's stage 1 "Quotation" was lost to the other companies' "Assigned", and its
opportunity could not find its stage. ERPNext names Sales Stage by stage_name, so the
mapping now does the same: companies that share a stage name share the stage.

Stages already named by number are renamed to their stage name (merged when that stage
exists), and the staged SAP stages are marked for resync so missing names are created.
"""

import json

import frappe

MAPPING = "SAP Sales Stage"


def execute():
	if not frappe.db.exists("SAP Doctype Mapping", MAPPING):
		return
	rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", MAPPING, "field_mapping") or "{}")
	if rules.get("name") != "Name":
		rules["name"] = "Name"
		frappe.db.set_value(
			"SAP Doctype Mapping", MAPPING, "field_mapping", json.dumps(rules, indent=2),
			update_modified=False,
		)
	for name, stage_name in frappe.get_all("Sales Stage", fields=["name", "stage_name"], as_list=True):
		if stage_name and name != stage_name:
			frappe.rename_doc(
				"Sales Stage", name, stage_name,
				merge=bool(frappe.db.exists("Sales Stage", stage_name)), force=True,
			)
	if frappe.db.has_column("External Sales Stage", "last_synced_on"):
		frappe.db.sql("update `tabExternal Sales Stage` set last_synced_on = null")
