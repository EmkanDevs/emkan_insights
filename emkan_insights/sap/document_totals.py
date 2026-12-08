"""Totals and derived fields of SAP transaction documents.

SAP documents are written straight to the tables, so the values ERPNext's controllers
compute on save stay empty: item stock quantity, base and net amounts, the header's total
quantity, totals, net, base and rounded totals, amount in words, invoice outstanding and
status, and stock entry values. ``update_document_totals`` fills them from what SAP sent:
item quantities and amounts, the header discount, grand total (DocTotal) and exchange
rate, the Payment Ledger (outstanding) and the Stock Ledger (stock entry values).

Run: ``bench --site <site> execute emkan_insights.sap.document_totals.enqueue_update``
"""

from __future__ import annotations

import frappe
from frappe.utils import money_in_words

# Buying and selling documents -> item table.
TRANSACTIONS = {
	"Supplier Quotation": "Supplier Quotation Item",
	"Purchase Order": "Purchase Order Item",
	"Purchase Receipt": "Purchase Receipt Item",
	"Purchase Invoice": "Purchase Invoice Item",
	"Quotation": "Quotation Item",
	"Sales Order": "Sales Order Item",
	"Delivery Note": "Delivery Note Item",
	"Sales Invoice": "Sales Invoice Item",
}
TAX_TABLES = {
	"Supplier Quotation": "Purchase Taxes and Charges", "Purchase Order": "Purchase Taxes and Charges",
	"Purchase Receipt": "Purchase Taxes and Charges", "Purchase Invoice": "Purchase Taxes and Charges",
	"Quotation": "Sales Taxes and Charges", "Sales Order": "Sales Taxes and Charges",
	"Delivery Note": "Sales Taxes and Charges", "Sales Invoice": "Sales Taxes and Charges",
}
# Mappings that load SAP's VAT total (VatSum) into total_taxes_and_charges (document_taxes).
VAT_TOTAL_DOCTYPES = {"Sales Invoice", "Delivery Note", "Purchase Invoice", "Purchase Receipt"}
# Staged invoices: the Payment Ledger points at them.
INVOICE_STAGING = {"Sales Invoice": "External Sales Invoice", "Purchase Invoice": "External Purchase Invoice"}
DOCTYPES = [*TRANSACTIONS, "Material Request", "Stock Entry"]

RATE = "if(ifnull(p.conversion_rate, 0) = 0, 1, p.conversion_rate)"
FACTOR = "if(ifnull(c.conversion_factor, 0) = 0, 1, c.conversion_factor)"


def _fields(doctype: str) -> set[str]:
	return {field.fieldname for field in frappe.get_meta(doctype).fields}


def _scope(alias: str, since: str | None) -> str:
	condition = f"{alias}.company in %(companies)s"
	if since:
		condition += f" and {alias}.modified >= %(since)s"
	return condition


def _item_master_fields(child: str) -> list[str]:
	"""UOM, conversion factor, stock quantity and names from the Item, where empty."""
	fields = _fields(child)
	sets = []
	if "conversion_factor" in fields:
		sets.append(f"c.conversion_factor = {FACTOR}")
	if "stock_uom" in fields:
		sets.append("c.stock_uom = if(ifnull(c.stock_uom, '') = '', item.stock_uom, c.stock_uom)")
	if "uom" in fields:
		# A multi-table update may read the old stock_uom, so it falls back to the Item too.
		stock_uom = "if(ifnull(c.stock_uom, '') = '', item.stock_uom, c.stock_uom)" if "stock_uom" in fields else "item.stock_uom"
		sets.append(f"c.uom = if(ifnull(c.uom, '') = '', {stock_uom}, c.uom)")
	if "stock_qty" in fields:
		sets.append(f"c.stock_qty = c.qty * {FACTOR}")
	if "transfer_qty" in fields:
		sets.append(f"c.transfer_qty = c.qty * {FACTOR}")
	for name in ("item_name", "description"):
		if name in fields:
			sets.append(f"c.{name} = if(ifnull(c.{name}, '') = '', item.item_name, c.{name})")
	return sets


