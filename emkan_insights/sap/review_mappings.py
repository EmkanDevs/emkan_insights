"""ERPNext-shaped field mappings for fetch-only SAP ledger review sources."""


def _context(key):
	return {"transform": "context", "transform_config": {"key": key}}


def _constant(value):
	return {"transform": "constant", "transform_config": {"value": value}}


def _date(fieldname):
	return {"fieldname": fieldname, "transform": "sap_date"}


def _quantity(factor):
	return {"fieldname": "Quantity", "transform": "multiply", "transform_config": {"factor": factor}}


def _account_amount(foreign_field, base_field):
	return {"fieldname": foreign_field, "transform": "sap_account_amount", "transform_config": {"base_field": base_field}}


def _account_currency():
	return {"fieldname": "FCCurrency", "transform": "sap_account_currency"}


def _link(fieldname, doctype, field="name", *, company_context=False, return_field="name"):
	return {
		"fieldname": fieldname,
		"transform": "lookup",
		"transform_config": {
			"doctype": doctype,
			"field": field,
			"return_field": return_field,
			"company_context": company_context,
			"required": True,
		},
	}


def _staged_document(fieldname, doctype=None, prefix="", targets=None):
	config = {"prefix": prefix}
	if doctype:
		config["doctype"] = doctype
	if targets:
		config.update({"type_field": "InvoiceType", "targets": targets})
	return {"fieldname": fieldname, "transform": "staged_document", "transform_config": config}


def _project_link(fieldname):
	return {"fieldname": fieldname, "transform": "sap_project_link"}


def _payment_ledger_amount(source_kind, currency_kind, *, verify_negative_invoice=False):
	config = {"source_kind": source_kind, "currency_kind": currency_kind}
	if verify_negative_invoice:
		config["verify_negative_invoice"] = True
	return {
		"transform": "payment_ledger_amount",
		"transform_config": config,
	}


PAYMENT_REFERENCE_TARGETS = {
	"it_Invoice": {"doctype": "External Sales Invoice"},
	"it_PurchaseInvoice": {"doctype": "External Purchase Invoice"},
	"it_PurchaseDownPayment": {
		"doctype": "External Purchase Invoice",
		"prefix": "down-payment:",
	},
	"it_JournalEntry": {"doctype": "External Journal Entry"},
	"it_PurchaseCreditNote": {"doctype": "External Journal Entry"},
	"it_PaymentAdvice": {"doctype": "External Payment Entry", "prefix": "outgoing:"},
	# Payments and documents without a document ledger mapping are in the ledger
	# through their SAP journal (see SAP Payment Journal Party Detail).
	"it_Receipt": {"doctype": "External Journal Entry"},
	"it_DownPayment": {"doctype": "External Journal Entry", "journal_of": "DownPayments"},
	"it_CredItnote": {"doctype": "External Journal Entry", "journal_of": "CreditNotes"},
}
# On a customer payment, a payment advice is the journal of an outgoing payment.
CUSTOMER_PAYMENT_REFERENCE_TARGETS = {
	**{key: value for key, value in PAYMENT_REFERENCE_TARGETS.items() if key != "it_PurchaseCreditNote"},
	"it_PaymentAdvice": {"doctype": "External Journal Entry"},
}

def _payment_header(prefix, account_type, party_type):
	voucher = _staged_document("DocEntry", "External Payment Entry", prefix)
	return {
		"company": _context("company"),
		"posting_date": _date("DocDate"),
		"account_type": _constant(account_type),
		"account": _link("ControlAccount", "Account", "account_number", company_context=True),
		"party_type": _constant(party_type),
		"party": _link("CardCode", party_type),
		"project": _project_link("ProjectCode"),
		"voucher_type": _constant("External Payment Entry"),
		"voucher_no": voucher,
		"against_voucher_type": _constant("External Payment Entry"),
		"against_voucher_no": voucher,
		"account_currency": _link(
			"ControlAccount", "Account", "account_number",
			company_context=True, return_field="account_currency",
		),
		"amount": _payment_ledger_amount("payment", "company"),
		"amount_in_account_currency": _payment_ledger_amount("payment", "account"),
		"delinked": {"fieldname": "Cancelled", "transform": "sap_bool"},
		"remarks": "Remarks",
	}


