"""Carry SAP's posted inventory value on Stock Ledger Entries.

The stock ledger mappings read StockInmPrice, which SAP leaves at 0, so every
ledger row had no value. They now keep the value SAP posted for each line in
``sap_stock_value``; ``emkan_insights.sap.stock_valuation`` turns it into the
ERPNext valuation fields.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from emkan_insights.sap.review_mappings import (
	REVIEW_MAPPINGS,
	STOCK_REVALUATION_MAPPING,
	STOCK_REVALUATION_SOURCE,
)

VALUE_FIELDS = ("sap_stock_value", "has_sap_stock_value")
# sap_base_line came from an earlier draft of this patch on test-backup.
REPLACED_FIELDS = ("incoming_rate", "sap_base_line", *VALUE_FIELDS)


def execute():
	add_value_fields()
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	create_revaluation_mapping()
	add_revaluation_to_configurations()
	update_mappings()
	clear_unvalued_rows()
	set_costing_mode()


def add_value_fields():
	create_custom_fields(
		{
			"Stock Ledger Entry": [
				{
					"fieldname": "sap_stock_value",
					"label": "SAP Stock Value",
					"fieldtype": "Currency",
					"options": "Company:company:default_currency",
					"insert_after": "stock_value_difference",
					"read_only": 1,
					"no_copy": 1,
					"description": "Inventory value SAP posted for this line.",
				},
				{
					"fieldname": "has_sap_stock_value",
					"label": "Has SAP Stock Value",
					"fieldtype": "Check",
					"insert_after": "sap_stock_value",
					"read_only": 1,
					"no_copy": 1,
				},
			],
			"External SAP Configuration": [
				{
					"fieldname": "sap_item_cost_per_warehouse",
					"label": "SAP Item Cost per Warehouse",
					"fieldtype": "Check",
					"insert_after": "company",
					"description": "SAP keeps a moving average per item and warehouse, not per item.",
				},
			],
		},
		update=True,
	)


def update_mappings():
	for name in frappe.get_all("SAP Doctype Mapping", filters={"erp_doctype": "Stock Ledger Entry"}, pluck="name"):
		definition = (REVIEW_MAPPINGS.get(name) or {}).get("field_mapping")
		if definition is None:
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping") or "{}")
		if not rules:
			continue
		updated = {key: value for key, value in rules.items() if key not in REPLACED_FIELDS}
		updated.update({key: definition[key] for key in VALUE_FIELDS if key in definition})
		if updated != rules:
			frappe.db.set_value(
				"SAP Doctype Mapping", name, "field_mapping", frappe.as_json(updated), update_modified=False
			)


def create_revaluation_mapping():
	endpoint, prefix, definition = STOCK_REVALUATION_SOURCE
	values = {
		"enabled": 1,
		"sap_doctype": endpoint,
		"erp_doctype": "Stock Ledger Entry",
		"external_doctype": "External Stock Ledger Entry",
		"source_array_field": definition["source_array"],
		"sap_id_field": definition["sap_id_field"],
		"sap_id_prefix": prefix,
		"fetch_limit": 0,
		"fetch_only": 0,
		"full_snapshot_sync": 0,
		"creation_date_filter_field": "CreationDate",
		"date_filter_field": "UpdateDate",
		"fetch_workers": 1,
		"abbr_required": 1,
		"field_mapping": frappe.as_json(definition["field_mapping"]),
	}
	if frappe.db.exists("SAP Doctype Mapping", STOCK_REVALUATION_MAPPING):
		frappe.db.set_value("SAP Doctype Mapping", STOCK_REVALUATION_MAPPING, values, update_modified=False)
	else:
		frappe.get_doc(
			{"doctype": "SAP Doctype Mapping", "mapping_name": STOCK_REVALUATION_MAPPING, **values}
		).insert(ignore_permissions=True)


def add_revaluation_to_configurations():
	for configuration in frappe.get_all("External SAP Configuration", pluck="name"):
		if frappe.db.exists(
			"External Site Configuration CT",
			{"parent": configuration, "parentfield": "mappings", "sap_mapping": STOCK_REVALUATION_MAPPING},
		):
			continue
		doc = frappe.get_doc("External SAP Configuration", configuration)
		doc.append("mappings", {
			"ref_doctype": "Stock Ledger Entry",
			"exported_doctype": "External Stock Ledger Entry",
			"sap_mapping": STOCK_REVALUATION_MAPPING,
			"abbr_required": 1,
		})
		doc.flags.ignore_validate = True
		doc.save(ignore_permissions=True)


def clear_unvalued_rows():
	"""Goods issue lines fetched while their line total was mapped keep no SAP value."""
	frappe.db.sql(
		"""update `tabStock Ledger Entry` set sap_stock_value = 0, has_sap_stock_value = 0
		where has_sap_stock_value = 1 and name like %s""",
		"%goods-out:%",
	)


def set_costing_mode():
	"""Read each company's SAP costing mode; a company SAP cannot be reached keeps its setting."""
	from emkan_insights.sap.stock_valuation import detect_cost_per_warehouse

	for configuration in frappe.get_all("External SAP Configuration", pluck="name"):
		try:
			mode = detect_cost_per_warehouse(configuration)
		except Exception:
			frappe.log_error(title=f"SAP costing mode not read: {configuration}"[:140])
			continue
		if mode is not None:
			frappe.db.set_value(
				"External SAP Configuration", configuration, "sap_item_cost_per_warehouse", int(mode),
				update_modified=False,
			)
