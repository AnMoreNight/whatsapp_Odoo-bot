"""WhatsApp templates for the messages the bot sends on its own (app/followups.py). WhatsApp delivers what a business writes in
its own words only within the 24 hours after the customer's last message; after that, only a template Meta has approved - each
number its own: the new one's at 360dialog, the older one's in the client's Odoo.

A send's text, as the client leaves it in the admin panel, is made a template there ("Enviar a Meta", app/panel.py): its blanks
- {dias}, {fecha}, {hora} - are the template's {{1}}, {{2}}... A text changed after that needs a template of its own, with a name
of its own (Meta doesn't let an approved one's words be changed at will): the newest one approved on the number is the one sent,
filled in with the blanks it was made with. Kept in data/panel.json ("templates"), newest first."""

import logging
import re
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple

import httpx

from app import odoo, odoo_channel, panel_store
from app.channels import Channel, all_channels
from app.whatsapp import send_template_message

logger = logging.getLogger("faq-bot")

# each blank a text can have: what it stands for (the panel says it) and the example Meta asks for
BLANKS = {"dias": ("los días desde que se le mandó el precio", "3"),
          "fecha": ("el día de la cita: martes 23 de diciembre", "martes 23 de diciembre"),
          "hora": ("la hora de la cita: a las 10:00, por la mañana...", "a las 10:00"),
          "problema": ("lo que falla - en el aviso a ustedes (app/alerts.py)", "la IA no tiene saldo")}
_BLANK_RE = re.compile(r"\{(" + "|".join(BLANKS) + r")\}")
LANGUAGE = "es"
APPROVED = "approved"
MISSING = "missing"  # not on that number
UNKNOWN = "unknown"  # it couldn't be asked
_RECHECK_SECONDS = 600  # Meta approves a template, or pauses it, any day
_states: Dict[Tuple[str, str], Tuple[float, str]] = {}  # (channel id, name) -> (when it was looked up, its state)
_TIMEOUT = 20


def body_of(text: str) -> Tuple[str, List[str]]:
    """The template's body for `text` - {{1}}, {{2}}... in place of its blanks - and the blanks, in that order."""
    names: List[str] = []

    def number(found: "re.Match[str]") -> str:
        names.append(found.group(1))
        return "{{%d}}" % len(names)

    return _BLANK_RE.sub(number, text.strip()), names


def fill(text: str, values: Dict[str, str]) -> str:
    """`text` with its blanks filled in."""
    return _BLANK_RE.sub(lambda found: values.get(found.group(1)) or found.group(0), text)


def problems(text: str, fills: Optional[Iterable[str]] = None) -> List[str]:
    """What's wrong with `text` as a send's text - and what Meta would refuse in a template of it: said in the panel. `fills`: the
    blanks that send fills in (app/followups.py FILLS) - another would reach the customer as written, "{fecha}", or as "-"."""
    found = []
    if not text.strip():
        return ["El texto está vacío."]
    body, names = body_of(text)
    usable = list(BLANKS) if fills is None else list(fills)
    unknown = sorted(set(re.findall(r"\{[^{}]*\}", _BLANK_RE.sub("", text))))
    unfilled = sorted({"{" + n + "}" for n in names if n not in usable})
    said = ([f"Huecos que el bot no conoce: {', '.join(unknown)}."] if unknown else []) + \
        ([f"Huecos que este envío no rellena: {', '.join(unfilled)}."] if unfilled else [])
    if said:
        found.append(" ".join(said) + " " + (f"Puede usar: {', '.join('{' + n + '}' for n in usable)}." if usable
                                             else "Este envío no lleva huecos."))
    if len(body) > 1024:
        found.append("Tiene más de 1024 caracteres: WhatsApp no lo acepta.")
    if re.match(r"\{\{", body) or re.search(r"\}\}[\s.!?¡¿,;:]*$", body):
        found.append("Meta no acepta un hueco ni al principio ni al final del texto.")
    return found


# ---- the templates of each send ------------------------------------------------------------------------------------

