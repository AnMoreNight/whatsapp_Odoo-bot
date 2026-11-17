"""OpenAI as a classifier, never a writer: it picks an FAQ id from a given
list when local fuzzy matching finds nothing or isn't sure (ai_select_entry_id), reads
what a customer's message tells us for the intake (ai_extract), and what their
photo shows (ai_read_photo). Every message the customer sees comes from
faq_data/ or app/intake.py, never from the model, and it never sets a price -
"La IA podrá interpretar fotos o mensajes, pero no decidirá libremente el
importe" (config/client_reference.json: process)."""

import base64
import json
import logging
from typing import Dict, List, Optional

from openai import AsyncOpenAI

from app import services
from app.config import settings

logger = logging.getLogger("faq-bot")

# async client - a sync call here would block the whole event loop, freezing every other customer's webhook too
_client: Optional[AsyncOpenAI] = AsyncOpenAI(api_key=settings.openai_api_key) if settings.openai_api_key else None

if _client is None:
    logger.warning("OPENAI_API_KEY not set - AI is disabled: FAQ matching and intake "
                   "replies use local rules only.")

# OPENAI_REASONING_EFFORT, on every call. No `temperature` override - the GPT-6 models reject non-default values
_EFFORT = {"reasoning_effort": settings.openai_reasoning_effort} if settings.openai_reasoning_effort else {}

_SYSTEM_PROMPT = (
    "Eres un clasificador de intenciones para el bot de WhatsApp de una "
    "empresa de limpieza en España (servicios: eliminación de chinches, "
    "limpieza de colchones, limpieza de alfombras/moquetas, limpieza de "
    "sofás). Se te da una lista de preguntas frecuentes (con su id) y el "
    "mensaje real de un cliente. Elige el id de la pregunta que mejor "
    "coincide con la INTENCIÓN del cliente, incluso si usa palabras muy "
    "distintas a las de la pregunta guardada. Si el cliente ya estaba "
    "hablando de un servicio concreto, prefiere preguntas de ese mismo "
    "servicio salvo que el mensaje indique claramente que ha cambiado de "
    "tema. Aunque no pregunte nada, si cuenta algo de su caso que una de las "
    "preguntas resuelve (una duda que no llega a escribir: 'tengo un gato' -> "
    "la de si es seguro con mascotas), elige esa: su respuesta le sirve. Pero "
    "si solo dice cuándo puede o da un dato para la cita (un día, una hora, una "
    "dirección: 'el miércoles me viene bien', 'a partir de las cinco'), ninguna "
    "pregunta le responde: id null. Si ninguna pregunta coincide "
    "razonablemente, o no está claro a qué servicio se refiere, responde con "
    "id null - nunca fuerces una "
    'coincidencia dudosa. Responde SOLO en JSON: {"id": "<id>"} o {"id": null}.'
)


def is_configured() -> bool:
    return _client is not None


class Unavailable(Exception):
    """The AI couldn't be asked - no credit left, network down, a timeout. Not the same
    as it finding nothing: the caller does what it would do without the AI."""


async def ai_select_entry_id(
    user_text: str, candidates: List[Dict], current_topic: Optional[str] = None,
) -> Optional[str]:
    """Id OpenAI picked from `candidates`, or None if none fits. Raises Unavailable
    when the call fails (no credit, network): the caller keeps its local match -
    treating a failure as "none fits" threw away answers the local matcher had right."""
    if _client is None or not candidates:
        return None

    catalog = "\n".join(f"- id={c['id']} | {c['questions'][0]}" for c in candidates)
    context = f"El cliente ya estaba hablando sobre: {current_topic}.\n\n" if current_topic else ""
    user_content = (
        f"{context}Preguntas frecuentes disponibles:\n{catalog}\n\n"
        f"Mensaje del cliente: {user_text!r}"
    )

    try:
        response = await _client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_content},
            ],
            response_format={"type": "json_object"},
            timeout=20,
            **_EFFORT,
        )
        parsed = json.loads(response.choices[0].message.content)
        picked_id = parsed.get("id")
    except Exception as exc:  # noqa: BLE001 - any failure is Unavailable, never a crash of the webhook
        logger.error("OpenAI FAQ matching failed, using the local match instead: %s", exc)
        raise Unavailable(str(exc)) from exc

    if not picked_id:
        return None

    valid_ids = {c["id"] for c in candidates}
    if picked_id not in valid_ids:
        logger.warning("OpenAI returned an id outside the candidate list (%r) - ignoring", picked_id)
        return None

    logger.info("OpenAI picked %r for %r", picked_id, user_text)
    return picked_id