def _payment_allocation(prefix, account_type, party_type):
	reference_targets = (
		PAYMENT_REFERENCE_TARGETS if party_type == "Supplier" else CUSTOMER_PAYMENT_REFERENCE_TARGETS
	)
	return {
		"company": _context("company"),
		"posting_date": _date("__parent_DocDate"),
		"account_type": _constant(account_type),
		"account": _link(
			"__parent_ControlAccount", "Account", "account_number", company_context=True
		),
		"party_type": _constant(party_type),
		"party": _link("__parent_CardCode", party_type),
		"project": _project_link("__parent_ProjectCode"),
		"voucher_type": _constant("External Payment Entry"),
		"voucher_no": _staged_document(
			"__parent_DocEntry", "External Payment Entry", prefix
		),
		"against_voucher_type": {
			"fieldname": "InvoiceType",
			"transform": "value_map",
			"transform_config": {
				"mapping": {key: target["doctype"] for key, target in reference_targets.items()},
				"strict": True,
			},
		},
		"against_voucher_no": {
			**_staged_document("DocEntry", targets=reference_targets),
			"transform": "payment_allocation_reference",
		},
		"voucher_detail_no": "LineNum",
		"account_currency": _link(
			"__parent_ControlAccount", "Account", "account_number",
			company_context=True, return_field="account_currency",
		),
		"amount": _payment_ledger_amount("allocation", "company"),
		"amount_in_account_currency": _payment_ledger_amount("allocation", "account"),
		"delinked": {"fieldname": "__parent_Cancelled", "transform": "sap_bool"},
		"remarks": "__parent_Remarks",
	}


def _invoice_payment(staging_doctype, prefix, account_type, party_type, *, verify_negative_invoice=False):
	voucher = _staged_document("DocEntry", staging_doctype, prefix)
	return {
		"company": _context("company"),
		"posting_date": _date("DocDate"),
		"due_date": _date("DocDueDate"),
		"account_type": _constant(account_type),
		"account": _link("ControlAccount", "Account", "account_number", company_context=True),
		"party_type": _constant(party_type),
		"party": _link("CardCode", party_type),
		"project": _project_link("Project"),
		"voucher_type": _constant(staging_doctype),
		"voucher_no": voucher,
		"against_voucher_type": _constant(staging_doctype),
		"against_voucher_no": voucher,
		"account_currency": _link(
			"ControlAccount", "Account", "account_number",
			company_context=True, return_field="account_currency",
		),
		"amount": _payment_ledger_amount("invoice", "company", verify_negative_invoice=verify_negative_invoice),
		"amount_in_account_currency": _payment_ledger_amount("invoice", "account", verify_negative_invoice=verify_negative_invoice),
		"delinked": {"fieldname": "Cancelled", "transform": "sap_cancelled"},
		"remarks": "JournalMemo",
	}


def _credit_note_payment(staging_doctype, account_type, party_type):
	"""Supplier credit note, entered against the journal SAP posted for it."""
	voucher = _staged_document("TransNum", staging_doctype)
	return {
		"company": _context("company"),
		"posting_date": _date("DocDate"),
		"due_date": _date("DocDueDate"),
		"account_type": _constant(account_type),
		"account": _link("ControlAccount", "Account", "account_number", company_context=True),
		"party_type": _constant(party_type),
		"party": _link("CardCode", party_type),
		"project": _project_link("Project"),
		"voucher_type": _constant(staging_doctype),
		"voucher_no": voucher,
		"against_voucher_type": _constant(staging_doctype),
		"against_voucher_no": voucher,
		"account_currency": _link(
			"ControlAccount", "Account", "account_number",
			company_context=True, return_field="account_currency",
		),
		"amount": _payment_ledger_amount("credit_note", "company"),
		"amount_in_account_currency": _payment_ledger_amount("credit_note", "account"),
		"delinked": {"fieldname": "Cancelled", "transform": "sap_cancelled"},
		"remarks": "JournalMemo",
	}


# SAP journal types whose partner lines no document mapping puts in the ledger.
JOURNAL_PARTY_TYPES = ("ttJournalEntry", "ttARCredItnote", "ttDownPayment")
# Payment journals: their partner lines are in the ledger through the payment mapping
# when the payment is staged under this prefix, and through the journal otherwise
# (receipts from suppliers, payments to customers, payments on account).
JOURNAL_PAYMENT_TYPES = {"ttReceipt": "incoming:", "ttVendorPayment": "outgoing:"}
JOURNAL_PARTY_FILTER = " or ".join(
	f"OriginalJournal eq '{journal_type}'" for journal_type in (*JOURNAL_PARTY_TYPES, *JOURNAL_PAYMENT_TYPES)
)


