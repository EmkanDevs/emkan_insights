"""SAP purchase documents link to the documents they were copied from.

Only the mapping rules change here. Documents already loaded get their links, and orders
their received and billed status, from emkan_insights.sap.document_links.enqueue_refetch
(SAP calls, hours).
"""

from emkan_insights.sap.document_links import set_link_mapping_rules


def execute():
	set_link_mapping_rules()
