"""Docstatus of SAP documents and the cancelled flag on their GL rows.

SAP never deletes a posted document. Cancelling one keeps the original (Cancelled tYES,
CancelStatus csYes) and adds a second document (CancelStatus csCancellation) whose
journal reverses the original's. In ERPNext both are cancelled, and so are the GL rows
of both journals: the GL report then shows neither, and balances do not change because
the two journals offset each other.

The invoice mappings used SAP's ``Submitted`` flag for draft or submitted. That flag is
not about posting: every invoice SAP returns is posted (SAP keeps drafts separately), so
open and closed invoices loaded as drafts while their journals were in the GL.

``repair`` fixes documents loaded with the old rule. It reads only DocEntry and the
cancel status from SAP, so it does not refetch documents.

Run: ``bench --site <site> execute emkan_insights.sap.document_cancellation.repair``
"""

from __future__ import annotations

import frappe

DOCSTATUS_RULE = {
	"fieldname": "Cancelled",
	"transform": "conditional_value",
	"transform_config": {
		"conditions": [
			{"when": {"Cancelled": "tYES"}, "value": 2},
			{"when": {"CancelStatus": "csCancellation"}, "value": 2},
		],
		"default": 1,
	},
}

# Mapping -> (SAP entity, ERPNext DocType, staging prefix).
DOCUMENT_MAPPINGS = {
	"SAP Purchase Invoice": ("PurchaseInvoices", "Purchase Invoice", ""),
	"SAP Purchase Down Payment": ("PurchaseDownPayments", "Purchase Invoice", "down-payment:"),
	"SAP Sales Invoice": ("Invoices", "Sales Invoice", ""),
	"SAP Delivery Note": ("DeliveryNotes", "Delivery Note", ""),
	"SAP Purchase Receipt": ("PurchaseDeliveryNotes", "Purchase Receipt", ""),
	"SAP Supplier Quotation": ("PurchaseQuotations", "Supplier Quotation", ""),
}

# Voucher types whose GL rows follow the document's docstatus.
GL_VOUCHER_TYPES = (
	"Purchase Invoice", "Sales Invoice", "Purchase Receipt", "Delivery Note",
	"Payment Entry", "Stock Entry", "Journal Entry",
)


def set_mapping_rules() -> list[str]:
	changed = []
	for mapping in DOCUMENT_MAPPINGS:
		if not frappe.db.exists("SAP Doctype Mapping", mapping):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", mapping, "field_mapping") or "{}")
		if rules and rules.get("docstatus") != DOCSTATUS_RULE:
			rules["docstatus"] = DOCSTATUS_RULE
			frappe.db.set_value(
				"SAP Doctype Mapping", mapping, "field_mapping", frappe.as_json(rules), update_modified=False
			)
			changed.append(mapping)
	return changed


def sap_companies() -> list[str]:
	return sorted(set(frappe.get_all("External SAP Configuration", pluck="company")) - {None, ""})


def sync_gl_cancellation(companies: list[str] | None = None, voucher_types: list[str] | None = None) -> dict:
	"""GL rows count only for submitted documents.

	A draft has no GL rows, as in ERPNext: they are deleted. A cancelled document keeps
	its rows with is_cancelled ticked, and a submitted one keeps them live.

	A deleted row comes back on the next GL sync (``sync._recover_mislinked_gl_entries``
	resyncs staged rows with no GL Entry) and is deleted again here while its document is
	still a draft. Once the document is submitted, the row stays.

	voucher_types limits the pass to those documents, after a sync that changed only them.
	"""
	companies = companies or sap_companies()
	if not companies:
		return {}
	changed = {}
	for voucher_type in _voucher_types(GL_VOUCHER_TYPES, voucher_types):
		frappe.db.sql(
			f"""delete gl from `tabGL Entry` gl
			join `tab{voucher_type}` doc on doc.name = gl.voucher_no
			where gl.voucher_type = %(voucher_type)s and gl.company in %(companies)s
			and doc.docstatus = 0""",
			{"voucher_type": voucher_type, "companies": companies},
		)
		count = frappe.db.sql("select row_count()")[0][0]
		if count:
			changed[f"{voucher_type} draft rows deleted"] = count
		frappe.db.sql(
			f"""update `tabGL Entry` gl
			join `tab{voucher_type}` doc on doc.name = gl.voucher_no
			set gl.is_cancelled = if(doc.docstatus = 2, 1, 0)
			where gl.voucher_type = %(voucher_type)s and gl.company in %(companies)s
			and doc.docstatus in (1, 2) and gl.is_cancelled != if(doc.docstatus = 2, 1, 0)""",
			{"voucher_type": voucher_type, "companies": companies},
		)
		count = frappe.db.sql("select row_count()")[0][0]
		if count:
			changed[voucher_type] = count
	return changed


