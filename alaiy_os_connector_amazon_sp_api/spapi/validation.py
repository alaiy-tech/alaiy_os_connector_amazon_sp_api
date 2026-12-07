# Copyright (c) 2026, Alaiy and contributors
# For license information, please see license.txt
"""Checking a listing with Amazon before it is submitted, and submitting it.

For a caller that composes the attributes itself (an agent, not a register row)
and needs three things from Amazon: what a product type demands, whether a draft
meets it, and a submission whose rejection is data rather than an exception.

Every function runs in the caller's `connections.using(<Amazon Connection>)`
scope, like the rest of the write path, and so answers for that seller's
marketplace and selling partner.
"""

import frappe
from frappe import _

from alaiy_os_connector_amazon_sp_api.spapi import listings, product_types
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiClient, SpApiError
from alaiy_os_connector_amazon_sp_api.spapi.constants import DEFAULT_ISSUE_LOCALE

ENUM_CAP = 50
EXAMPLE_CAP = 3
# Keys every attribute value carries and no author chooses.
_ENVELOPE_KEYS = {"marketplace_id", "language_tag", "value"}


def _value_spec(prop):
	"""The object an attribute's value lives in: the array's items, or the property itself."""
	return (prop.get("items") if prop.get("type") == "array" else prop) or {}


def _capped_enum(spec):
	enum = [v for v in (spec.get("enum") or []) if isinstance(v, str)]
	return enum[:ENUM_CAP], len(enum)


def _attribute_entry(schema, name, prop):
	spec = _value_spec(prop)
	properties = spec.get("properties") or {}
	value = properties.get("value") or {}
	entry = {"title": product_types.attribute_title(schema, name), "type": value.get("type")}

	enum, total = _capped_enum(value)
	if enum:
		entry["enum"] = enum
		if total > len(enum):
			entry["enum_total"] = total
	for key, limit in (
		("max_length", value.get("maxLength")),
		("min_length", value.get("minLength")),
		("max_items", prop.get("maxItems")),
	):
		if limit is not None:
			entry[key] = limit
	if prop.get("examples"):
		entry["examples"] = prop["examples"][:EXAMPLE_CAP]

	# An attribute such as item_weight is a value and a unit; naming the other
	# keys is what lets a caller build it without guessing.
	fields = {}
	for key, sub in properties.items():
		if key in _ENVELOPE_KEYS:
			continue
		sub_enum = _capped_enum(sub)[0]
		fields[key] = {"type": sub.get("type"), **({"enum": sub_enum} if sub_enum else {})}
	if fields:
		entry["fields"] = fields
	return entry


def _consts(node):
	"""Every `const` and `enum` string under a JSON Schema fragment."""
	found = []
	if isinstance(node, dict):
		if isinstance(node.get("const"), str):
			found.append(node["const"])
		found.extend(v for v in node.get("enum") or [] if isinstance(v, str))
		for child in node.values():
			found.extend(_consts(child))
	elif isinstance(node, list):
		for child in node:
			found.extend(_consts(child))
	return found


def _condition_text(if_clause):
	"""A short plain statement of an `if`: which attributes are set, to what."""
	properties = if_clause.get("properties") or {}
	parts = []
	for name in if_clause.get("required") or []:
		values = _consts(properties.get(name))
		parts.append(f"{name} is {' or '.join(dict.fromkeys(values))}" if values else f"{name} is set")
	for name, sub in properties.items():
		if name not in (if_clause.get("required") or []):
			values = _consts(sub)
			if values:
				parts.append(f"{name} is {' or '.join(dict.fromkeys(values))}")
	return " and ".join(parts)


def _conditional_requirements(schema):
	"""[{attribute, when}] from the `allOf` of if/then clauses at the top of a schema."""
	out = []
	for clause in (schema or {}).get("allOf") or []:
		if_clause, then_clause = clause.get("if"), clause.get("then")
		if not isinstance(if_clause, dict) or not isinstance(then_clause, dict):
			continue
		when = _condition_text(if_clause)
		for name in then_clause.get("required") or []:
			out.append({"attribute": name, "when": when})
	return out


def _marketplace_name(marketplace_id):
	if not marketplace_id:
		return None
	name = frappe.db.get_value("Amazon Marketplace", {"marketplace_id": marketplace_id}, "name")
	if not name:
		frappe.throw(_("Unknown Amazon marketplace id {0}.").format(marketplace_id))
	return name