def _transaction_statements(doctype: str, child: str, since: str | None) -> dict[str, str]:
	head = _fields(doctype)
	items = _fields(child)
	scope = _scope("p", since)
	statements = {
		f"{doctype}: item quantities": f"""update `tab{child}` c
			join `tab{doctype}` p on p.name = c.parent
			left join `tabItem` item on item.name = c.item_code
			set {", ".join(_item_master_fields(child))}
			where {scope}""",
	}
	net = "t.amount - ifnull(p.discount_amount, 0)" if "discount_amount" in head else "t.amount"
	statements[f"{doctype}: totals"] = f"""update `tab{doctype}` p
		join (select parent, sum(qty) qty, sum(amount) amount from `tab{child}` group by parent) t on t.parent = p.name
		set p.total_qty = t.qty, p.total = t.amount, p.base_total = t.amount * {RATE},
			p.net_total = {net}, p.base_net_total = ({net}) * {RATE}
		where {scope}"""
	# ERPNext spreads the header discount over the rows' net amounts.
	net_amount = "c.amount * if(ifnull(p.total, 0) = 0, 1, p.net_total / p.total)"
	item_sets = [
		f"c.base_rate = c.rate * {RATE}", f"c.base_amount = c.amount * {RATE}",
		f"c.net_amount = {net_amount}",
		f"c.net_rate = if(ifnull(c.qty, 0) = 0, c.rate, {net_amount} / c.qty)",
		f"c.base_net_amount = {net_amount} * {RATE}",
		f"c.base_net_rate = if(ifnull(c.qty, 0) = 0, c.rate, {net_amount} / c.qty) * {RATE}",
	]
	statements[f"{doctype}: item amounts"] = f"""update `tab{child}` c
		join `tab{doctype}` p on p.name = c.parent
		set {", ".join(s for s in item_sets if s.split(" = ")[0][2:] in items)}
		where {scope}"""
	# An order or quotation has no VAT total from SAP: its VAT is the gap between SAP's
	# grand total and the net total. Invoices, receipts and deliveries carry SAP's VatSum.
	taxes = TAX_TABLES[doctype]
	if doctype not in VAT_TOTAL_DOCTYPES:
		statements[f"{doctype}: taxes without rows"] = f"""update `tab{doctype}` p
		set p.total_taxes_and_charges = greatest(ifnull(p.grand_total, 0) - p.net_total, 0),
			p.base_total_taxes_and_charges = greatest(ifnull(p.grand_total, 0) - p.net_total, 0) * {RATE}
		where {scope} and ifnull(p.grand_total, 0) != 0
		and not exists (select 1 from `tab{taxes}` x where x.parent = p.name and x.parenttype = %(doctype)s)"""
	grand_sets = [
		"p.grand_total = if(ifnull(p.grand_total, 0) = 0, p.net_total + ifnull(p.total_taxes_and_charges, 0), p.grand_total)",
		f"p.base_grand_total = p.grand_total * {RATE}",
		"p.rounded_total = p.grand_total", "p.base_rounded_total = p.grand_total * " + RATE,
		"p.rounding_adjustment = 0", "p.base_rounding_adjustment = 0",
		"p.price_list_currency = if(ifnull(p.price_list_currency, '') = '', p.currency, p.price_list_currency)",
		f"p.plc_conversion_rate = if(ifnull(p.plc_conversion_rate, 0) = 0, {RATE}, p.plc_conversion_rate)",
	]
	statements[f"{doctype}: grand totals"] = f"""update `tab{doctype}` p
		set {", ".join(s for s in grand_sets if s.split(" = ")[0][2:] in head)}
		where {scope}"""
	return statements


