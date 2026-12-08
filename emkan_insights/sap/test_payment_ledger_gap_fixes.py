from types import SimpleNamespace
from unittest.mock import Mock, patch

import frappe
from frappe.tests.utils import FrappeTestCase

from emkan_insights.sap.review_mappings import REVIEW_MAPPINGS
from emkan_insights.sap.services.fetch import fetch
from emkan_insights.sap.services.transforms import (
	apply_transform,
	is_cancelled,
	journal_ledger_amount,
	payment_ledger_amount,
)

INVOICE = {"transform_config": {"source_kind": "invoice", "currency_kind": "company"}}
CREDIT_NOTE = {"transform_config": {"source_kind": "credit_note", "currency_kind": "company"}}
CONTEXT = {"currency": "SAR"}


def invoice(**values):
	return {"DocEntry": 1, "DocCurrency": "SAR", "DocTotal": 100, "Cancelled": "tNO", "CancelStatus": "csNo", **values}


class TestCancellationAndCreditNotes(FrappeTestCase):
	def test_cancelling_document_is_cancelled_like_the_cancelled_original(self):
		self.assertFalse(is_cancelled(invoice()))
		self.assertTrue(is_cancelled(invoice(Cancelled="tYES", CancelStatus="csYes")))
		self.assertTrue(is_cancelled(invoice(CancelStatus="csCancellation")))

	def test_cancellation_invoice_is_delinked_and_negative(self):
		source = invoice(CancelStatus="csCancellation")
		rule = REVIEW_MAPPINGS["SAP Payment Purchase Invoice Detail"]["field_mapping"]["delinked"]
		self.assertEqual(apply_transform(source["Cancelled"], rule, {"source": source}), 1)
		self.assertEqual(payment_ledger_amount(INVOICE, {"source": source, **CONTEXT}), -100)

	def test_normal_and_cancelled_original_invoices_are_unchanged(self):
		rule = REVIEW_MAPPINGS["SAP Payment Purchase Invoice Detail"]["field_mapping"]["delinked"]
		normal = invoice()
		original = invoice(Cancelled="tYES", CancelStatus="csYes")
		self.assertEqual(apply_transform("tNO", rule, {"source": normal}), 0)
		self.assertEqual(payment_ledger_amount(INVOICE, {"source": normal, **CONTEXT}), 100)
		self.assertEqual(apply_transform("tYES", rule, {"source": original}), 1)
		self.assertEqual(payment_ledger_amount(INVOICE, {"source": original, **CONTEXT}), -100)

	def test_every_invoice_source_uses_the_cancellation_rule(self):
		for name in (
			"SAP Payment Purchase Invoice Detail",
			"SAP Payment Purchase Down Payment Detail",
			"SAP Payment Sales Invoice Detail",
			"SAP Payment Purchase Credit Note Detail",
		):
			self.assertEqual(REVIEW_MAPPINGS[name]["field_mapping"]["delinked"]["transform"], "sap_cancelled", name)

	def test_credit_note_reduces_payable_and_cancelled_credit_note_is_reversed(self):
		self.assertEqual(payment_ledger_amount(CREDIT_NOTE, {"source": invoice(DocTotal=38467.5), **CONTEXT}), -38467.5)
		cancelled = invoice(DocTotal=38467.5, CancelStatus="csCancellation")
		self.assertEqual(payment_ledger_amount(CREDIT_NOTE, {"source": cancelled, **CONTEXT}), 38467.5)

	def test_negative_credit_note_total_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			payment_ledger_amount(CREDIT_NOTE, {"source": invoice(DocTotal=-5), **CONTEXT})

	def test_credit_note_is_entered_against_its_journal(self):
		mapping = REVIEW_MAPPINGS["SAP Payment Purchase Credit Note Detail"]["field_mapping"]
		self.assertEqual(mapping["voucher_no"]["fieldname"], "TransNum")
		self.assertEqual(mapping["voucher_no"]["transform_config"]["doctype"], "External Journal Entry")
		self.assertEqual(mapping["against_voucher_no"], mapping["voucher_no"])


