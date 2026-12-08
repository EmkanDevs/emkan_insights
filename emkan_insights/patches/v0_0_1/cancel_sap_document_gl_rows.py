"""Docstatus of SAP invoices from SAP's cancel status; GL rows of cancelled documents cancelled.

Changes the mapping rules and the GL rows. Documents already loaded as drafts or as live
cancelling invoices are fixed by ``emkan_insights.sap.document_cancellation.repair``,
which reads SAP and so is not run from this patch.
"""

from emkan_insights.sap.document_cancellation import set_mapping_rules, sync_gl_cancellation


def execute():
	set_mapping_rules()
	sync_gl_cancellation()
