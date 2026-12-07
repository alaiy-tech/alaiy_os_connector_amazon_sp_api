# Copyright (c) 2026, Alaiy and contributors
# For license information, please see license.txt
"""Unit tests for reading a product type's sheet, the dry run, and the submission.

The SP-API client is mocked, so nothing here reaches Amazon. Plain unittest on
purpose: none of it needs a site, and `frappe.local` is never touched.
"""

import unittest
from unittest.mock import MagicMock, patch

import frappe

from alaiy_os_connector_amazon_sp_api.spapi import listings, product_types, validation
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiError

MP_ID = "A21TJRUUN4KGV"
MARKETPLACE = frappe._dict(name="Amazon.in", marketplace_id=MP_ID, currency="INR", language="en_IN")
CONNECTION = frappe._dict(name="Buyer A", selling_partner_id="SELLER1")


def _text(max_length=None, enum=None, min_length=None):
	value = {"type": "string"}
	if max_length:
		value["maxLength"] = max_length
	if min_length:
		value["minLength"] = min_length
	if enum:
		value["enum"] = enum
	return {"type": "array", "items": {"type": "object", "properties": {"value": value}}}


SCHEMA = {
	"required": ["item_name", "brand", "country_of_origin"],
	"properties": {
		"item_name": {"title": "Item Name", **_text(max_length=200, min_length=1), "maxItems": 1, "examples": [[{"value": "Cotton shirt"}]]},
		"brand": {"title": "Brand", **_text(max_length=50)},
		"country_of_origin": {"title": "Country of Origin", **_text(enum=["CN", "IN", "US"])},
		"supplier_declared_dg_hz_regulation": {"title": "DG Regulation", **_text(enum=["ghs", "not_applicable"])},
		"ghs_classification_class": {"title": "GHS Class", **_text()},
		"item_weight": {
			"title": "Item Weight",
			"type": "array",
			"items": {
				"type": "object",
				"properties": {"value": {"type": "number"}, "unit": {"type": "string", "enum": ["grams", "kilograms"]}},
			},
		},
		"variation_theme": {
			"title": "Variation Theme",
			"type": "array",
			"items": {"type": "object", "properties": {"name": {"enum": ["SIZE", "COLOR/SIZE"]}}},
		},
	},
	"allOf": [
		{
			"if": {
				"required": ["supplier_declared_dg_hz_regulation"],
				"properties": {"supplier_declared_dg_hz_regulation": {"contains": {"properties": {"value": {"const": "ghs"}}}}},
			},
			"then": {"required": ["ghs_classification_class"]},
		},
		{"if": {"required": ["item_weight"]}, "then": {"required": ["item_name"]}},
	],
}


class TestProductTypeSheet(unittest.TestCase):
	def setUp(self):
		patches = [
			patch.object(listings, "_marketplace", return_value=MARKETPLACE),
			patch.object(product_types, "get_definition", return_value=SCHEMA),
		]
		self.get_definition = patches[1].start()
		patches[0].start()
		for p in patches:
			self.addCleanup(p.stop)
		self.sheet = validation.product_type_sheet("SHIRT")

	def test_it_reads_the_definition_for_listing_in_this_marketplace(self):
		self.assertEqual(self.sheet["product_type"], "SHIRT")
		self.get_definition.assert_called_once_with("SHIRT", marketplace="Amazon.in")

	def test_required_attributes_are_listed(self):
		self.assertEqual(self.sheet["required"], ["item_name", "brand", "country_of_origin"])

	def test_if_then_clauses_become_conditional_requirements(self):
		self.assertEqual(
			self.sheet["conditional"],
			[
				{"attribute": "ghs_classification_class", "when": "supplier_declared_dg_hz_regulation is ghs"},
				{"attribute": "item_name", "when": "item_weight is set"},
			],
		)

	def test_limits_and_enums_are_read_off_the_value(self):
		attrs = self.sheet["attributes"]
		self.assertEqual(attrs["item_name"]["max_length"], 200)
		self.assertEqual(attrs["item_name"]["min_length"], 1)
		self.assertEqual(attrs["item_name"]["max_items"], 1)
		self.assertEqual(attrs["item_name"]["examples"], [[{"value": "Cotton shirt"}]])
		self.assertEqual(attrs["country_of_origin"]["enum"], ["CN", "IN", "US"])
		self.assertEqual(attrs["brand"]["title"], "Brand")

	def test_an_attribute_with_a_unit_names_its_other_fields(self):
		self.assertEqual(
			self.sheet["attributes"]["item_weight"]["fields"],
			{"unit": {"type": "string", "enum": ["grams", "kilograms"]}},
		)

	def test_a_long_enum_is_capped_and_says_how_long_it_was(self):
		schema = {"properties": {"color": {"title": "Color", **_text(enum=[f"c{i}" for i in range(120)])}}}
		with patch.object(product_types, "get_definition", return_value=schema):
			entry = validation.product_type_sheet("SHIRT")["attributes"]["color"]
		self.assertEqual(len(entry["enum"]), 50)
		self.assertEqual(entry["enum_total"], 120)

	def test_variation_themes_come_from_the_variation_theme_attribute(self):
		self.assertEqual(self.sheet["variation_themes"], ["SIZE", "COLOR/SIZE"])


def _sent(client):
	"""(path, params, body) of the one PUT a mocked client received."""
	client.put.assert_called_once()
	(path,), kwargs = client.put.call_args
	return path, kwargs["params"], kwargs["body"]


