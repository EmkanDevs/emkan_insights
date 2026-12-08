"""SAP invoices, receipts and delivery notes carry their VAT as tax rows.

Only the mapping rules change here. Documents already loaded get their rows when they are
fetched again: emkan_insights.sap.document_taxes.enqueue_refetch (SAP calls, hours).
"""

from emkan_insights.sap.document_taxes import set_tax_mapping_rules


def execute():
	set_tax_mapping_rules()
