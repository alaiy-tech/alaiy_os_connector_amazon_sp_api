# Copyright (c) 2026, Alaiy and contributors
# For license information, please see license.txt
"""Shared helpers for the SP-API OAuth self-authorize flow.

App identity (LWA client id/secret, SP app id, consent host) lives in
site_config.json — never per-seller and never in the browser. The seller
authorizes via Amazon's consent screen; we store only the returned refresh
token, encrypted, on the Amazon Connection Single.
"""

from urllib.parse import urlencode

import frappe
from frappe import _

from alaiy_os_connector_amazon_sp_api import app_config as config
from alaiy_os_connector_amazon_sp_api import connections
from alaiy_os_connector_amazon_sp_api.spapi import auth
from alaiy_os_connector_amazon_sp_api.spapi.client import SpApiClient, SpApiError, describe_forbidden

OAUTH_ROLES = ("System Manager", "Amazon Manager")
STATE_TTL = 600  # seconds


def require_oauth_role():
	"""Only an Amazon Manager / System Manager may drive the OAuth flow."""
	roles = set(frappe.get_roles())
	if not roles.intersection(OAUTH_ROLES):
		raise frappe.PermissionError(_("You are not permitted to connect an Amazon account."))


def redirect_uri():
	return f"{config.app_url()}/amazon-oauth/callback"


def checked_redirect_uri(redirect_to=None):
	"""The callback this round trip returns to: the bench's own, or an allowed other.

	An app with its own frontend on its own hostname — a buyer portal, say —
	cannot use the bench's callback: the browser would come back to a host the
	user has no session on. It names its own instead, and that name is only
	accepted from `amazon_allowed_redirect_uris`. Amazon refuses a URI the SP-API
	app does not have registered anyway, but that refusal comes on Amazon's
	screen, after the user has left; this one comes back to the caller, and keeps
	the bench from being used to bounce a consent code somewhere it never meant
	to send one.
	"""
	default = redirect_uri()
	if not redirect_to:
		return default
	redirect_to = redirect_to.strip().rstrip("/")
	if redirect_to == default or redirect_to in config.allowed_redirect_uris():
		return redirect_to
	# Thrown, not raised: frappe.throw puts the reason in the response, so the caller can tell the user
	# which URI to add to amazon_allowed_redirect_uris. A bare raise reaches the browser as a 403 with no
	# reason at all.
	frappe.throw(
		_("{0} is not an allowed Amazon OAuth redirect URI.").format(redirect_to), frappe.PermissionError
	)


def _state_cache_key(state):
	# Keyed by the state itself, never by the session that minted it.
	#
	# The round trip does not come back to the hostname it left from. The
	# redirect URI is built from `app_url`, and on a split deployment that is the
	# *other* host: the OS frontend owns the site's hostname and the Desk moves
	# to `desk.<host>`, or the reverse, depending on which side `app_url` points
	# at. Frappe's `sid` cookie carries no Domain attribute, so each of those two
	# hosts holds a session of its own — and a key built from the session id is
	# looked for, on the way back, in a session that never minted anything.
	#
	# The state is a 32-character `generate_hash`, single-use and TTL-bound, so
	# it is no easier to guess as a key than it was as a value. What the session
	# id used to provide is the user check in `consume_state` instead.
	return f"amazon_oauth_state::{state}"


def issue_state(connection=None, redirect_to=None):
	"""
	Mint a single-use state, remembering who it is for and what it authorises.

	The connection is stored with the state rather than re-resolved in the
	callback: by then the operator may have several, and Amazon tells us
	nothing about which one the round trip was for.

	The user is stored for the reason the cache key used to be the session id —
	so that a state can only ever be spent by the operator who started it. See
	`_state_cache_key` for why the session id itself cannot do that job here.

	`redirect_to` is stored too, already checked, because the code exchange has
	to name the very URI the consent screen was given — and by the callback the
	only party left that knows which one that was is this entry.
	"""
	entry = {"user": frappe.session.user, "connection": connections.resolve_name(connection)}
	if redirect_to:
		entry["redirect_uri"] = checked_redirect_uri(redirect_to)
	state = frappe.generate_hash(length=32)
	frappe.cache().set_value(_state_cache_key(state), entry, expires_in_sec=STATE_TTL)
	return state


def consume_state(received):
	"""
	The connection this state authorises, or None if it does not match.

	Answers rather than throws: a mismatch is the operator's stale tab or a
	back-button replay far more often than it is an attack, and both callbacks
	below report it as a failed connection with a "start again" message.

	None covers two things, which are one thing to the operator. There is no
	such state — expired, already spent, or never issued by this bench at all —
	or it belongs to somebody else. The second is the check that makes this
	safe to key on the state: a forged callback can only attach an Amazon
	account to this bench if it also arrives as the user who asked for one.

	Single-use — the entry is dropped whether or not the user checks out.
	"""
	stored = _consume(received)
	return stored.get("connection") if stored else None


