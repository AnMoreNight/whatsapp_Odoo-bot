"""OpenAI fallback for FAQ matching - only used when local fuzzy matching
(app/faq.py) finds nothing confident. The model only ever picks an id from a
given candidate list; it never generates or sees answer text, so it can't
hallucinate a reply - the actual text always comes from faq_data/."""

import json
import logging
from typing import Dict, List, Optional

from openai import AsyncOpenAI

from app.config import settings

logger = logging.getLogger("faq-bot")

# async client - a sync call here would block the whole event loop, freezing every other customer's webhook too
_client: Optional[AsyncOpenAI] = AsyncOpenAI(api_key=settings.openai_api_key) if settings.openai_api_key else None

if _client is None:
    logger.warning("OPENAI_API_KEY not set - AI fallback matching is disabled, "
                    "local fuzzy matching only.")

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
    "tema. Si ninguna pregunta coincide razonablemente, o no está claro a "
    "qué servicio se refiere, responde con id null - nunca fuerces una "
    'coincidencia dudosa. Responde SOLO en JSON: {"id": "<id>"} o {"id": null}.'
)


def is_configured() -> bool:
    return _client is not None


async def ai_select_entry_id(
    user_text: str, candidates: List[Dict], current_topic: Optional[str] = None,
) -> Optional[str]:
    """Id OpenAI picked from `candidates`, or None if unconfident or the call
    failed - both treated like a local no-match by the caller."""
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
            timeout=8,  # no `temperature` override - gpt-6-luna rejects any non-default value
        )
        parsed = json.loads(response.choices[0].message.content)
        picked_id = parsed.get("id")
    except Exception as exc:  # noqa: BLE001 - any failure here must degrade to "no AI match", never crash the webhook
        logger.error("OpenAI FAQ matching failed, falling back to no-match: %s", exc)
        return None

    if not picked_id:
        return None

    valid_ids = {c["id"] for c in candidates}
    if picked_id not in valid_ids:
        logger.warning("OpenAI returned an id outside the candidate list (%r) - ignoring", picked_id)
        return None

    logger.info("OpenAI picked %r for %r", picked_id, user_text)
    return picked_id
