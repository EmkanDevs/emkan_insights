"""SAP IRPO / RPO contract progress (sml.svc/ERPNContractProgressQuery) into IRPO Contract Progress.

The view returns one row per contract + IRPO, plus one row per RPO without an IRPO.
Two mappings share the view so every row has a non-empty key:
	SAP IRPO Contract Progress  IRPOEntry ne null, key irpo:<IRPOEntry>
	SAP RPO Contract Progress   IRPOEntry eq null, key rpo:<RPOEntry>
Progress and JV totals change on existing rows, so both mappings are full snapshots.
The view is exposed per SAP company database; add the mappings only to configurations
whose database exposes it (check with view_available).
"""

from __future__ import annotations

import frappe

VIEW = "sml.svc/ERPNContractProgressQuery"
TARGET_DOCTYPE = "IRPO Contract Progress"
STAGING_DOCTYPE = "External IRPO Contract Progress"
MAPPINGS = ("SAP IRPO Contract Progress", "SAP RPO Contract Progress")


def view_available(configuration_name: str) -> bool:
	"""True when the configuration's SAP database exposes the contract progress view."""
	import requests

	from emkan_insights.sap.services.client import SAPB1Client

	client = SAPB1Client.from_configuration(configuration_name)
	try:
		client.get(VIEW, {"$top": "1", "$select": "ContractNo"})
	except requests.HTTPError as exc:
		if exc.response is not None and exc.response.status_code in (400, 404):
			return False
		raise
	return True


def add_to_configuration(configuration_name: str, check_view: bool = True) -> list[str]:
	"""Add both mappings to an External SAP Configuration. Returns the mappings added."""
	from emkan_insights.sap.catalog import ensure_catalog_mappings

	ensure_catalog_mappings()
	if check_view and not view_available(configuration_name):
		frappe.throw(
			f"SAP database of {configuration_name} does not expose {VIEW}. "
			"Ask the SAP partner to create and expose the view first."
		)
	configuration = frappe.get_doc("External SAP Configuration", configuration_name)
	present = {row.sap_mapping for row in configuration.mappings}
	added = []
	for mapping in MAPPINGS:
		if mapping in present:
			continue
		configuration.append("mappings", {
			"ref_doctype": TARGET_DOCTYPE,
			"exported_doctype": STAGING_DOCTYPE,
			"sap_mapping": mapping,
			"abbr_required": 1,
		})
		added.append(mapping)
	if added:
		configuration.save(ignore_permissions=True)
	return added
