"""The admin panel - the client (2026-12-22) chose what to change without us:
 1 general texts and the CV address (Textos)          8 the price table, by hand or as an Excel file (Precios)
 2 the bot's own phrases (Frases)                     9 surcharges, discounts, extra euros by town (Recargos)
 3 the FAQ: change, add, take out (Preguntas)        10 zones served or not (Zonas)
 4 temporary notices with start and end (Avisos)     11 the bot stopped or started per customer, the staff pause (Clientes)
 5-6 each send on or off, its days, hour, text       12 statistics (Estadísticas)
     (Recordatorios)                                 13 alerts: a number disconnected, the AI without credit (Alertas)
 7 what will be sent, cancelled per customer; the visits (Envíos)
At /admin on the bot's own address, in Spanish, behind ADMIN_PASSWORD - without it, there's no panel. The password can be changed
in the panel (Contraseña, next to Salir): kept hashed in data/panel_password, in force until ADMIN_PASSWORD changes in .env - the
way back in when it's forgotten. What it changes is kept
by app/panel_store.py: phrases, FAQ, prices and zones once the bot restarts ("Aplicar cambios"), the rest at once.

Security: a signed session cookie (HttpOnly, SameSite=Strict, Secure over https), a token of the session in every form, logins
limited per address and overall, nothing cached by the browser. Pages are written here - no templates, no JavaScript but the
Excel upload."""

import asyncio
import hashlib
import hmac
import html
import io
import json
import logging
import os
import re
import secrets
import string
import time
import unicodedata
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import (alerts, faq, followups, jobs, locations, notices, panel_store, pricing, services, stats, store, templates,
                 visits)
from app.config import settings
from app import conversation as conversations
from app.intake import opening_greeting, part_of_day, spain_salutation, with_greeting

logger = logging.getLogger("faq-bot")

router = APIRouter()

# app/main.py: the bot started again for a customer (as staff's /bot) / stopped for them
start_bot: Optional[Callable[[str], Awaitable[None]]] = None
stop_bot: Optional[Callable[[str], Awaitable[None]]] = None

_MADRID = ZoneInfo("Europe/Madrid")
_COOKIE = "panel"
_SESSION_SECONDS = 12 * 3600
_FAILURE_WINDOW = 900
_MAX_FAILURES_PER_ADDRESS = 5
_MAX_FAILURES = 50  # from everywhere: what a guesser spreading over addresses gets - not a browser that has logged in (_DEVICE_COOKIE)
_failures: Dict[str, List[float]] = defaultdict(list)
_DEVICE_COOKIE = "panel_device"  # a browser the password was right in: the failures from everywhere don't lock it out
_DEVICE_SECONDS = 180 * 86400
_MAX_BODY = 6 * 1024 * 1024  # the Excel of prices
_MAX_FORM = 2 * 1024 * 1024  # any form of the panel, the longest (the FAQ, the prices) well under it
_MAX_FIELDS = 5000
_MAX_LOGIN = 4096
_secret: Optional[bytes] = None
_PASSWORD_ITERATIONS = 600_000  # PBKDF2-SHA256, for the password set in the panel: about 0.15 s - in a thread, the bot goes on
_PASSWORD_MIN, _PASSWORD_MAX = 10, 200
_password: Optional[dict] = None  # that password, as data/panel_password keeps it - read once (_panel_password)
_password_read = False
_STATES_TIMEOUT = 12  # asking 360dialog and Odoo for the templates' state
_WHATSAPP_LIMIT = 4096  # the longest text WhatsApp sends

_NAV = (("/admin/textos", "Textos"), ("/admin/frases", "Frases"), ("/admin/faq", "Preguntas"),
        ("/admin/avisos", "Avisos"), ("/admin/recordatorios", "Recordatorios"), ("/admin/envios", "Envíos y citas"),
        ("/admin/precios", "Precios"), ("/admin/recargos", "Recargos"), ("/admin/zonas", "Zonas"), ("/admin/clientes", "Clientes"),
        ("/admin/estadisticas", "Estadísticas"), ("/admin/alertas", "Alertas"), ("/admin/registro", "Registro"))
_HOME = _NAV[0][0]  # the page the panel opens on: after the login, from /admin and from the logo
_PASSWORD_PAGE = "/admin/contrasena"  # not a tab: a button next to "Salir"
_PART_NAMES = {"phrases": "frases", "faq": "preguntas frecuentes", "prices": "precios y recargos", "zones": "zonas"}
_LOG_NAMES = {**_PART_NAMES, "phrases_before": "frases", "process_info": "textos generales", "process_info_before": "textos generales",
              "cv_email": "correo para currículums", "notices": "avisos", "reminders": "recordatorios", "templates": "plantillas",
              "pause": "pausa", "customers": "clientes", "visits": "citas", "sends": "envíos",
              "password": "contraseña"}

_CSS = """
body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;background:#f5f6f8;color:#1d2330;font-size:15px}
.top{position:sticky;top:0;z-index:20;box-shadow:0 1px 3px rgba(16,24,40,.08)}
.bar{max-width:1212px;margin:0 auto;padding:0 16px;display:flex;align-items:center;gap:12px;box-sizing:border-box}
header{background:#1f3b57;color:#fff}header .bar{min-height:56px;justify-content:space-between}
.brand{display:flex;align-items:center;gap:10px;min-width:0;color:#fff;text-decoration:none}
.brand .logo{flex:none;width:32px;height:32px;border-radius:8px;background:#fff;color:#1f3b57;display:flex;align-items:center;justify-content:center}
.brand b{font-size:16px;white-space:nowrap}
.brand .sub{color:#c3d1df;font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;border-left:1px solid rgba(255,255,255,.3);padding-left:10px}
button.exit{flex:none;background:transparent;border-color:rgba(255,255,255,.55);color:#fff;padding:6px 16px}
button.exit:hover,a.exit:hover,a.exit.on{background:rgba(255,255,255,.14);border-color:#fff}
.acts{flex:none;display:flex;align-items:center;gap:8px}
a.exit{border:1px solid rgba(255,255,255,.55);border-radius:6px;color:#fff;text-decoration:none;padding:6px 16px}
nav{background:#fff;border-bottom:1px solid #dde1e6;position:relative}nav .bar{gap:2px;flex-wrap:wrap;padding:0 6px;position:relative}
nav a{padding:12px 10px 10px;color:#475467;text-decoration:none;border-bottom:2px solid transparent;white-space:nowrap;font-size:14px;font-weight:500}
nav a:hover{color:#1f3b57;border-bottom-color:#c5ccd6}nav a.on{color:#1f3b57;border-bottom-color:#1f3b57}
@media (max-width:760px){header .bar{min-height:52px}.brand .sub{display:none}button.exit,a.exit{padding:6px 10px}
nav .bar{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none}nav .bar::-webkit-scrollbar{display:none}
nav::after{content:"";position:absolute;top:0;right:0;bottom:1px;width:28px;background:linear-gradient(90deg,rgba(255,255,255,0),#fff);pointer-events:none}}
main{max-width:1180px;margin:0 auto;padding:16px}
h1{font-size:21px;margin:6px 0 14px}h2{font-size:17px;margin:22px 0 8px}
.box{background:#fff;border:1px solid #dde1e6;border-radius:8px;padding:12px 14px;margin:10px 0}
.ok{background:#e8f6ec;border-color:#9fd3ad}.err{background:#fdecec;border-color:#efa3a3}.warn{background:#fff6e0;border-color:#f0cf7a}
.muted{color:#667085;font-size:13px}
textarea{width:100%;box-sizing:border-box;font:inherit;padding:6px;border:1px solid #c5ccd6;border-radius:6px}
input[type=text],input[type=email],input[type=password],input[type=number],input[type=date],select{font:inherit;padding:5px 6px;
border:1px solid #c5ccd6;border-radius:6px}
button{font:inherit;padding:6px 12px;border-radius:6px;border:1px solid #1f3b57;background:#1f3b57;color:#fff;cursor:pointer}
button.light{background:#fff;color:#1f3b57}button.danger{background:#b42318;border-color:#b42318}
table{border-collapse:collapse;width:100%;background:#fff}th,td{border:1px solid #e3e6ea;padding:5px 7px;text-align:left;vertical-align:top}
th{background:#eef1f5;font-weight:600}td.num{text-align:right}
.grid{overflow-x:auto}.grid input{width:64px;padding:3px}.grid td,.grid th{white-space:nowrap;font-size:13px}
form.inline{display:inline}label{display:block;margin:6px 0 3px;font-weight:600}
.row{display:flex;gap:10px;flex-wrap:wrap;align-items:end}
"""
_BRAND = ('<a class="brand" href="' + _HOME + '"><span class="logo"><svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true">'
          '<path fill="currentColor" d="M4 4h16a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H9l-4.5 3.6a.5.5 0 0 1-.8-.4V17H4a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2z"/>'
          '</svg></span><b>SR Cleaner</b><span class="sub">Panel del bot de WhatsApp</span></a>')
# on a phone the tabs are one row that scrolls: the open one is brought into view - the row only, never the page
_NAV_SCRIPT = ('<script>(function(){var n=document.querySelector("nav .bar"),a=n&&n.querySelector("a.on");'
               'if(a&&n.scrollWidth>n.clientWidth)n.scrollLeft=a.offsetLeft-(n.clientWidth-a.offsetWidth)/2;})();</script>')


# ---- helpers -------------------------------------------------------------------------------------------------------

def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _when(at: Optional[float]) -> str:
    return datetime.fromtimestamp(at, _MADRID).strftime("%d/%m/%Y %H:%M") if at else ""


def _enabled() -> bool:
    return bool(settings.admin_password)


def _server_secret() -> bytes:
    """A random secret made once and kept next to the database (data/panel_secret). With the password, it signs the panel's
    cookies and links - changing the password logs everyone out -, but the password alone doesn't: a signed link seen by others
    (a screenshot, a log) would let them try passwords offline."""
    global _secret
    if _secret is None:
        path = panel_store.PATH.with_name("panel_secret")
        try:
            found = path.read_bytes()
        except OSError:
            found = b""
        if len(found) < 32:
            found = secrets.token_bytes(32)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(found)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        _secret = found
    return _secret


def _key() -> bytes:
    """What signs the panel's cookies and links: the server's secret with the password in force - the one set in the panel (its
    hash), else ADMIN_PASSWORD."""
    record = _panel_password()
    secret = "set:" + record["hash"] if record else (settings.admin_password or "")
    return hmac.new(_server_secret(), b"srcleaner-panel:" + secret.encode(), hashlib.sha256).digest()


def _env_mark() -> str:
    """ADMIN_PASSWORD (.env) as the record of the panel's password notes it, keyed by the server's secret: once it's another - put
    on the server when the panel's is forgotten -, that one is in force again."""
    return hmac.new(_server_secret(), b"admin-env:" + (settings.admin_password or "").encode(), hashlib.sha256).hexdigest()