# The voucher subtype ERPNext writes on GL rows (AccountsController.get_voucher_subtype).
VOUCHER_SUBTYPE_SQL = {
	"Purchase Invoice": "if(doc.is_return, 'Debit Note', 'Purchase Invoice')",
	"Sales Invoice": "if(doc.is_return, 'Credit Note', if(doc.is_debit_note, 'Debit Note', 'Sales Invoice'))",
	"Purchase Receipt": "if(doc.is_return, 'Purchase Return', 'Purchase Receipt')",
	"Delivery Note": "if(doc.is_return, 'Sales Return', 'Delivery Note')",
	"Payment Entry": "doc.payment_type",
	"Stock Entry": "doc.stock_entry_type",
	"Journal Entry": "doc.voucher_type",
}


def _voucher_types(known, wanted: list[str] | None) -> list[str]:
	return list(known) if wanted is None else [voucher_type for voucher_type in known if voucher_type in wanted]


def sync_gl_voucher_subtype(companies: list[str] | None = None, voucher_types: list[str] | None = None) -> dict:
	"""Set the GL voucher subtype from the document, as ERPNext does.

	The SAP GL mapping loads SAP's journal type (OriginalJournal, such as ttAPInvoice).
	The staged row keeps that code, which ``relink_gl_to_documents`` reads.
	"""
	companies = companies or sap_companies()
	if not companies:
		return {}
	changed = {}
	for voucher_type in _voucher_types(VOUCHER_SUBTYPE_SQL, voucher_types):
		subtype = VOUCHER_SUBTYPE_SQL[voucher_type]
		frappe.db.sql(
			f"""update `tabGL Entry` gl
			join `tab{voucher_type}` doc on doc.name = gl.voucher_no
			set gl.voucher_subtype = {subtype}
			where gl.voucher_type = %(voucher_type)s and gl.company in %(companies)s
			and not gl.voucher_subtype <=> {subtype}""",
			{"voucher_type": voucher_type, "companies": companies},
		)
		count = frappe.db.sql("select row_count()")[0][0]
		if count:
			changed[voucher_type] = count
	return changed


def set_child_docstatus(doctype: str, companies: list[str]) -> None:
	"""Child rows carry their parent's docstatus."""
	for field in frappe.get_meta(doctype).get_table_fields():
		frappe.db.sql(
			f"""update `tab{field.options}` child
			join `tab{doctype}` doc on doc.name = child.parent
			set child.docstatus = doc.docstatus
			where child.parenttype = %(doctype)s and child.parentfield = %(field)s
			and doc.company in %(companies)s and child.docstatus != doc.docstatus""",
			{"doctype": doctype, "field": field.fieldname, "companies": companies},
		)


