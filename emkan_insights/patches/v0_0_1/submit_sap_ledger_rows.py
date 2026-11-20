"""Mark SAP stock and payment ledger rows as submitted and give stock rows a posting time.

The bulk sync inserted Stock Ledger Entry and Payment Ledger Entry rows as drafts
(docstatus 0) and left Stock Ledger Entry posting_time and posting_datetime empty.
ERPNext's Stock Ledger report filters on posting_datetime, so it showed nothing.
SAP stock documents have no posting time, so the day starts at midnight.
"""

import frappe


def execute():
	frappe.db.sql(
		"""update `tabStock Ledger Entry`
		set docstatus = 1,
			posting_time = ifnull(posting_time, '00:00:00'),
			posting_datetime = timestamp(posting_date, ifnull(posting_time, '00:00:00'))
		where docstatus = 0 or posting_datetime is null"""
	)
	frappe.db.sql("update `tabPayment Ledger Entry` set docstatus = 1 where docstatus = 0")