def records(kind: str, default: Optional[dict] = None) -> List[dict]:
    """The templates made for a send, newest first: {"name", "text", "blanks", "at", "category", "sent": {channel id: what happened}} -
    and the one the bot ships with (`default`: {"name", "text"}), last."""
    made = [r for r in (panel_store.get("templates") or {}).get(kind) or [] if isinstance(r, dict) and r.get("name")]
    if default and default.get("name") and not any(r["name"] == default["name"] for r in made):
        made.append({"name": default["name"], "text": default["text"], "blanks": body_of(default["text"])[1], "at": None})
    return made


def _channels() -> List[Channel]:
    return [c for c in all_channels() if c.enabled and not c.is_sandbox and (c.provider != "odoo" or odoo.is_configured())]


async def _state_360dialog(channel: Channel, name: str) -> str:
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.get(f"{channel.api_base_url.rstrip('/')}/v1/configs/templates",
                                    headers={"D360-API-KEY": channel.api_key}, params={"limit": 1000})
    response.raise_for_status()
    found = [t for t in response.json().get("waba_templates", []) if t.get("name") == name and t.get("language", LANGUAGE) == LANGUAGE]
    return str(found[0].get("status") or UNKNOWN).lower() if found else MISSING


async def _state_odoo(channel: Channel, name: str) -> str:
    rows = await odoo.search_read("whatsapp.template", [["wa_account_id", "=", channel.odoo_account_id], ["template_name", "=", name]],
                                  ["status"], limit=1, order="id desc")
    return str(rows[0]["status"]).lower() if rows else MISSING


async def state(channel: Channel, name: str, fresh: bool = False) -> str:
    """approved, pending, rejected, paused, draft... - MISSING when the number hasn't it, UNKNOWN when it couldn't be asked."""
    looked_up, found = _states.get((channel.id, name), (0.0, UNKNOWN))
    if fresh or found == UNKNOWN or time.time() - looked_up > _RECHECK_SECONDS:
        try:
            found = await (_state_odoo(channel, name) if channel.provider == "odoo" else _state_360dialog(channel, name))
        except (httpx.HTTPError, odoo.OdooError, ValueError) as exc:
            logger.warning("[%s] template %s: its state couldn't be read (%s)", channel.id, name, exc)
            found = UNKNOWN
        _states[(channel.id, name)] = (time.time(), found)
    return found


async def states(kind: str, default: Optional[dict] = None, fresh: bool = False) -> List[dict]:
    """Each template of a send and its state on each number - for the panel."""
    out = []
    for record in records(kind, default):
        on = {}
        for channel in _channels():
            on[channel.label] = await state(channel, record["name"], fresh)
        out.append({**record, "states": on})
    return out


async def send(channel: Channel, phone: str, kind: str, values: Dict[str, str], default: Optional[dict] = None,
               fits: Optional[Callable[[dict], bool]] = None, asking: Optional[Callable[[], None]] = None) -> Tuple[Optional[bool], str]:
    """A send as the newest template approved on `channel`: (True, its text) once sent - or once it may have gone (the number got
    it and didn't say): not to be sent again -, (False, "") if it was refused, (None, "") when there's no approved one to send.
    `asking`: called the moment it's asked of Odoo or 360dialog (app/followups.py: cut by a stop from then on, it may have gone)."""
    for record in records(kind, default):
        if (fits is not None and not fits(record)) or await state(channel, record["name"]) != APPROVED:
            continue  # `fits`: one that would read wrong now ("Buenos días" in the afternoon) isn't sent
        parameters = [" ".join(str(values.get(blank) or "-").split()) for blank in record.get("blanks") or []]  # one line each
        if channel.provider == "odoo":
            sent = await odoo_channel.send_template(channel, phone, record["name"], parameters, asking=asking)
        else:
            if asking is not None:
                asking()
            sent = send_template_message(channel, phone, record["name"], LANGUAGE, parameters)  # on the loop, as app/staff.py sends one
        if sent is None:
            logger.warning("[%s] template %s to %s: the number didn't say if it went - taken as sent, so it isn't sent twice",
                           channel.id, record["name"], phone)
        went = sent is not False
        return went, fill(record.get("text") or "", values) if went else ""
    return None, ""


