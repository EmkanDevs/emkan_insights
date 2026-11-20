import frappe

from emkan_insights.sap.review_mappings import STOCK_DOCUMENT_LEDGER_SOURCES

SNAPSHOT_SOURCES = {"SAP Stock Opening Balance Detail"}
CANCELLED_RULE = {"fieldname": "Cancelled", "transform": "sap_cancelled"}
LEDGER_MAPPINGS_FOR_EVERY_CONFIGURATION = (
	*STOCK_DOCUMENT_LEDGER_SOURCES,
	"SAP Stock Posting Detail",
)


def execute():
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	# The ledger definitions now carry SAP stock values; their fields come from a later patch.
	from emkan_insights.patches.v0_0_1.map_sap_stock_ledger_values import add_value_fields

	add_value_fields()
	create_stock_document_ledger_mappings()
	mark_cancelled_stock_ledger_lines()
	cancel_purchase_receipt_cancellation_documents()
	add_ledger_mappings_to_configurations()


def create_stock_document_ledger_mappings():
	"""Invoices, credit notes and returns also move stock in SAP."""
	for name, (endpoint, prefix, definition) in STOCK_DOCUMENT_LEDGER_SOURCES.items():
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
			# Opening balances have no creation or update date to fetch by.
			"full_snapshot_sync": int(name in SNAPSHOT_SOURCES),
			"creation_date_filter_field": None if name in SNAPSHOT_SOURCES else "CreationDate",
			"date_filter_field": None if name in SNAPSHOT_SOURCES else "UpdateDate",
			"fetch_workers": 4,
			"field_mapping": frappe.as_json(definition["field_mapping"]),
		}
		if frappe.db.exists("SAP Doctype Mapping", name):
			frappe.db.set_value("SAP Doctype Mapping", name, values, update_modified=False)
		else:
			frappe.get_doc({"doctype": "SAP Doctype Mapping", "mapping_name": name, **values}).insert(
				ignore_permissions=True
			)


def mark_cancelled_stock_ledger_lines():
	for name in frappe.get_all(
		"SAP Doctype Mapping", filters={"erp_doctype": "Stock Ledger Entry"}, pluck="name"
	):
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping") or "{}")
		if not rules or rules.get("is_cancelled") == CANCELLED_RULE:
			continue
		rules["is_cancelled"] = CANCELLED_RULE
		frappe.db.set_value(
			"SAP Doctype Mapping", name, "field_mapping", frappe.as_json(rules), update_modified=False
		)


def cancel_purchase_receipt_cancellation_documents():
	"""SAP cancels a Goods Receipt PO by posting a reversing document (CancelStatus csCancellation)."""
	name = "SAP Purchase Receipt"
	if not frappe.db.exists("SAP Doctype Mapping", name):
		return
	rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping"))
	rule = rules.get("docstatus") or {}
	conditions = (rule.get("transform_config") or {}).get("conditions") or []
	cancellation = {"when": {"CancelStatus": "csCancellation"}, "value": 2}
	if rule.get("transform") != "conditional_value" or cancellation in conditions:
		return
	conditions.insert(0, cancellation)
	frappe.db.set_value(
		"SAP Doctype Mapping", name, "field_mapping", frappe.as_json(rules), update_modified=False
	)


def add_ledger_mappings_to_configurations():
	for configuration in frappe.get_all("External SAP Configuration", pluck="name"):
		existing = set(frappe.get_all(
			"External Site Configuration CT",
			filters={"parent": configuration, "parentfield": "mappings"},
			pluck="sap_mapping",
		))
		missing = [name for name in LEDGER_MAPPINGS_FOR_EVERY_CONFIGURATION if name not in existing]
		if not missing:
			continue
		doc = frappe.get_doc("External SAP Configuration", configuration)
		for name in missing:
			doc.append("mappings", {
				"ref_doctype": "Stock Ledger Entry",
				"exported_doctype": "External Stock Ledger Entry",
				"sap_mapping": name,
				"abbr_required": 1,
			})
		doc.flags.ignore_validate = True
		doc.save(ignore_permissions=True)