def _panel_password() -> Optional[dict]:
    """The password set in the panel (_set_password) - None when there's none, or ADMIN_PASSWORD has changed since."""
    global _password, _password_read
    if not _password_read:
        try:
            record = json.loads(panel_store.PATH.with_name("panel_password").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = None
        fits = (isinstance(record, dict) and all(isinstance(record.get(k), str) for k in ("salt", "hash", "env"))
                and isinstance(record.get("iterations"), int))
        _password, _password_read = (record if fits else None), True
    return _password if _password and hmac.compare_digest(_password["env"], _env_mark()) else None


def _hashed(password: str, salt: str, iterations: int) -> str:
    """The password's hash: salted, and with the server's secret - the file alone lets no one try passwords. NFKC: an "ñ" is one
    whatever keyboard typed it."""
    return hashlib.pbkdf2_hmac("sha256", unicodedata.normalize("NFKC", password).encode(), bytes.fromhex(salt) + _server_secret(),
                               iterations).hex()


def _password_ok(given: str) -> bool:
    """Whether it's the password in force: the panel's - slow on purpose, so it's asked in a thread -, else ADMIN_PASSWORD."""
    record = _panel_password()
    if record:
        return hmac.compare_digest(_hashed(given, record["salt"], record["iterations"]), record["hash"])
    return hmac.compare_digest(given.encode(), (settings.admin_password or "").encode())


def _set_password(new: str) -> None:
    """The new password, kept hashed in data/panel_password, readable by the bot's user only: whatever was signed with the one
    before - every session, every browser known - is no longer valid."""
    global _password, _password_read
    salt = secrets.token_hex(16)
    record = {"salt": salt, "iterations": _PASSWORD_ITERATIONS, "hash": _hashed(new, salt, _PASSWORD_ITERATIONS), "env": _env_mark(),
              "at": time.time()}
    path = panel_store.PATH.with_name("panel_password")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        try:
            os.chmod(temporary, 0o600)  # one left over from before keeps its own
        except OSError:
            pass
        json.dump(record, f)
    os.replace(temporary, path)
    _password, _password_read = record, True


def _sign(value: str) -> str:
    return hmac.new(_key(), value.encode(), hashlib.sha256).hexdigest()


def _new_session() -> str:
    expires, nonce = str(int(time.time()) + _SESSION_SECONDS), secrets.token_hex(8)
    return f"{expires}.{nonce}.{_sign(expires + '.' + nonce)}"


def _session(request: Request) -> Optional[str]:
    parts = (request.cookies.get(_COOKIE) or "").split(".")
    if len(parts) != 3 or not parts[0].isdigit() or int(parts[0]) < time.time():
        return None
    return ".".join(parts) if hmac.compare_digest(parts[2], _sign(parts[0] + "." + parts[1])) else None


def _csrf(session: str) -> str:
    return _sign("csrf:" + session)[:32]


def _address(request: Request) -> str:
    """Where a login comes from - ngrok puts the visitor's address last in X-Forwarded-For."""
    forwarded = [a.strip() for a in (request.headers.get("x-forwarded-for") or "").split(",") if a.strip()]
    return forwarded[-1] if forwarded else (request.client.host if request.client else "?")


def _too_many(address: str, known_device: bool = False) -> bool:
    now = time.time()
    for key in (address, "*"):
        _failures[key] = [at for at in _failures[key] if now - at < _FAILURE_WINDOW]
    return len(_failures[address]) >= _MAX_FAILURES_PER_ADDRESS or (not known_device and len(_failures["*"]) >= _MAX_FAILURES)


def _attempt(address: str) -> float:
    """A password tried: counted as a failure before it's checked (in a thread), so many sent at once count at once."""
    now = time.time()
    _failures[address].append(now)
    _failures["*"].append(now)
    return now


def _right(address: str, tried: float) -> None:
    """It was right: that address starts afresh, and the try isn't a failure from everywhere either."""
    _failures.pop(address, None)
    if tried in _failures["*"]:
        _failures["*"].remove(tried)


def _new_device() -> str:
    issued, nonce = str(int(time.time())), secrets.token_hex(8)
    return f"{issued}.{nonce}.{_sign('device:' + issued + '.' + nonce)}"


def _known_device(request: Request) -> bool:
    """A browser the password was right in, in the last months: others' failures don't lock the client out of their own panel."""
    parts = (request.cookies.get(_DEVICE_COOKIE) or "").split(".")
    return (len(parts) == 3 and parts[0].isdigit() and time.time() - int(parts[0]) < _DEVICE_SECONDS
            and hmac.compare_digest(parts[2], _sign("device:" + parts[0] + "." + parts[1])))


def _headers(response: Response) -> Response:
    response.headers.update({
        "Cache-Control": "no-store", "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; "
                                   "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"})
    return response


def _not_found() -> Response:
    return _headers(Response(status_code=404))


def _redirect(path: str, ok: str = "", error: str = "") -> Response:
    """To `path`, saying `ok` or `error` there - signed: a link made elsewhere can't put words in the panel."""
    query = "&".join(f"{k}={quote(v)}" for k, v in (("ok", ok), ("err", error)) if v)
    if query:
        query += "&s=" + _sign("flash:" + ok + "|" + error)[:20]
    return _headers(RedirectResponse(path + (("&" if "?" in path else "?") + query if query else ""), status_code=303))


def _guard(request: Request) -> Tuple[Optional[str], Optional[Response]]:
    """(the session, None) - or (None, what to answer instead): no panel, or not logged in."""
    if not _enabled():
        return None, _not_found()
    session = _session(request)
    if session is None:
        return None, _redirect("/admin/login")
    return session, None


async def _body(request: Request, limit: int) -> Optional[bytes]:
    """What was posted - None when it's over `limit` bytes: refused as soon as that's known, the rest never read."""
    length = request.headers.get("content-length", "")
    if length and (not length.isdigit() or int(length) > limit):
        return None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def _form(request: Request, limit: int = _MAX_FORM, fields: int = _MAX_FIELDS) -> Dict[str, str]:
    body = await _body(request, limit)
    if not body:
        return {}
    try:
        parsed = parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=fields)
    except ValueError:  # more fields than any form of the panel has
        return {}
    return {k: v[-1] for k, v in parsed.items()}


async def _posted(request: Request) -> Tuple[Dict[str, str], Optional[Response]]:
    """The form - or what to answer instead: no panel, not logged in, or not sent from the panel's own page."""
    session, denied = _guard(request)
    if denied is not None:
        return {}, denied
    form = await _form(request)
    if not hmac.compare_digest(form.get("csrf", ""), _csrf(session)):
        return {}, _redirect(_HOME, error="El formulario ha caducado: vuelva a intentarlo.")
    return form, None


def _hidden(session: str) -> str:
    return f'<input type="hidden" name="csrf" value="{_csrf(session)}">'


def _button(session: str, action: str, label: str, fields: Dict[str, str], kind: str = "light", confirm: str = "") -> str:
    """A one-button form."""
    inputs = "".join(f'<input type="hidden" name="{_e(k)}" value="{_e(v)}">' for k, v in fields.items())
    ask = f' onsubmit="return confirm({_e(json.dumps(confirm))})"' if confirm else ""
    return (f'<form class="inline" method="post" action="{_e(action)}"{ask}>{_hidden(session)}{inputs}'
            f'<button class="{kind}">{_e(label)}</button></form>')


def _page(request: Request, session: str, title: str, body: str) -> Response:
    path = request.url.path
    ok, error = request.query_params.get("ok", ""), request.query_params.get("err", "")
    if (ok or error) and not hmac.compare_digest(request.query_params.get("s", ""), _sign("flash:" + ok + "|" + error)[:20]):
        ok = error = ""
    flash = (f'<div class="box ok">{_e(ok)}</div>' if ok else "") + (f'<div class="box err">{_e(error)}</div>' if error else "")
    waiting = panel_store.waiting()
    if waiting:  # phrases, FAQ, prices and zones are read as the bot starts: on every page, with the button
        flash += (f'<div class="box warn"><b>Cambios guardados que el bot aún no usa:</b> {_e(", ".join(_PART_NAMES[p] for p in waiting))}. '
                  f'<span class="muted">Los usará al reiniciarse: tarda unos segundos, y lo que esté contestando termina antes.</span><div style="margin-top:10px">'
                  + _button(session, "/admin/aplicar", "Aplicar cambios (reinicia el bot)", {"back": path}, "",
                            "¿Reiniciar el bot ahora para aplicar los cambios?") + '</div></div>')
    if pricing.LEFT_OUT and path != "/admin/precios":  # listed there (_left_out)
        flash += '<div class="box warn">Hay precios guardados que el bot no usa: <a href="/admin/precios">ver Precios</a>.</div>'
    active = alerts.active()
    if active and path != "/admin/alertas":
        flash += f'<div class="box err">Hay {len(active)} alerta(s): <a href="/admin/alertas">ver</a>.</div>'
    nav = "".join(f'<a href="{href}" class="{"on" if href == path else ""}">{_e(name)}</a>' for href, name in _NAV)
    logout = _button(session, "/admin/salir", "Salir", {}, "exit")
    account = (f'<div class="acts"><a class="exit{" on" if path == _PASSWORD_PAGE else ""}" href="{_PASSWORD_PAGE}">Contraseña</a>'
               f'{logout}</div>')
    return _headers(HTMLResponse(
        f'<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="robots" content="noindex"><title>{_e(title)} - Panel SR Cleaner</title><style>{_CSS}</style></head><body>'
        f'<div class="top"><header><div class="bar">{_BRAND}{account}</div></header><nav><div class="bar">{nav}</div></nav></div>'
        f'<main><h1>{_e(title)}</h1>{flash}{body}</main>{_NAV_SCRIPT}</body></html>'))