def _invoice_statements(doctype: str, since: str | None) -> dict[str, str]:
	"""Advance (down payments drawn) and status, as ERPNext does for invoices. The
	outstanding comes from SAP (mapping rule ``sap_outstanding``)."""
	scope = _scope("p", since)
	# Overdue follows the date, so every invoice's status is refreshed.
	status_scope = _scope("p", None)
	return {
		# SAP lowers an invoice's DocTotal and VatSum by the down payments drawn on it; ERPNext
		# keeps such amounts as the invoice's advance.
		f"{doctype}: advance": f"""update `tab{doctype}` p
			set p.total_advance = if(p.net_total + ifnull(p.total_taxes_and_charges, 0) - p.grand_total > 0.01,
				p.net_total + ifnull(p.total_taxes_and_charges, 0) - p.grand_total, 0)
			where {scope} and ifnull(p.grand_total, 0) != 0""",
		f"{doctype}: status": f"""update `tab{doctype}` p
			set p.status = case
				when p.docstatus = 2 then 'Cancelled'
				when p.docstatus = 0 then 'Draft'
				when p.is_return then 'Return'
				when p.outstanding_amount <= 0 then 'Paid'
				when p.outstanding_amount < p.grand_total and p.due_date < curdate() then 'Overdue'
				when p.due_date < curdate() then 'Overdue'
				when p.outstanding_amount < p.grand_total then 'Partly Paid'
				else 'Unpaid' end
			where {status_scope}""",
	}


def _material_request_statements(since: str | None) -> dict[str, str]:
	return {
		"Material Request: item quantities": f"""update `tabMaterial Request Item` c
			join `tabMaterial Request` p on p.name = c.parent
			left join `tabItem` item on item.name = c.item_code
			set {", ".join(_item_master_fields("Material Request Item"))}
			where {_scope("p", since)}""",
	}


def _stock_entry_statements(since: str | None) -> dict[str, str]:
	"""Row values from the Stock Ledger: the SAP line number is the row position less one."""
	scope = _scope("p", since)
	return {
		"Stock Entry: item quantities": f"""update `tabStock Entry Detail` c
			join `tabStock Entry` p on p.name = c.parent
			left join `tabItem` item on item.name = c.item_code
			set {", ".join(_item_master_fields("Stock Entry Detail"))}
			where {scope}""",
		"Stock Entry: item values": f"""update `tabStock Entry Detail` c
			join `tabStock Entry` p on p.name = c.parent
			join (
				select voucher_no, voucher_detail_no, item_code,
					sum(if(actual_qty < 0, -stock_value_difference, 0)) outgoing,
					sum(if(actual_qty > 0, stock_value_difference, 0)) incoming
				from `tabStock Ledger Entry`
				where voucher_type = 'Stock Entry' and is_cancelled = 0 and company in %(companies)s
				group by voucher_no, voucher_detail_no, item_code
			) sle on sle.voucher_no = c.parent and sle.voucher_detail_no = cast(c.idx - 1 as char)
				and sle.item_code = c.item_code
			set c.basic_amount = if(ifnull(c.s_warehouse, '') != '', sle.outgoing, sle.incoming),
				c.amount = if(ifnull(c.s_warehouse, '') != '', sle.outgoing, sle.incoming),
				c.basic_rate = if(ifnull(c.transfer_qty, 0) = 0, 0,
					if(ifnull(c.s_warehouse, '') != '', sle.outgoing, sle.incoming) / c.transfer_qty),
				c.valuation_rate = if(ifnull(c.transfer_qty, 0) = 0, 0,
					if(ifnull(c.s_warehouse, '') != '', sle.outgoing, sle.incoming) / c.transfer_qty)
			where {scope}""",
		"Stock Entry: totals": f"""update `tabStock Entry` p
			join (
				select parent,
					sum(if(ifnull(s_warehouse, '') != '', amount, 0)) outgoing,
					sum(if(ifnull(t_warehouse, '') != '', amount, 0)) incoming,
					sum(amount) amount
				from `tabStock Entry Detail` group by parent
			) t on t.parent = p.name
			set p.total_outgoing_value = t.outgoing, p.total_incoming_value = t.incoming,
				p.value_difference = t.incoming - t.outgoing, p.total_amount = t.amount
			where {scope}""",
	}


def statements_for(doctype: str, since: str | None = None) -> dict[str, str]:
	if doctype in TRANSACTIONS:
		statements = _transaction_statements(doctype, TRANSACTIONS[doctype], since)
		if doctype in INVOICE_STAGING:
			statements.update(_invoice_statements(doctype, since))
		return statements
	if doctype == "Material Request":
		return _material_request_statements(since)
	if doctype == "Stock Entry":
		return _stock_entry_statements(since)
	return {}


