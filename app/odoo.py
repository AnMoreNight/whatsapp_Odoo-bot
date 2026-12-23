"""The client's Odoo (Odoo Online 19, sr-cleaner.odoo.com) through its JSON-2 API:
POST {ODOO_URL}/json/2/<model>/<method>, the method's arguments as a JSON object, an
API key as the bearer token. Off (is_configured() False) until ODOO_URL and
ODOO_API_KEY are set. Odoo's documentation reserves the API for the Custom plan; on
the client's Standard plan it worked when checked (2026-11-17) - if Odoo starts
refusing it, every call fails with OdooError and app/odoo_sync.py keeps the work. XML-RPC / JSON-RPC aren't used: Odoo removes
them in Odoo Online 21.1.

Every call can raise OdooError; app/odoo_sync.py keeps the work queued for later.
Nothing here talks to the customer, and the API key is never logged."""

import base64
import logging
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from app.config import settings

logger = logging.getLogger("faq-bot")

_TIMEOUT_SECONDS = 30
_transport: Optional[httpx.AsyncBaseTransport] = None  # a fake Odoo, in tests
_sync_transport: Optional[httpx.BaseTransport] = None  # ... for call_sync

TODO_ACTIVITY = "mail.mail_activity_data_todo"  # Odoo's own "To-Do" activity type


class OdooError(Exception):
    """A call Odoo refused, or that didn't reach it. `status` is Odoo's HTTP status (0: not
    reached); `missing` - what the call was about doesn't exist (a deleted record, an app
    that isn't installed): retrying won't help."""

    def __init__(self, message: str, status: int = 0, unsent: bool = False):
        super().__init__(message)
        self.status = status
        self.missing = status == 404
        # it surely did nothing: Odoo wasn't reached (no connection), or turned it down (4xx). A call that got no answer - a
        # timeout, a broken connection - or that failed while Odoo was at it (5xx) may have done what it was asked
        self.refused = unsent or 400 <= status < 500


# the request was sent, or part of it, and no answer came: Odoo may have done it
_MAY_HAVE_REACHED = (httpx.ReadTimeout, httpx.ReadError, httpx.WriteTimeout, httpx.WriteError, httpx.RemoteProtocolError)


def is_configured() -> bool:
    return bool(settings.odoo_url and settings.odoo_api_key)