def product_type_sheet(product_type, marketplace_id=None):
	"""What Amazon demands of a product type, compact enough for an agent to read.

	Returns {product_type, required: [name], conditional: [{attribute, when}],
	attributes: {name: {title, type, enum?, enum_total?, max_length?, min_length?,
	max_items?, examples?, fields?}}, variation_themes: [name]}.

	`conditional` is what the schema's `allOf` if/then clauses add once the `when`
	attributes are present. `enum` is capped at 50 values and `enum_total` is
	there only when the cap cut it. `fields` appears on attributes made of more
	than a value (a unit, say) and maps each extra key to {type, enum?}.
	Throws when Amazon has no definition for the product type in this marketplace.
	"""
	mp = listings._marketplace(_marketplace_name(marketplace_id))
	schema = product_types.get_definition(product_type, marketplace=mp.name)
	if schema is None:
		frappe.throw(
			_("Amazon has no definition for product type {0} on this marketplace.").format(product_type)
		)

	properties = schema.get("properties") or {}
	themes = _value_spec(properties.get("variation_theme") or {}).get("properties", {}).get("name") or {}
	return {
		"product_type": product_type,
		"required": product_types.required_attributes(schema),
		"conditional": _conditional_requirements(schema),
		"attributes": {
			name: _attribute_entry(schema, name, prop)
			for name, prop in properties.items()
			if isinstance(prop, dict)
		},
		"variation_themes": _capped_enum(themes)[0],
	}


def _put_listing(sku, product_type, attributes, requirements, preview):
	"""PUT the listing and read the answer; an Amazon rejection is returned, never raised.

	Returns (connection, marketplace, status, response, issues). HTTP and auth
	failures still raise: they say nothing about the listing.
	"""
	conn = listings._connection()
	mp = listings._marketplace()
	body = {"productType": product_type, "attributes": attributes}
	# Omitted for LISTING, as `create_asin` does: Amazon's default is the catalog
	# entry, and that submission is the one already proven.
	if requirements and requirements != "LISTING":
		body["requirements"] = requirements
	params = {"marketplaceIds": mp.marketplace_id, "issueLocale": DEFAULT_ISSUE_LOCALE}
	if preview:
		params["mode"] = "VALIDATION_PREVIEW"

	try:
		resp = SpApiClient(conn).put(
			listings._seller_path(conn.selling_partner_id, sku), params=params, body=body, context="listing"
		)
	except SpApiError as e:
		if e.status_code != 400:
			listings._handle_forbidden(e)
		# A 400 is Amazon refusing the body itself (a malformed attribute), which
		# the author can fix just like a validation issue.
		issues = [
			{"code": err.get("code"), "message": err.get("message") or err.get("details"),
			 "severity": "ERROR", "attribute_names": ""}
			for err in ((e.body or {}).get("errors") or [])
			if isinstance(err, dict)
		] or [{"code": e.error_code, "message": e.message, "severity": "ERROR", "attribute_names": ""}]
		return conn, mp, "INVALID", None, issues

	issues = listings._issues_from(resp)
	status = ((resp or {}).get("status") or "").upper()
	if any(i["severity"] == "ERROR" for i in issues):
		status = "INVALID"
	return conn, mp, status, resp, issues


def validate_listing(sku, product_type, attributes, requirements="LISTING"):
	"""Amazon's free dry run of a listing. Records nothing, on Amazon or here.

	Returns {status, issues}. `status` is Amazon's (VALID or INVALID; INVALID
	whenever an issue has severity ERROR). `issues` is a list of {code, message,
	severity, attribute_names} where severity is ERROR or WARNING and
	attribute_names is the affected attributes joined by ", ".
	"""
	_conn, _mp, status, _resp, issues = _put_listing(sku, product_type, attributes, requirements, preview=True)
	return {"status": status, "issues": issues}


def submit_listing(sku, product_type, attributes, requirements="LISTING"):
	"""Submit a listing to Amazon for real, and record the submission.

	Returns {status, submission_id, issues}. An Amazon rejection comes back as
	status INVALID with its issues and `submission_id` None, and records nothing.
	On ACCEPTED the register row is stamped `pending` with the submission id, so
	`reconcile_pending_submissions` follows it up, exactly as for `create_asin`.
	The row is created first when the SKU is not in the register yet. ACCEPTED
	means queued, not live.
	"""
	conn, mp, status, resp, issues = _put_listing(sku, product_type, attributes, requirements, preview=False)
	if status != "ACCEPTED":
		return {"status": status, "submission_id": None, "issues": issues}

	# Amazon has the submission now; a failed local record must not hide its id.
	try:
		if not frappe.db.exists("Amazon Product Listing", sku):
			listings.draft_listing(
				sku,
				product_type=product_type,
				marketplace=mp.name,
				connection=conn.name,
				ignore_permissions=True,
			)
		submission_id = listings._record_submitted_creation(sku, resp, issues)["submission_id"]
	except Exception:
		frappe.log_error(frappe.get_traceback(), f"submit_listing: could not record {sku}")
		submission_id = (resp or {}).get("submissionId")
	return {"status": status, "submission_id": submission_id, "issues": issues}
