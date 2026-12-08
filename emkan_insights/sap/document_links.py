"""Links between SAP documents, as ERPNext keeps them on each item row:
Supplier Quotation -> Purchase Order -> Purchase Receipt -> Purchase Invoice, and
Quotation -> Sales Order -> Delivery Note -> Sales Invoice, and
Inventory Transfer Request (Material Request) -> Stock Transfer (Stock Entry).

SAP keeps the document a line was copied from on the line (BaseType, BaseEntry, BaseLine).
``transforms.sap_base_document_link`` turns that into the ERPNext link and row link. The
Material Request -> Purchase Order and Purchase Receipt -> Purchase Invoice links have
their own rules (``purchase_order_request_link``, ``purchase_invoice_receipt_link``).

Documents already loaded get their links when fetched again, and the order statuses
(received, billed) are then recalculated: ``enqueue_refetch``.
"""

from __future__ import annotations

import frappe

SUPPLIER_QUOTATION = 540000006
PURCHASE_ORDER = 22
GOODS_RECEIPT = 20
SALES_QUOTATION = 23
SALES_ORDER = 17
DELIVERY = 15
TRANSFER_REQUEST = 1250000001


def _link(base_type: int, doctype: str, item_doctype: str, part: str, through: tuple = (), name_prefix: str = "") -> dict:
	config = {"base_type": base_type, "doctype": doctype, "item_doctype": item_doctype, "part": part}
	if name_prefix:
		config["name_prefix"] = name_prefix
	if through:
		config["through"] = list(through)
	return {"fieldname": "BaseEntry", "transform": "sap_base_document_link", "transform_config": config}


def _order_links(document_field: str, row_field: str, through: tuple = ()) -> dict:
	return {
		document_field: _link(PURCHASE_ORDER, "Purchase Order", "Purchase Order Item", "document", through),
		row_field: _link(PURCHASE_ORDER, "Purchase Order", "Purchase Order Item", "row", through),
	}


# Mapping -> item row rules.
LINK_MAPPINGS = {
	"SAP Purchase Order": {
		"supplier_quotation": _link(SUPPLIER_QUOTATION, "Supplier Quotation", "Supplier Quotation Item", "document"),
		"supplier_quotation_item": _link(SUPPLIER_QUOTATION, "Supplier Quotation", "Supplier Quotation Item", "row"),
	},
	"SAP Purchase Receipt": _order_links("purchase_order", "purchase_order_item"),
	# An invoice copied from a goods receipt carries the receipt's order too, as in ERPNext.
	"SAP Purchase Invoice": _order_links("purchase_order", "po_detail", through=(GOODS_RECEIPT,)),
	"SAP Purchase Down Payment": _order_links("purchase_order", "po_detail"),
	"SAP Sales Order": {
		"prevdoc_docname": _link(SALES_QUOTATION, "Quotation", "Quotation Item", "document"),
		"quotation_item": _link(SALES_QUOTATION, "Quotation", "Quotation Item", "row"),
	},
	"SAP Delivery Note": {
		"against_sales_order": _link(SALES_ORDER, "Sales Order", "Sales Order Item", "document"),
		"so_detail": _link(SALES_ORDER, "Sales Order", "Sales Order Item", "row"),
	},
	# An invoice copied from a delivery carries the delivery's order too, as in ERPNext.
	"SAP Sales Invoice": {
		"sales_order": _link(SALES_ORDER, "Sales Order", "Sales Order Item", "document", (DELIVERY,)),
		"so_detail": _link(SALES_ORDER, "Sales Order", "Sales Order Item", "row", (DELIVERY,)),
		"delivery_note": _link(DELIVERY, "Delivery Note", "Delivery Note Item", "document"),
		"dn_detail": _link(DELIVERY, "Delivery Note", "Delivery Note Item", "row"),
	},
	# Transfer requests are staged as "transfer_request:<DocEntry>" Material Requests.
	"SAP Stock Entry Transfer": {
		"material_request": _link(
			TRANSFER_REQUEST, "Material Request", "Material Request Item", "document", name_prefix="transfer_request:"
		),
		"material_request_item": _link(
			TRANSFER_REQUEST, "Material Request", "Material Request Item", "row", name_prefix="transfer_request:"
		),
	},
}

PURCHASE_MAPPINGS = ["SAP Purchase Order", "SAP Purchase Receipt", "SAP Purchase Invoice", "SAP Purchase Down Payment"]
SALES_MAPPINGS = ["SAP Sales Order", "SAP Delivery Note", "SAP Sales Invoice"]
STOCK_MAPPINGS = ["SAP Stock Entry Transfer"]