def _journal_party_line():
	"""A journal line posted to a customer or supplier that no document mapping covers."""
	voucher = _staged_document("__parent_JdtNum", "External Journal Entry")
	return {
		"company": _context("company"),
		"posting_date": _date("__parent_ReferenceDate"),
		"due_date": _date("DueDate"),
		"account_type": _link(
			"AccountCode", "Account", "account_number", company_context=True, return_field="account_type"
		),
		"account": _link("AccountCode", "Account", "account_number", company_context=True),
		"party_type": {"fieldname": "ShortName", "transform": "journal_party"},
		"party": {"fieldname": "ShortName", "transform": "journal_party"},
		"project": _project_link("ProjectCode"),
		"voucher_type": _constant("External Journal Entry"),
		"voucher_no": voucher,
		"voucher_detail_no": "Line_ID",
		"against_voucher_type": _constant("External Journal Entry"),
		"against_voucher_no": voucher,
		"account_currency": _link(
			"AccountCode", "Account", "account_number",
			company_context=True, return_field="account_currency",
		),
		"amount": {"transform": "journal_ledger_amount", "transform_config": {"currency_kind": "company"}},
		"amount_in_account_currency": {
			"transform": "journal_ledger_amount", "transform_config": {"currency_kind": "account"},
		},
		"delinked": _constant(0),
		"remarks": "LineMemo",
	}


STOCK_LINE = {
	"company": _context("company"),
	"posting_date": _date("DocDate"),
	# The time the document was entered in SAP; transfers, opening balances and
	# inventory postings have none, and the sync starts them at midnight.
	"posting_time": "DocTime",
	"item_code": "ItemCode",
	"warehouse": "WarehouseCode",
	"voucher_no": "DocEntry",
	"voucher_detail_no": "LineNum",
	"project": "ProjectCode",
	"stock_uom": "UoMCode",
	# A cancelled document and the document SAP posts to cancel it both leave the ledger.
	"is_cancelled": {"fieldname": "Cancelled", "transform": "sap_cancelled"},
}


def _stock_voucher(prefix):
	return {
		"fieldname": "DocEntry", "transform": "stock_entry_voucher",
		"transform_config": {"prefix": prefix},
	}


def _stock_value(fieldname, sign, header_discount=False):
	"""The inventory value SAP posted for a line, which the valuation pass uses as is.

	StockInmPrice is empty in these SAP databases; the line total (less the header
	discount) and PostedValueLC match the inventory account in SAP's journal entries.
	"""
	config = {"sign": sign}
	if header_discount:
		config["header_discount"] = 1
	return {
		"sap_stock_value": {"fieldname": fieldname, "transform": "sap_stock_value", "transform_config": config},
		"has_sap_stock_value": _constant(1),
	}


def _no_stock_value():
	"""SAP posts these at the item's moving average; the valuation pass works it out."""
	return {"sap_stock_value": _constant(0), "has_sap_stock_value": _constant(0)}


def _document_stock_line(factor, voucher_type, voucher_no=None, valued=True):
	mapping = {
		**STOCK_LINE, "actual_qty": _quantity(factor),
		"voucher_type": _constant(voucher_type),
	}
	if voucher_no:
		mapping["voucher_no"] = voucher_no
	mapping.update(_stock_value("LineTotal", factor, header_discount=True) if valued else _no_stock_value())
	return {"source_array": "DocumentLines", "sap_id_field": "DocEntry+LineNum", "field_mapping": mapping}

# SAP documents besides the stock documents that change warehouse stock.
STOCK_DOCUMENT_LEDGER_SOURCES = {
	"SAP Stock Purchase Invoice Detail": ("PurchaseInvoices", "purchase-invoice-stock:", _document_stock_line(1, "Purchase Invoice")),
	"SAP Stock Sales Invoice Detail": ("Invoices", "sales-invoice-stock:", _document_stock_line(-1, "Sales Invoice", valued=False)),
	"SAP Stock Sales Credit Note Detail": ("CreditNotes", "credit-stock:", _document_stock_line(1, "Sales Invoice", _stock_voucher("credit:"), valued=False)),
	"SAP Stock Purchase Credit Note Detail": ("PurchaseCreditNotes", "purchase-credit-stock:", _document_stock_line(-1, "Purchase Invoice", _stock_voucher("purchase-credit:"))),
	"SAP Stock Opening Balance Detail": ("InventoryOpeningBalances", "opening:", {
		"source_array": "InventoryOpeningBalanceLines",
		"sap_id_field": "DocumentEntry+LineNumber",
		"field_mapping": {
			**STOCK_LINE,
			"posting_date": _date("PostingDate"),
			"voucher_type": _constant("Stock Reconciliation"),
			"voucher_no": {
				"fieldname": "DocumentEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "opening:"},
			},
			"voucher_detail_no": "LineNumber",
			"actual_qty": "OpeningBalance",
			**_stock_value("PostedValueLC", 1),
		},
	}),
	"SAP Stock Purchase Return Detail": ("PurchaseReturns", "purchase-return-stock:", _document_stock_line(-1, "Purchase Receipt", _stock_voucher("purchase-return:"))),
}