def set_amounts_in_words(doctype: str, companies: list[str], since: str | None = None) -> int:
	"""Amount in words of each document, written in groups of documents with the same words."""
	if "in_words" not in _fields(doctype):
		return 0
	rows = frappe.db.sql(
		f"""select p.name, p.grand_total, p.currency, p.base_grand_total, company.default_currency,
			p.in_words, p.base_in_words
		from `tab{doctype}` p join `tabCompany` company on company.name = p.company
		where {_scope("p", since)}""",
		{"companies": companies, "since": since},
	)
	words_cache: dict = {}
	groups: dict[tuple[str, str], list[str]] = {}
	for name, grand_total, currency, base_grand_total, company_currency, in_words, base_in_words in rows:
		key = (grand_total or 0, currency, base_grand_total or 0, company_currency)
		if key not in words_cache:
			words_cache[key] = (
				money_in_words(grand_total or 0, currency),
				money_in_words(base_grand_total or 0, company_currency),
			)
		if words_cache[key] != (in_words, base_in_words):
			groups.setdefault(words_cache[key], []).append(name)
	changed = 0
	for (words, base_words), names in groups.items():
		for start in range(0, len(names), 1000):
			chunk = names[start:start + 1000]
			frappe.db.sql(
				f"update `tab{doctype}` set in_words = %s, base_in_words = %s where name in %s",
				(words, base_words, chunk),
			)
			changed += len(chunk)
	return changed


def update_document_totals(
	companies: list[str] | None = None, doctypes: list[str] | None = None, since: str | None = None,
) -> dict:
	"""Fill totals of SAP documents. ``since`` limits it to documents written after then."""
	from emkan_insights.sap.document_cancellation import sap_companies

	companies = companies or sap_companies()
	if not companies:
		return {}
	result = {}
	for doctype in doctypes or DOCTYPES:
		for label, statement in statements_for(doctype, since).items():
			frappe.db.sql(statement, {
				"companies": companies, "since": since, "doctype": doctype,
				"staging": INVOICE_STAGING.get(doctype),
			})
			result[label] = frappe.db.sql("select row_count()")[0][0]
		if doctype in TRANSACTIONS:
			result[f"{doctype}: amounts in words"] = set_amounts_in_words(doctype, companies, since)
		frappe.db.commit()
	return result


STAGING = {
	"Sales Invoice": "External Sales Invoice", "Purchase Invoice": "External Purchase Invoice",
	"Purchase Receipt": "External Purchase Receipt", "Delivery Note": "External Delivery Note",
}


def restore_sap_discounts(companies: list[str]) -> dict:
	"""Put SAP's own discount (TotalDiscount, kept in the staged document) back on documents
	whose discount an earlier version of this module derived from the totals."""
	result = {}
	for doctype, staging in STAGING.items():
		frappe.db.sql(
			f"""update `tab{doctype}` p
			join `tabCompany` company on company.name = p.company
			join `tabExternal SAP Configuration` cfg on cfg.company = p.company
			join `tab{staging}` s on s.external_sap_configuration = cfg.name
				and concat(company.abbr, '-', s.remote_id) = p.name
			set p.discount_amount = ifnull(json_value(s.json, '$.discount_amount'), 0)
			where p.company in %(companies)s and s.json != ''
			and not p.discount_amount <=> ifnull(json_value(s.json, '$.discount_amount'), 0)""",
			{"companies": companies},
		)
		result[doctype] = frappe.db.sql("select row_count()")[0][0]
	frappe.db.commit()
	return result


OUTSTANDING_RULE = {"transform": "sap_outstanding"}
OUTSTANDING_MAPPINGS = {
	"SAP Sales Invoice": "Invoices", "SAP Purchase Invoice": "PurchaseInvoices",
	"SAP Purchase Down Payment": "PurchaseDownPayments",
}