def set_link_mapping_rules() -> list[str]:
	changed = []
	for mapping, link_rules in LINK_MAPPINGS.items():
		if not frappe.db.exists("SAP Doctype Mapping", mapping):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", mapping, "field_mapping") or "{}")
		items = (rules.get("items") or {}).get("mapping")
		if not isinstance(items, dict):
			continue
		if any(items.get(field) != rule for field, rule in link_rules.items()):
			items.update(link_rules)
			frappe.db.set_value(
				"SAP Doctype Mapping", mapping, "field_mapping", frappe.as_json(rules), update_modified=False
			)
			changed.append(mapping)
	return changed


def update_purchase_status(companies: list[str] | None = None) -> dict:
	"""Received and billed quantities and percentages on SAP orders and receipts.

	ERPNext's controllers keep these when documents are submitted; SAP documents are
	written directly, so they are recalculated from the linked rows here. Only submitted
	receipts and invoices count, as in ERPNext.
	"""
	from emkan_insights.sap.document_cancellation import sap_companies

	companies = companies or sap_companies()
	if not companies:
		return {}
	values = {"companies": companies}
	statements = {
		"order rows received": """update `tabPurchase Order Item` poi
			join `tabPurchase Order` po on po.name = poi.parent
			left join (
				select pri.purchase_order_item,
					# SAP receipt rows carry no stock_qty; it is qty times the conversion factor.
					sum(pri.qty * if(ifnull(pri.conversion_factor, 0) = 0, 1, pri.conversion_factor)) stock_qty
				from `tabPurchase Receipt Item` pri join `tabPurchase Receipt` pr on pr.name = pri.parent
				where pr.docstatus = 1 and pr.company in %(companies)s and ifnull(pri.purchase_order_item, '') != ''
				group by pri.purchase_order_item
			) r on r.purchase_order_item = poi.name
			set poi.received_qty = ifnull(r.stock_qty, 0) / if(ifnull(poi.conversion_factor, 0) = 0, 1, poi.conversion_factor)
			where po.company in %(companies)s
			and not poi.received_qty <=> ifnull(r.stock_qty, 0) / if(ifnull(poi.conversion_factor, 0) = 0, 1, poi.conversion_factor)""",
		"order rows billed": """update `tabPurchase Order Item` poi
			join `tabPurchase Order` po on po.name = poi.parent
			left join (
				select pii.po_detail, sum(pii.amount) amount
				from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi on pi.name = pii.parent
				where pi.docstatus = 1 and pi.company in %(companies)s and ifnull(pii.po_detail, '') != ''
				group by pii.po_detail
			) b on b.po_detail = poi.name
			set poi.billed_amt = ifnull(b.amount, 0)
			where po.company in %(companies)s and not poi.billed_amt <=> ifnull(b.amount, 0)""",
		"receipt rows billed": """update `tabPurchase Receipt Item` pri
			join `tabPurchase Receipt` pr on pr.name = pri.parent
			left join (
				select pii.pr_detail, sum(pii.amount) amount
				from `tabPurchase Invoice Item` pii join `tabPurchase Invoice` pi on pi.name = pii.parent
				where pi.docstatus = 1 and pi.company in %(companies)s and ifnull(pii.pr_detail, '') != ''
				group by pii.pr_detail
			) b on b.pr_detail = pri.name
			set pri.billed_amt = ifnull(b.amount, 0)
			where pr.company in %(companies)s and not pri.billed_amt <=> ifnull(b.amount, 0)""",
		"order percentages": """update `tabPurchase Order` po
			join (
				select parent,
					least(100, ifnull(sum(least(received_qty, qty)) / nullif(sum(qty), 0) * 100, 0)) per_received,
					least(100, ifnull(sum(least(billed_amt, amount)) / nullif(sum(amount), 0) * 100, 0)) per_billed
				from `tabPurchase Order Item` group by parent
			) t on t.parent = po.name
			set po.per_received = t.per_received, po.per_billed = t.per_billed
			where po.company in %(companies)s
			and (not po.per_received <=> t.per_received or not po.per_billed <=> t.per_billed)""",
		"receipt percentages": """update `tabPurchase Receipt` pr
			join (
				select parent, least(100, ifnull(sum(least(billed_amt, amount)) / nullif(sum(amount), 0) * 100, 0)) per_billed
				from `tabPurchase Receipt Item` group by parent
			) t on t.parent = pr.name
			set pr.per_billed = t.per_billed
			where pr.company in %(companies)s and not pr.per_billed <=> t.per_billed""",
		"order status": """update `tabPurchase Order` po
			set po.status = case
				when po.docstatus = 2 then 'Cancelled'
				when po.docstatus = 0 then 'Draft'
				when po.status in ('Closed', 'On Hold', 'Delivered') then po.status
				when po.per_received >= 100 and po.per_billed >= 100 then 'Completed'
				when po.per_received >= 100 then 'To Bill'
				when po.per_billed >= 100 then 'To Receive'
				else 'To Receive and Bill' end
			where po.company in %(companies)s""",
		"receipt status": """update `tabPurchase Receipt` pr
			set pr.status = case
				when pr.docstatus = 2 then 'Cancelled'
				when pr.docstatus = 0 then 'Draft'
				when pr.is_return then 'Return'
				when pr.status = 'Closed' then 'Closed'
				when pr.per_billed >= 100 then 'Completed'
				else 'To Bill' end
			where pr.company in %(companies)s""",
	}
	result = {}
	for label, statement in statements.items():
		frappe.db.sql(statement, values)
		result[label] = frappe.db.sql("select row_count()")[0][0]
	return result