# An inventory revaluation changes the value of stock on hand without moving any.
STOCK_REVALUATION_MAPPING = "SAP Stock Revaluation Detail"
STOCK_REVALUATION_SOURCE = ("MaterialRevaluation", "revaluation:", {
	"source_array": "MaterialRevaluationLines",
	"sap_id_field": "DocEntry+LineNum",
	"field_mapping": {
		"company": _context("company"),
		"posting_date": _date("DocDate"),
		"posting_time": "DocTime",
		"item_code": "ItemCode",
		"warehouse": "WarehouseCode",
		"voucher_type": _constant("Stock Reconciliation"),
		"voucher_no": _stock_voucher("revaluation:"),
		"voucher_detail_no": "LineNum",
		"actual_qty": _constant(0),
		**_stock_value("RevalAmountToStock", 1),
		"is_cancelled": {"fieldname": "Cancelled", "transform": "sap_cancelled"},
	},
})

REVIEW_MAPPINGS = {
	"SAP GL Journal Detail": {
		"source_array": "JournalEntryLines",
		"sap_filter": None,
		"sap_id_field": "JdtNum+Line_ID",
		"field_mapping": {
			"company": _context("company"),
			"posting_date": _date("ReferenceDate"),
			"transaction_date": _date("TaxDate"),
			"account": {
				"fieldname": "AccountCode", "transform": "lookup",
				"transform_config": {
					"doctype": "Account", "field": "account_number",
					"company_context": True, "required": True,
				},
			},
			"against": {"fieldname": "ContraAccount", "transform": "journal_against"},
			"cost_center": {"fieldname": "CostingCode", "transform": "journal_cost_center"},
			"debit": "Debit",
			"credit": "Credit",
			"debit_in_account_currency": _account_amount("FCDebit", "Debit"),
			"credit_in_account_currency": _account_amount("FCCredit", "Credit"),
			"account_currency": _account_currency(),
			"party_type": {"fieldname": "ShortName", "transform": "journal_party"},
			"party": {"fieldname": "ShortName", "transform": "journal_party"},
			"project": "ProjectCode",
			"remarks": "LineMemo",
			"voucher_type": {
				"fieldname": "JdtNum", "transform": "journal_original_voucher",
				"transform_config": {"part": "type"},
			},
			"voucher_no": {
				"fieldname": "JdtNum", "transform": "journal_original_voucher",
				"transform_config": {"part": "name"},
			},
			"docstatus": _constant(1),
			"voucher_subtype": "OriginalJournal",
			"voucher_detail_no": "Line_ID",
		},
	},
	"SAP Stock Item Warehouse Detail": {
		"enabled": 0,
		"source_array": "ItemWarehouseInfoCollection",
		"field_mapping": {
			"company": _context("company"),
			"item_code": "ItemCode",
			"warehouse": "WarehouseCode",
			"qty_after_transaction": "InStock",
			"valuation_rate": "StandardAveragePrice",
		},
	},
	"SAP Stock Purchase Receipt Detail": {
		"source_array": "DocumentLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {
			**STOCK_LINE, "actual_qty": _quantity(1), "voucher_type": _constant("Purchase Receipt"),
			**_stock_value("LineTotal", 1, header_discount=True),
		},
	},
	"SAP Stock Delivery Detail": {
		"source_array": "DocumentLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {**STOCK_LINE, "actual_qty": _quantity(-1), "voucher_type": _constant("Delivery Note"), **_no_stock_value()},
	},
	"SAP Stock Goods Receipt Detail": {
		"source_array": "DocumentLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {
			**STOCK_LINE,
			"actual_qty": _quantity(1),
			**_stock_value("LineTotal", 1),
			"voucher_type": _constant("Stock Entry"),
			"voucher_no": {
				"fieldname": "DocEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "receipt:"},
			},
		},
	},
	"SAP Stock Goods Issue Detail": {
		"source_array": "DocumentLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {
			**STOCK_LINE,
			"actual_qty": _quantity(-1),
			# The line price is only a default; SAP takes the item cost off stock.
			**_no_stock_value(),
			"voucher_type": _constant("Stock Entry"),
			"voucher_no": {
				"fieldname": "DocEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "issue:"},
			},
		},
	},
	"SAP Stock Transfer Detail": {
		"source_array": "StockTransferLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {
			**STOCK_LINE, "warehouse": "FromWarehouseCode", "actual_qty": _quantity(-1),
			"voucher_type": _constant("Stock Entry"), **_no_stock_value(),
			"voucher_no": {
				"fieldname": "DocEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "transfer:"},
			},
		},
	},
	"SAP Stock Transfer Receipt Detail": {
		"source_array": "StockTransferLines",
		"sap_id_field": "DocEntry+LineNum",
		"field_mapping": {
			**STOCK_LINE, "actual_qty": _quantity(1), "voucher_type": _constant("Stock Entry"),
			**_no_stock_value(),
			"voucher_no": {
				"fieldname": "DocEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "transfer:"},
			},
		},
	},
	"SAP Stock Posting Detail": {
		"enabled": 1,
		"source_array": "InventoryPostingLines",
		"sap_id_field": "DocumentEntry+LineNumber",
		"field_mapping": {
			**STOCK_LINE,
			"posting_date": _date("PostingDate"),
			"voucher_no": {
				"fieldname": "DocumentEntry", "transform": "stock_entry_voucher",
				"transform_config": {"prefix": "posting:"},
			},
			"voucher_detail_no": "LineNumber",
			"actual_qty": "Variance",
			**_stock_value("PostedValueLC", 1),
			"voucher_type": _constant("Stock Reconciliation"),
		},
	},
	"SAP Stock Counting Detail": {
		"enabled": 0,
		"source_array": "InventoryCountingLines",
		"sap_id_field": "DocumentEntry+LineNumber",
		"field_mapping": {
			**STOCK_LINE,
			"posting_date": _date("CountDate"),
			"voucher_no": "DocumentNumber",
			"voucher_detail_no": "LineNumber",
			"voucher_type": _constant("Stock Reconciliation"),
		},
	},
	"SAP Payment Incoming Detail": {
		"sap_filter": "DocType eq 'rCustomer'",
		"field_mapping": _payment_header("incoming:", "Receivable", "Customer"),
	},
	"SAP Payment Outgoing Detail": {
		"sap_filter": "DocType eq 'rSupplier'",
		"field_mapping": _payment_header("outgoing:", "Payable", "Supplier"),
	},
	"SAP Payment Incoming Allocation Detail": {
		"source_array": "PaymentInvoices",
		"sap_filter": "DocType eq 'rCustomer'",
		"sap_id_field": "__parent_DocEntry+__line_index",
		"field_mapping": _payment_allocation("incoming:", "Receivable", "Customer"),
	},
	"SAP Payment Outgoing Allocation Detail": {
		"source_array": "PaymentInvoices",
		"sap_filter": "DocType eq 'rSupplier'",
		"sap_id_field": "__parent_DocEntry+__line_index",
		"field_mapping": _payment_allocation("outgoing:", "Payable", "Supplier"),
	},
	"SAP Payment Sales Invoice Detail": {
		"field_mapping": _invoice_payment(
			"External Sales Invoice", "", "Receivable", "Customer"
		),
	},
	"SAP Payment Purchase Invoice Detail": {
		"field_mapping": _invoice_payment(
			"External Purchase Invoice", "", "Payable", "Supplier", verify_negative_invoice=True
		),
	},
	"SAP Payment Purchase Credit Note Detail": {
		"field_mapping": _credit_note_payment("External Journal Entry", "Payable", "Supplier"),
	},
	"SAP Payment Journal Party Detail": {
		"source_array": "JournalEntryLines",
		"sap_filter": JOURNAL_PARTY_FILTER,
		"sap_id_field": "JdtNum+Line_ID",
		"field_mapping": _journal_party_line(),
	},
	"SAP Payment Purchase Down Payment Detail": {
		"field_mapping": _invoice_payment(
			"External Purchase Invoice", "down-payment:", "Payable", "Supplier"
		),
	},
}

REVIEW_MAPPINGS.update({name: definition for name, (_, _, definition) in STOCK_DOCUMENT_LEDGER_SOURCES.items()})
REVIEW_MAPPINGS[STOCK_REVALUATION_MAPPING] = STOCK_REVALUATION_SOURCE[2]