def _consume(received):
	"""The whole state entry — connection and redirect URI — or None. See `consume_state`."""
	if not received:
		return None
	key = _state_cache_key(received)
	stored = frappe.cache().get_value(key)
	frappe.cache().delete_value(key)
	if not stored:
		return None
	if stored.get("user") != frappe.session.user:
		return None
	return stored


def consent_url(state, connection=None, redirect_to=None):
	"""Build the Amazon Seller Central consent URL.

	`redirect_to` must be the one `issue_state` was given for this state, so the
	exchange in `complete_authorization` names the same URI.
	"""
	config.assert_ready()

	connection = connections.resolve(connection)
	base = config.consent_base_url(connection.region)
	if not base:
		frappe.throw(_("No consent base URL for region {0}.").format(connection.region))

	params = {
		"application_id": config.sp_app_id(),
		"state": state,
		"redirect_uri": checked_redirect_uri(redirect_to),
	}
	# Draft apps must request the beta consent.
	if config.app_beta() or connection.app_status == "Draft":
		params["version"] = "beta"

	return f"{base}/apps/authorize/consent?{urlencode(params)}"


def store_refresh_token(refresh_token, selling_partner_id, connection=None):
	"""Persist the token on the named Amazon Connection (encrypted)."""
	connection = connections.for_write(connection)
	connection.refresh_token = refresh_token
	if selling_partner_id:
		connection.selling_partner_id = selling_partner_id
	connection.connected_at = frappe.utils.now_datetime()
	connection.last_status = "connected"
	connection.last_status_message = "Connected via OAuth"
	connection.save(ignore_permissions=True)
	return connection


def complete_authorization(code, state, selling_partner_id=None, error=None, error_description=None):
	"""Finish the consent round trip: check state, exchange, persist, verify.

	Shared by the *two* places Amazon's redirect can land, because which one it
	reaches is decided by `app_url` — that is, by which side of the deployment
	owns the site's hostname:

	  * `www/amazon_oauth_callback.py`, when Frappe serves the site (the Desk
	    keeps the hostname and the frontend, if any, is on its own).
	  * the OS's own `/amazon-oauth/callback` screen, via `api.complete_oauth`,
	    when the composed frontend owns the hostname and Frappe has moved to
	    `desk.<host>` — where the www page above is no longer reachable at all.

	Both have to behave identically, so the flow lives here once and neither
	caller decides anything.

	Returns `{"success", "message", "status", "selling_partner_id"}` and raises
	for nothing an operator can act on — every outcome here is something to tell
	them, and half of them arrive as a query parameter from Amazon rather than as
	an exception. Callers add their own role gate.
	"""
	# Amazon can redirect back with a refusal instead of a code.
	if error:
		return _failed(error_description or error)

	# The state names which connection this round trip authorises; Amazon sends
	# nothing that would let us work it out afterwards.
	stored = _consume(state)
	target = stored.get("connection") if stored else None
	if not target:
		return _failed(_("OAuth state mismatch. Please start the connection again."))

	if not code:
		return _failed(_("No authorization code returned by Amazon."))

	try:
		token_payload = auth.exchange_authorization_code(code, stored.get("redirect_uri") or redirect_uri())
	except auth.LwaError as e:
		return _failed(_("Token exchange failed: {0}").format(e.message))

	refresh_token = token_payload.get("refresh_token")
	if not refresh_token:
		return _failed(_("Amazon did not return a refresh token."))

	connection = store_refresh_token(refresh_token, selling_partner_id, connection=target)

	# Verify with a role-free preflight. Keep the token even if it fails — the
	# authorization succeeded, and a 403 here is usually a fixable region / beta /
	# role problem. Mark the connection `error` with an actionable message so the
	# operator can fix config and retry with Test connection instead of re-doing
	# the whole OAuth dance.
	try:
		SpApiClient(connection).preflight()
	except SpApiError as e:
		message = describe_forbidden(e, role_free=True) if e.is_forbidden() else e.message
		connection.set_status("error", message)
		# A GET request rolls back in Frappe unless we commit, which would drop the
		# stored token, the error status and the SP-API Log rows. The www callback
		# is exactly that GET; committing here costs the API caller nothing.
		frappe.db.commit()
		return {
			"success": False,
			"message": message,
			"status": "error",
			"selling_partner_id": connection.selling_partner_id,
		}

	connection.set_status("connected", "Connected and verified")
	frappe.db.commit()  # persist across the GET-request rollback (see above)
	return {
		"success": True,
		"message": _("Amazon account connected successfully."),
		"status": "connected",
		"selling_partner_id": connection.selling_partner_id,
	}


def _failed(message):
	"""A refusal that never reached the point of storing anything."""
	return {"success": False, "message": message, "status": None, "selling_partner_id": None}