def update_sales_status(companies: list[str] | None = None) -> dict:
	"""Delivered and billed quantities and percentages on SAP sales orders and deliveries.

	As for purchases: ERPNext's controllers keep these on submit, SAP documents are written
	directly, so they are recalculated from submitted linked rows.
	"""
	from emkan_insights.sap.document_cancellation import sap_companies

	companies = companies or sap_companies()
	if not companies:
		return {}
	values = {"companies": companies}
	statements = {
		"order rows delivered": """update `tabSales Order Item` soi
			join `tabSales Order` so on so.name = soi.parent
			left join (
				select so_detail, sum(stock_qty) stock_qty from (
					select dni.so_detail,
						dni.qty * if(ifnull(dni.conversion_factor, 0) = 0, 1, dni.conversion_factor) stock_qty
					from `tabDelivery Note Item` dni join `tabDelivery Note` dn on dn.name = dni.parent
					where dn.docstatus = 1 and dn.company in %(companies)s and ifnull(dni.so_detail, '') != ''
					union all
					# A SAP A/R invoice not copied from a delivery issues the stock itself, like an
					# ERPNext invoice with Update Stock.
					select sii.so_detail,
						sii.qty * if(ifnull(sii.conversion_factor, 0) = 0, 1, sii.conversion_factor)
					from `tabSales Invoice Item` sii join `tabSales Invoice` si on si.name = sii.parent
					where si.docstatus = 1 and si.company in %(companies)s and ifnull(sii.so_detail, '') != ''
					and ifnull(sii.dn_detail, '') = ''
				) moved group by so_detail
			) d on d.so_detail = soi.name
			set soi.delivered_qty = ifnull(d.stock_qty, 0) / if(ifnull(soi.conversion_factor, 0) = 0, 1, soi.conversion_factor)
			where so.company in %(companies)s
			and not soi.delivered_qty <=> ifnull(d.stock_qty, 0) / if(ifnull(soi.conversion_factor, 0) = 0, 1, soi.conversion_factor)""",
		"order rows billed": """update `tabSales Order Item` soi
			join `tabSales Order` so on so.name = soi.parent
			left join (
				select sii.so_detail, sum(sii.amount) amount
				from `tabSales Invoice Item` sii join `tabSales Invoice` si on si.name = sii.parent
				where si.docstatus = 1 and si.company in %(companies)s and ifnull(sii.so_detail, '') != ''
				group by sii.so_detail
			) b on b.so_detail = soi.name
			set soi.billed_amt = ifnull(b.amount, 0)
			where so.company in %(companies)s and not soi.billed_amt <=> ifnull(b.amount, 0)""",
		"delivery rows billed": """update `tabDelivery Note Item` dni
			join `tabDelivery Note` dn on dn.name = dni.parent
			left join (
				select sii.dn_detail, sum(sii.amount) amount
				from `tabSales Invoice Item` sii join `tabSales Invoice` si on si.name = sii.parent
				where si.docstatus = 1 and si.company in %(companies)s and ifnull(sii.dn_detail, '') != ''
				group by sii.dn_detail
			) b on b.dn_detail = dni.name
			set dni.billed_amt = ifnull(b.amount, 0)
			where dn.company in %(companies)s and not dni.billed_amt <=> ifnull(b.amount, 0)""",
		# Only stock items are delivered. An order without one needs no delivery: ERPNext's
		# Skip Delivery Note, so its status follows billing alone.
		"order percentages": """update `tabSales Order` so
			join (
				select soi.parent,
					least(100, ifnull(
						sum(if(item.is_stock_item, least(soi.delivered_qty, soi.qty), 0))
						/ nullif(sum(if(item.is_stock_item, soi.qty, 0)), 0) * 100, 0)) per_delivered,
					least(100, ifnull(sum(least(soi.billed_amt, soi.amount)) / nullif(sum(soi.amount), 0) * 100, 0)) per_billed,
					max(ifnull(item.is_stock_item, 0)) = 0 skip_delivery_note
				from `tabSales Order Item` soi left join `tabItem` item on item.name = soi.item_code
				group by soi.parent
			) t on t.parent = so.name
			set so.per_delivered = t.per_delivered, so.per_billed = t.per_billed,
				so.skip_delivery_note = t.skip_delivery_note
			where so.company in %(companies)s
			and (not so.per_delivered <=> t.per_delivered or not so.per_billed <=> t.per_billed
				or not so.skip_delivery_note <=> t.skip_delivery_note)""",
		"delivery percentages": """update `tabDelivery Note` dn
			join (
				select parent, least(100, ifnull(sum(least(billed_amt, amount)) / nullif(sum(amount), 0) * 100, 0)) per_billed
				from `tabDelivery Note Item` group by parent
			) t on t.parent = dn.name
			set dn.per_billed = t.per_billed
			where dn.company in %(companies)s and not dn.per_billed <=> t.per_billed""",
		"order status": """update `tabSales Order` so
			set so.status = case
				when so.docstatus = 2 then 'Cancelled'
				when so.docstatus = 0 then 'Draft'
				when so.status in ('Closed', 'On Hold') then so.status
				when (so.per_delivered >= 100 or so.skip_delivery_note) and so.per_billed >= 100 then 'Completed'
				when so.per_delivered >= 100 or so.skip_delivery_note then 'To Bill'
				when so.per_billed >= 100 then 'To Deliver'
				else 'To Deliver and Bill' end,
			so.delivery_status = case
				when so.skip_delivery_note then 'Not Applicable'
				when so.per_delivered >= 100 then 'Fully Delivered'
				when so.per_delivered > 0 then 'Partly Delivered'
				else 'Not Delivered' end,
			so.billing_status = case
				when so.per_billed >= 100 then 'Fully Billed'
				when so.per_billed > 0 then 'Partly Billed'
				else 'Not Billed' end
			where so.company in %(companies)s""",
		"delivery status": """update `tabDelivery Note` dn
			set dn.status = case
				when dn.docstatus = 2 then 'Cancelled'
				when dn.docstatus = 0 then 'Draft'
				when dn.is_return then 'Return'
				when dn.status = 'Closed' then 'Closed'
				when dn.per_billed >= 100 then 'Completed'
				else 'To Bill' end
			where dn.company in %(companies)s""",
	}
	result = {}
	for label, statement in statements.items():
		frappe.db.sql(statement, values)
		result[label] = frappe.db.sql("select row_count()")[0][0]
	return result