class _ListingCall(unittest.TestCase):
	"""A mocked SP-API client behind the connection scope, for the two PUT callers."""

	response = {}

	def setUp(self):
		self.client = MagicMock()
		self.client.put.return_value = self.response
		for p in (
			patch.object(listings, "_connection", return_value=CONNECTION),
			patch.object(listings, "_marketplace", return_value=MARKETPLACE),
			patch.object(validation, "SpApiClient", return_value=self.client),
		):
			p.start()
			self.addCleanup(p.stop)


class TestValidateListing(_ListingCall):
	response = {
		"sku": "NG-1",
		"status": "INVALID",
		"submissionId": "dry-1",
		"issues": [
			{"code": "90220", "message": "'Brand' is required.", "severity": "ERROR", "attributeNames": ["brand"]},
			{"code": "100", "message": "Title is long.", "severity": "WARNING", "attributeNames": ["item_name", "bullet_point"]},
		],
	}

	def test_it_asks_for_a_validation_preview_not_a_submission(self):
		validation.validate_listing("NG-1", "SHIRT", {"item_name": []})
		path, params, body = _sent(self.client)
		self.assertEqual(path, "/listings/2021-08-01/items/SELLER1/NG-1")
		self.assertEqual(params["mode"], "VALIDATION_PREVIEW")
		self.assertEqual(params["marketplaceIds"], MP_ID)
		self.assertEqual(params["issueLocale"], "en_US")
		self.assertEqual(body, {"productType": "SHIRT", "attributes": {"item_name": []}})

	def test_errors_and_warnings_come_back_with_their_attribute_names(self):
		result = validation.validate_listing("NG-1", "SHIRT", {})
		self.assertEqual(result["status"], "INVALID")
		self.assertEqual(
			[(i["severity"], i["code"], i["attribute_names"]) for i in result["issues"]],
			[("ERROR", "90220", "brand"), ("WARNING", "100", "item_name, bullet_point")],
		)

	def test_it_writes_nothing_locally(self):
		with patch.object(frappe, "get_doc") as get_doc, patch.object(listings, "draft_listing") as draft:
			validation.validate_listing("NG-1", "SHIRT", {})
		get_doc.assert_not_called()
		draft.assert_not_called()

	def test_a_non_default_requirement_is_sent(self):
		validation.validate_listing("NG-1", "SHIRT", {}, requirements="LISTING_OFFER_ONLY")
		self.assertEqual(_sent(self.client)[2]["requirements"], "LISTING_OFFER_ONLY")

	def test_a_http_failure_still_raises(self):
		self.client.put.side_effect = SpApiError("boom", status_code=500)
		with self.assertRaises(SpApiError):
			validation.validate_listing("NG-1", "SHIRT", {})

	def test_a_malformed_body_comes_back_as_issues_to_fix(self):
		self.client.put.side_effect = SpApiError(
			"bad", status_code=400,
			body={"errors": [{"code": "InvalidInput", "message": "item_name is not an array"}]})
		out = validation.validate_listing("NG-1", "SHIRT", {"item_name": "x"})
		self.assertEqual(out["status"], "INVALID")
		self.assertEqual(out["issues"][0]["code"], "InvalidInput")
		self.assertEqual(out["issues"][0]["severity"], "ERROR")


class TestSubmitListing(_ListingCall):
	accepted = {"sku": "NG-1", "status": "ACCEPTED", "submissionId": "sub-9", "issues": []}
	rejected = {
		"status": "INVALID",
		"submissionId": "sub-10",
		"issues": [{"code": "90244", "message": "Bad value.", "severity": "ERROR", "attributeNames": ["country_of_origin"]}],
	}

	def _submit(self, response, registered=True):
		self.client.put.return_value = response
		with (
			patch.object(frappe, "db", MagicMock(**{"exists.return_value": registered})),
			patch.object(listings, "draft_listing") as draft,
			patch.object(
				listings,
				"_record_submitted_creation",
				side_effect=lambda sku, resp, issues: {"submission_id": resp["submissionId"]},
			) as record,
		):
			result = validation.submit_listing("NG-1", "SHIRT", {"brand": []})
		return result, record, draft

	def test_it_is_a_real_submission_not_a_preview(self):
		self._submit(self.accepted)
		self.assertNotIn("mode", _sent(self.client)[1])

	def test_an_accepted_submission_is_recorded_with_its_id(self):
		result, record, _draft = self._submit(self.accepted)
		self.assertEqual(result, {"status": "ACCEPTED", "submission_id": "sub-9", "issues": []})
		record.assert_called_once_with("NG-1", self.accepted, [])

	def test_a_sku_not_in_the_register_is_drafted_before_recording(self):
		_result, _record, draft = self._submit(self.accepted, registered=False)
		draft.assert_called_once_with(
			"NG-1", product_type="SHIRT", marketplace="Amazon.in", connection="Buyer A", ignore_permissions=True
		)

	def test_a_rejection_returns_its_issues_without_raising_or_recording(self):
		result, record, draft = self._submit(self.rejected, registered=False)
		self.assertEqual(result["status"], "INVALID")
		self.assertIsNone(result["submission_id"])
		self.assertEqual(result["issues"][0]["attribute_names"], "country_of_origin")
		record.assert_not_called()
		draft.assert_not_called()
