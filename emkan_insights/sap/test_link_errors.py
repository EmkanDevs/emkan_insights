from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.services.client import SAPLoginError
from emkan_insights.sap.services.mapper import Mapper
from emkan_insights.sap.services.references import SAPReferenceError
from emkan_insights.sap.services.transforms import sap_base_document_link, sap_opportunity_party

LINK_RULE = {"transform_config": {"base_type": 17, "doctype": "Sales Order", "part": "document"}}


class TestBaseDocumentLinkErrors(FrappeTestCase):
	def _link(self, error):
		resolver = Mock()
		resolver.base_line.side_effect = error
		return sap_base_document_link(
			LINK_RULE, {"source": {"BaseType": 17}, "sap_references": resolver, "company": "C"},
		)

	def test_missing_base_document_leaves_the_line_unlinked(self):
		self.assertIsNone(self._link(SAPReferenceError("did not resolve uniquely")))

	def test_refused_login_is_not_turned_into_a_missing_link(self):
		with self.assertRaises(SAPLoginError):
			self._link(SAPLoginError("SAP Service Layer login failed"))


class TestMapperLoginError(FrappeTestCase):
	def _map(self, error):
		mapper = Mapper(SimpleNamespace(field_mapping='{"customer_name": "CardName"}', erp_doctype="Customer"))
		with patch.object(Mapper, "_map_field", side_effect=error):
			return mapper, mapper._map_fields({"CardName": "Acme"}, mapper.field_mapping)

	def test_record_error_is_staged_on_the_row(self):
		mapper, result = self._map(frappe.ValidationError("Customer C1 was not found"))
		self.assertIsNone(result["customer_name"])
		self.assertEqual(mapper.mapping_errors[0]["field"], "customer_name")

	def test_refused_login_aborts_the_fetch(self):
		with self.assertRaises(SAPLoginError):
			self._map(SAPLoginError("SAP Service Layer login failed"))


class TestOpportunityParty(FrappeTestCase):
	def _party(self, existing, prefixed=True, target="party_name"):
		resolver = Mock()
		resolver.resolve.return_value = "cCustomer"
		context = {
			"sap_references": resolver, "company_abbr": "S", "target_field": target,
			"prefixed_doctypes": frozenset({"Customer"} if prefixed else ()),
		}
		with patch(
			"emkan_insights.sap.services.transforms.frappe.db.exists",
			side_effect=lambda doctype, name: name in existing,
		):
			return sap_opportunity_party("C001", context)

	def test_prefixed_customer_is_found_and_left_for_sync_to_prefix(self):
		self.assertEqual(self._party({"S-C001"}), "C001")
		self.assertEqual(self._party({"S-C001"}, target="opportunity_from"), "Customer")

	def test_another_companys_unprefixed_customer_is_not_accepted(self):
		with self.assertRaisesRegex(frappe.ValidationError, "S-C001 was not found"):
			self._party({"C001"})

	def test_unprefixed_customer_doctype_uses_the_bare_code(self):
		self.assertEqual(self._party({"C001"}, prefixed=False), "C001")