class TestJournalPartyLines(FrappeTestCase):
	def _amount(self, account_type, kind="company", account_currency="USD", **line):
		rule = {"transform_config": {"currency_kind": kind}}
		values = {"account_type": account_type, "account_currency": account_currency}
		with patch(
			"emkan_insights.sap.services.transforms.frappe.db.get_value",
			side_effect=lambda doctype, filters, fieldname, **kwargs: values[fieldname],
		):
			return journal_ledger_amount(
				rule, {"source": {"AccountCode": "2131101", **line}, "company": "C", "currency": "SAR"}
			)

	def test_payable_grows_with_credit_and_receivable_with_debit(self):
		self.assertEqual(self._amount("Payable", Credit=40, Debit=10), 30)
		self.assertEqual(self._amount("Receivable", Credit=10, Debit=40), 30)
		self.assertEqual(self._amount("Payable", Credit=0, Debit=25), -25)

	def test_account_currency_amount_uses_foreign_columns_when_present(self):
		line = {"Credit": 375, "Debit": 0, "FCCredit": 100, "FCDebit": 0, "FCCurrency": "USD"}
		self.assertEqual(self._amount("Payable", "account", **line), 100)
		self.assertEqual(self._amount("Payable", "company", **line), 375)
		self.assertEqual(self._amount("Payable", "account", Credit=375, Debit=0), 375)

	def test_foreign_line_on_company_currency_account_stays_in_company_currency(self):
		line = {"Credit": 375, "Debit": 0, "FCCredit": 100, "FCDebit": 0, "FCCurrency": "USD"}
		self.assertEqual(self._amount("Payable", "account", account_currency="SAR", **line), 375)
		# SAP "all currencies" (##) accounts have no currency in ERPNext: company currency.
		self.assertEqual(self._amount("Payable", "account", account_currency=None, **line), 375)

	def test_line_on_a_non_ledger_account_is_rejected(self):
		with self.assertRaises(frappe.ValidationError):
			self._amount("Expense Account", Credit=1, Debit=0)

	def test_fetch_keeps_only_lines_posted_to_a_partner(self):
		client = Mock()
		client.fetch_all.return_value = [{
			"JdtNum": 7, "ReferenceDate": "2026-10-01",
			"JournalEntryLines": [
				{"Line_ID": 0, "AccountCode": "2131101", "ShortName": "V1", "Credit": 50, "Debit": 0},
				{"Line_ID": 1, "AccountCode": "5000", "ShortName": "5000", "Credit": 0, "Debit": 50},
				{"Line_ID": 2, "AccountCode": "2131101", "ShortName": "V2", "Credit": 0, "Debit": 0},
			],
		}]
		definition = REVIEW_MAPPINGS["SAP Payment Journal Party Detail"]
		mapping = SimpleNamespace(
			name="SAP Payment Journal Party Detail", sap_doctype="JournalEntries",
			sap_filter=definition["sap_filter"], full_snapshot_sync=True, fetch_limit=0,
			source_array_field=definition["source_array"], sap_id_field=definition["sap_id_field"],
		)
		rows = fetch(client, mapping)
		self.assertEqual([row["Line_ID"] for row in rows], [0])
		self.assertEqual(rows[0]["__parent_JdtNum"], 7)

	def test_lines_on_non_ledger_accounts_are_dropped(self):
		from emkan_insights.sap.services import _lines_on_ledger_accounts

		with patch("emkan_insights.sap.services.frappe.get_all", return_value=["2131101", "1131101"]):
			kept = _lines_on_ledger_accounts(
				[{"AccountCode": "2131101"}, {"AccountCode": 1131101}, {"AccountCode": "1159004"}], "C"
			)
		self.assertEqual([row["AccountCode"] for row in kept], ["2131101", 1131101])

	def test_journals_without_a_document_mapping_are_fetched(self):
		sap_filter = REVIEW_MAPPINGS["SAP Payment Journal Party Detail"]["sap_filter"]
		for journal_type in ("ttJournalEntry", "ttARCredItnote", "ttDownPayment", "ttReceipt", "ttVendorPayment"):
			self.assertIn(f"OriginalJournal eq '{journal_type}'", sap_filter)
		self.assertNotIn("ttARInvoice", sap_filter)

	def test_payment_journal_lines_are_kept_only_without_a_payment_mapping(self):
		from emkan_insights.sap.services import _lines_on_ledger_accounts

		lines = [
			{"AccountCode": "2131101", "__parent_OriginalJournal": "ttReceipt", "__parent_Original": 630},
			{"AccountCode": "1131101", "__parent_OriginalJournal": "ttReceipt", "__parent_Original": 337},
			{"AccountCode": "1131101", "__parent_OriginalJournal": "ttARCredItnote", "__parent_Original": 9},
			{"AccountCode": "1131101", "__parent_OriginalJournal": "ttARInvoice", "__parent_Original": 5},
		]
		ledger_accounts = ["2131101", "1131101"]
		staged_payments = ["incoming:337"]
		with patch("emkan_insights.sap.services.frappe.get_all", side_effect=[ledger_accounts, staged_payments]):
			kept = _lines_on_ledger_accounts(lines, "C", "Config")
		# Receipt 337 is a staged customer receipt; 630 (from a supplier) is not.
		self.assertEqual([(row["__parent_OriginalJournal"], row["__parent_Original"]) for row in kept], [
			("ttReceipt", 630), ("ttARCredItnote", 9),
		])

	def test_rows_staged_before_their_payment_are_removed(self):
		from types import SimpleNamespace

		from emkan_insights.sap.services import _lines_on_ledger_accounts, _remove_covered_journal_rows

		line = {
			"AccountCode": "1131101", "__parent_OriginalJournal": "ttReceipt", "__parent_Original": 97,
			"JdtNum": 2629, "Line_ID": 1,
		}
		covered = []
		with patch("emkan_insights.sap.services.frappe.get_all", side_effect=[["1131101"], ["incoming:97"]]):
			self.assertEqual(_lines_on_ledger_accounts([line], "C", "Config", covered), [])
		self.assertEqual(covered, [line])

		mapping = SimpleNamespace(
			sap_id_prefix="journal-party:", sap_id_field="JdtNum+Line_ID",
			external_doctype="External Payment Ledger Entry",
		)
		configuration = SimpleNamespace(name="Config", company="C")
		services = "emkan_insights.sap.services"
		with patch(f"{services}.frappe.get_all", return_value=["journal-party:2629:1"]) as get_all, \
				patch(f"{services}.frappe.get_cached_value", return_value="S"), \
				patch(f"{services}.frappe.db.delete") as delete:
			_remove_covered_journal_rows(mapping, configuration, covered)
		self.assertEqual(get_all.call_args.kwargs["filters"]["remote_id"], ["in", ["journal-party:2629:1"]])
		self.assertEqual(delete.call_args_list[1].args[1]["name"], ["in", ["journal-party:2629:1", "S-journal-party:2629:1"]])


