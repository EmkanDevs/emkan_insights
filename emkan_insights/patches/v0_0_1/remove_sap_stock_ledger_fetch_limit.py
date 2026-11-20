import frappe

# Ledger review-source patches created these mappings with fetch_limit=20.
# Keep the incremental date fields so large fetches can run in date windows.
# A cap leaves most Stock Entry / Purchase Receipt documents without ledger rows.
STOCK_LEDGER_MAPPINGS = (
	"SAP Stock Delivery Detail",
	"SAP Stock Goods Issue Detail",
	"SAP Stock Goods Receipt Detail",
	"SAP Stock Purchase Receipt Detail",
	"SAP Stock Transfer Detail",
	"SAP Stock Transfer Receipt Detail",
)


def execute():
	if not frappe.db.table_exists("SAP Doctype Mapping"):
		return
	for name in STOCK_LEDGER_MAPPINGS:
		if frappe.db.exists("SAP Doctype Mapping", name):
			frappe.db.set_value("SAP Doctype Mapping", name, {
				"fetch_limit": 0,
				"fetch_only": 0,
				"full_snapshot_sync": 0,
				"creation_date_filter_field": "CreationDate",
				"date_filter_field": "UpdateDate",
			}, update_modified=False)