# ---- making one: the client's "Enviar a Meta" ------------------------------------------------------------------------

async def _create_360dialog(channel: Channel, name: str, body: str, blanks: List[str], category: str) -> str:
    component = {"type": "BODY", "text": body}
    if blanks:
        component["example"] = {"body_text": [[BLANKS[blank][1] for blank in blanks]]}
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        response = await client.post(f"{channel.api_base_url.rstrip('/')}/v1/configs/templates", headers={"D360-API-KEY": channel.api_key},
                                     json={"name": name, "category": category.upper(), "language": LANGUAGE, "allow_category_change": True,
                                           "components": [component]})
    if response.status_code >= 400:
        return f"360dialog no lo aceptó: {response.text[:300]}"
    return "enviada"


async def _create_odoo(channel: Channel, name: str, body: str, blanks: List[str], category: str) -> str:
    partner_model = await odoo.search_read("ir.model", [["model", "=", "res.partner"]], ["id"], limit=1)
    values = {"name": name, "template_name": name, "wa_account_id": channel.odoo_account_id, "model_id": partner_model[0]["id"],
              "phone_field": "phone", "lang_code": LANGUAGE, "template_type": category.lower(), "header_type": "none", "body": body}
    # as Odoo's own form saves a new one: this model's create can't be called from outside
    template = odoo._ids(await odoo.call("whatsapp.template", "web_save", vals=values, specification={"id": {}}))[0]
    row = (await odoo.call("whatsapp.template", "read", ids=[template], fields=["variable_ids"]))[0]
    have = {v["name"]: v["id"] for v in await odoo.call("whatsapp.template.variable", "read", ids=row["variable_ids"], fields=["name"])} \
        if row["variable_ids"] else {}
    for number, blank in enumerate(blanks, start=1):  # free text, filled in as it's sent (odoo_channel.send_template)
        variable, example = "{{%d}}" % number, BLANKS[blank][1]
        if variable in have:
            await odoo.call("whatsapp.template.variable", "write", ids=[have[variable]], vals={"demo_value": example, "field_type": "free_text"})
        else:
            await odoo.create("whatsapp.template.variable", {"name": variable, "line_type": "body", "field_type": "free_text",
                                                             "demo_value": example, "wa_template_id": template})
    await odoo.call("whatsapp.template", "button_submit_template", ids=[template])
    return "enviada"


async def submit(kind: str, text: str, category: str, base_name: str) -> dict:
    """Make `text` a template on each number and send it to Meta for approval - a name of its own: `base_name`, else with _2, _3...
    The record it's kept as (records)."""
    body, blanks = body_of(text)
    taken = {r["name"] for r in records(kind)}
    name, n = base_name, 1
    while name in taken or any([await state(channel, name, fresh=True) not in (MISSING, UNKNOWN) for channel in _channels()]):
        n += 1
        name = f"{base_name}_{n}"
    sent = {}
    for channel in _channels():
        try:
            sent[channel.label] = await (_create_odoo(channel, name, body, blanks, category) if channel.provider == "odoo"
                                         else _create_360dialog(channel, name, body, blanks, category))
        except (httpx.HTTPError, odoo.OdooError, KeyError, IndexError) as exc:
            sent[channel.label] = f"no se pudo: {exc}"
        _states.pop((channel.id, name), None)
    record = {"name": name, "text": text.strip(), "blanks": blanks, "at": time.time(), "category": category, "sent": sent}
    made = panel_store.get("templates") or {}
    made[kind] = [record] + [r for r in made.get(kind) or [] if r.get("name") != name]
    panel_store.save("templates", made, f"plantilla {name} enviada a Meta")
    logger.info("panel: template %s made for %s - %s", name, kind, sent)
    return record
