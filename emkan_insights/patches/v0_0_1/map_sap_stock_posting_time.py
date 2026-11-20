"""Map the SAP document entry time (DocTime) to Stock Ledger Entry posting_time.

Rows already imported keep their midnight time until
``emkan_insights.sap.stock_posting_time.backfill`` runs; it reads SAP, so it is not run
from this patch.
"""

from emkan_insights.sap.stock_posting_time import set_mapping_rules


def execute():
	set_mapping_rules()