class TestJournalAllocationReferences(FrappeTestCase):
	def _reference(self, invoice_type, value, resolver):
		from emkan_insights.sap.services.transforms import payment_allocation_reference

		rule = REVIEW_MAPPINGS["SAP Payment Incoming Allocation Detail"]["field_mapping"]["against_voucher_no"]
		context = {
			"source": {"InvoiceType": invoice_type, "DocEntry": value},
			"sap_references": resolver, "configuration_name": "Config",
		}
		with patch("emkan_insights.sap.services.transforms.frappe.db.get_value", side_effect=lambda doctype, filters, field: f"{doctype}|{filters['remote_id']}"):
			return payment_allocation_reference(value, rule, context)

	def test_down_payment_points_at_its_journal(self):
		resolver = Mock()
		resolver.document_journal.return_value = 118269
		self.assertEqual(self._reference("it_DownPayment", 164, resolver), "External Journal Entry|118269")
		resolver.document_journal.assert_called_once_with("DownPayments", 164)

	def test_receipt_and_customer_advice_are_journal_ids(self):
		resolver = Mock()
		self.assertEqual(self._reference("it_Receipt", 29732, resolver), "External Journal Entry|29732")
		self.assertEqual(self._reference("it_PaymentAdvice", 47508, resolver), "External Journal Entry|47508")
		resolver.vendor_payment_from_advice.assert_not_called()


class TestInvoiceAccountCurrency(FrappeTestCase):
	RULE = {"transform_config": {"source_kind": "invoice", "currency_kind": "account"}}

	def _amount(self, account_currency):
		source = invoice(DocCurrency="USD", DocTotal=3750, DocTotalFc=1000, ControlAccount="2131101")
		with patch(
			"emkan_insights.sap.services.transforms.frappe.db.get_value", return_value=account_currency,
		):
			return payment_ledger_amount(self.RULE, {"source": source, "currency": "SAR", "company": "C"})

	def test_usd_invoice_on_usd_account_uses_sap_foreign_total(self):
		# SAP's field is DocTotalFc; reading DocTotalFC gave 0 without an error.
		self.assertEqual(self._amount("USD"), 1000)

	def test_usd_invoice_on_sar_or_all_currency_account_stays_in_sar(self):
		self.assertEqual(self._amount("SAR"), 3750)
		self.assertEqual(self._amount(None), 3750)