def update_material_request_status(companies: list[str] | None = None) -> dict:
	"""Ordered (or transferred) and received quantities, percentages and status of SAP
	Material Requests, as ERPNext keeps them (status_updater "Material Request").

	A purchase request is ordered by Purchase Order rows linked to it, and received by the
	Purchase Receipt rows of those order rows. A transfer request is ordered (transferred)
	by Stock Entry rows linked to it. Only submitted documents count.
	"""
	from emkan_insights.sap.document_cancellation import sap_companies

	companies = companies or sap_companies()
	if not companies:
		return {}
	values = {"companies": companies}
	stock = "{qty} * if(ifnull({cf}, 0) = 0, 1, {cf})"
	statements = {
		"rows ordered": f"""update `tabMaterial Request Item` mri
			join `tabMaterial Request` mr on mr.name = mri.parent
			left join (
				select material_request_item, sum(stock_qty) stock_qty from (
					select poi.material_request_item, {stock.format(qty="poi.qty", cf="poi.conversion_factor")} stock_qty
					from `tabPurchase Order Item` poi join `tabPurchase Order` po on po.name = poi.parent
					where po.docstatus = 1 and po.company in %(companies)s and ifnull(poi.material_request_item, '') != ''
					union all
					select sed.material_request_item, {stock.format(qty="sed.qty", cf="sed.conversion_factor")}
					from `tabStock Entry Detail` sed join `tabStock Entry` se on se.name = sed.parent
					where se.docstatus = 1 and se.company in %(companies)s and ifnull(sed.material_request_item, '') != ''
				) linked group by material_request_item
			) o on o.material_request_item = mri.name
			set mri.ordered_qty = ifnull(o.stock_qty, 0) / if(ifnull(mri.conversion_factor, 0) = 0, 1, mri.conversion_factor)
			where mr.company in %(companies)s
			and not mri.ordered_qty <=> ifnull(o.stock_qty, 0) / if(ifnull(mri.conversion_factor, 0) = 0, 1, mri.conversion_factor)""",
		"rows received": f"""update `tabMaterial Request Item` mri
			join `tabMaterial Request` mr on mr.name = mri.parent
			left join (
				select poi.material_request_item, sum({stock.format(qty="pri.qty", cf="pri.conversion_factor")}) stock_qty
				from `tabPurchase Receipt Item` pri
				join `tabPurchase Receipt` pr on pr.name = pri.parent
				join `tabPurchase Order Item` poi on poi.name = pri.purchase_order_item
				where pr.docstatus = 1 and pr.company in %(companies)s and ifnull(poi.material_request_item, '') != ''
				group by poi.material_request_item
			) r on r.material_request_item = mri.name
			set mri.received_qty = ifnull(r.stock_qty, 0) / if(ifnull(mri.conversion_factor, 0) = 0, 1, mri.conversion_factor)
			where mr.company in %(companies)s
			and not mri.received_qty <=> ifnull(r.stock_qty, 0) / if(ifnull(mri.conversion_factor, 0) = 0, 1, mri.conversion_factor)""",
		"percentages": """update `tabMaterial Request` mr
			join (
				select parent,
					least(100, ifnull(sum(least(ordered_qty, qty)) / nullif(sum(qty), 0) * 100, 0)) per_ordered,
					least(100, ifnull(sum(least(received_qty, qty)) / nullif(sum(qty), 0) * 100, 0)) per_received
				from `tabMaterial Request Item` group by parent
			) t on t.parent = mr.name
			set mr.per_ordered = t.per_ordered, mr.per_received = t.per_received
			where mr.company in %(companies)s
			and (not mr.per_ordered <=> t.per_ordered or not mr.per_received <=> t.per_received)""",
		# ERPNext applies the last matching rule, so the partial states come first here.
		"status": """update `tabMaterial Request` mr
			set mr.status = case
				when mr.docstatus = 2 then 'Cancelled'
				when mr.docstatus = 0 then 'Draft'
				when mr.status = 'Stopped' then 'Stopped'
				when mr.material_request_type = 'Material Transfer' then case
					when mr.per_ordered > 0 and mr.per_ordered < 100 then 'Partially Received'
					when mr.per_ordered >= 100 then 'Transferred'
					else 'Pending' end
				when mr.per_ordered > 0 and mr.per_ordered < 100 then 'Partially Ordered'
				when mr.material_request_type = 'Purchase' and mr.per_received > 0 and mr.per_received < 100 then 'Partially Received'
				when mr.material_request_type = 'Purchase' and mr.per_received >= 100 then 'Received'
				when mr.per_ordered >= 100 and mr.material_request_type = 'Material Issue' then 'Issued'
				when mr.per_ordered >= 100 then 'Ordered'
				else 'Pending' end
			where mr.company in %(companies)s""",
	}
	result = {}
	for label, statement in statements.items():
		frappe.db.sql(statement, values)
		result[label] = frappe.db.sql("select row_count()")[0][0]
	return result

def refetch_documents(configurations: list[str] | None = None, mappings: list[str] | None = None) -> dict:
	"""Fetch the staged documents again so they get their links, then statuses."""
	from emkan_insights.sap.document_taxes import refetch_staged

	set_link_mapping_rules()
	frappe.db.commit()
	# Order matters: a link is set only when the document it points to is in ERPNext.
	result = refetch_staged(configurations, mappings or list(LINK_MAPPINGS), "SAP Link Refetch")
	result["purchase_status"] = update_purchase_status()
	result["sales_status"] = update_sales_status()
	result["material_request_status"] = update_material_request_status()
	frappe.db.commit()
	return result


def enqueue_refetch(configurations: list[str] | None = None, mappings: list[str] | None = None) -> str:
	job = frappe.enqueue(
		"emkan_insights.sap.document_links.refetch_documents",
		queue="long",
		timeout=8 * 60 * 60,
		job_id="sap_document_link_refetch",
		deduplicate=True,
		configurations=configurations,
		mappings=mappings,
	)
	return job.id if job else "already queued"
