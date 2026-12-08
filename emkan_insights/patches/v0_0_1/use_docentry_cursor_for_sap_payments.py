import frappe

# SAP payments have no update date and are never deleted or edited after posting; the only
# later change is a cancellation. Fetch payments above the highest staged DocEntry, and
# refetch the cancelled ones each run (services.RECHECK_FILTERS), instead of all of them.
PAYMENT_MAPPINGS = (
	"SAP Payment Entry Incoming",
	"SAP Payment Entry Outgoing",
	"SAP Payment Incoming Detail",
	"SAP Payment Outgoing Detail",
	"SAP Payment Incoming Allocation Detail",
	"SAP Payment Outgoing Allocation Detail",
)


def execute():
	frappe.reload_doc("sap", "doctype", "sap_doctype_mapping")
	for name in PAYMENT_MAPPINGS:
		if frappe.db.exists("SAP Doctype Mapping", name):
			frappe.db.set_value("SAP Doctype Mapping", name, {
				"full_snapshot_sync": 0,
				"cursor_field": "DocEntry",
				"cursor_overlap": 50,
			}, update_modified=False)
