"""SAP sales documents link to the documents they were copied from (Quotation -> Sales
Order -> Delivery Note -> Sales Invoice).

Only the mapping rules change here. Documents already loaded get their links, and orders
their delivered and billed status, from emkan_insights.sap.document_links.enqueue_refetch
with the sales mappings (SAP calls).
"""

from emkan_insights.sap.document_links import set_link_mapping_rules


def execute():
	set_link_mapping_rules()
