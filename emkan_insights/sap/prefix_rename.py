"""Add the company prefix to many SAP-imported records at once.

``frappe.rename_doc`` updates every linking table once per record, which takes hours for
hundreds of suppliers on ledgers with a million rows. This does the same work with one
statement per linking field for the whole set: link fields, dynamic links, child rows,
and the records themselves. Where the prefixed record already exists (a resync created
it), the old record is merged into it: its links move over and it is deleted.
"""

from __future__ import annotations

import frappe
from frappe.model.dynamic_links import get_dynamic_link_map
from frappe.model.rename_doc import get_link_fields

CHUNK = 500


def prefix_names(doctype: str, names: list[str], prefix: str) -> dict:
	"""Rename ``name`` to ``f"{prefix}{name}"`` for each name; returns counts."""
	names = sorted({str(name) for name in names if name and not str(name).startswith(prefix)})
	names = [name for name in names if frappe.db.exists(doctype, name)]
	if not names:
		return {"renamed": 0, "merged": 0}
	meta = frappe.get_meta(doctype)
	if (meta.autoname or "").startswith("field:"):
		raise frappe.ValidationError(f"{doctype} names come from a field; rename it with frappe.rename_doc.")
	existing = set(frappe.get_all(
		doctype, filters={"name": ["in", [f"{prefix}{name}" for name in names]]},
		pluck="name", limit_page_length=0,
	))
	merged = [name for name in names if f"{prefix}{name}" in existing]
	renamed = [name for name in names if f"{prefix}{name}" not in existing]

	for chunk in _chunks(names):
		_update_links(doctype, chunk, prefix)
	child_tables = [field.options for field in meta.get_table_fields()]
	for chunk in _chunks(renamed):
		_rename_records(doctype, child_tables, chunk, prefix)
	for chunk in _chunks(merged):
		_delete_records(doctype, child_tables, chunk)
	return {"renamed": len(renamed), "merged": len(merged)}


def _chunks(values: list[str]):
	for start in range(0, len(values), CHUNK):
		yield values[start:start + CHUNK]


def _placeholders(values: list[str]) -> str:
	return ", ".join(["%s"] * len(values))


def _update_links(doctype: str, names: list[str], prefix: str) -> None:
	for field in get_link_fields(doctype):
		if field.get("issingle"):
			_update_single(field["parent"], field["fieldname"], names, prefix)
			continue
		if not frappe.db.has_column(field["parent"], field["fieldname"]):
			continue
		frappe.db.sql(
			f"""update `tab{field['parent']}` set `{field['fieldname']}` = concat(%s, `{field['fieldname']}`)
			where `{field['fieldname']}` in ({_placeholders(names)})""",
			[prefix, *names],
		)
	for field in get_dynamic_link_map().get(doctype, []):
		parent_meta = frappe.get_meta(field.parent)
		if parent_meta.is_virtual:
			continue
		if parent_meta.issingle:
			if frappe.db.get_single_value(field.parent, field.options) == doctype:
				_update_single(field.parent, field.fieldname, names, prefix)
			continue
		frappe.db.sql(
			f"""update `tab{field.parent}` set `{field.fieldname}` = concat(%s, `{field.fieldname}`)
			where `{field.options}` = %s and `{field.fieldname}` in ({_placeholders(names)})""",
			[prefix, doctype, *names],
		)


def _update_single(doctype: str, fieldname: str, names: list[str], prefix: str) -> None:
	value = frappe.db.get_single_value(doctype, fieldname)
	if value in names:
		frappe.db.set_single_value(doctype, fieldname, f"{prefix}{value}")


def _rename_records(doctype: str, child_tables: list[str], names: list[str], prefix: str) -> None:
	frappe.db.sql(
		f"update `tab{doctype}` set name = concat(%s, name) where name in ({_placeholders(names)})",
		[prefix, *names],
	)
	for child in child_tables:
		frappe.db.sql(
			f"""update `tab{child}` set parent = concat(%s, parent)
			where parenttype = %s and parent in ({_placeholders(names)})""",
			[prefix, doctype, *names],
		)


def _delete_records(doctype: str, child_tables: list[str], names: list[str]) -> None:
	for child in child_tables:
		frappe.db.sql(
			f"delete from `tab{child}` where parenttype = %s and parent in ({_placeholders(names)})",
			[doctype, *names],
		)
	frappe.db.sql(f"delete from `tab{doctype}` where name in ({_placeholders(names)})", names)