def relink_gl_to_documents(configuration: str, client=None) -> dict:
	"""Point GL rows that fell back to the Journal Entry at the document that posted them.

	A GL line goes to the posting document only if that document is in ERPNext when the
	line is synced; otherwise it falls back to the journal (a full load syncs journals
	before documents). The rows then miss the document's cancellation and drill-down.
	SAP keeps the posting document on the journal (OriginalJournal and Original). The staged
	GL row keeps OriginalJournal as voucher_subtype (the GL row gets ERPNext's subtype, see
	``sync_gl_voucher_subtype``); Original is read again here: JdtNum and Original only.
	"""
	from emkan_insights.sap.services.client import SAPB1Client
	from emkan_insights.sap.services.transforms import ORIGINAL_JOURNAL_VOUCHERS

	company = frappe.db.get_value("External SAP Configuration", configuration, "company")
	abbr = frappe.get_cached_value("Company", company, "abbr")
	prefixed = set(frappe.get_all(
		"External Site Configuration CT", filters={"parent": configuration, "abbr_required": 1}, pluck="ref_doctype",
	))
	subtypes = frappe.db.sql(
		"""select distinct json_unquote(json_extract(staged.json, '$.voucher_subtype')) as voucher_subtype
		from `tabExternal GL Entry` staged
		join `tabGL Entry` gl on gl.name = concat(%s, staged.remote_id)
		where staged.external_sap_configuration = %s and gl.voucher_type = 'Journal Entry'
		and staged.json != ''""",
		(f"{abbr}-" if "GL Entry" in prefixed else "", configuration),
	)
	subtypes = [(subtype,) for (subtype,) in subtypes if subtype in ORIGINAL_JOURNAL_VOUCHERS]
	client = client or SAPB1Client.from_configuration(configuration)
	result = {}
	for (subtype,) in subtypes:
		doctype, prefix = ORIGINAL_JOURNAL_VOUCHERS[subtype]
		name_prefix = f"{abbr}-{prefix}" if doctype in prefixed else prefix
		existing = set(frappe.get_all(
			doctype, filters={"company": company, "name": ["like", f"{name_prefix}%"]}, pluck="name", limit_page_length=0,
		))
		journals = client.fetch_all("JournalEntries", params={
			"$select": "JdtNum,Original", "$filter": f"OriginalJournal eq '{subtype}'",
		})
		gl_prefix = f"{abbr}-journal:" if "GL Entry" in prefixed else "journal:"
		moved = 0
		for index, journal in enumerate(journals, start=1):
			name = f"{name_prefix}{journal.get('Original')}"
			if not journal.get("Original") or name not in existing:
				continue
			frappe.db.sql(
				"""update `tabGL Entry` set voucher_type = %s, voucher_no = %s
				where name like %s and voucher_type = 'Journal Entry' and company = %s""",
				(doctype, name, f"{gl_prefix}{journal['JdtNum']}:%", company),
			)
			moved += frappe.db.sql("select row_count()")[0][0]
			if index % 2000 == 0:
				frappe.db.commit()
		frappe.db.commit()
		result[subtype] = moved
	return result


def repair(configurations: list[str] | None = None) -> dict:
	"""Fix docstatus of documents loaded with the old rule, then their GL rows."""
	from emkan_insights.sap.services.client import SAPB1Client

	set_mapping_rules()
	configurations = configurations or frappe.get_all("External SAP Configuration", pluck="name")
	result = {}
	companies = []
	for configuration in configurations:
		company = frappe.db.get_value("External SAP Configuration", configuration, "company")
		abbr = frappe.get_cached_value("Company", company, "abbr")
		companies.append(company)
		enabled = set(frappe.get_all(
			"External Site Configuration CT", filters={"parent": configuration, "parentfield": "mappings"},
			pluck="sap_mapping",
		))
		client = SAPB1Client.from_configuration(configuration)
		for mapping, (entity, doctype, prefix) in DOCUMENT_MAPPINGS.items():
			if mapping not in enabled:
				continue
			cancelled = [
				record["DocEntry"] for record in client.fetch_all(entity, params={
					"$select": "DocEntry",
					"$filter": "Cancelled eq 'tYES' or CancelStatus eq 'csCancellation'",
				})
			]
			names = [f"{abbr}-{prefix}{doc_entry}" for doc_entry in cancelled]
			for start in range(0, len(names), 1000):
				frappe.db.sql(
					f"update `tab{doctype}` set docstatus = 2 where company = %s and name in %s and docstatus != 2",
					(company, names[start:start + 1000]),
				)
			# Everything else SAP returned is posted. Only SAP's own documents are touched:
			# their names carry this company's prefix (and the mapping's prefix).
			cancelled_names = set(names)
			drafts = [
				name for name in frappe.get_all(
					doctype, filters={"company": company, "docstatus": 0, "name": ["like", f"{abbr}-{prefix}%"]},
					pluck="name", limit_page_length=0,
				)
				if name not in cancelled_names and (prefix or ":" not in name.removeprefix(f"{abbr}-"))
			]
			for start in range(0, len(drafts), 1000):
				frappe.db.sql(
					f"update `tab{doctype}` set docstatus = 1 where name in %s and docstatus = 0",
					(drafts[start:start + 1000],),
				)
			result[f"{configuration}|{mapping}"] = {"cancelled_in_sap": len(names), "drafts_submitted": len(drafts)}
			frappe.db.commit()
		result[f"{configuration}|gl_rows_relinked"] = relink_gl_to_documents(configuration, client)
	for doctype in {doctype for _, doctype, _ in DOCUMENT_MAPPINGS.values()}:
		set_child_docstatus(doctype, companies)
	result["gl_rows_changed"] = sync_gl_cancellation(companies)
	result["gl_voucher_subtype"] = sync_gl_voucher_subtype(companies)
	frappe.db.commit()
	return result
