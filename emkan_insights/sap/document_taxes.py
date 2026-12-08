"""VAT rows (Sales / Purchase Taxes and Charges) on SAP documents.

SAP keeps VAT on each document line (TaxTotal, TaxPercentagePerRow) and the document's
total in VatSum. The rows are built per rate by ``transforms.sap_sales_tax_rows``. The
staged JSON is the mapped document, so documents already loaded get their rows only when
they are fetched again: ``refetch_documents``.

Run: ``bench --site <site> execute emkan_insights.sap.document_taxes.enqueue_refetch``
"""

from __future__ import annotations

import frappe

OUTPUT_VAT = {
	"rate_accounts": {"0": "2144103", "5": "2144102", "15": "2144101"},
	"description": "Output VAT",
}
INPUT_VAT = {
	"rate_accounts": {"0": "1155103", "5": "1155102", "15": "1155101"},
	"description": "Input VAT",
	"row_defaults": {"category": "Total", "add_deduct_tax": "Add"},
}


def _rules(vat: dict, purchase: bool) -> dict:
	rules = {
		"taxes": {"transform": "sap_sales_tax_rows", "transform_config": vat},
		"total_taxes_and_charges": {"transform": "sap_tax_total"},
		"base_total_taxes_and_charges": {"transform": "sap_tax_total", "transform_config": {"currency": "company"}},
	}
	if purchase:
		rules["taxes_and_charges_added"] = rules["total_taxes_and_charges"]
		rules["base_taxes_and_charges_added"] = rules["base_total_taxes_and_charges"]
	return rules


TAX_MAPPINGS = {
	"SAP Sales Invoice": _rules(OUTPUT_VAT, purchase=False),
	"SAP Delivery Note": _rules(OUTPUT_VAT, purchase=False),
	"SAP Purchase Invoice": _rules(INPUT_VAT, purchase=True),
	"SAP Purchase Down Payment": _rules(INPUT_VAT, purchase=True),
	"SAP Purchase Receipt": _rules(INPUT_VAT, purchase=True),
}


def set_tax_mapping_rules() -> list[str]:
	changed = []
	for mapping, tax_rules in TAX_MAPPINGS.items():
		if not frappe.db.exists("SAP Doctype Mapping", mapping):
			continue
		rules = frappe.parse_json(frappe.db.get_value("SAP Doctype Mapping", mapping, "field_mapping") or "{}")
		if rules and any(rules.get(field) != rule for field, rule in tax_rules.items()):
			rules.update(tax_rules)
			frappe.db.set_value(
				"SAP Doctype Mapping", mapping, "field_mapping", frappe.as_json(rules), update_modified=False
			)
			changed.append(mapping)
	return changed


def staged_ids(mapping_name: str, configuration: str) -> list[int]:
	"""SAP keys (DocEntry) of every staged document of a mapping."""
	mapping = frappe.get_doc("SAP Doctype Mapping", mapping_name)
	prefix = mapping.sap_id_prefix or ""
	rows = frappe.db.sql(
		f"""select distinct substring_index(substring(remote_id, %s), ':', 1)
		from `tab{mapping.external_doctype}`
		where external_sap_configuration = %s and remote_id like %s""",
		(len(prefix) + 1, configuration, f"{prefix}%"),
	)
	# Down payments share the purchase invoice staging table as "down-payment:<DocEntry>";
	# for the invoice mapping their first part is not a number, so they are left out.
	return sorted(int(key) for (key,) in rows if str(key).isdigit())


def refetch_documents(configurations: list[str] | None = None, mappings: list[str] | None = None) -> dict:
	"""Fetch every staged document of the tax mappings again, so they get their VAT rows."""
	from emkan_insights.sap.document_cancellation import sap_companies, sync_gl_cancellation, sync_gl_voucher_subtype

	set_tax_mapping_rules()
	frappe.db.commit()
	result = refetch_staged(configurations, mappings or list(TAX_MAPPINGS), "SAP Tax Refetch")
	# Synced documents may have changed docstatus; their GL rows follow.
	sync_gl_cancellation(sap_companies())
	sync_gl_voucher_subtype(sap_companies())
	frappe.db.commit()
	return result


def refetch_staged(configurations: list[str] | None, mappings: list[str], log_title: str) -> dict:
	"""Fetch and sync every staged document of these mappings again, in batches.

	One summary per configuration and mapping goes to the Error Log as "<log_title>: ...".
	A failed batch is recorded and the next one runs.
	"""
	from emkan_insights.sap.refetch import BATCH, refetch

	configurations = configurations or frappe.get_all("External SAP Configuration", pluck="name", order_by="name")
	result = {}
	for configuration in configurations:
		enabled = set(frappe.get_all(
			"External Site Configuration CT",
			filters={"parent": configuration, "parenttype": "External SAP Configuration"},
			pluck="sap_mapping",
		))
		for mapping in mappings:
			if mapping not in enabled:
				continue
			ids = staged_ids(mapping, configuration)
			summary = {"ids": len(ids), "rows": 0, "still_failing": 0, "errors": []}
			for start in range(0, len(ids), BATCH):
				batch_ids = ids[start:start + BATCH]
				try:
					batch = refetch(configuration, mapping, batch_ids)
					summary["rows"] += batch.get("rows", 0)
					summary["still_failing"] += batch.get("still_failing", 0)
				except Exception as error:
					frappe.db.rollback()
					summary["errors"].append({
						"first_id": batch_ids[0], "last_id": batch_ids[-1],
						"error": f"{type(error).__name__}: {str(error)[:300]}",
					})
				frappe.db.commit()
			result[f"{configuration}|{mapping}"] = summary
			frappe.log_error(
				title=f"{log_title}: {configuration} {mapping}"[:140],
				message=frappe.as_json(summary),
				reference_doctype="External SAP Configuration",
				reference_name=configuration,
			)
			frappe.db.commit()
	return result


def enqueue_refetch(configurations: list[str] | None = None, mappings: list[str] | None = None) -> str:
	job = frappe.enqueue(
		"emkan_insights.sap.document_taxes.refetch_documents",
		queue="long",
		timeout=6 * 60 * 60,
		job_id="sap_document_tax_refetch",
		deduplicate=True,
		configurations=configurations,
		mappings=mappings,
	)
	return job.id if job else "already queued"
