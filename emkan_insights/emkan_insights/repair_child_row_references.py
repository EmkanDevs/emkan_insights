"""Repair child-row references copied from another ERPNext site without the company prefix.

Copied child rows are named with the company prefix (CPC-e2snlqf2v6) when their parent
DocType is prefixed, but fields that point at them (purchase_order_item, so_detail...)
kept the source site's bare name until external_data_bulk_insert prefixed them too.
This fixes rows already synced: a reference is changed only when it points at no row
now and the prefixed name is a row of the same company.

Dry run (counts only):
	bench --site <site> execute emkan_insights.emkan_insights.repair_child_row_references.run
Apply:
	bench --site <site> execute emkan_insights.emkan_insights.repair_child_row_references.run --kwargs "{'apply': True}"
"""

from __future__ import annotations

import frappe

# Reference field -> the child DocType whose row it names.
REFERENCED_ROW_DOCTYPES = {
	"so_detail": "Sales Order Item",
	"sales_order_item": "Sales Order Item",
	"dn_detail": "Delivery Note Item",
	"delivery_note_item": "Delivery Note Item",
	"si_detail": "Sales Invoice Item",
	"sales_invoice_item": "Sales Invoice Item",
	"po_detail": "Purchase Order Item",
	"purchase_order_item": "Purchase Order Item",
	"pr_detail": "Purchase Receipt Item",
	"purchase_receipt_item": "Purchase Receipt Item",
	"purchase_invoice_item": "Purchase Invoice Item",
	"material_request_item": "Material Request Item",
	"quotation_item": "Quotation Item",
	"supplier_quotation_item": "Supplier Quotation Item",
	"ste_detail": "Stock Entry Detail",
}

# Child tables of the transactions the ERPNext sync copies.
CHILD_DOCTYPES = (
	"Sales Order Item", "Delivery Note Item", "Sales Invoice Item", "Quotation Item",
	"Purchase Order Item", "Purchase Receipt Item", "Purchase Invoice Item",
	"Material Request Item", "Supplier Quotation Item", "Stock Entry Detail",
)


def run(apply: bool = False) -> dict:
	result = {}
	for child_doctype in CHILD_DOCTYPES:
		meta = frappe.get_meta(child_doctype)
		parents = frappe.get_all(
			"DocField", filters={"fieldtype": "Table", "options": child_doctype}, pluck="parent", distinct=True,
		)
		for fieldname, referenced in REFERENCED_ROW_DOCTYPES.items():
			if not meta.has_field(fieldname):
				continue
			for parent_doctype in parents:
				if not frappe.get_meta(parent_doctype).has_field("company"):
					continue
				count = _repair(child_doctype, parent_doctype, fieldname, referenced, apply)
				if count:
					result[f"{child_doctype}.{fieldname} ({parent_doctype})"] = count
	if apply:
		frappe.db.commit()
	return {"applied": apply, "rows": result, "total": sum(result.values())}


def _repair(child_doctype: str, parent_doctype: str, fieldname: str, referenced: str, apply: bool) -> int:
	# The referenced row must belong to a document of the same company.
	referenced_parent = _parent_doctypes(referenced)
	condition = f"""
		from `tab{child_doctype}` child
		join `tab{parent_doctype}` doc on doc.name = child.parent
		join `tabCompany` company on company.name = doc.company
		join `tab{referenced}` target on target.name = concat(company.abbr, '-', child.`{fieldname}`)
		left join `tab{referenced}` current on current.name = child.`{fieldname}`
		where child.parenttype = %(parent_doctype)s
			and ifnull(child.`{fieldname}`, '') != ''
			and current.name is null
			and target.parenttype in %(referenced_parents)s
			and exists (
				select 1 from {" union all select 1 from ".join(
					f"`tab{doctype}` owner where owner.name = target.parent and owner.company = doc.company"
					for doctype in referenced_parent
				)}
			)
	"""
	values = {"parent_doctype": parent_doctype, "referenced_parents": tuple(referenced_parent)}
	if not apply:
		return frappe.db.sql(f"select count(*) {condition}", values)[0][0]
	frappe.db.sql(
		f"update `tab{child_doctype}` fix join (select child.name, concat(company.abbr, '-', child.`{fieldname}`) value "
		f"{condition}) found on found.name = fix.name set fix.`{fieldname}` = found.value",
		values,
	)
	return frappe.db.sql("select row_count()")[0][0]


def _parent_doctypes(child_doctype: str) -> list[str]:
	return [
		doctype for doctype in frappe.get_all(
			"DocField", filters={"fieldtype": "Table", "options": child_doctype}, pluck="parent", distinct=True,
		)
		if frappe.get_meta(doctype).has_field("company")
	]
