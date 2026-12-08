"""SAP invoices carry SAP's outstanding (DocTotal - PaidToDate).

Only the mapping rules change here. Invoices already loaded get it from
emkan_insights.sap.document_totals.refresh_outstanding_from_sap (reads three fields from SAP).
"""

from emkan_insights.sap.document_totals import set_outstanding_mapping_rules


def execute():
	set_outstanding_mapping_rules()
