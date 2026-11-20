"""Set the ERPNext account type of SAP accounts from the SAP account Category."""

import json

import frappe

# Applies to every SAP AccountType.
CATEGORY_MAP = {
	"-32": "Cost of Goods Sold",
	"-39": "Depreciation",
}

# Applies only to at_Other accounts, and only when the ERPNext account has no type yet.
OTHER_CATEGORY_MAP = {
	"-1": {"default": "Cash", "bank": "Bank", "bank_name_words": ["bank"]},
	"-2": "Current Asset",
	"-5": "Current Asset",
	"-6": "Current Asset",
	"-7": "Current Asset",
	"-9": "Fixed Asset",
	"-11": "Current Asset",
	"-12": "Capital Work in Progress",
	"-14": "Current Liability",
	"-15": "Current Liability",
	"-16": "Current Liability",
	"-17": "Tax",
	"-18": "Current Liability",
	"-19": "Current Liability",
	"-20": "Current Liability",
	"-21": "Current Liability",
	"-23": "Equity",
	"-24": "Equity",
	"-25": "Equity",
	"-26": "Equity",
	"-27": "Equity",
	"-28": "Equity",
	"-29": "Equity",
	"-37": "Expense Account",
	"-38": "Expense Account",
	"-40": "Expense Account",
	"-41": "Expense Account",
	"-42": "Income Account",
	"-43": "Income Account",
}


def execute():
	name = "SAP Account"
	if not frappe.db.exists("SAP Doctype Mapping", name):
		return
	doc = frappe.get_doc("SAP Doctype Mapping", name)
	mapping = frappe.parse_json(doc.field_mapping or "{}")
	mapping["account_type"] = {
		"fieldname": "AccountType",
		"transform": "sap_account_type",
		"transform_config": {"category_map": CATEGORY_MAP, "other_category_map": OTHER_CATEGORY_MAP},
	}
	doc.field_mapping = json.dumps(mapping, ensure_ascii=False, indent=2)
	doc.save(ignore_permissions=True)