_EXTRACT_PROMPT = f"""Lees mensajes de WhatsApp de clientes de una empresa de limpieza en España y anotas los datos que dan para preparar un presupuesto. Nunca escribes al cliente.

Servicios (clave: nombre — datos que nos interesan, como clave (tipo): descripción):
{services.catalog_for_prompt()}

Te damos lo que ya sabemos, lo último que le preguntamos y el mensaje del cliente. Responde SOLO en JSON:
{{"ciudad": string o null, "provincia": string o null, "codigo_postal": string o null, "cuando": string o null, "servicios": [{{"servicio": "<clave>", "datos": {{"<clave del dato>": valor}}, "notas": string o null}}], "pregunta": true o false}}

Reglas:
- servicios: los que el cliente pide o describe en este mensaje, y los ya en curso de los que da datos. Si contesta a lo que le preguntamos sin nombrar el servicio, los datos son de ese servicio. Solo claves de la lista; si describe algo sin nombrarlo ("tengo bichos en la cama" -> bedbugs), usa el servicio que corresponda.
- datos: solo lo que el cliente dice de verdad, nunca supongas ni completes. Números como números ("seis sillas" -> quantity 6, "un colchón" -> quantity 1), sí/no como true/false.
- notas: otra información útil sobre ese servicio que no encaje en los datos, o null.
- ciudad: la ciudad, pueblo o localidad donde está el cliente, o null. Escríbela con su nombre oficial y la ortografía corregida ("cordova" -> "Córdoba", "alcala de guadaira" -> "Alcalá de Guadaíra").
- provincia: la provincia española a la que pertenece esa ciudad o pueblo, solo si estás seguro; si no, null.
- cuando: para cuándo necesita el servicio (urgente, un día o fecha, "en unas semanas"...), con sus palabras, o null si no lo dice.
- pregunta: true si nos pregunta algo o pide información, aunque no use "?" - incluida una afirmación general sobre el servicio, el proceso o los productos ("las chinches se van solas con el frío", "el sofá tarda mucho en secarse"), que en WhatsApp suele ser una pregunta sin signos; hablar de su propio caso ("mi sofá está muy sucio") no es una pregunta."""


