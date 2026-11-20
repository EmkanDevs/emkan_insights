import frappe

# Purchase Receipt and Delivery Note are named from DocEntry, but their ledger
# mappings used DocNum, so ledger rows pointed at vouchers that do not exist.
MAPPINGS = ("SAP Stock Purchase Receipt Detail", "SAP Stock Delivery Detail")


def execute():
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	for name in MAPPINGS:
		if not frappe.db.exists("SAP Doctype Mapping", name):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping"))
		if rules.get("voucher_no") == "DocNum":
			rules["voucher_no"] = "DocEntry"
			frappe.db.set_value("SAP Doctype Mapping", name, "field_mapping", frappe.as_json(rules), update_modified=False)
	fix_transfer_vouchers()
	enable_stock_reconciliation_ledger()


TRANSFER_MAPPINGS = ("SAP Stock Transfer Detail", "SAP Stock Transfer Receipt Detail")


def fix_transfer_vouchers():
	"""Stock Entry transfers are named transfer:<DocEntry>, not by DocNum."""
	for name in TRANSFER_MAPPINGS:
		if not frappe.db.exists("SAP Doctype Mapping", name):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping"))
		rules["voucher_no"] = {
			"fieldname": "DocEntry", "transform": "stock_entry_voucher",
			"transform_config": {"prefix": "transfer:"},
		}
		frappe.db.set_value("SAP Doctype Mapping", name, "field_mapping", frappe.as_json(rules), update_modified=False)


def enable_stock_reconciliation_ledger():
	"""Stock Reconciliations are named posting:<DocumentEntry>; post their variance."""
	name = "SAP Stock Posting Detail"
	if not frappe.db.exists("SAP Doctype Mapping", name):
		return
	rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", name, "field_mapping"))
	rules["voucher_no"] = {
		"fieldname": "DocumentEntry", "transform": "stock_entry_voucher",
		"transform_config": {"prefix": "posting:"},
	}
	rules["actual_qty"] = "Variance"
	rules["incoming_rate"] = "Price"
	frappe.db.set_value("SAP Doctype Mapping", name, {
		"field_mapping": frappe.as_json(rules), "enabled": 1, "fetch_limit": 0, "fetch_only": 0,
	}, update_modified=False)