def _plain(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii").lower()


# ---- login ---------------------------------------------------------------------------------------------------------

def _login_page(error: str = "") -> Response:
    message = f'<div class="box err">{_e(error)}</div>' if error else ""
    return _headers(HTMLResponse(
        f'<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f'<meta name="robots" content="noindex"><title>Panel SR Cleaner</title><style>{_CSS}</style></head><body>'
        f'<div class="top"><header><div class="bar">{_BRAND}</div></header></div><main style="max-width:420px;padding-top:40px">'
        f'<h1>Acceso al panel</h1>{message}<form method="post" action="/admin/login" class="box">'
        f'<label for="password">Contraseña</label><input id="password" type="password" name="password" autofocus '
        f'style="width:100%;box-sizing:border-box">'
        f'<p><button>Entrar</button></p></form></main></body></html>'))


@router.get("/admin/login")
async def login_page(request: Request) -> Response:
    if not _enabled():
        return _not_found()
    if _session(request):
        return _redirect(_HOME)
    return _login_page()


@router.post("/admin/login")
async def login(request: Request) -> Response:
    if not _enabled():
        return _not_found()
    address = _address(request)
    # read first - a few bytes at most -, then checked and counted with nothing awaited in between, compared after (in a thread:
    # slow with the panel's own password): many sent at once don't all pass the check before any counts
    form = await _form(request, _MAX_LOGIN, 5)
    if _too_many(address, _known_device(request)):
        logger.warning("panel: login refused - too many failed attempts (%s)", address)
        return _login_page("Demasiados intentos fallidos. Espere unos minutos.")
    tried = _attempt(address)
    if not await asyncio.to_thread(_password_ok, form.get("password", "")):
        logger.warning("panel: wrong password (%s)", address)
        await asyncio.sleep(1)
        return _login_page("Contraseña incorrecta.")
    _right(address, tried)
    logger.info("panel: logged in (%s)", address)
    response = _redirect(_HOME)
    _signed_in(request, response)
    return response


def _signed_in(request: Request, response: Response) -> None:
    """The cookies of a browser the password was right in: its session, and the browser's own (_known_device)."""
    secure = request.headers.get("x-forwarded-proto") == "https" or request.url.scheme == "https"
    response.set_cookie(_COOKIE, _new_session(), max_age=_SESSION_SECONDS, httponly=True, samesite="strict", secure=secure, path="/admin")
    response.set_cookie(_DEVICE_COOKIE, _new_device(), max_age=_DEVICE_SECONDS, httponly=True, samesite="strict", secure=secure, path="/admin")


@router.post("/admin/salir")
async def logout(request: Request) -> Response:
    _, denied = await _posted(request)
    if denied is not None:
        return denied
    response = _redirect("/admin/login")
    response.delete_cookie(_COOKIE, path="/admin")
    return response


# ---- the password ----------------------------------------------------------------------------------------------------

@router.get(_PASSWORD_PAGE)
async def password_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    field = 'style="width:100%;box-sizing:border-box" required'
    body = (f'<form method="post" action="{_PASSWORD_PAGE}" class="box" style="max-width:420px">{_hidden(session)}'
            f'<label for="current">Contraseña actual</label><input id="current" type="password" name="current" '
            f'autocomplete="current-password" {field}>'
            f'<label for="new">Contraseña nueva</label><input id="new" type="password" name="new" autocomplete="new-password" '
            f'minlength="{_PASSWORD_MIN}" maxlength="{_PASSWORD_MAX}" {field}>'
            f'<label for="again">Repita la contraseña nueva</label><input id="again" type="password" name="again" '
            f'autocomplete="new-password" {field}>'
            f'<p class="muted">Al menos {_PASSWORD_MIN} caracteres. Al cambiarla, en los demás dispositivos hay que volver a entrar, '
            f'con la nueva.</p><p><button>Cambiar la contraseña</button></p></form>'
            f'<p class="muted">¿La ha olvidado? Quien mantiene el servidor puede ponerle una nueva.</p>')
    return _page(request, session, "Cambiar la contraseña", body)


@router.post(_PASSWORD_PAGE)
async def change_password(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    address = _address(request)
    if _too_many(address, _known_device(request)):  # the login's count: the current password isn't guessed here either
        logger.warning("panel: password change refused - too many failed attempts (%s)", address)
        return _redirect(_PASSWORD_PAGE, error="Demasiados intentos fallidos. Espere unos minutos.")
    current, new = form.get("current", ""), form.get("new", "")
    tried = _attempt(address)
    if not await asyncio.to_thread(_password_ok, current):
        logger.warning("panel: wrong password, changing it (%s)", address)
        await asyncio.sleep(1)
        return _redirect(_PASSWORD_PAGE, error="La contraseña actual no es correcta.")
    _right(address, tried)
    problem = _weak(new, form.get("again", ""), current)
    if problem:
        return _redirect(_PASSWORD_PAGE, error=problem)
    await asyncio.to_thread(_set_password, new)
    panel_store.note("password", "contraseña cambiada")
    logger.info("panel: password changed (%s)", address)
    response = _redirect(_PASSWORD_PAGE, ok="Contraseña cambiada. En los demás dispositivos se entra ya con la nueva.")
    _signed_in(request, response)  # signed with the new one: this browser stays in, the others are out
    return response


def _weak(new: str, again: str, current: str) -> str:
    """What's wrong with the new password - "" when nothing."""
    if len(new) < _PASSWORD_MIN:
        return f"La contraseña nueva debe tener al menos {_PASSWORD_MIN} caracteres."
    if len(new) > _PASSWORD_MAX:
        return f"La contraseña nueva puede tener {_PASSWORD_MAX} caracteres como mucho."
    if new != new.strip():
        return "La contraseña nueva no puede empezar ni terminar con un espacio."
    if new != again:
        return "Las dos contraseñas nuevas no coinciden."
    if new == current:
        return "La contraseña nueva es la misma que la actual."
    return ""


# ---- /admin: the first page ------------------------------------------------------------------------------------------

@router.get("/admin")
async def home(request: Request) -> Response:
    _, denied = _guard(request)
    if denied is not None:
        return denied
    query = request.url.query  # what a redirect here said goes on with it (signed: _page checks it)
    return _headers(RedirectResponse(_HOME + ("?" + query if query else ""), status_code=303))


@router.post("/admin/aplicar")
async def apply_changes(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    panel_store.apply()
    back = form.get("back", "")
    back = back if back in {href for href, _ in _NAV} else _HOME  # the page it was pressed on - only one of the panel's
    return _headers(HTMLResponse(
        f'<!DOCTYPE html><html lang="es"><head><meta charset="utf-8"><meta http-equiv="refresh" content="12;url={back}">'
        f'<title>Reiniciando</title><style>{_CSS}</style></head><body><main><div class="box warn">Reiniciando el bot para aplicar los '
        f'cambios... Esta página volverá al panel en unos segundos.</div></main></body></html>'))


# ---- 1 Textos ----------------------------------------------------------------------------------------------------------

@router.get("/admin/textos")
async def texts_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    shipped = {key: text for key, _, text in services.PROCESS_INFO}
    rows = ""
    for key, _, text in services.process_texts():
        changed = text != shipped[key]
        rows += (f'<label for="t_{_e(key)}">{_e(services.PROCESS_INFO_NAMES.get(key, key))}</label>'
                 f'<textarea id="t_{_e(key)}" name="text_{_e(key)}" rows="9">{_e(text)}</textarea>'
                 + (f'<p class="muted">Cambiado. Para volver al texto original, deje el cuadro vacío y guarde.</p>' if changed else ""))
    body = (f'<form method="post" action="/admin/textos" class="box">{_hidden(session)}'
            f'<p class="muted">Lo que el bot manda para explicar cómo trabajan. Los cambios valen desde que se guardan.</p>{rows}'
            f'<label for="cv">Correo para los currículums</label><input id="cv" type="email" name="cv_email" value="{_e(jobs.email())}" '
            f'style="width:320px"><p class="muted">El bot contesta «{_e(jobs.send_cv())}»</p><p><button>Guardar</button></p></form>')
    return _page(request, session, "Textos generales", body)


@router.post("/admin/textos")
async def save_texts(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    email = form.get("cv_email", "").strip()
    if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}", email):
        return _redirect("/admin/textos", error="El correo no es válido.")
    shipped = {key: text for key, _, text in services.PROCESS_INFO}
    before = {k: list(v or []) for k, v in (panel_store.get("process_info_before") or {}).items()}
    changed, now = {}, {key: text for key, _, text in services.process_texts()}
    for key in shipped:
        text = form.get(f"text_{key}", "").strip().replace("\r\n", "\n")
        if len(text) > _WHATSAPP_LIMIT:
            return _redirect("/admin/textos", error="Un texto tiene más de 4096 caracteres: WhatsApp no lo envía.")
        if text and text != shipped[key]:
            changed[key] = text
        if (changed.get(key) or shipped[key]) != now[key] and now[key] not in before.get(key, []):
            before.setdefault(key, []).append(now[key])  # a chat that had the old one still shows it was sent
    for part, value, summary in (("process_info_before", before or None, "textos anteriores"),
                                 ("process_info", changed or None, "textos generales"),
                                 ("cv_email", email if email and email != jobs.EMAIL else None, f"correo para currículums: {email or jobs.EMAIL}")):
        if panel_store.get(part) != value:
            panel_store.save(part, value, summary)
    return _redirect("/admin/textos", ok="Guardado. El bot ya usa estos textos.")


# ---- 2 Frases ----------------------------------------------------------------------------------------------------------

def _phrase_problems(key: str, text: str) -> List[str]:
    default = panel_store.PHRASES[key]["default"]
    try:
        used = {name for _, name, _, _ in string.Formatter().parse(text) if name is not None}
    except ValueError:
        return [f"«{panel_store.PHRASES[key]['label']}»: llaves {{ }} sin cerrar."]
    allowed = {name for _, name, _, _ in string.Formatter().parse(default) if name is not None}
    unknown = used - allowed
    if unknown:
        return [f"«{panel_store.PHRASES[key]['label']}»: huecos que el bot no rellena: {', '.join('{' + u + '}' for u in sorted(unknown))}."]
    if len(text) > _WHATSAPP_LIMIT:
        return [f"«{panel_store.PHRASES[key]['label']}»: demasiado largo."]
    return []


@router.get("/admin/frases")
async def phrases_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    saved = panel_store.get("phrases") or {}
    groups: Dict[str, List[Tuple[str, dict]]] = defaultdict(list)
    for key, info in sorted(panel_store.PHRASES.items(), key=lambda item: item[1]["order"]):
        groups[info["group"]].append((key, info))
    sections = ""
    for group, items in groups.items():
        sections += f'<h2>{_e(group)}</h2>'
        for key, info in items:
            text = saved.get(key) or info["default"]
            rows = max(2, min(8, len(text) // 90 + text.count("\n") + 1))
            note = f'<span class="muted"> - {_e(info["note"])}</span>' if info.get("note") else ""
            original = (f'<p class="muted">Original: «{_e(info["default"])}» - deje el cuadro vacío para volver a él.</p>'
                        if key in saved else "")
            sections += (f'<label for="f_{_e(key)}">{_e(info["label"])}{note}</label>'
                         f'<textarea id="f_{_e(key)}" name="phrase_{_e(key)}" rows="{rows}">{_e(text)}</textarea>{original}')
    body = (f'<form method="post" action="/admin/frases" class="box">{_hidden(session)}'
            f'<p class="muted">Las frases propias del bot: el saludo, sus preguntas, las despedidas... Lo que va entre llaves, como '
            f'{{items}}, lo rellena el bot: no lo cambie. El bot las usará después de «Aplicar cambios».</p>{sections}'
            f'<p><button>Guardar</button></p></form>')
    return _page(request, session, "Frases del bot", body)


@router.post("/admin/frases")
async def save_phrases(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    saved = panel_store.get("phrases") or {}
    changed, wrong = {}, []
    for key, info in panel_store.PHRASES.items():
        name = f"phrase_{key}"
        if name not in form:
            continue
        text = form[name].strip().replace("\r\n", "\n")
        if text == (saved.get(key) or info["default"]):
            continue
        if text:
            wrong += _phrase_problems(key, text)
        changed[key] = text or None
    if wrong:
        return _redirect("/admin/frases", error=" ".join(wrong))
    if not changed:
        return _redirect("/admin/frases", ok="No había cambios.")
    panel_store.save_phrases(changed)
    return _redirect("/admin/frases", ok=f"{len(changed)} frase(s) guardada(s). El bot las usará después de «Aplicar cambios».")


# ---- 3 Preguntas frecuentes -------------------------------------------------------------------------------------------------

def _faq_changes() -> dict:
    changes = panel_store.get("faq") or {}
    return {"changed": dict(changes.get("changed") or {}), "added": list(changes.get("added") or []),
            "removed": list(changes.get("removed") or [])}


def _faq_view() -> List[dict]:
    """faq_data/ with the panel's changes as saved now - each entry with its state: changed, added, taken out."""
    changes = _faq_changes()
    out = []
    for entry in faq.shipped_entries():
        change = changes["changed"].get(entry["id"]) or {}
        state = "quitada" if entry["id"] in changes["removed"] else "cambiada" if change else ""
        out.append({**entry, "questions": change.get("questions") or entry["questions"], "answer": change.get("answer") or entry["answer"],
                    "state": state})
    out += [{**added, "category": added.get("category") or "Añadida en el panel", "state": "añadida"} for added in changes["added"]]
    return out


def _topics() -> List[str]:
    return sorted({entry["topic"] for entry in faq.shipped_entries()})


# the FAQ's topics are its files' names (faq_data/): as the client reads them
_TOPIC_NAMES = {"alfombras_moquetas": "Alfombras y moquetas", "sofas": "Sofás", "colchones": "Colchones", "chinches": "Chinches",
                "general": "General"}


def _topic_name(topic: str) -> str:
    return _TOPIC_NAMES.get(topic) or topic.replace("_", " ").capitalize()


@router.get("/admin/faq")
async def faq_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    query, topic = request.query_params.get("q", "").strip(), request.query_params.get("tema", "")
    asked = request.query_params.get("p", "1")
    page = int(asked) if asked.isdigit() and int(asked) > 0 else 1
    entries = [e for e in _faq_view() if (not topic or e["topic"] == topic)
               and (not query or _plain(query) in _plain(" ".join(e["questions"]) + " " + e["answer"] + " " + e["id"]))]
    per_page = 40
    shown = entries[(page - 1) * per_page: page * per_page]
    options = "".join(f'<option value="{_e(t)}"{" selected" if t == topic else ""}>{_e(_topic_name(t))}</option>' for t in _topics())
    rows = "".join(
        f'<tr><td><a href="/admin/faq/editar?id={quote(e["id"])}">{_e(e["questions"][0])}</a>'
        f'<div class="muted">{_e(e["id"])}{" - " + _e(e["state"]) if e["state"] else ""}</div></td><td>{_e(_topic_name(e["topic"]))}</td>'
        f'<td>{_e(e["answer"][:220])}{"..." if len(e["answer"]) > 220 else ""}</td></tr>' for e in shown)
    pages = (len(entries) + per_page - 1) // per_page
    links = " ".join(f'<a href="/admin/faq?q={quote(query)}&tema={quote(topic)}&p={n}">{"<b>%d</b>" % n if n == page else n}</a>'
                     for n in range(1, pages + 1)) if pages > 1 else ""
    body = (f'<form method="get" action="/admin/faq" class="box row"><div><label for="q">Buscar</label>'
            f'<input id="q" type="text" name="q" value="{_e(query)}" style="width:260px"></div><div><label for="tema">Tema</label>'
            f'<select id="tema" name="tema"><option value="">Todos</option>{options}</select></div><div><button>Buscar</button></div>'
            f'<div><a href="/admin/faq/nueva">Añadir una pregunta</a></div></form>'
            f'<p class="muted">{len(entries)} preguntas. Los cambios los usará el bot después de «Aplicar cambios».</p>'
            f'<table><tr><th>Pregunta</th><th>Tema</th><th>Respuesta</th></tr>{rows}</table><p>{links}</p>')
    return _page(request, session, "Preguntas frecuentes", body)


def _faq_form(entry: Optional[dict], topic_choice: bool) -> str:
    entry = entry or {"id": "", "topic": "", "questions": [], "answer": "", "state": "añadida"}
    topic = (f'<label for="topic">Tema</label><select id="topic" name="topic">'
             + "".join(f'<option value="{_e(t)}"{" selected" if t == entry["topic"] else ""}>{_e(_topic_name(t))}</option>' for t in _topics())
             + '</select>') if topic_choice else f'<p><b>Tema:</b> {_e(_topic_name(entry["topic"]))} - <span class="muted">{_e(entry["id"])}</span></p>'
    return (f'{topic}<input type="hidden" name="id" value="{_e(entry["id"])}">'
            f'<label for="questions">Preguntas (una por línea: las formas en que la hacen los clientes)</label>'
            f'<textarea id="questions" name="questions" rows="6">{_e(chr(10).join(entry["questions"]))}</textarea>'
            f'<label for="answer">Respuesta</label><textarea id="answer" name="answer" rows="8">{_e(entry["answer"])}</textarea>')


@router.get("/admin/faq/editar")
async def faq_edit_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    entry_id = request.query_params.get("id", "")
    entry = next((e for e in _faq_view() if e["id"] == entry_id), None)
    if entry is None:
        return _redirect("/admin/faq", error="Esa pregunta no existe.")
    actions = _button(session, "/admin/faq/quitar", "Quitar esta pregunta", {"id": entry_id}, "danger",
                      "¿Quitar esta pregunta? El bot dejará de usarla.") if entry["state"] != "quitada" else ""
    if entry["state"] in ("cambiada", "quitada"):
        actions += " " + _button(session, "/admin/faq/restaurar", "Volver a la original", {"id": entry_id})
    state = f'<div class="box warn">Esta pregunta está {entry["state"]}.</div>' if entry["state"] else ""
    body = (f'{state}<form method="post" action="/admin/faq/guardar" class="box">{_hidden(session)}{_faq_form(entry, False)}'
            f'<p><button>Guardar</button> <a href="/admin/faq">Volver</a></p></form><p>{actions}</p>')
    return _page(request, session, "Cambiar una pregunta", body)


@router.get("/admin/faq/nueva")
async def faq_new_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    body = (f'<form method="post" action="/admin/faq/guardar" class="box">{_hidden(session)}{_faq_form(None, True)}'
            f'<p><button>Añadir</button> <a href="/admin/faq">Volver</a></p></form>')
    return _page(request, session, "Añadir una pregunta", body)


def _new_id(questions: List[str], taken: set) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", _plain(questions[0])).strip("-")[:40].strip("-") or "pregunta"
    found, n = base, 1
    while found in taken:
        n += 1
        found = f"{base}-{n}"
    return found


@router.post("/admin/faq/guardar")
async def faq_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    questions = list(dict.fromkeys(q.strip() for q in form.get("questions", "").splitlines() if q.strip()))
    answer = form.get("answer", "").strip().replace("\r\n", "\n")
    if not questions or not answer:
        return _redirect("/admin/faq", error="Hacen falta al menos una pregunta y la respuesta.")
    if len(answer) > _WHATSAPP_LIMIT:
        return _redirect("/admin/faq", error="La respuesta tiene más de 4096 caracteres: WhatsApp no la envía.")
    changes, entry_id = _faq_changes(), form.get("id", "")
    shipped = {e["id"]: e for e in faq.shipped_entries()}
    if not entry_id:  # a new one
        topic = form.get("topic", "")
        if topic not in _topics():
            return _redirect("/admin/faq", error="Elija un tema.")
        entry_id = _new_id(questions, set(shipped) | {a["id"] for a in changes["added"]})
        changes["added"].append({"id": entry_id, "topic": topic, "questions": questions, "answer": answer})
        summary = f"pregunta añadida {entry_id}"
    elif entry_id in shipped:
        if questions == shipped[entry_id]["questions"] and answer == shipped[entry_id]["answer"]:
            changes["changed"].pop(entry_id, None)
        else:
            changes["changed"][entry_id] = {"questions": questions, "answer": answer}
        summary = f"pregunta cambiada {entry_id}"
    else:
        added = next((a for a in changes["added"] if a["id"] == entry_id), None)
        if added is None:
            return _redirect("/admin/faq", error="Esa pregunta no existe.")
        added.update(questions=questions, answer=answer)
        summary = f"pregunta añadida cambiada {entry_id}"
    panel_store.save("faq", changes, summary)
    return _redirect(f"/admin/faq/editar?id={quote(entry_id)}", ok="Guardado. El bot la usará después de «Aplicar cambios».")


@router.post("/admin/faq/quitar")
async def faq_remove(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    changes, entry_id = _faq_changes(), form.get("id", "")
    if any(a["id"] == entry_id for a in changes["added"]):
        changes["added"] = [a for a in changes["added"] if a["id"] != entry_id]
        panel_store.save("faq", changes, f"pregunta añadida quitada {entry_id}")
        return _redirect("/admin/faq", ok="Pregunta quitada.")
    if entry_id not in {e["id"] for e in faq.shipped_entries()}:
        return _redirect("/admin/faq", error="Esa pregunta no existe.")
    if entry_id not in changes["removed"]:
        changes["removed"].append(entry_id)
    panel_store.save("faq", changes, f"pregunta quitada {entry_id}")
    return _redirect(f"/admin/faq/editar?id={quote(entry_id)}", ok="Quitada. El bot dejará de usarla después de «Aplicar cambios».")


@router.post("/admin/faq/restaurar")
async def faq_restore(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    changes, entry_id = _faq_changes(), form.get("id", "")
    changes["changed"].pop(entry_id, None)
    changes["removed"] = [r for r in changes["removed"] if r != entry_id]
    panel_store.save("faq", changes, f"pregunta original {entry_id}")
    return _redirect(f"/admin/faq/editar?id={quote(entry_id)}", ok="Vuelve a ser la original (después de «Aplicar cambios»).")


# ---- 4 Avisos ----------------------------------------------------------------------------------------------------------------

@router.get("/admin/avisos")
async def notices_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    today = datetime.now(_MADRID).date().isoformat()
    rows = "".join(
        f'<tr><td>{_e(n["text"])}</td><td>{_e(n["start"])}</td><td>{_e(n["end"])}</td>'
        f'<td>{"en vigor" if n["start"] <= today <= n["end"] else "terminado" if n["end"] < today else "próximo"}</td>'
        f'<td>{_button(session, "/admin/avisos/quitar", "Quitar", {"id": n["id"]}, "danger")}</td></tr>' for n in notices.all_notices())
    body = (f'<div class="box"><p class="muted">Un aviso (vacaciones, cerrado por festivo, agenda llena...) se manda una vez a cada '
            f'cliente al que contesta el bot entre la fecha de inicio y la de fin, en un mensaje aparte, después de su respuesta.</p>'
            f'<table><tr><th>Aviso</th><th>Desde</th><th>Hasta</th><th>Estado</th><th></th></tr>{rows or "<tr><td colspan=5>Ninguno</td></tr>"}'
            f'</table></div><form method="post" action="/admin/avisos" class="box">{_hidden(session)}<h2>Nuevo aviso</h2>'
            f'<label for="text">Texto</label><textarea id="text" name="text" rows="3"></textarea><div class="row">'
            f'<div><label for="start">Desde</label><input id="start" type="date" name="start" value="{today}"></div>'
            f'<div><label for="end">Hasta (incluido)</label><input id="end" type="date" name="end"></div>'
            f'<div><button>Añadir</button></div></div></form>')
    return _page(request, session, "Avisos temporales", body)


@router.post("/admin/avisos")
async def notices_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    wrong = notices.save(form.get("text", "").replace("\r\n", "\n"), form.get("start", ""), form.get("end", ""))
    return _redirect("/admin/avisos", error=" ".join(wrong)) if wrong else _redirect("/admin/avisos", ok="Aviso guardado.")


@router.post("/admin/avisos/quitar")
async def notices_remove(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    notices.remove(form.get("id", ""))
    return _redirect("/admin/avisos", ok="Aviso quitado.")


# ---- 5-6 Recordatorios ---------------------------------------------------------------------------------------------------

_STATE_NAMES = {"approved": "aprobada", "pending": "pendiente de Meta", "in_appeal": "en apelación", "rejected": "rechazada",
                "paused": "pausada por Meta", "disabled": "desactivada", "draft": "borrador", "missing": "no creada",
                "unknown": "no se pudo consultar"}
_TYPED_SECONDS = 600
_typed: Dict[str, Tuple[float, Dict[str, str]]] = {}  # a session -> a send's form it posted that wasn't saved, and when


def _refused(request: Request, form: Dict[str, str], error: str) -> Response:
    """A send's settings not saved: back to the page, saying why - with what was typed in its form, there to correct, not lost."""
    session, now = _session(request), time.time()
    for stale in [s for s, (at, _) in _typed.items() if now - at > _TYPED_SECONDS]:
        _typed.pop(stale, None)
    if session:
        _typed[session] = (now, {field: form.get(field, "") for field in ("kind", "enabled", "days", "hour", "text")})
    return _redirect("/admin/recordatorios", error=error)


def _typed_back(session: str) -> Dict[str, str]:
    """What _refused kept for this session, once: the page after the refusal shows it."""
    at, typed = _typed.pop(session, (0.0, {}))
    return typed if time.time() - at <= _TYPED_SECONDS else {}


async def _states(kind: str, default: Optional[dict]) -> Optional[List[dict]]:
    """Each template of a send and its state on each number - None when 360dialog and Odoo can't be asked now."""
    try:
        return await asyncio.wait_for(templates.states(kind, default), _STATES_TIMEOUT)
    except asyncio.TimeoutError:
        return None


def _has_template(found: Optional[List[dict]], text: str) -> bool:
    """A template with this very text is approved, or waiting for Meta, on some number: no need to send it again - not one left a
    draft (Meta refused it as it went), refused, paused or deleted."""
    return any(r["text"].strip() == text.strip() and any(s in _THERE for s in r["states"].values()) for r in found or [])


def _template_rows(found: Optional[List[dict]]) -> str:
    if found is None:
        return '<p class="muted">No se pudo consultar el estado de las plantillas ahora.</p>'
    if not found:
        return '<p class="muted">Aún no hay plantilla.</p>'
    rows = "".join(f'<tr><td>{_e(r["name"])}</td><td>{_e(r["text"])}</td><td>'
                   + "<br>".join(f'{_e(number)}: {_e(_STATE_NAMES.get(state, state))}' for number, state in r["states"].items())
                   + '</td></tr>' for r in found)
    return f'<table><tr><th>Plantilla</th><th>Texto</th><th>Estado en cada número</th></tr>{rows}</table>'


# a template in one of these on a number is there: approved, or waiting for Meta...
_THERE = (templates.APPROVED, "pending", "in_appeal")
# ... and so it can go there, or may once Meta says - as may one whose state couldn't be asked (templates.UNKNOWN)
_CAN_GO = (*_THERE, templates.UNKNOWN)


def _numbers(found: List[dict]) -> List[str]:
    """The numbers the templates' states are known on - [""] when they couldn't be asked: all of them, as one."""
    return list(dict.fromkeys(number for r in found for number in r.get("states") or {})) or [""]


def _usable_on(record: dict, number: str) -> bool:
    """A template that can go on that number, or may once Meta says - or whose state couldn't be asked. Each number sends its own
    (templates.send): one approved on another doesn't help it."""
    on = record.get("states")
    return not on or on.get(number, templates.UNKNOWN) in _CAN_GO


def _hour_part(hour: int) -> str:
    """The part of the day ("morning", "afternoon") a send at `hour` (Spain) goes in."""
    return part_of_day(datetime.now(_MADRID).replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())


def _hour_greeting(hour: int) -> str:
    """The greeting of a send at `hour` (Spain), as the bot words it: "Buenas tardes" at 16 h."""
    return spain_salutation(datetime.now(_MADRID).replace(hour=hour, minute=0, second=0, microsecond=0).timestamp())


def _greeting_said(text: str) -> str:
    """The greeting `text` opens with, as it's written there: "¡Buenos días! Le..." -> "Buenos días"."""
    _, span = opening_greeting(text)
    return text[span[0]:span[1]] if span else text.split(",")[0][:30]


def _other_hours(hour: int) -> str:
    return "antes de las 14" if _hour_part(hour) != "morning" else "a partir de las 14"


def _unfit(found: List[dict], hour: int) -> Tuple[Dict[str, Tuple[int, List[dict]]], Dict[str, Tuple[int, List[dict]]], List[str]]:
    """On each number where some of a send's templates can go (`found`), the first hour from `hour` until 20:00 (app/followups.py)
    none of them opens with a greeting that fits, and those templates: (where it's `hour` itself, where it's later; all the numbers)."""
    window = [(h, _hour_part(h)) for h in range(hour, followups._TO_HOUR)]
    numbers, at_hour, later = _numbers(found), {}, {}
    for number in numbers:
        usable = [r for r in found if _usable_on(r, number)]
        unfit = next((h for h, part in window if not any(followups.opens_fitting(r.get("text") or "", part) for r in usable)), None)
        if usable and unfit is not None:  # with none that can go there, it doesn't go past the 24 hours at any hour: the states say so
            (at_hour if unfit == hour else later)[number] = (unfit, usable)
    return at_hour, later, numbers


def _on(failing: dict, numbers: List[str]) -> str:
    """On some of the numbers, not all: which."""
    return "" if len(failing) == len(numbers) else " en el número " + " y ".join(f"«{number}»" for number in failing)


def _said(failing: dict) -> str:
    """The greetings the templates there open with."""
    return "» o «".join(dict.fromkeys(_greeting_said(r.get("text") or "") for _, usable in failing.values() for r in usable))


def _hour_unfit(found: List[dict], hour: int, kind: str = "", text: str = "") -> Tuple[Optional[str], Optional[str]]:
    """Why a send can't go past the 24 hours, where it can't - a template goes as Meta approved it, and on a number where some of its
    templates can go (`found`) none opens with a greeting that fits: at `hour` itself, "Buenos días" at 16 h (the first: it isn't
    saved so); or later that day, until 20:00 (app/followups.py), where it goes when it couldn't at its hour - the bot stopped then,
    a visit noted after it (the second: the page warns of it). Each None when it can on every number. `text`: the send's own, when it
    isn't one of its templates yet - fitting `hour`, it goes there once Meta approves it: where none of them can, it waits for that
    (_waits_for_meta), and that's no reason not to save it."""
    at_hour, later, numbers = _unfit(found, hour)
    if text and followups.opens_fitting(text, _hour_part(hour)):
        at_hour = {}
    error = warning = None
    if at_hour:
        fitting = " o por ".join(f"«{said}»" for said in dict.fromkeys((_hour_greeting(hour), "Hola")))  # the panel may word one "Hola"
        error = (f"Pasadas las 24 horas se manda una plantilla tal cual la aprobó Meta, y las de este envío{_on(at_hour, numbers)} empiezan "
                 f"por «{_said(at_hour)}»: a las {hour}:00 no se podría mandar. Elija una hora {_other_hours(hour)}, o escriba un texto "
                 f"nuevo que empiece por {fitting}, o sin saludo: ese se guarda, y a esa hora saldrá cuando Meta lo apruebe.")
    if later:
        why = "el bot parado a esa hora, o la cita apuntada después para el día siguiente" if kind == "visit" else "el bot parado a esa hora"
        warning = (f"Si a las {hour}:00 no sale ({why}), a partir de las {min(h for h, _ in later.values())}:00 ya no podría mandarse"
                   f"{_on(later, numbers)}: las plantillas de este envío empiezan por «{_said(later)}». Para que pueda ir a cualquier hora, "
                   f"envíe a Meta un texto sin el saludo de la hora, o con «Buenos días/tardes».")
    return error, warning


def _waits_for_meta(found: List[dict], hour: int, text: str) -> Optional[str]:
    """Where none of a send's templates can go at `hour` past the 24 hours but its own text (`text`: not one of them yet) fits that
    hour, it doesn't go there until Meta approves the text: said as it's saved, and on the page, by the button that sends it."""
    at_hour, _, numbers = _unfit(found, hour)
    if not at_hour or not text or not followups.opens_fitting(text, _hour_part(hour)):
        return None
    return (f"Pasadas las 24 horas, a las {hour}:00{_on(at_hour, numbers)} no puede ir ninguna de las plantillas de este envío (empiezan "
            f"por «{_said(at_hour)}»): no se mandará hasta que Meta apruebe este texto. Envíelo con el botón «Enviar este texto a Meta "
            f"como plantilla».")


def _next_day_note() -> str:
    """How the next day's text goes, with examples made as the bot makes the text it sends (intake.with_greeting): what it says
    is what goes, whatever the greetings are worded as in «Frases»."""
    examples = [f"«{said}...» va como «{with_greeting(said + '...', 'afternoon')}»" for said in ("Hola, ", "Buenas, ", "Muy buenas, ")]
    return ("Va dentro de las 24 horas del último mensaje del cliente, sin plantilla, con el saludo de la hora: si el texto ya empieza por "
            "«Buenos días» o «Buenas tardes», se cambia por el de la hora; si empieza por «Hola», «Buenas» o «Muy buenas», se completa con "
            f"él (por la tarde, {examples[0]}; {examples[1]}; {examples[2]}); si no, se pone delante, en una línea aparte.")


def _older_sent(found: List[dict], hour: int) -> Optional[str]:
    """On a number where the newest template approved can't go at `hour` - its greeting doesn't fit - an older one goes instead
    (templates.send): which, said on the page."""
    part, numbers, said = _hour_part(hour), _numbers(found), []
    for number in numbers:
        approved = [r for r in found if (r.get("states") or {}).get(number) == templates.APPROVED]
        if not approved or followups.opens_fitting(approved[0].get("text") or "", part):
            continue
        instead = next((r for r in approved[1:] if followups.opens_fitting(r.get("text") or "", part)), None)
        if instead is not None:
            where = f" en el número «{number}»" if len(numbers) > 1 else ""
            said.append(f"A las {hour}:00{where} no puede ir la plantilla más nueva, {approved[0]['name']} (empieza por "
                        f"«{_greeting_said(approved[0].get('text') or '')}»): se manda {instead['name']}, con su texto.")
    return " ".join(said) or None


@router.get("/admin/recordatorios")
async def reminders_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    typed = _typed_back(session)  # a save just refused: what its form had, back in it
    sections = ""
    for kind in followups.KINDS:
        rule = followups.rule(kind)
        shown = {**rule, "enabled": typed.get("enabled") == "1", "days": typed.get("days", ""), "hour": typed.get("hour", ""),
                 "text": typed.get("text", "").strip().replace("\r\n", "\n")} if typed.get("kind") == kind else rule
        days = (f'<div><label for="d_{kind}">Días</label><input id="d_{kind}" type="number" name="days" value="{_e(shown["days"])}" '
                f'min="{followups.DAYS_LIMITS[kind][0]}" max="{followups.DAYS_LIMITS[kind][1]}" style="width:80px"></div>') if "days" in rule else ""
        hour = (f'<div><label for="h_{kind}">Hora (España)</label><input id="h_{kind}" type="number" name="hour" value="{_e(shown["hour"])}" '
                f'min="8" max="19" style="width:70px"></div>') if "hour" in rule else ""
        wrong = templates.problems(rule["text"], followups.FILLS[kind]) if rule["text"] else []
        wrong_shown = wrong if shown is rule else templates.problems(shown["text"], followups.FILLS[kind]) if shown["text"] else []
        blanks = ", ".join(f"{{{name}}} = {templates.BLANKS[name][0]}" for name in followups.FILLS[kind])
        note = {"next_day": _next_day_note(),
                "three_day": "A los días indicados del presupuesto, mientras el cliente no haya dicho ni que sí ni que no.",
                "visit": "El día antes de la cita (las citas se apuntan solas desde el chat; vea «Envíos y citas»).",
                "yearly": "Al año de la cita.",
                "bedbug_prep": "Después de que ustedes manden el precio de un tratamiento de chinches."}[kind]
        meta = ""
        if kind in followups.TEMPLATES:
            default = followups.default_template(kind)
            made = templates.records(kind, default)
            found = await _states(kind, default)
            sendable = bool(rule["text"]) and not wrong and not _has_template(found, rule["text"])  # the button that sends it to Meta
            own, checked = rule["text"] if sendable else "", rule["enabled"] and "hour" in rule
            unfit, later = _hour_unfit(made if found is None else found, rule["hour"], kind, own) if checked else (None, None)
            waiting = _waits_for_meta(made if found is None else found, rule["hour"], own) if checked else None
            instead = _older_sent(found, rule["hour"]) if found and checked else None
            outdated = bool(made) and rule["text"] and made[0]["text"].strip() != rule["text"].strip() and not waiting
            meta = ('<h3 style="font-size:15px">Plantillas de WhatsApp (pasadas 24 horas desde el último mensaje del cliente)</h3>'
                    + _template_rows(found)
                    + (f'<p class="muted" style="color:#b42318">{_e(unfit)}</p>' if unfit else "")
                    + (f'<p class="muted" style="color:#b54708">{_e(waiting)}</p>' if waiting else "")
                    + (f'<p class="muted" style="color:#b54708">{_e(later)}</p>' if later else "")
                    + (f'<p class="muted">{_e(instead)}</p>' if instead else "")
                    + ('<p class="muted">El texto ha cambiado desde la última plantilla: fuera de las 24 horas se manda la última aprobada '
                       'hasta que Meta apruebe una nueva.</p>' if outdated else "")
                    + (_button(session, "/admin/recordatorios/meta", "Enviar este texto a Meta como plantilla", {"kind": kind}, "light",
                               "¿Enviar este texto a Meta para su aprobación, en cada número?") if sendable else ""))
        note += f" Huecos que puede usar: {blanks}." if blanks else " Este texto no lleva huecos."
        sections += (f'<div class="box"><h2>{_e(followups.NAMES[kind])}</h2><p class="muted">{_e(note)}</p>'
                     f'<form method="post" action="/admin/recordatorios">{_hidden(session)}<input type="hidden" name="kind" value="{kind}">'
                     f'<div class="row"><div><label><input type="checkbox" name="enabled" value="1"{" checked" if shown["enabled"] else ""}> '
                     f'Activado</label></div>{days}{hour}</div><label for="t_{kind}">Texto</label>'
                     f'<textarea id="t_{kind}" name="text" rows="4">{_e(shown["text"])}</textarea>'
                     + ('<p class="muted" style="color:#b42318">Sin guardar: es lo que escribió. Corríjalo y vuelva a guardar.</p>'
                        if shown is not rule else "")
                     + ("".join(f'<p class="muted" style="color:#b42318">{_e(w)}</p>' for w in wrong_shown))
                     + ('<p class="muted">Sin texto no se manda. Escríbalo aquí cuando lo tenga.</p>' if not shown["text"] else "")
                     + f'<p><button>Guardar</button></p></form>{meta}</div>')
    body = f'<p class="muted">Los cambios valen desde que se guardan.</p>{sections}'
    return _page(request, session, "Recordatorios y seguimientos", body)


@router.post("/admin/recordatorios")
async def reminders_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    kind = form.get("kind", "")
    if kind not in followups.KINDS:
        return _redirect("/admin/recordatorios", error="Recordatorio desconocido.")
    text = form.get("text", "").strip().replace("\r\n", "\n")
    if kind == "next_day" and not text:
        return _refused(request, form, "El recordatorio del día siguiente necesita un texto.")
    wrong = templates.problems(text, followups.FILLS[kind]) if text else []
    if wrong:
        return _refused(request, form, " ".join(wrong))
    reminders = panel_store.get("reminders") or {}
    old, rule = reminders.get(kind) or {}, followups.rule(kind)
    new: Dict[str, Any] = {"enabled": form.get("enabled") == "1", "text": text}
    low, high = followups.DAYS_LIMITS.get(kind, (0, 0))
    for field, limits in (("days", (low, high)), ("hour", (8, 19))):
        if field in rule:
            value = form.get(field, "")
            if not value.isdigit() or not limits[0] <= int(value) <= limits[1]:
                return _refused(request, form, f"{'Los días' if field == 'days' else 'La hora'}: entre {limits[0]} y {limits[1]}.")
            new[field] = int(value)
    waiting = None
    if new["enabled"] and "hour" in new and kind in followups.TEMPLATES:
        # pasadas las 24 horas va una plantilla tal cual la aprobó Meta: alguna de las que pueden ir ha de empezar con el saludo de esa
        # hora - o el texto que se guarda, si aún no es una de ellas: hasta que Meta lo apruebe no va a esa hora, y se dice (con el botón
        # de enviarlo, que lo acepta). Desactivado, no va: no se mira
        default = followups.default_template(kind)
        found = await _states(kind, default)
        made = templates.records(kind, default) if found is None else found
        own = "" if _has_template(found, text) else text
        unfit, _ = _hour_unfit(made, new["hour"], kind, own)
        if unfit:
            return _refused(request, form, unfit)
        waiting = _waits_for_meta(made, new["hour"], own)
    before = list(old.get("before") or [])
    if rule["text"] and rule["text"] != text and rule["text"] not in before:
        before.append(rule["text"])  # a reminder sent before still reads as one (intake.is_reminder)
    if before:
        new["before"] = before
    reminders[kind] = new
    panel_store.save("reminders", reminders, f"{followups.NAMES[kind]}: {'activado' if new['enabled'] else 'desactivado'}")
    return _redirect("/admin/recordatorios", ok="Guardado." + (f" {waiting}" if waiting else ""))


@router.post("/admin/recordatorios/meta")
async def reminders_template(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    kind = form.get("kind", "")
    if kind not in followups.TEMPLATES:
        return _redirect("/admin/recordatorios", error="Ese envío no lleva plantilla.")
    rule = followups.rule(kind)
    text = rule["text"]
    if not text or templates.problems(text, followups.FILLS[kind]):
        return _redirect("/admin/recordatorios", error="Antes hace falta un texto válido.")
    if "hour" in rule and not followups.opens_fitting(text, _hour_part(rule["hour"])):
        # once approved it's the newest, and it couldn't go at the hour saved: an older one would, unsaid - or none
        return _redirect("/admin/recordatorios", error=f"Este texto empieza por «{_greeting_said(text)}», y pasadas las 24 horas la plantilla "
                                                       f"se manda tal cual la apruebe Meta: a las {rule['hour']}:00 no se podría mandar. "
                                                       f"Antes de enviarlo, elija una hora {_other_hours(rule['hour'])} o cambie el saludo del texto.")
    name, category = followups.TEMPLATES[kind]
    record = await templates.submit(kind, text, category, name)
    said = "; ".join(f"{number}: {result}" for number, result in record["sent"].items()) or "no hay números"
    return _redirect("/admin/recordatorios", ok=f"Plantilla {record['name']} - {said}. Meta suele aprobarlas en minutos u horas.")


# ---- 7 Envíos y citas --------------------------------------------------------------------------------------------------------

def _name(phone: str) -> str:
    return (store.load_conversation(phone) or {}).get("name") or ""


@router.get("/admin/envios")
async def sends_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    coming = followups.coming(7)
    rows = "".join(
        f'<tr><td>{_e(_when(item["at"]))}</td><td>{_e(followups.NAMES[item["kind"]].split(" (")[0])}'
        f'{"" if item["on"] else " <span class=muted>(desactivado: no se manda)</span>"}</td>'
        f'<td>{_e(item["name"] or "")} <span class="muted">{_e(item["phone"])}</span></td><td>{_e(item["about"])}</td>'
        f'<td>{_button(session, "/admin/envios/cancelar", "Cancelar", {"phone": item["phone"], "key": item["key"]}, "danger", "¿Cancelar este envío para este cliente?")}</td></tr>'
        for item in coming)
    today = datetime.now(_MADRID).date()
    visit_rows = ""
    for visit in store.visits_between((today - timedelta(days=30)).isoformat(), (today + timedelta(days=120)).isoformat()):
        sent = ", ".join(followups.NAMES[k].split(" (")[0].lower() for k in visit.get("sent") or {}) or "-"
        visit_rows += (
            f'<tr><td>{_e(visits.label(visit["day"], visit.get("hour", "")))}</td><td>{_e(_name(visit["phone"]))} '
            f'<span class="muted">{_e(visit["phone"])}</span></td><td class="muted">{_e(visit.get("said", ""))}</td><td>{_e(sent)}</td><td>'
            f'<form class="inline" method="post" action="/admin/citas">{_hidden(session)}<input type="hidden" name="id" value="{_e(visit["id"])}">'
            f'<input type="hidden" name="phone" value="{_e(visit["phone"])}"><input type="date" name="day" value="{_e(visit["day"])}">'
            f'<input type="text" name="hour" value="{_e(visit.get("hour", ""))}" style="width:110px"><button class="light">Cambiar</button></form> '
            f'{_button(session, "/admin/citas/quitar", "Quitar", {"id": visit["id"]}, "danger", "¿Quitar esta cita?")}</td></tr>')
    body = (f'<h2>Lo que se mandará en los próximos 7 días</h2><table><tr><th>Cuándo</th><th>Qué</th><th>Cliente</th><th>Sobre</th><th></th></tr>'
            f'{rows or "<tr><td colspan=5>Nada</td></tr>"}</table>'
            f'<h2>Citas</h2><p class="muted">Se apuntan solas: cuando ustedes dan el día y el cliente acepta, cuando ustedes aceptan el que '
            f'pide él, o cuando escriben que queda agendada («Agendado para el viernes»). '
            f'Corrija aquí lo que no esté bien, o apunte una cita acordada por teléfono. La hora: «10:00», «por la mañana»...</p>'
            f'<table><tr><th>Día</th><th>Cliente</th><th>Dicho en el chat</th><th>Ya mandado</th><th></th></tr>'
            f'{visit_rows or "<tr><td colspan=5>Ninguna</td></tr>"}</table>'
            f'<form method="post" action="/admin/citas" class="box">{_hidden(session)}<h2>Apuntar una cita</h2><div class="row">'
            f'<div><label for="phone">Teléfono (con prefijo: 34...)</label><input id="phone" type="text" name="phone"></div>'
            f'<div><label for="day">Día</label><input id="day" type="date" name="day"></div>'
            f'<div><label for="hour">Hora</label><input id="hour" type="text" name="hour" placeholder="10:00"></div>'
            f'<div><button>Apuntar</button></div></div></form>')
    return _page(request, session, "Envíos y citas", body)


@router.post("/admin/envios/cancelar")
async def sends_cancel(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    phone, key = re.sub(r"\D", "", form.get("phone", "")), form.get("key", "")
    if not phone or not re.fullmatch(r"[a-z_]+(?::[\w-]+)?", key):
        return _redirect("/admin/envios", error="Envío desconocido.")
    await followups.cancel(phone, key)
    name = followups.NAMES.get(key.split(":")[0], key).split(" (")[0]  # "Seguimiento del presupuesto", not "three_day:3f9c2a1b"
    panel_store.note("sends", f"envío cancelado para {phone}: {name}")
    return _redirect("/admin/envios", ok="Envío cancelado para ese cliente.")


@router.post("/admin/citas")
async def visit_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    phone = re.sub(r"\D", "", form.get("phone", ""))
    try:
        day = date.fromisoformat(form.get("day", ""))
    except ValueError:
        return _redirect("/admin/envios", error="Falta el día.")
    if len(phone) < 9:
        return _redirect("/admin/envios", error="El teléfono no es válido: con el prefijo del país (34...).")
    hour = form.get("hour", "").strip()[:30]
    if re.fullmatch(r"\d{1,2}", hour):
        hour = f"{int(hour):02d}:00"
    elif re.fullmatch(r"\d{1,2}[:.h]\d{2}", hour):
        hour = f"{int(re.split(r'[:.h]', hour)[0]):02d}:{hour[-2:]}"
    visits.set_by_panel(phone, day, hour, form.get("id") or None)
    panel_store.note("visits", f"cita de {phone}: {visits.label(day.isoformat(), hour)}")
    return _redirect("/admin/envios", ok="Cita guardada.")


@router.post("/admin/citas/quitar")
async def visit_remove(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    visits.remove(form.get("id", ""))
    panel_store.note("visits", f"cita quitada ({form.get('id', '')})")
    return _redirect("/admin/envios", ok="Cita quitada.")


# ---- 8-9 Precios y recargos ----------------------------------------------------------------------------------------------

def _is_extra(item: str) -> bool:
    return item.startswith(("recargo_", "descuento_"))


def _price_items(extras: bool) -> List[str]:
    return [item for item in pricing.ITEMS if _is_extra(item) == extras]


def _rows_now() -> Dict[str, Dict[str, Any]]:
    """The price table as saved now: the shipped one, with the panel's rows over it."""
    rows = {zone: dict(row) for zone, row in pricing.SHIPPED_PRICES.items()}
    for zone, row in ((panel_store.get("prices") or {}).get("prices") or {}).items():
        if zone in locations.ZONES and isinstance(row, dict):
            rows[zone] = dict(row)
    return rows


def _shown(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return "/".join(_shown(v) for v in value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _price_value(text: Any) -> Any:
    """What a cell says: a price, a range "160/170", "depende" or nothing - ValueError for anything else."""
    if text is None:
        return None
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return int(text) if float(text).is_integer() else float(text)
    said = str(text).strip().lower().replace("€", "").replace(" ", "")
    if not said:
        return None
    if said == pricing.DEPENDS:
        return pricing.DEPENDS
    found = re.fullmatch(r"(\d+(?:[.,]\d{1,2})?)(?:[/-](\d+(?:[.,]\d{1,2})?))?", said)
    if not found:
        raise ValueError(said)
    numbers = [float(n.replace(",", ".")) for n in found.groups() if n]
    numbers = [int(n) if n.is_integer() else n for n in numbers]
    return numbers if len(numbers) == 2 else numbers[0]


def _zones_now() -> Dict[str, dict]:
    """Each zone as saved now: served or not, its towns' extra euros."""
    changes = panel_store.get("zones") or {}
    out = {}
    for zone in locations.SHIPPED_ZONES:
        key = zone["key"]
        change = changes.get(key) if isinstance(changes.get(key), dict) else {}
        out[key] = {**zone, "no_service": change["no_service"] if isinstance(change.get("no_service"), bool) else bool(zone.get("no_service")),
                    "adjustments": change["adjustments"] if isinstance(change.get("adjustments"), list) else list(zone.get("adjustments") or [])}
    return out


def _save_rows(rows: Dict[str, Dict[str, Any]], summary: str) -> List[str]:
    """Checked, then saved: the zones whose row isn't the shipped one."""
    wrong = [problem for zone, row in rows.items() for item, value in row.items()
             for problem in [pricing.check_value(f"{locations.ZONE_LABELS.get(zone, zone)} - {pricing.ITEMS.get(item, item)}", value)] if problem]
    if wrong:
        return [w.replace("config/price_list.json: ", "") for w in wrong[:10]]
    changed = {zone: {item: value for item, value in row.items() if value is not None} for zone, row in rows.items()
               if {i: v for i, v in row.items() if v is not None} != pricing.SHIPPED_PRICES.get(zone, {})}
    panel_store.save("prices", {"prices": changed} if changed else None, summary)
    return []


def _grid(session: str, extras: bool, action: str) -> str:
    items, rows, zones = _price_items(extras), _rows_now(), _zones_now()
    head = "".join(f'<th title="{_e(item)}">{_e(pricing.ITEMS[item])}</th>' for item in items)
    body = ""
    for key, zone in zones.items():
        off = zone["no_service"]
        cells = "".join(f'<td><input type="text" name="p|{_e(key)}|{_e(item)}" value="{_e(_shown(rows.get(key, {}).get(item)))}"'
                        f'{" disabled" if off else ""}></td>' for item in items)
        body += f'<tr><th>{_e(zone["label"])}{" <span class=muted>(sin servicio)</span>" if off else ""}</th>{cells}</tr>'
    return (f'<form method="post" action="{action}">{_hidden(session)}<p><button>Guardar</button></p>'
            f'<div class="grid"><table><tr><th>Zona</th>{head}</tr>{body}'
            f'</table></div><p><button>Guardar</button></p></form>')


def _read_grid(form: Dict[str, str], extras: bool) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
    rows, wrong, items = _rows_now(), [], set(_price_items(extras))
    for name, text in form.items():
        parts = name.split("|")
        if len(parts) != 3 or parts[0] != "p" or parts[1] not in locations.ZONES or parts[2] not in items:
            continue
        try:
            value = _price_value(text)
        except ValueError:
            wrong.append(f"{locations.ZONE_LABELS[parts[1]]} - {pricing.ITEMS[parts[2]]}: «{text}» no es un precio")
            continue
        row = rows.setdefault(parts[1], {})
        if value is None:
            row.pop(parts[2], None)
        else:
            row[parts[2]] = value
    return rows, wrong


_PRICE_HELP = ('<p class="muted">Un precio («130»), una horquilla («160/170»: ustedes eligen dentro), «depende» (lo valoran ustedes) '
               'o vacío (sin precio en esa zona: lo valoran ustedes). Los cambios los usará el bot después de «Aplicar cambios».</p>')


@router.get("/admin/precios")
async def prices_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    upload = (f'<div class="box"><b>Con Excel:</b> <a href="/admin/precios/excel">descargar la tabla</a> (precios y recargos), cámbiela y '
              f'súbala: <input type="file" id="xlsx" accept=".xlsx"> <button class="light" onclick="subir()">Subir</button>'
              f'<script>async function subir(){{const f=document.getElementById("xlsx").files[0];if(!f){{alert("Elija el archivo");return}}'
              f'const r=await fetch("/admin/precios/excel",{{method:"POST",headers:{{"X-CSRF":"{_csrf(session)}",'
              f'"Content-Type":"application/octet-stream","ngrok-skip-browser-warning":"1"}},body:f,credentials:"same-origin"}});location.href=r.url||"/admin/precios"}}</script></div>')
    return _page(request, session, "Precios", _left_out() + _PRICE_HELP + upload + _grid(session, False, "/admin/precios"))


def _left_out() -> str:
    """The panel's prices the bot doesn't use, if any (data/panel.json edited by hand): it uses the shipped ones there."""
    if not pricing.LEFT_OUT:
        return ""
    return ('<div class="box warn"><b>Precios guardados que el bot no usa</b> (no son precios; usa los de fábrica en su lugar):<ul>'
            + "".join(f"<li>{_e(wrong)}</li>" for wrong in pricing.LEFT_OUT[:20]) + "</ul>Corríjalos aquí y pulse «Aplicar cambios».</div>")


@router.post("/admin/precios")
async def prices_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    rows, wrong = _read_grid(form, False)
    wrong = wrong or _save_rows(rows, "precios")
    return _redirect("/admin/precios", error="; ".join(wrong[:10])) if wrong else \
        _redirect("/admin/precios", ok="Precios guardados. El bot los usará después de «Aplicar cambios».")


@router.get("/admin/precios/excel")
async def prices_excel(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    from openpyxl import Workbook
    from openpyxl.styles import Font
    book = Workbook()
    sheet = book.active
    sheet.title = "Precios"
    items, rows, zones = list(pricing.ITEMS), _rows_now(), _zones_now()
    sheet.append(["Zona", "Nombre"] + [pricing.ITEMS[item] for item in items])
    sheet.append(["clave", "(no cambie esta fila)"] + items)
    for cell in sheet[2]:
        cell.font = Font(color="999999", size=8)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for key, zone in zones.items():
        values = []
        for item in items:
            value = rows.get(key, {}).get(item)
            values.append(value if isinstance(value, (int, float)) else _shown(value) or None)
        sheet.append([key, zone["label"] + (" (sin servicio)" if zone["no_service"] else "")] + values)
    sheet.freeze_panes = "C3"
    out = io.BytesIO()
    book.save(out)
    return _headers(Response(out.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": 'attachment; filename="precios_sr_cleaner.xlsx"'}))


def read_excel(data: bytes) -> Tuple[Dict[str, Dict[str, Any]], List[str], List[str]]:
    """The price table of an Excel file downloaded from the panel and changed: (rows, what's wrong, the columns it hasn't got). Cell
    by cell: an emptied cell takes that price out, a column taken out of the file (or a zone's row) leaves its prices as they were."""
    from openpyxl import load_workbook
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - whatever the file is, it isn't the table
        return {}, ["El archivo no es un Excel (.xlsx)."], []
    sheet = book["Precios"] if "Precios" in book.sheetnames else book.active
    lines = list(sheet.iter_rows(values_only=True))
    if len(lines) < 2 or str(lines[1][0] or "").strip() != "clave":
        return {}, ["No es la tabla descargada del panel: use «descargar la tabla» y cambie esa."], []
    columns = {i: str(v).strip() for i, v in enumerate(lines[1]) if i >= 2 and v and str(v).strip() in pricing.ITEMS}
    rows, wrong = _rows_now(), []
    for number, line in enumerate(lines[2:], start=3):
        zone = str(line[0] or "").strip() if line else ""
        if zone not in locations.ZONES:
            if zone:
                wrong.append(f"fila {number}: zona «{zone}» desconocida")
            continue
        row = dict(rows.get(zone, {}))
        for i, item in columns.items():
            text = line[i] if i < len(line) else None
            try:
                value = _price_value(text)
            except ValueError:
                wrong.append(f"fila {number} ({locations.ZONE_LABELS[zone]}), {pricing.ITEMS[item]}: «{text}» no es un precio")
                continue
            if value is None:
                row.pop(item, None)
            else:
                row[item] = value
        rows[zone] = row
    missing = [name for item, name in pricing.ITEMS.items() if item not in columns.values()]
    return rows, wrong, missing


@router.post("/admin/precios/excel")
async def prices_excel_upload(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    if not hmac.compare_digest(request.headers.get("x-csrf", ""), _csrf(session)):
        return _redirect("/admin/precios", error="El formulario ha caducado: vuelva a cargar la página.")
    data = await _body(request, _MAX_BODY)
    if not data:
        return _redirect("/admin/precios", error="El archivo está vacío o es demasiado grande.")
    rows, wrong, missing = read_excel(data)
    for zone, zone_info in _zones_now().items():
        if zone_info["no_service"]:
            rows[zone] = _rows_now().get(zone, {})  # where we don't serve, what was there stays: it isn't used
    wrong = wrong or _save_rows(rows, "precios desde Excel")
    kept = f" El archivo no traía estas columnas, que siguen como estaban: {', '.join(missing)}." if missing else ""
    return _redirect("/admin/precios", error="; ".join(wrong[:10])) if wrong else \
        _redirect("/admin/precios", ok="Tabla subida. El bot la usará después de «Aplicar cambios»." + kept)


@router.get("/admin/recargos")
async def extras_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    zones = _zones_now()
    adjustments = "".join(
        f'<tr><td>{_e(zone["label"])}</td><td>{_e(a["municipality"])}</td><td class="num">{_e(_shown(a["amount"]))} €</td>'
        f'<td>{_e(a.get("reason", ""))}</td><td>{_button(session, "/admin/recargos/pueblo", "Quitar", {"zone": key, "municipality": a["municipality"], "action": "quitar"}, "danger")}</td></tr>'
        for key, zone in zones.items() for a in zone["adjustments"])
    options = "".join(f'<option value="{_e(k)}">{_e(z["label"])}</option>' for k, z in zones.items() if not z["no_service"])
    body = (_PRICE_HELP + '<p class="muted">Recargos y descuentos por zona: tapicería blanca, suciedad alta, orina de mascota, '
            'varias sillas, varios artículos...</p>' + _grid(session, True, "/admin/recargos")
            + f'<h2>Recargo por distancia (por municipio)</h2><table><tr><th>Zona</th><th>Municipio</th><th>Euros</th><th>Motivo</th><th></th></tr>'
            f'{adjustments or "<tr><td colspan=5>Ninguno</td></tr>"}</table>'
            f'<form method="post" action="/admin/recargos/pueblo" class="box">{_hidden(session)}<input type="hidden" name="action" value="poner">'
            f'<div class="row"><div><label for="zone">Zona</label><select id="zone" name="zone">{options}</select></div>'
            f'<div><label for="municipality">Municipio (se guarda como lo nombra el bot: Elche, «Elx / Elche»)</label><input id="municipality" type="text" name="municipality"></div>'
            f'<div><label for="amount">Euros</label><input id="amount" type="number" step="1" name="amount" style="width:80px"></div>'
            f'<div><label for="reason">Motivo</label><input id="reason" type="text" name="reason" placeholder="distancia"></div>'
            f'<div><button>Añadir</button></div></div></form>')
    return _page(request, session, "Recargos y descuentos", body)


@router.post("/admin/recargos")
async def extras_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    rows, wrong = _read_grid(form, True)
    wrong = wrong or _save_rows(rows, "recargos y descuentos")
    return _redirect("/admin/recargos", error="; ".join(wrong[:10])) if wrong else \
        _redirect("/admin/recargos", ok="Guardado. El bot los usará después de «Aplicar cambios».")


def _save_zones(zones: Dict[str, dict], summary: str) -> None:
    """Saved: what differs from config/zones.json."""
    changes = {}
    for key, zone in zones.items():
        shipped = next(z for z in locations.SHIPPED_ZONES if z["key"] == key)
        change = {}
        if zone["no_service"] != bool(shipped.get("no_service")):
            change["no_service"] = zone["no_service"]
        if zone["adjustments"] != list(shipped.get("adjustments") or []):
            change["adjustments"] = zone["adjustments"]
        if change:
            changes[key] = change
    panel_store.save("zones", changes or None, summary)


@router.post("/admin/recargos/pueblo")
async def extras_town(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    zones, key = _zones_now(), form.get("zone", "")
    municipality = " ".join(form.get("municipality", "").split())
    if key not in zones or not municipality:
        return _redirect("/admin/recargos", error="Faltan la zona y el municipio.")
    note = ""
    if form.get("action") == "poner":
        # as the bot names it when a customer writes it ("Elche" is «Elx / Elche»): typed otherwise, it would never be applied. The
        # name as typed, all of it - "La Moraleja" isn't Moraleja, in Cáceres - in the zone's provinces if it's in several
        provinces = zones[key].get("provinces") or []
        named = locations.named_exactly(municipality)
        here = [m for m in named if m["province"] in provinces]
        if named and not here:
            where = " y ".join(dict.fromkeys(m["province"] for m in named))
            # ... but a customer who writes it with a province of the zone is in its town whose name begins so: "Priego, Córdoba" is
            # Priego de Córdoba - the surcharge for them goes there
            longer = next(filter(None, (locations.find_municipality(municipality, province=p) for p in provinces)), None)
            also = f" Un cliente que escriba «{municipality}, {longer['province']}» queda en {longer['name']}: póngalo a " \
                   f"{longer['name']}." if longer else ""
            return _redirect("/admin/recargos", error=f"«{named[0]['name']}» está en la provincia de {where}, que no es de la "
                                                      f"zona {zones[key]['label']}.{also}")
        if here:  # the one of that very name: "Tacoronte", not «San Cristóbal de La Laguna / Tacoronte» (a postal code of both)
            municipality = next((m for m in here if locations.town_key(m["name"]) == locations.town_key(municipality)), here[0])["name"]
        else:
            # as the bot reads a customer of this zone who writes it ("El Arahal" is Arahal): a name it takes for another of its
            # towns never gets its surcharge
            town = locations.find_municipality(municipality, provinces)
            if town and town["province"] in provinces:
                return _redirect("/admin/recargos", error=f"Un cliente que escriba «{municipality}» queda en {town['name']} "
                                                          f"({town['province']}): con ese nombre el recargo no se aplicaría nunca. "
                                                          f"Póngalo a {town['name']}, o al municipio al que pertenece.")
            # one of another province ("Ciudad Quesada" is Quesada, in Jaén) only when it's the whole answer: with its province, not
            other = town or next((p.town for p in locations.places_named(municipality) if p.town), None)
            note = (f" «{municipality}» no está en nuestra lista de municipios: el recargo solo se aplicará cuando el cliente lo escriba "
                    f"así. Si es parte de un municipio (una urbanización, una pedanía), póngalo también al municipio.")
            if other:
                note += (f" Ojo: si el cliente contesta solo «{municipality}» a la pregunta de la ciudad, el bot entiende "
                         f"{other['name']} ({other['province']}).")
    kept = [a for a in zones[key]["adjustments"] if _plain(a["municipality"]) != _plain(municipality)]
    if form.get("action") == "poner":
        try:
            amount = float(form.get("amount", "").replace(",", "."))
        except ValueError:
            return _redirect("/admin/recargos", error="Faltan los euros.")
        if not -500 <= amount <= 500:
            return _redirect("/admin/recargos", error="Los euros: entre -500 y 500.")
        kept.append({"municipality": municipality, "amount": int(amount) if amount.is_integer() else amount,
                     "reason": form.get("reason", "").strip()[:80]})
    zones[key]["adjustments"] = kept
    _save_zones(zones, f"recargo de {municipality}")
    return _redirect("/admin/recargos", ok=f"Guardado para «{municipality}». El bot lo usará después de «Aplicar cambios»." + note)


# ---- 10 Zonas ------------------------------------------------------------------------------------------------------------

@router.get("/admin/zonas")
async def zones_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    rows_now = _rows_now()
    rows = "".join(
        f'<tr><td><label style="font-weight:normal"><input type="checkbox" name="served_{_e(key)}" value="1"{"" if z["no_service"] else " checked"}> '
        f'{_e(z["label"])}</label></td><td>{_e(", ".join(z.get("provinces") or []))}</td><td>{_e(", ".join(z.get("main_cities") or []))}</td>'
        f'<td>{"sí" if rows_now.get(key) else "no (los valoran ustedes)"}</td></tr>' for key, z in _zones_now().items())
    body = (f'<form method="post" action="/admin/zonas">{_hidden(session)}<p class="muted">Marcadas: zonas donde dan servicio. Sin marcar, '
            f'el bot contesta que por ahora no dan servicio allí. Los cambios los usará el bot después de «Aplicar cambios».</p>'
            f'<table><tr><th>Zona</th><th>Provincias</th><th>Ciudades principales</th><th>Con precios</th></tr>{rows}</table>'
            f'<p><button>Guardar</button></p></form>')
    return _page(request, session, "Zonas", body)


@router.post("/admin/zonas")
async def zones_save(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    zones = _zones_now()
    for key, zone in zones.items():
        zone["no_service"] = form.get(f"served_{key}") != "1"
    _save_zones(zones, "zonas con y sin servicio")
    return _redirect("/admin/zonas", ok="Guardado. El bot lo usará después de «Aplicar cambios».")


# ---- 11 Clientes -----------------------------------------------------------------------------------------------------------

def _staff_pause_on(record: dict) -> bool:
    human = record.get("human_active_at")
    return bool(human) and (time.time() - human) / 60 < conversations.pause_minutes()


def _state_of(record: dict) -> str:
    if record.get("bot_off_at"):
        return "bot parado"
    if _staff_pause_on(record):
        return "ustedes escribiendo (bot en pausa)"
    last = (record.get("requests") or [{}])[-1]
    if record.get("stage") not in (None, "idle"):
        return "pidiendo presupuesto"
    return {"pending_price_review": "solicitud con ustedes", "price_sent": "presupuesto enviado", "accepted": "aceptado",
            "rejected": "rechazado", "postponed": "lo pensará"}.get(last.get("status"), "")


@router.get("/admin/clientes")
async def customers_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    query = request.query_params.get("q", "").strip()
    digits = re.sub(r"\D", "", query)
    found = sorted(store.conversations_since(time.time() - (400 if query else 30) * 86400), key=lambda r: -float(r[1].get("updated") or 0))
    if query:
        found = [(p, r) for p, r in found if (digits and digits in p) or (_plain(query) in _plain(r.get("name") or ""))]
    rows = ""
    for phone, record in found[:100]:
        quiet = bool(record.get("bot_off_at")) or _staff_pause_on(record)  # stopped here, or paused while staff write
        action = _button(session, "/admin/clientes/bot", "Reanudar el bot" if quiet else "Parar el bot",
                         {"phone": phone, "action": "start" if quiet else "stop"}, "" if quiet else "danger")
        rows += (f'<tr><td>{_e(record.get("name") or "")}</td><td>{_e(phone)}</td><td>{_e(_when(record.get("updated")))}</td>'
                 f'<td>{_e(_state_of(record))}</td><td>{action}</td></tr>')
    body = (f'<form method="get" action="/admin/clientes" class="box row"><div><label for="q">Buscar por nombre o teléfono</label>'
            f'<input id="q" type="text" name="q" value="{_e(query)}"></div><div><button>Buscar</button></div></form>'
            f'<p class="muted">{"Resultados" if query else "Los que han escrito en los últimos 30 días"} (hasta 100). «Parar el bot»: no contesta '
            f'a ese cliente hasta que lo reanude aquí o escriban /bot en su chat. «Reanudar el bot» hace lo mismo que /bot: también vale '
            f'para que vuelva a contestar antes de que acabe la pausa de cuando ustedes escriben.</p>'
            f'<table><tr><th>Nombre</th><th>Teléfono</th><th>Último mensaje</th><th>Estado</th><th></th></tr>'
            f'{rows or "<tr><td colspan=5>Nadie</td></tr>"}</table>'
            f'<form method="post" action="/admin/clientes/pausa" class="box">{_hidden(session)}<h2>Pausa cuando escriben ustedes</h2>'
            f'<p class="muted">Cuando ustedes escriben a un cliente, el bot no le contesta durante este tiempo.</p><div class="row">'
            f'<div><label for="minutes">Minutos</label><input id="minutes" type="number" name="minutes" min="1" max="10080" '
            f'value="{conversations.pause_minutes():.0f}" style="width:100px"></div><div><button>Guardar</button></div></div></form>')
    return _page(request, session, "Clientes", body)


@router.post("/admin/clientes/bot")
async def customers_bot(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    phone, action = re.sub(r"\D", "", form.get("phone", "")), form.get("action", "")
    if not phone or store.load_conversation(phone) is None:
        return _redirect("/admin/clientes", error="Cliente desconocido.")
    hook = start_bot if action == "start" else stop_bot if action == "stop" else None
    if hook is None:
        return _redirect("/admin/clientes", error="No se pudo.")
    await hook(phone)
    panel_store.note("customers", f"bot {'reanudado' if action == 'start' else 'parado'} para {phone}")
    return _redirect(f"/admin/clientes?q={phone}", ok="Bot reanudado." if action == "start" else "Bot parado para ese cliente.")


@router.post("/admin/clientes/pausa")
async def customers_pause(request: Request) -> Response:
    form, denied = await _posted(request)
    if denied is not None:
        return denied
    value = form.get("minutes", "")
    if not value.isdigit() or not 1 <= int(value) <= 7 * 24 * 60:
        return _redirect("/admin/clientes", error="Los minutos: entre 1 y 10080 (una semana).")
    panel_store.save("pause", {"minutes": int(value)}, f"pausa de {value} minutos")
    return _redirect("/admin/clientes", ok="Guardado.")


# ---- 12 Estadísticas -------------------------------------------------------------------------------------------------------

@router.get("/admin/estadisticas")
async def stats_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    found = stats.figures(12)
    columns = (("customers", "Clientes que escribieron"), ("requests", "Solicitudes"), ("priced", "Con presupuesto"),
               ("accepted", "Aceptados"), ("rejected", "Rechazados"), ("postponed", "Lo pensarán"), ("unanswered", "Sin respuesta"),
               ("accepted_euros", "Aceptado (€)"),
               ("visits", "Citas"), ("follow_ups", "Seguimientos"), ("reminders", "Recordatorios"))
    head = "".join(f"<th>{_e(name)}</th>" for _, name in columns)
    rows = "".join("<tr><td>" + _e(m["month"]) + "</td>" + "".join(f'<td class="num">{_e(_shown(round(m[k])) if k == "accepted_euros" else m[k])}</td>'
                                                                  for k, _ in columns) + "</tr>" for m in reversed(found["months"]))
    totals = found["totals"]
    total_row = "<tr><th>Total</th>" + "".join(f'<th class="num">{"" if k == "customers" else _e(_shown(round(totals[k])))}</th>' for k, _ in columns) + "</tr>"
    conversion = f"{totals['conversion']} %" if totals["conversion"] is not None else "-"

    def listing(title: str, pairs: List) -> str:
        return (f'<div class="box" style="flex:1;min-width:240px"><b>{_e(title)}</b><table>'
                + "".join(f'<tr><td>{_e(name)}</td><td class="num">{count}</td></tr>' for name, count in pairs)
                + (("<tr><td colspan=2>-</td></tr>") if not pairs else "") + "</table></div>")

    body = (f'<p class="muted">Últimos 12 meses. Presupuestos aceptados sobre los enviados: <b>{conversion}</b>. Las solicitudes cuentan '
            f'en el mes en que se pidieron. «Con presupuesto» incluye los que se mandaron en PDF o foto si el cliente contestó: aceptados, '
            f'rechazados, «lo pensarán» y sin respuesta suman «Con presupuesto». «Aceptado» es lo que el bot entendió de la respuesta del '
            f'cliente. Las listas de abajo cuentan clientes, cada uno una vez, también los que no terminaron de pedir el presupuesto.</p>'
            f'<div class="grid"><table><tr><th>Mes</th>{head}</tr>{rows}{total_row}</table></div>'
            f'<div class="row" style="align-items:stretch">{listing("Qué piden", found["services"])}{listing("Ciudad o pueblo", found["towns"])}'
            f'{listing("Zona de precios", found["zones"])}'
            f'{listing("Por qué número", found["numbers"])}</div>')
    return _page(request, session, "Estadísticas", body)


# ---- 13 Alertas ----------------------------------------------------------------------------------------------------------

@router.get("/admin/alertas")
async def alerts_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    active = {a["key"] for a in alerts.active()}
    rows = "".join(f'<tr><td>{"<b>ahora</b>" if a["key"] in active else "terminada"}</td><td>{_e(a["title"])}</td>'
                   f'<td>{_e(_when(a["first_at"]))}</td><td>{_e(_when(a["last_at"]))}</td><td>{a.get("count", 1)}</td>'
                   f'<td class="muted">{_e(a.get("detail", "")[:160])}</td></tr>' for a in alerts.history(30))
    staff = ", ".join(settings.staff_notify_numbers) or "ninguno (STAFF_NOTIFY_NUMBERS)"
    template = alerts.TEMPLATE
    found = await _states("alert", template)
    body = (f'<p class="muted">El bot avisa cuando un número deja de funcionar (desconectado, bloqueado por WhatsApp, clave caducada, mensajes '
            f'que no llegan), cuando no puede leer el número de Odoo y cuando la IA no tiene saldo o su clave ha caducado - aquí y por WhatsApp '
            f'a: {_e(staff)}, como mucho cada 6 horas por el mismo problema.</p><table><tr><th>Estado</th><th>Qué pasa</th><th>Desde</th><th>Última vez</th><th>Veces</th><th>Detalle</th></tr>'
            f'{rows or "<tr><td colspan=6>Ninguna</td></tr>"}</table>'
            f'<div class="box"><h2>Plantilla del aviso</h2><p class="muted">Para avisarles por WhatsApp aunque no hayan escrito al número en '
            f'24 horas hace falta esta plantilla aprobada: «{_e(template["text"])}»</p>'
            + _template_rows(found)
            + ("" if _has_template(found, template["text"]) else
               _button(session, "/admin/alertas/meta", "Enviar la plantilla a Meta", {}, "light", "¿Enviar la plantilla del aviso a Meta?"))
            + '</div>')
    return _page(request, session, "Alertas", body)


@router.post("/admin/alertas/meta")
async def alerts_template(request: Request) -> Response:
    _, denied = await _posted(request)
    if denied is not None:
        return denied
    record = await templates.submit("alert", alerts.TEMPLATE["text"], "utility", alerts.TEMPLATE["name"])
    said = "; ".join(f"{number}: {result}" for number, result in record["sent"].items()) or "no hay números"
    return _redirect("/admin/alertas", ok=f"Plantilla {record['name']} - {said}.")


# ---- Registro ------------------------------------------------------------------------------------------------------------

@router.get("/admin/registro")
async def log_page(request: Request) -> Response:
    session, denied = _guard(request)
    if denied is not None:
        return denied
    rows = "".join(f'<tr><td>{_e(r.get("at"))}</td><td>{_e(_LOG_NAMES.get(r.get("part"), r.get("part")))}</td><td>{_e(r.get("summary"))}</td></tr>'
                   for r in panel_store.log(200))
    body = f'<table><tr><th>Cuándo</th><th>Qué</th><th>Cambio</th></tr>{rows or "<tr><td colspan=3>Nada todavía</td></tr>"}</table>'
    return _page(request, session, "Registro de cambios", body)
