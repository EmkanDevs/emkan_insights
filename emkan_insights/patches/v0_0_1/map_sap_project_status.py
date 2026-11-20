"""Set Project status from SAP.

SAP Projects carry no status, only Active, and the mapping left ERPNext's status empty.
An active SAP project is Open; SAP marks a finished project inactive, so it is Completed.

Projects imported before the Project mapping required the company prefix (Samif) are
renamed to the prefixed name the mapping and the ledgers use; where a resync already
created the prefixed Project, the old one is merged into it.
"""

import json

import frappe


STATUS_RULE = {
	"fieldname": "Active",
	"transform": "value_map",
	"transform_config": {"mapping": {"tYES": "Open", "tNO": "Completed"}, "strict": True},
}


def execute():
	if not frappe.db.exists("SAP Doctype Mapping", "SAP Project"):
		return
	prefix_imported_projects()
	rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", "SAP Project", "field_mapping") or "{}")
	if rules.get("status") != STATUS_RULE:
		rules["status"] = STATUS_RULE
		frappe.db.set_value(
			"SAP Doctype Mapping", "SAP Project", "field_mapping", json.dumps(rules, indent=2),
			update_modified=False,
		)
	# Projects already imported: is_active holds SAP's Active flag.
	frappe.db.sql(
		"""update `tabProject` set status = if(is_active = 'No', 'Completed', 'Open')
		where ifnull(status, '') = '' and name in (
			select remote_id from `tabExternal Project`
			union select concat(c.abbr, '-', p.remote_id) from `tabExternal Project` p
			join `tabExternal SAP Configuration` s on s.name = p.external_sap_configuration
			join `tabCompany` c on c.name = s.company
		)"""
	)


def prefix_imported_projects():
	from emkan_insights.sap.prefix_rename import prefix_names

	for configuration, company in frappe.get_all(
		"External SAP Configuration", fields=["name", "company"], as_list=True
	):
		if not frappe.db.exists("External Site Configuration CT", {
			"parent": configuration, "parentfield": "mappings",
			"sap_mapping": "SAP Project", "abbr_required": 1,
		}):
			continue
		abbr = frappe.get_cached_value("Company", company, "abbr")
		codes = [str(code) for code in frappe.get_all(
			"External Project", filters={"external_sap_configuration": configuration},
			pluck="remote_id", limit_page_length=0,
		)]
		own = set(frappe.get_all(
			"Project", filters={"name": ["in", codes], "company": company}, pluck="name", limit_page_length=0,
		)) if codes else set()
		prefix_names("Project", sorted(own), f"{abbr}-")
