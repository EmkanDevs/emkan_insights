"""SAP stock transfers link to the inventory transfer request they were copied from.

Only the mapping rules change here. Stock entries already loaded get their links, and
material requests their status, from emkan_insights.sap.document_links.enqueue_refetch
with the stock mappings (SAP calls).
"""

from emkan_insights.sap.document_links import set_link_mapping_rules


def execute():
	set_link_mapping_rules()