def set_outstanding_mapping_rules() -> list[str]:
	changed = []
	for mapping in OUTSTANDING_MAPPINGS:
		if not frappe.db.exists("SAP Doctype Mapping", mapping):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", mapping, "field_mapping") or "{}")
		if rules and rules.get("outstanding_amount") != OUTSTANDING_RULE:
			rules["outstanding_amount"] = OUTSTANDING_RULE
			frappe.db.set_value(
				"SAP Doctype Mapping", mapping, "field_mapping", frappe.as_json(rules), update_modified=False
			)
			changed.append(mapping)
	return changed


def refresh_outstanding_from_sap(configurations: list[str] | None = None) -> dict:
	"""Outstanding of every loaded SAP invoice from SAP (DocTotal - PaidToDate), reading only
	those fields, then invoice statuses. Documents loaded before the outstanding rule."""
	from emkan_insights.sap.services.client import SAPB1Client
	from emkan_insights.sap.services.transforms import sap_outstanding

	set_outstanding_mapping_rules()
	configurations = configurations or frappe.get_all("External SAP Configuration", pluck="name", order_by="name")
	result = {}
	for configuration in configurations:
		company = frappe.db.get_value("External SAP Configuration", configuration, "company")
		abbr = frappe.get_cached_value("Company", company, "abbr")
		client = SAPB1Client.from_configuration(configuration)
		for mapping, entity in OUTSTANDING_MAPPINGS.items():
			doctype = frappe.db.get_value("SAP Doctype Mapping", mapping, "erp_doctype")
			prefix = frappe.db.get_value("SAP Doctype Mapping", mapping, "sap_id_prefix") or ""
			rows = client.fetch_all(entity, params={
				"$select": "DocEntry,DocCurrency,DocTotal,DocTotalFc,PaidToDate,PaidToDateFC",
			})
			changed = 0
			for row in rows:
				name = f"{abbr}-{prefix}{row['DocEntry']}"
				outstanding = sap_outstanding({"source": row, "company": company})
				frappe.db.sql(
					f"""update `tab{doctype}` set outstanding_amount = %s
					where name = %s and company = %s and not outstanding_amount <=> %s""",
					(outstanding, name, company, outstanding),
				)
				changed += frappe.db.sql("select row_count()")[0][0]
			frappe.db.commit()
			result[f"{configuration}|{mapping}"] = {"sap": len(rows), "changed": changed}
		result[f"{configuration}|status"] = update_document_totals([company], list(INVOICE_STAGING))
	return result


def update_invoice_status(companies: list[str]) -> dict:
	"""Status of every SAP invoice (Overdue moves with the date)."""
	result = {}
	for doctype in INVOICE_STAGING:
		statement = _invoice_statements(doctype, None)[f"{doctype}: status"]
		frappe.db.sql(statement, {"companies": companies})
		result[doctype] = frappe.db.sql("select row_count()")[0][0]
	return result


def after_sync(erp_doctype: str, company: str, since) -> dict:
	"""What a SAP sync of erp_doctype changes: totals of the documents it wrote (since),
	then the statuses that depend on them."""
	from emkan_insights.sap import document_links

	result = {}
	if erp_doctype in DOCTYPES:
		result["totals"] = update_document_totals([company], [erp_doctype], since=str(since))
	if erp_doctype in {"Purchase Order", "Purchase Receipt", "Purchase Invoice"}:
		result["purchase_status"] = document_links.update_purchase_status([company])
	if erp_doctype in {"Sales Order", "Delivery Note", "Sales Invoice"}:
		result["sales_status"] = document_links.update_sales_status([company])
	if erp_doctype in {"Material Request", "Purchase Order", "Purchase Receipt", "Stock Entry"}:
		result["material_request_status"] = document_links.update_material_request_status([company])
	return result


def enqueue_update(companies: list[str] | None = None, doctypes: list[str] | None = None) -> str:
	job = frappe.enqueue(
		"emkan_insights.sap.document_totals.update_document_totals",
		queue="long",
		timeout=4 * 60 * 60,
		job_id="sap_document_totals",
		deduplicate=True,
		companies=companies,
		doctypes=doctypes,
	)
	return job.id if job else "already queued"