def _error_detail(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(data, dict):
        return str(data.get("message") or data.get("name") or data)[:300]
    return str(data)[:300]


def _request(model: str, ids: Optional[Sequence[int]], params: dict) -> Tuple[dict, dict]:
    headers = {"Authorization": f"bearer {settings.odoo_api_key}"}
    if settings.odoo_db:
        headers["X-Odoo-Database"] = settings.odoo_db
    body = dict(params)
    if ids is not None:
        body["ids"] = list(ids)
    return headers, body


async def call(model: str, method: str, ids: Optional[Sequence[int]] = None, **params: Any) -> Any:
    """One public method of one model: `ids` the records it runs on (none for a model-level
    method like search_read or create), `params` its named arguments. Odoo's answer."""
    headers, body = _request(model, ids, params)
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, transport=_transport) as client:
            response = await client.post(f"{settings.odoo_url}/json/2/{model}/{method}", json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise OdooError(f"{model}.{method}: Odoo not reached ({type(exc).__name__})",
                        unsent=not isinstance(exc, _MAY_HAVE_REACHED)) from None
    return _answer(model, method, response)


def call_sync(model: str, method: str, ids: Optional[Sequence[int]] = None, **params: Any) -> Any:
    """call(), waiting for the answer - for the bot's replies on a number answered through Odoo
    (app/odoo_channel.py): sent in order, like the other replies."""
    headers, body = _request(model, ids, params)
    try:
        with httpx.Client(timeout=_TIMEOUT_SECONDS, transport=_sync_transport) as client:
            response = client.post(f"{settings.odoo_url}/json/2/{model}/{method}", json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise OdooError(f"{model}.{method}: Odoo not reached ({type(exc).__name__})",
                        unsent=not isinstance(exc, _MAY_HAVE_REACHED)) from None
    return _answer(model, method, response)


def _answer(model: str, method: str, response: httpx.Response) -> Any:
    if response.status_code == 401:
        raise OdooError(f"{model}.{method}: Odoo rejected the API key - expired or revoked: create a new one "
                        f"(Preferencias -> Seguridad de la cuenta -> Nueva clave API) and put it in ODOO_API_KEY", 401)
    if response.status_code >= 400:
        raise OdooError(f"{model}.{method}: Odoo answered {response.status_code} {_error_detail(response)}",
                        response.status_code)
    return response.json() if response.content else None


def _ids(value: Any) -> List[int]:
    """Record ids from what a method returned: an id, a list of ids, or [{"id": ...}]."""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, int):
        return [value]
    if isinstance(value, list):
        return [v if isinstance(v, int) else v.get("id") for v in value if isinstance(v, int) or isinstance(v, dict)]
    return []


async def search_read(model: str, domain: list, fields: List[str], limit: Optional[int] = None,
                      order: Optional[str] = None) -> List[dict]:
    params: Dict[str, Any] = {"domain": domain, "fields": fields}
    if limit:
        params["limit"] = limit
    if order:
        params["order"] = order
    return await call(model, "search_read", **params) or []


async def create(model: str, values: dict) -> int:
    created = _ids(await call(model, "create", vals_list=[values]))
    if not created:
        raise OdooError(f"{model}.create: no record id in Odoo's answer")
    return created[0]


async def write(model: str, record_id: int, values: dict) -> None:
    await call(model, "write", ids=[record_id], vals=values)


_fields_cache: Dict[str, Dict[str, dict]] = {}


async def fields_of(model: str) -> Dict[str, dict]:
    """The model's fields in this Odoo (name -> type) - asked once: field names change
    between versions (Odoo 18 dropped the contacts' separate mobile field)."""
    if model not in _fields_cache:
        _fields_cache[model] = await call(model, "fields_get", attributes=["type"]) or {}
    return _fields_cache[model]


def e164(phone: str) -> str:
    """WhatsApp's "34611222333" -> "+34611222333", how Odoo stores a sanitized phone."""
    return "+" + re.sub(r"\D", "", phone)


async def find_partner(phone: str) -> Optional[int]:
    """The contact with this phone - also one Odoo's own WhatsApp app created for the
    other number, so the two numbers share one contact. The oldest if there are several."""
    number = e164(phone)
    fields = await fields_of("res.partner")
    domains = []
    if "phone_sanitized" in fields:  # +34611222333, however it was typed
        domains.append([["phone_sanitized", "=", number]])
    if "phone_mobile_search" in fields:  # phone or mobile, spaces and prefix aside
        domains.append([["phone_mobile_search", "ilike", number[-9:]]])
    domains.append([["phone", "ilike", number[-9:]]])
    for domain in domains:
        found = await search_read("res.partner", domain, ["id"], limit=1, order="id")
        if found:
            return found[0]["id"]
    return None


_tag_ids: Dict[str, Optional[int]] = {}


async def tag_ids(names: Sequence[str]) -> List[int]:
    """The ids of the contact tags with these names - only tags that already exist in the
    client's Odoo: a missing one is skipped (and said once in the log), never created."""
    wanted = [n for n in dict.fromkeys(names) if n]
    unknown = [n for n in wanted if n not in _tag_ids]
    if unknown:
        found = await search_read("res.partner.category", [["name", "in", unknown]], ["id", "name"])
        for name in unknown:
            _tag_ids[name] = next((t["id"] for t in found if t["name"] == name), None)
            if _tag_ids[name] is None:
                logger.info("Odoo: no contact tag %r - not applied (config/odoo.json)", name)
    return [_tag_ids[n] for n in wanted if _tag_ids[n]]


_country_ids: Dict[str, Optional[int]] = {}


async def country_id(code: str) -> Optional[int]:
    if code not in _country_ids:
        found = await search_read("res.country", [["code", "=", code]], ["id"], limit=1)
        _country_ids[code] = found[0]["id"] if found else None
    return _country_ids[code]


async def find_or_create_partner(phone: str, name: Optional[str], city: Optional[str] = None,
                                 zip_code: Optional[str] = None, note: str = "", tags: Sequence[str] = (),
                                 country_code: Optional[str] = None) -> Tuple[int, bool]:
    """The customer's contact (id, created?) - one there is already is left as it is (fill_in)."""
    partner_id = await find_partner(phone)
    if partner_id:
        return partner_id, False
    values: Dict[str, Any] = {"name": name or e164(phone), "phone": e164(phone)}
    if city:
        values["city"] = city
    if zip_code:
        values["zip"] = zip_code
    if note:
        values["comment"] = note
    if country_code:
        country = await country_id(country_code)
        if country:
            values["country_id"] = country
    found_tags = await tag_ids(tags)
    if found_tags:
        values["category_id"] = [[4, t] for t in found_tags]
    return await create("res.partner", values), True


async def fill_in(partner_id: int, city: Optional[str] = None, zip_code: Optional[str] = None, tags: Sequence[str] = (),
                  country_code: Optional[str] = None) -> None:
    """Give the contact what it lacks: where they live, if it says nothing of it - half of one address and half of another is no
    address -, the country, the tags it doesn't have yet (an item added to the request: its service's tag). What staff typed in
    Odoo is never overwritten, and no tag is ever removed."""
    current = (await call("res.partner", "read", ids=[partner_id],
                          fields=["street", "city", "zip", "country_id", "category_id"]) or [{}])[0]
    missing: Dict[str, Any] = {}
    if not any(current.get(field) for field in ("street", "city", "zip")):
        missing = {field: value for field, value in (("city", city), ("zip", zip_code)) if value}
    if country_code and not current.get("country_id"):
        country = await country_id(country_code)
        if country:
            missing["country_id"] = country
    new_tags = [t for t in await tag_ids(tags) if t not in (current.get("category_id") or [])]
    if new_tags:
        missing["category_id"] = [[4, t] for t in new_tags]
    if missing:
        await write("res.partner", partner_id, missing)


async def post_note(partner_id: int, html: str, files: Sequence[Tuple[str, bytes, str]] = ()) -> int:
    """An internal note on the contact's chatter, with `files` (name, bytes, MIME type)
    attached - staff see it in the contact, the customer never does."""
    attachments = []
    for name, data, mime_type in files:
        attachments.append(await create("ir.attachment", {
            "name": name, "datas": base64.b64encode(data).decode("ascii"), "mimetype": mime_type,
            "res_model": "res.partner", "res_id": partner_id}))
    result = await call("res.partner", "message_post", ids=[partner_id], body=html, body_is_html=True,
                        message_type="comment", subtype_xmlid="mail.mt_note", attachment_ids=attachments)
    return (_ids(result) or [0])[0]


_user_ids: Dict[str, Optional[int]] = {}


async def user_id(login: str) -> Optional[int]:
    """The Odoo user with this login (their email, usually) - None if there's none."""
    if login not in _user_ids:
        found = await search_read("res.users", [["login", "=", login]], ["id"], limit=1)
        _user_ids[login] = found[0]["id"] if found else None
        if not found:
            logger.warning("Odoo: no user with login %r (ODOO_REVIEW_USER) - activities go to the API's own user", login)
    return _user_ids[login]


_own_uid: Optional[int] = None


async def own_user_id() -> Optional[int]:
    """The Odoo user the API key belongs to (SR Cleaner's: "Sr Cleaner")."""
    global _own_uid
    if _own_uid is None:
        _own_uid = ((await call("res.users", "context_get")) or {}).get("uid")
    return _own_uid


async def schedule_todo(partner_id: int, summary: str, html: str, deadline: str,
                        assignee: Optional[int] = None) -> int:
    """A To-Do activity on the contact - it shows in the assignee's activity menu until marked done."""
    params: Dict[str, Any] = {"act_type_xmlid": TODO_ACTIVITY, "date_deadline": deadline,
                              "summary": summary, "note": html}
    if assignee:
        params["user_id"] = assignee
    result = await call("res.partner", "activity_schedule", ids=[partner_id], **params)
    return (_ids(result) or [0])[0]


async def mark_done(activity_id: int, feedback: str) -> None:
    """Mark the activity done - Odoo logs it on the contact with the feedback. One already
    done or deleted in Odoo is left as it is."""
    try:
        await call("mail.activity", "action_feedback", ids=[activity_id], feedback=feedback)
    except OdooError as exc:
        if not exc.missing:
            raise


async def create_lead(partner_id: int, name: str, html: str, phone: str) -> Optional[int]:
    """A CRM opportunity for the contact - None when the CRM app isn't installed."""
    try:
        return await create("crm.lead", {"name": name, "partner_id": partner_id, "type": "opportunity",
                                         "description": html, "phone": e164(phone)})
    except OdooError as exc:
        if exc.missing:
            logger.info("Odoo: no CRM app - the company request stays on the contact only")
            return None
        raise