async def ai_extract(user_text: str, known: str, asked: str) -> Optional[Dict]:
    """The AI's raw reading of a customer message (services, details, city,
    whether it's a question) - validated by app/intake.py - or None if the AI
    isn't configured or the call failed (the caller then uses local rules)."""
    if _client is None:
        return None
    try:
        response = await _client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": _EXTRACT_PROMPT},
                {"role": "user", "content": f"{known}\nLe preguntamos: {asked or '(nada todavía)'}\n"
                                            f"Mensaje del cliente: {user_text!r}"},
            ],
            response_format={"type": "json_object"},
            timeout=25,
            **_EFFORT,
        )
        parsed = json.loads(response.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 - any failure falls back to the local rules
        logger.error("OpenAI extraction failed, using local rules instead: %s", exc)
        return None
    if not isinstance(parsed, dict):
        return None
    logger.info("OpenAI read %r as %s", user_text, json.dumps(parsed, ensure_ascii=False))
    return parsed


_PHOTO_PROMPT = f"""Eres un técnico con años de experiencia en una empresa de limpieza de sofás, colchones, alfombras, moquetas y placas solares en España. Los clientes mandan por WhatsApp una foto de lo que quieren limpiar para pedir presupuesto. Analiza la foto con atención, como harías en una visita, y saca de ella todo lo que sirva para el presupuesto. Nunca escribes al cliente.

Lo que saques de la foto ya no se le pregunta al cliente; solo se le pregunta lo que la foto no permita saber. Así que da tu mejor lectura de cada dato que se vea, también cuando tengas que deducirlo de la forma, los respaldos, los cojines o las proporciones, igual que lo haría un técnico. Deja fuera solo lo que de verdad no se vea en la foto.

Servicios (clave: nombre — datos que se pueden ver en una foto, como clave (tipo): descripción):
{services.photo_catalog_for_prompt()}

Responde SOLO en JSON, con las claves en este orden:
{{"analisis": string, "resumen": string, "articulos": [{{"servicio": "<clave>", "datos": {{"<clave del dato>": valor}}}}]}}

- analisis: primero describe en detalle lo que ves, en español: qué artículo es y de qué tipo (sofá recto, sofá con chaise longue, rinconero, en U, sillón, colchón de matrimonio...), su tamaño aproximado, cuántas plazas o unidades tiene y cómo las has contado (respaldos, reposacabezas, cojines de asiento), material y color de la tapicería, su estado (manchas, zonas más sucias, desgaste, roturas, piezas desmontadas, pelo de mascota) y lo que complique la limpieza. Después rellena los datos a partir de este análisis.
- articulos: lo que el cliente quiere limpiar (solo claves de la lista). Lo que sale de fondo o de pasada no cuenta. Si no se ve nada de la lista, [].
- datos: cada dato de la lista que se sepa por la foto. Números como números, sí/no como true/false, y en los datos de tipo "uno de" solo uno de sus valores.
- plazas (sofá): cuántas plazas tiene, contadas como se dice al describir un sofá ("sofá de 3 plazas con chaise longue"): una por cada asiento con su respaldo, incluida la chaise longue. Si los cojines de asiento no se distinguen, cuenta los respaldos o los reposacabezas. En un rinconero o en U, todos los lados.
- chaise longue: true si uno de los asientos es alargado, más profundo que los demás, para estirar las piernas; false si el sofá no tiene ninguno.
- cantidad (de sofás, sillones, sillas, colchones, alfombras): cuántas unidades del artículo hay en la foto.
- material de la tapicería del sofá: lo que parezca (tela, microfibra o similar al ante, piel, polipiel, terciopelo, chenilla...).
- material de la alfombra: "persa" si tiene el dibujo tradicional oriental, "sintética", "lana" o "seda" si se reconoce; nunca "no lo sabe" - si no lo reconoces, no lo pongas.
- placas solares: el número de placas; el acceso, dónde están (tejado inclinado, tejado plano, suelo...) y a qué altura.
- nivel de suciedad: "bajo" si se ve limpio o con poco uso; "medio" si hay manchas o suciedad en algunas zonas (asientos, brazos); "alto" si está muy sucio, con manchas grandes o por todas partes.
- resumen: una o dos frases para el equipo con lo esencial del análisis: tipo y tamaño, plazas, material, estado y lo que complique la limpieza. Sin precios.
- Si el cliente escribió algo con la foto, te lo damos solo para saber a qué se refiere; los datos salen de la foto."""


async def ai_read_photo(image: bytes, mime_type: str, caption: str = "",
                        model: Optional[str] = None, effort: Optional[str] = None) -> Optional[Dict]:
    """The AI's raw reading of a customer's photo (what it shows and the details
    visible in it) - validated by app/intake.py - or None if the AI isn't
    configured or the call failed (the photo then just counts as received).
    OPENAI_PHOTO_MODEL / OPENAI_PHOTO_REASONING_EFFORT: the photo is where most of
    the quote's details come from, so it gets the strongest model and the most
    thinking, at full resolution (`model`/`effort` override them, for comparing)."""
    if _client is None:
        return None
    said = f"El cliente escribió con la foto: {caption!r}" if caption else "La foto llegó sin texto."
    image_url = f"data:{mime_type};base64,{base64.b64encode(image).decode('ascii')}"
    effort = effort or settings.openai_photo_reasoning_effort
    try:
        response = await _client.chat.completions.create(
            model=model or settings.openai_photo_model,
            messages=[
                {"role": "system", "content": _PHOTO_PROMPT},
                {"role": "user", "content": [{"type": "text", "text": said},
                                             {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}}]},
            ],
            response_format={"type": "json_object"},
            timeout=120,  # a careful look at a full-resolution photo takes a while - the webhook doesn't wait for it
            **({"reasoning_effort": effort} if effort else {}),
        )
        parsed = json.loads(response.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 - a photo that can't be read just counts as received
        logger.error("OpenAI photo reading failed, the photo just counts as received: %s", exc)
        return None
    if not isinstance(parsed, dict):
        return None
    logger.info("OpenAI read a photo as %s", json.dumps(parsed, ensure_ascii=False))
    return parsed
