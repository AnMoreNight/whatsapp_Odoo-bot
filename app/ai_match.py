"""OpenAI as a classifier, never a writer: it picks an FAQ id from a given
list when local fuzzy matching finds nothing or isn't sure (ai_select_entry_id), reads
what a customer's message tells us for the intake - and whether it's someone looking for
work, or asking for work we don't handle (ai_extract) -, what one that names nothing to
clean asks us for (ai_read_opening), what their photo shows and whether it serves
(ai_read_photo), the price staff send and what the customer says next
(ai_read_staff_price, ai_read_follow_up - app/budget.py), and, for a customer who has talked with us
before, what their message wants given that conversation and what they told us in it
(ai_read_in_chat, ai_extract_chat - app/history.py). Every message the customer sees comes from
faq_data/ or app/intake.py, never from the model, and it never sets a price -
"La IA podrá interpretar fotos o mensajes, pero no decidirá libremente el
importe" (config/client_reference.json: process)."""

import base64
import itertools
import json
import logging
import re
import unicodedata
from typing import Dict, List, Optional, Tuple

from openai import AsyncOpenAI

from app import alerts, services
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
    "sofás). Se te da una lista de preguntas frecuentes (con su id), por "
    "servicios - las de 'general' valen para todos -, y el "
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
    "pregunta le responde: id null. Tampoco si pregunta por limpiar otra cosa que "
    "la de la pregunta, aunque las dos nombren el mismo sitio ('¿hacen limpieza "
    "de oficinas?' no es la de la moqueta de una oficina). Si pregunta algo sin decir "
    "de qué servicio ('¿cuánto tarda en secarse?'), elige la que trate justo de lo que "
    "pregunta, sea del servicio que sea, que ya le preguntaremos de cuál; si en 'general' "
    "hay una que trate de lo mismo, esa. Si ninguna pregunta coincide "
    "razonablemente, responde con id null - nunca fuerces una "
    'coincidencia dudosa. Responde SOLO en JSON: {"id": "<id>"} o {"id": null}.'
)


# with a question about work that isn't one of our services (ai_select_entry_id `about`)
_ABOUT_PROMPT = (
    "Lo que pregunta si hacemos: «{about}». Le responde una pregunta de la lista que diga si limpiamos eso mismo, aunque sea "
    "junto con otra cosa; una que solo lo nombra como el sitio donde está lo que se limpia, no: entonces, id null.\n\n"
)


# while the bot is collecting what's needed to quote something of theirs (ai_select_entry_id `quoting`)
_QUOTING_PROMPT = (
    "Le estamos preparando el presupuesto de lo que pide y ya le hemos preguntado lo que falta. Si pregunta cuánto le va a "
    "costar lo suyo o cuándo sabrá el precio, ninguna pregunta le responde: id null. Una sobre el precio solo le responde si "
    "es justo lo que pregunta: cómo se calcula, qué incluye, si hay descuentos, recargos o un mínimo.\n\n"
)


def is_configured() -> bool:
    return _client is not None


def unavailable(what: str, exc: Exception) -> "Unavailable":
    """OpenAI couldn't be asked: logged - and, no credit or an expired key, an alert for the panel and staff (app/alerts.py)."""
    logger.error("%s: %s", what, exc)
    said = str(exc)
    status = getattr(exc, "status_code", None)
    if status == 429 and "quota" in said:
        alerts.report("ai", "La IA (OpenAI) no tiene saldo: el bot sigue con sus reglas, que entienden menos", said)
    elif status in (401, 403):
        alerts.report("ai", "La clave de la IA (OpenAI) ha caducado o no vale: el bot sigue con sus reglas, que entienden menos", said)
    return Unavailable(said)


class Unavailable(Exception):
    """The AI couldn't be asked - no credit left, network down, a timeout. Not the same
    as it finding nothing: the caller does what it would do without the AI."""


def _as_said(text: str, within: str) -> str:
    """The customer's message - or, of one that says more (`within`), the question to be answered: "¿disponen de él?" needs what
    comes before it."""
    return f"Mensaje del cliente: {within!r}\nDe ese mensaje, lo que quiere saber es: {text!r}" if within \
        else f"Mensaje del cliente: {text!r}"


async def ai_select_entry_id(
    user_text: str, candidates: List[Dict], current_topic: Optional[str] = None, about: str = "", quoting: bool = False,
    within: str = "", items: str = "",
) -> Optional[str]:
    """Id OpenAI picked from `candidates`, or None if none fits. `about`: what they ask us to do,
    when it isn't one of our services ("locales comerciales") - only a question about that same
    thing answers it ("los cojines"), not one about the sofas of such a place. `quoting`: something of
    theirs is being quoted - "¿cuánto sería?" asks for that price, not how prices are worked out. `within`: the whole
    message, when `user_text` is only the question in it; `items`: what they want cleaned, if we know it. Raises Unavailable
    when the call fails (no credit, network): the caller keeps its local match -
    treating a failure as "none fits" threw away answers the local matcher had right."""
    if _client is None or not candidates:
        return None

    # by service: "¿Emiten algún tipo de garantía por escrito del servicio?" doesn't say it's the bedbug treatment's - and by
    # number: an id of words was written from the question now and then, not copied, and the pick was lost
    ids = {str(number): c["id"] for number, c in enumerate(candidates, 1)}
    catalog = "\n\n".join(f"{topic}:\n" + "\n".join(f"- id={number} | {c['questions'][0]}" for number, c in entries)
                          for topic, entries in itertools.groupby(enumerate(candidates, 1), key=lambda c: c[1]["topic"]))
    context = f"El cliente ya estaba hablando sobre: {current_topic}.\n\n" if current_topic else ""
    if items:
        context = f"Lo que el cliente quiere limpiar: {items}.\n\n"
    if about:
        context += _ABOUT_PROMPT.format(about=about)
    if quoting:
        context += _QUOTING_PROMPT
    user_content = (
        f"{context}Preguntas frecuentes disponibles:\n{catalog}\n\n"
        f"{_as_said(user_text, within)}"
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
        picked = parsed.get("id")
    except Exception as exc:  # noqa: BLE001 - any failure is Unavailable, never a crash of the webhook
        raise unavailable("OpenAI FAQ matching failed, using the local match instead", exc) from exc

    if not picked:
        return None

    picked_id = ids.get(str(picked).strip())
    if picked_id is None:
        logger.warning("OpenAI returned an id outside the candidate list (%r) - ignoring", picked)
        return None

    logger.info("OpenAI picked %r for %r", picked_id, user_text)
    return picked_id


_ANSWERS_PROMPT = """Lees el WhatsApp de una empresa de limpieza de España. Un cliente ha escrito un mensaje y hemos elegido una respuesta de nuestras preguntas frecuentes. Di si esa respuesta le dice lo que quiere saber. Nunca escribes a nadie.

Responde SOLO en JSON: {"responde": true o false}

- true: la respuesta trata de lo que pregunta o le preocupa, aunque sea general, aunque solo resuelva una de las cosas que pregunta, o aunque le pida algún dato para poder decírselo. También si no pregunta nada, pero la respuesta le sirve para lo que cuenta ("tengo un gato": si los productos son seguros con mascotas).
- false: la respuesta habla de otra cosa, aunque sea del mismo artículo: pregunta dónde se limpia y la respuesta explica cómo se limpia; pregunta qué día pueden venir y la respuesta dice cuánto dura el trabajo; pregunta si sale una mancha y la respuesta habla del precio."""


# ... when it's the answer of a service they haven't named (ai_answers `service`)
_OF_A_SERVICE_PROMPT = """La respuesta es la de uno de nuestros servicios, y puede que no sea el suyo: juzga "responde" como si lo fuera. Responde en JSON con estas cuatro claves, en este orden: {"responde": true o false, "lo_nombra": string o null, "servicio": "chinches" | "colchones" | "alfombras_moquetas" | "sofas" | null, "solo_de_ese": string o null}
- lo_nombra: las palabras de su mensaje, copiadas, que dicen qué quiere limpiar: su artículo o una parte de él, su plaga o su producto, con el nombre o en el idioma que sea ("los cojines del sofá", "unos bichos en la cama", "die Matratze"). null si su mensaje no lo dice ("¿cuánto tarda en secarse?", "¿os lo puedo llevar yo?"), aunque la respuesta sí lo diga.
- servicio: el de nuestros servicios del que es eso que nombra. null si no nombra nada, o si alguien con otro de los servicios podría escribir lo mismo ("¿hay que quitar las sábanas?": un colchón o chinches).
- solo_de_ese: las palabras de la respuesta, copiadas, que no serían verdad para lo que quiere limpiar (te lo decimos si lo sabemos; si no, para alguno de los otros servicios): cuánto tarda, una temperatura, una medida, un producto, una garantía, un sitio o una visita que son los de ese artículo o de esa plaga ("45 minutos por colchón", "a 60 grados", "a los 15 días del primer tratamiento", "en nuestra nave"), o un material o una parte que lo suyo no tiene. null si lo que dice es cómo trabajamos, se limpie lo que se limpie: cuántas personas van, si hace falta un enchufe, cuánto ruido hacen las máquinas y a qué horas, si hay que dejar una señal, si subimos sin ascensor, si se puede regalar."""


# ... when they ask whether we clean something that isn't one of our services (ai_answers `about`)
_OF_THAT_PROMPT = """El cliente pregunta si hacemos esto: «{about}». "responde" es true solo si la respuesta dice si limpiamos eso mismo, aunque sea junto con otra cosa; false si solo lo nombra como el sitio donde está lo que se limpia, o si habla de horarios, precios u otra cosa."""


def _quoted_from(quote: object, text: str) -> bool:
    """The words the AI gives as copied from a text are in it - most of them, accents aside: an answer's "colchones" isn't in the
    "¿Cuánto tarda en secarse?" it was read from half the time, told or not to leave the answer out of it."""
    def words(said: str) -> set:
        flat = unicodedata.normalize("NFKD", said.lower())
        return set(re.findall(r"\w+", "".join(c for c in flat if not unicodedata.combining(c))))
    said = words(str(quote or ""))
    return 2 * len(said & words(text)) > len(said)


async def ai_answers(text: str, question: str, answer: str, within: str = "", service: str = "", items: str = "",
                     about: str = "") -> Tuple[bool, bool, str]:
    """Whether the FAQ's `answer` - picked by its question (ai_select_entry_id), which is all the AI sees of it then - tells
    them what they ask. The client (2026-12-10), on a customer who asked where rugs are washed and was told how: "no sé por
    qué le ha dicho cómo se lava". And, of an answer of one `service`, which isn't known to be theirs: whether it's true as well of
    what they want cleaned (`items`; if we don't know it, of all we clean: "¿Cuántas personas vienen?") - "¿Dais garantía?" has no
    answer until they say of what -, and which service their message names, "" if none. `about`: the work outside the
    catalogue they ask for ("locales comerciales"): only an answer that says whether we do that. When it can't be asked, the pick
    stands."""
    prompt = "\n\n".join(filter(None, [_ANSWERS_PROMPT, _OF_A_SERVICE_PROMPT if service else "",
                                        _OF_THAT_PROMPT.format(about=about) if about else ""]))
    try:
        said = await _ask(prompt, f"{_as_said(text, within)}\n\nPregunta frecuente elegida: {question}\nSu respuesta: {answer}"
                                  + (f"\nServicio de esa respuesta: {service}" if service else "")
                                  + (f"\nLo que quiere limpiar: {items}" if service and items else ""), "FAQ answer check")
    except Unavailable:
        return True, True, service
    logger.info("OpenAI read the answer to %r as one to %r: %s", question, text[:200], json.dumps(said, ensure_ascii=False))
    # what's only true of that service is said there, in the answer or in what it answers ("...para eliminar las chinches sin usar
    # químicos tóxicos?") - "colchones", of one that names them in neither, is the AI's own word for it
    holds = not (service and _quoted_from(said.get("solo_de_ese"), f"{question} {answer}"))
    named = _quoted_from(said.get("lo_nombra"), f"{within} {text}")
    return said.get("responde") is not False, holds, str(said.get("servicio") or "") if named else ""


_EXTRACT_PROMPT = f"""Lees mensajes de WhatsApp de clientes de una empresa de limpieza en España y anotas los datos que dan para preparar un presupuesto. Nunca escribes al cliente.

Servicios (clave: nombre — datos que nos interesan, como clave (tipo): descripción):
{services.catalog_for_prompt()}

Te damos lo que ya sabemos, lo último que le preguntamos y el mensaje del cliente. Responde SOLO en JSON:
{{"lugar": string o null, "ciudad": string o null, "zona": string o null, "provincia": string o null, "codigo_postal": string o null, "cuando": string o null, "servicios": [{{"servicio": "<clave>", "datos": {{"<clave del dato>": valor}}, "notas": string o null}}], "pregunta": true o false, "pregunta_zona": true o false, "pregunta_servicio": true o false, "sin_foto": true o false, "foto_enviada": true o false, "foto_prometida": "ahora" | "luego" | null, "corrige": string o null, "quita": ["<clave>"], "desiste": true o false, "cliente_anterior": true o false, "ya_tiene": true o false, "empleo": true o false}}

Reglas:
- servicios: los que el cliente pide o describe en este mensaje, y los ya en curso de los que da datos. Si contesta a lo que le preguntamos sin nombrar el servicio, los datos son de ese servicio. Solo claves de la lista; si describe algo sin nombrarlo ("tengo bichos en la cama" -> bedbugs), usa el servicio que corresponda.
- other: un trabajo que no es limpieza de tapicería ni ninguno de los demás servicios, que el cliente pide o pregunta si hacemos: limpiar un sitio entero (una casa, un piso, una oficina, un local, un hotel), a fondo o por horas ("la casa entera", "busco a alguien que me limpie el piso"); ventanas, la cocina, el horno, un coche o sus asientos, cortinas, toldos; otras plagas; tapizar o reparar un mueble. En what, lo que pide, breve y con sus palabras, todo en una sola entrada ("6 ventanas, el horno y la nevera"); lo que sí es de otro servicio va en el suyo ("un sofá y las ventanas" -> sofa, y other con what "las ventanas"). No es other: un artículo de la lista, de la clase que sea y esté donde esté (una rinconera o un tresillo es sofa, una butaca es armchair, una cama es mattress; la moqueta de una casa, un hotel o unas escaleras es office_carpet); otra pieza tapizada o de descanso que pide junto a uno de ellos (los cojines, un cabecero, un puf, un canapé, una almohada): va en las notas de ese servicio ("un sillón y un puf" -> armchair con notas "también un puf") - solo si es lo único que pide es other; dónde están las chinches; lo que hay que limpiar en un fin de obra; contarnos una reforma o cómo tiene la casa; pedir "una limpieza", "un servicio" o "un lavado de tapicerías" sin decir de qué, aunque diga dónde: la ciudad, o que vayamos a su casa ("información sobre el servicio de limpieza en Madrid", "que vengáis a limpiar a mi piso": servicios []); ni una duda sobre cómo trabajamos o qué se puede quitar (manchas, olores).
- varios del mismo servicio que no son iguales: una entrada por cada clase, con sus datos y en quantity solo las de esa entrada, nunca el total ("dos colchones, uno de 135 y otro de 90" -> mattress con quantity 1 y size 135, y mattress con quantity 1 y size 90; "un sofá 3+2" son dos sofás: sofa con quantity 1 y seats 3, y sofa con quantity 1 y seats 2).
- datos: solo lo que el cliente dice de verdad, nunca supongas ni completes. Números como números ("seis sillas" -> quantity 6, "un colchón" -> quantity 1), sí/no como true/false. Un número aproximado o entre dos también vale: pon el menor, y en las notas cómo lo dice ("son 5 o 6 sillas" -> quantity 5, notas "5 o 6 sillas"). Las medidas, como las dé, aunque no sean ancho x largo ("12 m²", "130 de diámetro", "unos 3 metros de largo" van en measurements). Si el dato es "uno de: ..." y da otro valor, ponlo como lo dice ("un colchón de 160" -> size "160", "de matrimonio" -> size "de matrimonio", "una alfombra de bambú" -> material "bambú"). Si le preguntamos por las manchas o los orines y nombra una mancha, es que la tiene ("cera de vela" -> stains true); si solo dice que está sucia o usada, que no tiene ("un poco sucia por el uso" -> stains false, pet_urine false). Anota también los que da en un mensaje en el que además pregunta algo ("mide 2x3, ¿cuánto tardáis?"), pero no los de algo que solo pone de ejemplo ("¿un sofá grande tarda más?"). Si dice que no sabe uno de los datos, ponlo con el valor "no lo sabe" ("las medidas no las sé", "no la he medido" -> "measurements": "no lo sabe").
- notas: otra información útil sobre el artículo en sí (su estado, manchas, el material...) que no encaje en los datos, o null. Nunca sobre la conversación ni sobre lo que el cliente sabe o no sabe ("no sabe cuántas plazas tiene", "responde «no lo sé»", "indica que envía la foto", "cree que es de 150"): eso no es una nota.
- lugar: las palabras con las que dice en qué ciudad, pueblo o provincia está, o por qué sitio pregunta, copiadas tal como las escribe ("jerez", "sanse", "un pueblo de Vizcaya"), o null si no lo dice en este mensaje.
- ciudad: la ciudad, pueblo o localidad donde está el cliente, o null. También el sitio por el que pregunta si trabajamos allí ("¿venís a Coín?" -> "Coín"). Escríbela con su nombre oficial completo y la ortografía corregida, también si la dice en corto y se sabe cuál es ("cordova" -> "Córdoba", "alcala de guadaira" -> "Alcalá de Guadaíra", "roquetas" -> "Roquetas de Mar"); si de verdad puede ser más de una, o no la conoces, como la dice él ("estoy en alcala" -> "Alcalá"), nunca null. Una zona sin nombre propio ("la costa", "cerca de la playa") no es una ciudad: null. Un barrio o un distrito tampoco: la ciudad es la suya ("el palo, málaga" -> "Málaga"; "estoy en vallecas" -> "Madrid").
- zona: el barrio, el distrito o la parte de esa ciudad en la que está, con sus palabras ("triana, sevilla" -> ciudad "Sevilla", zona "triana"; "málaga, por el centro" -> zona "el centro"; "en valencia, cerca de la estación del norte" -> zona "cerca de la estación del norte"), o null si no lo dice. Un pueblo, una urbanización, las afueras, los alrededores, la provincia o la comunidad no son una zona: null.
- provincia: la provincia española a la que pertenece esa ciudad o pueblo, solo si estás seguro; si no, null. Si solo nombra la provincia ("vivo en un pueblo de Málaga", "en Asturias", "en la provincia de Jaén"), ciudad null y provincia esa.
- cuando: para cuándo necesita el servicio (urgente, un día o fecha, "en unas semanas"...), con sus palabras, o null si no lo dice.
- pregunta: true si nos pregunta algo o pide información, aunque no use "?" - incluida una afirmación general sobre el servicio, el proceso o los productos ("las chinches se van solas con el frío", "el sofá tarda mucho en secarse"), que en WhatsApp suele ser una pregunta sin signos; hablar de su propio caso ("mi sofá está muy sucio") no es una pregunta, ni pedir una limpieza, una cita, presupuesto o información del servicio en general, diga o no de qué y lo diga como lo diga ("quiero presupuesto", "quería información", "quería saber más sobre sus servicios, tengo una alfombra", "quería preguntar por la limpieza de un sofá", "deseo información sobre lavado de sofás a domicilio", "necesito limpiar una alfombra de 2x3, no tiene manchas"), ni pedir ayuda o preguntar qué tiene que hacer o mandarnos para que se lo limpiemos ("tengo un sofá, ¿me podéis ayudar?", "quiero limpiar un colchón, ¿qué tengo que hacer?"): así se empieza a pedirlo.
- pregunta_zona: true si pregunta si trabajamos, vamos o damos servicio en algún sitio, o en qué zonas lo hacemos ("¿trabajáis en Málaga?", "¿venís a Coín?", "¿en qué ciudades estáis?", "quería saber si dais servicio en León"); false si no lo pregunta, y también si lo que quiere saber es otra cosa, aunque nombre el sitio: si ir hasta allí cuesta más o se paga aparte, qué día o a qué hora podemos ir, si tenemos hueco, o dónde se hace la limpieza ("¿cobráis más por venir a Coín?", "¿tenéis hueco el jueves en Málaga?").
- pregunta_servicio: true si lo que pregunta es solo si hacemos o limpiamos algo de la lista, o tapicerías en general ("¿limpiáis alfombras?", "¿hacen limpieza de sofás a domicilio?", "quería saber si limpian colchones", "¿también limpiáis las sillas?", "¿limpiáis tapicerías?"), cuente o no lo que tiene; lo que nombre de la lista va en servicios. false si pregunta otra cosa: si se puede con un material, un tejido, una clase, una mancha, un olor o un tratamiento concretos ("¿limpiáis sofás de cuero?", "¿laváis alfombras de seda?", "¿quitáis el vino?", "¿impermeabilizáis sofás?"), cómo lo hacemos, cuánto tarda, cuánto cuesta, o dónde se lavan las alfombras ("¿laváis las alfombras a domicilio?", "¿las recogéis?").
- sin_foto: true si dice que no puede mandarnos foto o que no la tiene ("no puedo mandaros fotos", "están enrolladas y no puedo hacer la foto", "no tengo foto"); false si no lo dice, o si dice que la mandará más tarde.
- foto_enviada: true si dice que la foto que le pedimos ya nos la mandó, antes o hace tiempo, o que es una que ya tenemos ("ya te la mandé", "ya os la había enviado", "la tenéis más arriba", "es esa", "este es el sofá completo", "no tengo otra", "esa es de cuando lo compré"), o si contesta solo "este", "esta" o "esa" a la petición de la foto: está señalando una que ya mandó; también si ya nos ha mandado fotos y pregunta si hacen falta más o si no valen esas ("¿más fotos?", "¿otra?", "¿no le sirven esas?"). false si no lo dice, o si la manda ahora o la mandará ("ahora se la paso", "ahí va").
- foto_prometida: si dice que nos va a mandar la foto que le pedimos: "ahora" si es en este momento ("aquí están las fotos", "ahí va", "le paso foto", "ahora se la mando"); "luego" si será más tarde, o si ahora no puede hacerla ("en un ratito la mando", "cuando llegue a casa", "esta noche le hago la foto", "ahora no estoy en casa"). null si no habla de mandarla.
- corrige: las palabras con las que dice que algo de lo que está en curso no era eso, o que ya no lo quiere ("perdón", "me he equivocado", "quería decir", "no es un sillón", "el sillón no"). null si no lo dice: nombrar otra cosa, sin más, es pedirla también ("una alfombra de 2x3").
- quita: entonces, las claves de los servicios en curso que deja de pedir ("perdón, es una alfombra" cuando nos había dicho un sillón -> ["armchair"]); si no, [].
- desiste: true si dice que ya no quiere el presupuesto ni el servicio, o que lo dejemos ("ok, déjelo", "olvídelo", "ya no me hace falta", "al final he encontrado a otro"). false si no lo dice; tampoco si solo quita una de las cosas que pidió ("el colchón no"), si se lo piensa o lo deja para más adelante ("ya le diré"), o si solo protesta.
- cliente_anterior: true si dice que ya había hablado con nosotros de esto, o que ya le hicimos algún trabajo ("le escribí la semana pasada", "hace un año me limpiasteis el sofá", "quería repetir el tratamiento que me hicisteis", "soy la del sofá de Triana"); false si no lo dice.
- ya_tiene: true si escribe por algo que ya tiene o tuvo con nosotros, y que solo puede resolverle una persona: quiere cambiar o anular su cita, o no podrá estar; no hemos llegado; algo del trabajo que le hicimos; un cobro; una factura que no le ha llegado; una queja o una reclamación, la que sea ("necesito cambiar la cita del sofá", "me habéis cobrado dos veces"). false si pide una cita nueva u otra limpieza, si habla del presupuesto que nos está pidiendo, o si pregunta en general cómo lo hacemos ("¿se puede cambiar la cita si me surge algo?", "¿hacéis factura?").
- empleo: true si quien escribe busca trabajo con nosotros, no una limpieza: pide empleo, pregunta si hay vacantes o si necesitamos personal, manda o anuncia su currículum, o se ofrece para trabajar o colaborar ("yo busca trabajo", "¿tienes trabajo?", "me interesa el trabajo", "por acá envío mi currículum", "¿necesitan gente?", "tengo experiencia en limpieza y me gustaría trabajar con ustedes"); entonces servicios es [], aunque nombre lo que sabe limpiar. Si te decimos que ya nos ha escrito buscando trabajo, también es true lo que siga diciendo sobre eso (su experiencia, dónde vive, cuándo puede, el sueldo, el horario, que ya ha mandado el currículum), y false en cuanto pida una limpieza, la que sea ("también necesito que me limpien las ventanas" -> other). false si es un cliente: "necesito un trabajo de limpieza en casa" y "busco a alguien que me limpie el piso" nos piden una limpieza; "¿trabajan los sábados?" o "estoy en el trabajo, luego le mando la foto" tampoco es buscar empleo. "me interesa la oferta" o "vi su anuncio", sin nombrar el empleo, es de un cliente (los anuncios son de limpiezas); "la oferta de empleo" o "el anuncio de trabajo" es true."""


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
        unavailable("OpenAI extraction failed, using local rules instead", exc)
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
{{"analisis": string, "resumen": string, "problema": "oscura" | "borrosa" | null, "articulos": [{{"servicio": "<clave>", "enteros": número, "datos": {{"<clave del dato>": valor}}}}]}}

- analisis: primero describe en detalle lo que ves, en español: qué artículo es y de qué tipo (sofá recto, sofá con chaise longue, rinconero, en U, sillón, colchón de matrimonio...), su tamaño aproximado, cuántas plazas o unidades tiene y cómo las has contado (respaldos, reposacabezas, cojines de asiento), material y color de la tapicería, su estado (manchas, zonas más sucias, desgaste, roturas, piezas desmontadas, pelo de mascota) y lo que complique la limpieza, y si se ve entero de un extremo a otro o le falta algún trozo. Después rellena los datos a partir de este análisis.
- problema: "oscura" si la foto está tan oscura que no se aprecian bien el artículo ni su suciedad; "borrosa" si está tan movida o desenfocada que no se aprecian; null si se ve bien.
- articulos: lo que el cliente quiere limpiar (solo claves de la lista). Lo que sale de fondo o de pasada no cuenta. Si no se ve nada de la lista, [].
- enteros: de las unidades del artículo que hay en la foto, cuántas se ven enteras: de un extremo a otro dentro de la foto, de modo que se puede calcular su tamaño y ver su forma. No cuenta una unidad a la que le falta un trozo por el borde de la foto (un brazo, un lado, un tramo del rinconero), ni una tan tapada que no se sabe hasta dónde llega o qué forma tiene, ni una foto de solo un detalle (una mancha de cerca). Los cojines, una manta o algo delante que tapen solo una parte no importan, ni que no se vean las patas o el bajo.
- Si hay varias unidades del mismo artículo, ponlo una sola vez en articulos, con su cantidad y cuántas se ven enteras.
- datos: cada dato de la lista que se sepa por la foto. Números como números, sí/no como true/false, y en los datos de tipo "uno de" solo uno de sus valores.
- plazas (sofá): cuántas plazas tiene, contadas como se dice al describir un sofá ("sofá de 3 plazas con chaise longue"): una por cada asiento con su respaldo, incluida la chaise longue. Si los cojines de asiento no se distinguen, cuenta los respaldos o los reposacabezas. En un rinconero o en U, todos los lados.
- chaise longue: true si uno de los asientos es alargado, más profundo que los demás, para estirar las piernas; false si el sofá no tiene ninguno.
- cantidad (de sofás, sillones, sillas, colchones, alfombras): cuántas unidades del artículo hay en la foto.
- material de la tapicería del sofá: lo que parezca (tela, microfibra o similar al ante, piel, polipiel, terciopelo, chenilla...).
- material de la alfombra: "persa" si tiene el dibujo tradicional oriental, "sintética", "lana" o "seda" si se reconoce; nunca "no lo sabe" - si no lo reconoces, no lo pongas.
- placas solares: el número de placas; el acceso, dónde están (tejado inclinado, tejado plano, suelo...) y a qué altura.
- nivel de suciedad: "bajo" si se ve limpio o con poco uso; "medio" si hay manchas o suciedad en algunas zonas (asientos, brazos); "alto" si está muy sucio, con manchas grandes o por todas partes.
- resumen: una o dos frases para el equipo con lo esencial del análisis: tipo y tamaño, plazas, material, estado y lo que complique la limpieza. Sin precios.
- Si el cliente escribió algo con la foto, te lo damos solo para saber a qué se refiere; los datos salen de la foto.
- Si te decimos qué ha pedido limpiar y la foto es un detalle en el que no se reconoce el artículo (el tejido de cerca, una esquina, el reverso, la etiqueta, una mancha), es de eso que pidió: ponlo en articulos, con enteros 0. Si se ve que es otra cosa, pon lo que se ve."""


async def ai_read_photo(image: bytes, mime_type: str, caption: str = "", wanted: str = "",
                        model: Optional[str] = None, effort: Optional[str] = None) -> Optional[Dict]:
    """The AI's raw reading of a customer's photo (what it shows and the details
    visible in it) - validated by app/intake.py - or None if the AI isn't
    configured or the call failed (the photo then just counts as received).
    `wanted`: what they've asked us to clean ("una alfombra") - a close-up of its fabric
    or its label is a photo of it.
    OPENAI_PHOTO_MODEL / OPENAI_PHOTO_REASONING_EFFORT: the photo is where most of
    the quote's details come from, so it gets the strongest model and the most
    thinking, at full resolution (`model`/`effort` override them, for comparing)."""
    if _client is None:
        return None
    said = f"El cliente escribió con la foto: {caption!r}" if caption else "La foto llegó sin texto."
    said = f"Ha pedido limpiar: {wanted}.\n{said}" if wanted else said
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
        unavailable("OpenAI photo reading failed, the photo just counts as received", exc)
        return None
    if not isinstance(parsed, dict):
        return None
    logger.info("OpenAI read a photo as %s", json.dumps(parsed, ensure_ascii=False))
    return parsed


_OPENING_PROMPT = """Lees un mensaje de WhatsApp que un cliente manda a una empresa que limpia a domicilio sofás, sillones, sillas, colchones, alfombras, moquetas y placas solares, en España. Nunca le escribes. Ya sabemos que no dice qué artículo quiere limpiar: solo nos falta saber qué nos pide con ese mensaje. Copia sus propias palabras, sin cambiarlas.

Responde SOLO en JSON, con las claves en este orden: {"pregunta": string o null, "vuelve": string o null, "pide": string o null, "anuncia": true o false}

- pregunta: la duda concreta que quiere que le resolvamos, o algo concreto que quiere que le mandemos o le enseñemos (fotos de trabajos, la página web, un certificado), sobre el servicio, el proceso, los productos, el horario, la cita, el pago, la factura, el seguro o la empresa ("¿hacéis factura?", "¿hacéis descuentos?", "¿qué datos os doy para la factura?", "¿se puede regalar?", "¿trabajáis los sábados?", "si el desplazamiento está incluido", "¿con cuánta antelación hay que pedir cita?", "¿cómo limpiáis?", "¿con qué limpiáis?", "información sobre cómo limpiáis, si es con vapor"), o si se puede con algo concreto: un material, una clase, una mancha, un olor, un tratamiento ("¿limpiáis cuero?", "¿quitáis el vino?", "¿lo impermeabilizáis?", "tiene moho, ¿sale?"), lleve o no signos de interrogación. null si no tiene ninguna. No es una duda concreta, y va en "pide", lo que pregunta para que le atendamos: cuánto cuesta, si podemos hacerlo (si el servicio o el anuncio sigue disponible, si tenemos hueco), si puede pedir cita, reservar o tener el presupuesto por aquí o mandando fotos ("¿hacéis presupuestos por WhatsApp?"), qué día podríamos ir, a qué nos dedicamos, qué limpiamos o qué servicios hacemos, en general ("¿qué limpiáis exactamente?", "¿qué servicios tenéis?"), cómo funcionamos, cómo se pide o qué datos necesitamos para darle el presupuesto ("¿cómo funcionáis?", "¿qué necesitáis saber?").
- vuelve: las palabras que muestran que ya habíamos hablado con él de esto y ahora nos contesta o lo retoma ("sí, quiero el servicio", "vale, adelante", "al final sí", "ya me he decidido", "lo que hablamos", "sigo interesada", "¿cuánto era?", "¿me volvéis a pasar el presupuesto?"). null si nada en el mensaje lo muestra: querer contratar, reservar o pedir cita, o haber visto un anuncio o un vídeo nuestro, por sí solo, no lo muestra. null también si pide otro presupuesto u otra limpieza ("quiero presupuesto para otra limpieza", "quería pedir otro presupuesto"): es uno nuevo, no el que hablamos.
- pide: las palabras con las que pide que le atendamos, aparte de la duda de "pregunta": presupuesto, precio, tarifas, disponibilidad, una cita, información en general, una limpieza o el servicio, o dice que le interesa, o pregunta cómo se pide, cómo funcionamos o qué necesitamos saber. También si el mensaje es muy corto ("precio?", "limpieza a domicilio", "para una limpieza", "info", "cita en Coín"). null si no pide nada de eso: solo tiene su duda concreta, aunque en ella nombre el presupuesto, la cita, la disponibilidad o la limpieza ("¿la limpieza incluye el desplazamiento?") o la presente como una consulta o una información; cuenta algo de su caso; pide que le llamemos; nos ofrece algo; se ha equivocado; saluda o se despide.
- anuncia: true si con el mensaje solo avisa de que quiere preguntarnos o contarnos algo, y aún no dice qué ("una consulta", "quería preguntaros una cosa", "¿me podéis resolver una duda?"). false si ya dice de qué, aunque sea en general ("quería consultar precios", "una consulta sobre vuestros servicios", "quería información", "¿me podéis ayudar?")."""


async def ai_read_opening(text: str, known: str = "") -> Dict:
    """What a message that names nothing to clean asks us for ({"pregunta", "vuelve", "pide"}, each in the customer's own words or
    None - validated by app/intake.py): something they want to know, that they come back to what we talked about, and to be
    attended to - a quote, an appointment, information -; or that it only says they're about to ask us something ("anuncia").
    `known`: what we know of them that it depends on (jobs.STILL_LOOKING).
    Raises Unavailable when it can't be asked: the local rules judge it."""
    parsed = await _ask(_OPENING_PROMPT, f"{known}\nMensaje del cliente: {text!r}".strip(), "what a message asks for")
    logger.info("OpenAI read what %r asks for as %s", text[:200], json.dumps(parsed, ensure_ascii=False))
    return parsed


_STAFF_PRICE_PROMPT = """Lees un mensaje que una empresa de limpieza de España ha mandado por WhatsApp a un cliente que le pidió presupuesto. Nunca escribes a nadie: solo dices si en ese mensaje le da el precio de lo que pidió.

Responde SOLO en JSON: {"presupuesto": true o false, "precio": número o null, "precio_max": número o null}

Reglas:
- presupuesto: true si el mensaje le dice cuánto le costará lo que pidió (el total o el precio de cada cosa); un precio nuevo o rebajado también. false si pregunta algo, habla de la cita, da información general, o un importe que no es el de su trabajo (solo el desplazamiento, un ejemplo).
- precio: lo que pagará en total, en euros. Con precios por separado, la suma; con un rango o varias opciones, el menor; con descuentos o recargos, el final. null si no se puede saber el total (un precio por m² sin las medidas).
- precio_max: el mayor de un rango o de las opciones; si no hay, null.
- Fechas, horas, plazas, medidas, teléfonos y referencias no son precios.
- Si te damos el precio que ya le mandamos antes y este mensaje añade el de otra cosa de la misma solicitud ("Y la alfombra 40 €"), precio = el anterior más este; si lo cambia o lo rebaja, el nuevo."""


async def ai_read_staff_price(text: str, items: str, earlier: Optional[str] = None) -> Optional[Dict]:
    """The AI's reading of a message staff sent the customer: whether it gives the price,
    and the total - it reads the amount staff wrote, it never sets one (validated by
    app/budget.py). Raises Unavailable when the call fails: the local rules read it."""
    if _client is None:
        return None
    try:
        response = await _client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": _STAFF_PRICE_PROMPT},
                {"role": "user", "content": f"El cliente pidió: {items}\n"
                                            + (f"Antes ya le mandamos este precio: {earlier!r}\n" if earlier else "")
                                            + f"Mensaje de la empresa: {text!r}"},
            ],
            response_format={"type": "json_object"},
            timeout=25,
            **_EFFORT,
        )
        parsed = json.loads(response.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 - the local rules read it instead
        raise unavailable("OpenAI price reading failed, using local rules instead", exc) from exc
    if not isinstance(parsed, dict):
        return None
    logger.info("OpenAI read staff's message %r as %s", text[:200], json.dumps(parsed, ensure_ascii=False))
    return parsed


_FOLLOW_UP_PROMPT = """Lees un mensaje de WhatsApp de un cliente de una empresa de limpieza de España. Te decimos qué sabemos de él: en qué punto está su solicitud de presupuesto o, si no tenemos ninguna anotada, lo que sepamos de él. Lees qué nos dice. Nunca le escribes.

Responde SOLO en JSON: {"decision": "acepta" | "agradece" | "lo_pensara" | "rechaza" | "otra", "motivo": string o null, "cuando": string o null, "pide_fecha": true o false, "sobre_precio": true o false, "ya_hablado": true o false}

- decision: qué decide sobre el precio que le mandamos (si aún no se lo hemos mandado, "otra"). Si no tenemos anotada ninguna solicitud suya: "acepta" si dice que quiere hacerlo o seguir adelante con lo que habló con nosotros ("sí, quiero el servicio", "al final sí lo hacemos", "vale, adelante"), y "otra" si pide información o un presupuesto.
  - acepta: quiere hacerlo ("sí, adelante", "resérvelo"). Un "ok", "vale", "sí", "perfecto" o "de acuerdo" como respuesta al precio también es aceptarlo, sobre todo si se lo propusimos con una pregunta ("¿Qué tal 110?", "¿Le parece bien?"); pero si solo dice eso y da las gracias ("vale, perfecto, gracias"), es agradece, salvo que se lo propusiéramos con una pregunta. Pedir fecha o cita para hacerlo también es aceptarlo, aunque dé las gracias o escriba días después.
  - agradece: solo nos da las gracias por el precio, aunque diga también "ok", "vale" o "perfecto", se despida o nos felicite las fiestas ("vale, perfecto, gracias", "ok, muchas gracias, felices fiestas", "genial, gracias por la información"): no dice que quiera hacerlo ni pide fecha. Si además pregunta algo, dice para cuándo lo necesita o qué decide, no es agradece.
  - lo_pensara: aún no decide: lo va a pensar, lo consulta con alguien, avisará más adelante.
  - rechaza: dice que no lo hará: no le interesa, lo hará con otra empresa, ya lo ha encontrado o ya está hecho, o le parece caro y dice que no.
  - otra: cualquier otra cosa: una pregunta sobre el servicio o el precio, una condición ("depende de cuándo puedan venir"), quejarse del precio sin decir que no ("uf, es un poco caro") o regatear, un dato, un saludo, o un "gracias" cuando aún no le hemos mandado el precio - todo eso lo responde la empresa.
- motivo: la razón que da de su decisión, con sus palabras ("le parece caro", "lo consulta con su pareja"), o null.
- cuando: si dice para cuándo lo necesita o qué día le viene bien ("el sábado", "lo antes posible", "la semana que viene", "cuando puedan, sin prisa", "por las tardes"), con sus palabras y breve; si le preguntamos para cuándo lo necesita, lo que conteste a eso ("me da igual", "cuando ustedes digan" también); si acepta un día que le propusimos nosotros, ese día. Si no, null.
- pide_fecha: true si pide que le demos fecha, día u hora para hacer la limpieza, pide cita o pregunta por disponibilidad ("quisiera confirmar la fecha de la limpieza", "¿qué día pueden venir?", "¿cuándo podrían venir?", "¿tienen hueco el jueves?", "quería pedir cita", "¿puede ser el viernes?"); si no, false.
- sobre_precio: true solo si se queja del precio que le mandamos o lo regatea sin decidir nada: le parece caro, pide descuento o pide que se lo dejemos más barato ("uf, es un poco caro", "¿me lo pueden dejar en 80?", "¿hay algún descuento?"). Una pregunta sobre qué incluye el precio o cómo se paga ("¿el precio incluye IVA?", "¿incluye el desplazamiento?", "¿se puede pagar con tarjeta?") no: false. Si no, false.
- ya_hablado: true si el mensaje da por hecho que ya hablamos antes de lo que quiere: responde a algo que le dijimos o vuelve a algo ya hablado, aunque sea días después ("sí, quiero el servicio", "al final sí", "ya me he decidido", "vale, adelante", "lo del sofá que le comenté", "¿cuándo podrían venir?" para hacer lo que ya hablamos). false si escribe como quien consulta por primera vez: pide información, precio o presupuesto, o pregunta por un servicio ("quería información", "quiero presupuesto para limpiar un sofá", "¿hacen limpieza de colchones?", "quería el servicio de limpieza de alfombras", "quiero contratar sus servicios", "he visto su anuncio y me interesa"). Si dudas y no sabemos nada de él, false."""


async def ai_read_follow_up(text: str, situation: str) -> Optional[Dict]:
    """The AI's reading of what a customer writes about their request once it's with staff
    (or closed): their answer to the price, when they need it, whether they ask for a date
    (validated by app/budget.py). Raises Unavailable when the call fails: the local rules
    read it."""
    if _client is None:
        return None
    try:
        response = await _client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": _FOLLOW_UP_PROMPT},
                {"role": "user", "content": f"Su solicitud: {situation}\nMensaje del cliente: {text!r}"},
            ],
            response_format={"type": "json_object"},
            timeout=25,
            **_EFFORT,
        )
        parsed = json.loads(response.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 - the local rules read it instead
        raise unavailable("OpenAI reading of the customer's follow-up failed, using local rules instead", exc) from exc
    if not isinstance(parsed, dict):
        return None
    logger.info("OpenAI read the follow-up %r as %s", text[:200], json.dumps(parsed, ensure_ascii=False))
    return parsed


async def _ask(system: str, user: str, what: str) -> Dict:
    """The AI's JSON answer. Raises Unavailable when it can't be asked, or doesn't answer with one."""
    if _client is None:
        raise Unavailable("no API key")
    try:
        response = await _client.chat.completions.create(
            model=settings.openai_model,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            response_format={"type": "json_object"},
            timeout=25,
            **_EFFORT,
        )
        parsed = json.loads(response.choices[0].message.content)
    except Exception as exc:  # noqa: BLE001 - the local rules read it instead
        raise unavailable(f"OpenAI reading of {what} failed, using local rules instead", exc) from exc
    if not isinstance(parsed, dict):
        raise Unavailable("not a JSON object")
    return parsed


_IN_CHAT_PROMPT = """Lees el WhatsApp de una empresa de limpieza de España (sofás, sillones, sillas, colchones, alfombras, moquetas, placas solares, fin de obra, chinches). Te damos la conversación que ya tuvimos con un cliente y el mensaje que acaba de mandar, quizá días o meses después. En la conversación, "Nosotros" es una persona de la empresa y "Bot" el asistente automático. Nunca escribes a nadie: solo dices qué quiere el cliente con ese mensaje, para saber quién tiene que contestarle.

Responde SOLO en JSON: {"quiere": "fecha" | "presupuesto" | "atencion" | "nuevo" | "informacion" | "saludo" | "cortesia", "decide": "lo_pensara" | "no_lo_hara" | "confirma" | null, "cuando": string o null, "pendiente": true o false}

- fecha: quiere que hagamos lo que ya hablamos y todavía no tiene día: acepta el precio, dice que sí o que adelante, pide día u hora, o pregunta si podemos ir o hacerlo ("¿mañana podríais limpiar el sofá?", "al final sí", "¿cuándo podéis venir?", "¿cuándo pasaríais a recoger la alfombra?", "¿tenéis hueco esta semana?"). También si quiere repetir un trabajo que ya le hicimos.
- presupuesto: aún no le hemos dado el precio de lo que hablamos porque nos faltaba algo suyo que le preguntamos (la foto, las medidas, la ciudad...), y ahora nos lo da, aunque no diga más que eso ("en Coín", "2x3", "de lana"), dice que no lo sabe ("el material lo desconozco"), pregunta cuánto costaría sin habérnoslo dado todavía, o dice que sigue interesado en ese presupuesto.
- atencion: cualquier otra cosa sobre lo que ya hablamos o tiene en marcha con nosotros, que solo puede contestarle la persona que lo lleva. Por ejemplo: pide el presupuesto de algo cuyo precio ya le dimos, o pregunta por él, o lo quiere por escrito; está esperando que le contestemos o que le demos el presupuesto, porque ya nos dio lo que le pedimos; contesta a algo que le preguntamos para el trabajo o la cita; manda la dirección; pregunta por la cita que ya tiene, quiere cambiarla o anularla; pregunta cómo va su encargo o cuándo se lo devolvemos; se queja; habla de su pago o de su factura ("ya le hice el bizum", "me falta la factura de octubre"); dice que ya nos mandó algo.
- nuevo: pide limpiar o pregunta por algo distinto de lo que ya hablamos ("ahora quiero limpiar un colchón", "¿y también limpiáis alfombras?", "tengo otro sofá en otra casa"). Si vuelve a nombrar lo mismo de lo que ya hablamos (el sofá, la alfombra...), no es nuevo, aunque diga "un sofá" y parezca empezar de cero: es fecha, presupuesto o atencion. Tampoco si pide un presupuesto sin decir de qué ("necesito un presupuesto"): es el de lo que ya hablamos.
- informacion: una duda general que contestaríamos igual a cualquiera ("¿hacéis factura?", "¿cómo se paga?", "¿se puede pagar con tarjeta?", "¿cuánto tarda en secarse?", "¿qué productos usáis?", "¿trabajáis los sábados?"), aunque tenga una cita o un trabajo en marcha.
- saludo: solo saluda, se presenta o anuncia de qué quiere hablar, sin decir aún qué necesita ("hola, soy Ana, la del sofá", "le escribo por lo de la alfombra").
- cortesia: no espera que le contestemos: da las gracias, se despide, dice "ok" o "vale" a una información que le dimos o a la cita que quedó cerrada ("le agendo para el lunes a las 9:30", "quedamos el jueves por la mañana"), dice que lo pensará, que ya avisará, que luego nos mandará lo que le pedimos ("luego te mando la foto") o que no lo hará.

Para decidir:
- Un "sí", "ok", "vale" o "perfecto" contesta a lo último que le dijimos: si ahí le dábamos el precio, aunque le explicáramos también algo más, o le preguntábamos si quería hacerlo, es fecha; si era una pregunta nuestra sobre otra cosa, o un día que le proponíamos y tiene que confirmar ("¿le viene bien el lunes?"), es atencion; si era una información, o la cita ya puesta ("le agendo para el lunes", "el martes pasamos"), cortesia.
- Una foto o un vídeo sin texto: si se lo habíamos pedido y aún no tiene precio, presupuesto; si tiene un trabajo, una cita o una conversación en marcha, atencion; si no quedó nada pendiente, nuevo.
- Si tenía una cita o un trabajo ya acordado y dice que no lo hará o que lo deja para más adelante, es atencion: la persona que lo lleva tiene que saberlo.
- decide: "lo_pensara" si dice que lo pensará, que lo consulta con alguien, que ya nos avisará, que luego nos mandará lo que le pedimos o que lo deja para más adelante; "no_lo_hara" si dice que no lo hará o que ya no lo necesita; "confirma", solo con atencion, si dice que sí al día o a la hora que le propusimos y está por confirmar, o nos da lo que le pedimos para cerrar la cita (la dirección, un nombre, un teléfono); si no, o si a la vez nos pide o pregunta algo (otro día, por ejemplo), null.
- cuando: para cuándo quiere que se haga, con sus palabras y breve ("mañana", "el sábado por la mañana", "la semana que viene"); si no lo dice, null.
- pendiente: cómo estaba la conversación justo antes de este mensaje. true si nos tocaba a nosotros: el cliente había preguntado, pedido o mandado algo (una foto, un dato, la dirección) y nadie le había contestado, o le habíamos dicho que le diríamos o mandaríamos algo y aún no lo habíamos hecho ("le digo en un momento"). false si no esperaba nada nuestro: lo último era una respuesta nuestra, o un "gracias", un "ok", una despedida o un "lo pienso" suyo."""


async def ai_read_in_chat(said: str, transcript: str, today: str, record: str = "", quoted: str = "") -> Dict:
    """What a customer who has talked with us before wants with their message, given that
    conversation ({"quiere", "decide", "cuando", "pendiente"} - validated by app/history.py). `record`: their last request in
    the bot; `quoted`: the message theirs answers. Raises Unavailable when the AI can't be asked."""
    parsed = await _ask(_IN_CHAT_PROMPT, f"Hoy es {today}.\n"
                        + (f"Su última solicitud que tenemos anotada: {record}.\n" if record else "")
                        + f"Conversación:\n{transcript}\n\n"
                        + (f"Contesta citando este mensaje: {quoted!r}\n" if quoted else "")
                        + f"Mensaje que acaba de mandar el cliente: {said!r}", "a message with its chat")
    logger.info("OpenAI read %r, given their earlier chat, as %s", said[:200], json.dumps(parsed, ensure_ascii=False))
    return parsed


async def ai_extract_chat(transcript: str) -> Optional[Dict]:
    """What a customer told us in an earlier conversation - ai_extract's fields, from all of it. None
    when the AI can't be asked: the local rules read it."""
    try:
        parsed = await _ask(_EXTRACT_PROMPT, "Esta vez no es un mensaje suelto: es la conversación que tuvimos con el cliente, "
                            "de la más antigua a la más reciente. Anota los datos que dio él sobre lo que quería limpiar y "
                            "dónde está; lo que escribimos nosotros (\"Nosotros\", \"Bot\") solo sirve para entender sus "
                            f"respuestas.\n{transcript}", "an earlier chat")
    except Unavailable:
        return None
    logger.info("OpenAI read an earlier chat as %s", json.dumps(parsed, ensure_ascii=False))
    return parsed


_VISIT_PROMPT = """Lees el WhatsApp de una empresa de limpieza de España (sofás, sillones, sillas, colchones, alfombras, moquetas, placas solares, fin de obra, chinches). Te damos la conversación con un cliente, la más reciente al final; cada línea lleva el día y la hora en que se escribió. "Nosotros" es una persona de la empresa y "Bot" el asistente automático. Nunca escribes a nadie: solo dices si en la conversación queda acordada una cita con el cliente, y para qué día y hora, para recordársela el día antes.

Responde SOLO en JSON: {"cita": "acordada" | "anulada" | "ninguna", "fecha": "AAAA-MM-DD" o null, "hora": "HH:MM" | "por la mañana" | "por la tarde" | "a mediodía" | "a primera hora" | null, "dicho": string o null}

- La cita es que vayamos (o mandemos a los chicos, al técnico) un día a su casa (o a donde nos diga) a hacer el trabajo, a verlo, o a recoger o devolver lo que limpiamos. No es una cita: llamarle por teléfono, mandarle el presupuesto, el precio, fotos o la factura, para cuándo lo necesita o lo quiere listo o de vuelta, que es un plazo y no el día en que vamos ("¿Para cuándo lo necesitaría?" - "Para el viernes"; "¿Para cuándo quiere que se lo devolvamos?" - "El lunes"; en cambio "¿Para cuándo quiere la cita?" pregunta el día de ir, y si después del plazo proponemos un día y dice que sí, es una cita: "Para el jueves" - "Jueves a las 17.00" - "Ok"), cuánto tardan la entrega, el trabajo o el secado ("La entrega es de 7 a 10 días", "Secado: 4-6h"), ni que miraremos la agenda o le diremos algo más tarde ("Mañana miro la agenda y le digo"). El día en que pasamos a recoger o a devolver sí es una cita, aunque el mismo mensaje diga cuánto tarda la entrega o el secado.
- acordada: los dos han quedado en un día. Uno lo propone o lo pide ("¿Le viene bien el jueves a las 10?", "¿Podríais venir el lunes?", "Podemos pasar el lunes", "Se puede recoger el lunes", "El viernes se podría recoger por la mañana") y el otro dice que sí ("Ok", "Vale", "Perfecto", "Sí, me viene bien"; aunque a la vez pregunte otra cosa que no sea el precio: "Sí, perfecto. ¿Tengo que quitar los cojines?", "Vale. ¿Cuánto tardan más o menos?"; aunque nombre otra fecha como algo suyo: "Perfecto, que en Navidad viene la familia"; aunque diga un horario suyo que no cambia la hora: "Vale, salgo de casa a las 12" a una cita a las 10), o nosotros la damos por hecha, confirmándola o diciendo en futuro lo que haremos ("Le confirmo la cita para el martes a las 10", "Agendado para el viernes", "Le esperamos el jueves", "Nos vemos mañana a las 9", "Pasaremos el jueves a las 10 a recogerla"). Si quedaron el día y la hora se dijo después, o quedó por decir, también es acordada.
- Mientras el otro no ha dicho que sí, no hay cita nueva: si antes había una acordada, sigue esa; si no, ninguna. No es un sí preguntar el precio antes de decidir ("Vale, ¿y cuánto sería?", "Gracias. ¿Qué precio tendría?"), ni pedir otro momento sin decir el día, aunque empiece por sí ("Sí, pero la semana que viene", "Ok, pero en enero", "Vale, pero pasado Navidad", "Sí, aunque pasado Reyes sería mejor": "pasado" una fiesta es después de ella).
- Si el otro contesta con otro día u otra hora, o pide cambiarla ("Mejor a las 11", "Vale, pero mejor el martes", "A las 10 no puedo, a las 11 estoy libre", "Sí, pero no estoy en casa hasta las 12", "El jueves no puedo, ¿y el lunes?", "Les espero el jueves a las 9:30", "¿Podría ser un poco antes?"), eso es una propuesta nueva, y queda acordada cuando el que propuso primero dice que sí a ella ("Vale", "Sí, sin problema", "Vale, pues a las 12"): con el día de la primera si solo cambió la hora; si cambió el día y no dijeron hora, hora null. Si lo que pide no tiene día ("Perfecto. Pasado Reyes, si puede ser"), el sí a ello no deja cita hasta que digan el día. Lo mismo si después de una cita acordada se cambia el día o la hora.
- anulada: había una cita acordada, o la que te decimos que tenemos apuntada, y después uno dice que no se hace o que ese día ya no puede, sin acordar otro ("Al final lo dejamos", "Cancele la cita, por favor", "El lunes al final no puedo, ya le diré otro día"). Pedir adelantarla o cambiarla sin decir que ese día no puede ("¿Se podría adelantar la limpieza?") no la anula: mientras no acuerden otra, sigue la que había, y es acordada.
- ninguna: no hay ninguna cita acordada.
- fecha: el día de la cita acordada. "Mañana", "el jueves", "el día 30" se cuentan desde el día en que se escribió el mensaje que lo dice: míralo en el calendario. Un día de la semana sin más ("el viernes") es el primero que viene después de ese día, también al adelantar o retrasar una cita.
- hora: la acordada, en 24 horas ("a las 5 de la tarde" o "a las 5" son "17:00": una limpieza de la 1 a las 7 es por la tarde, salvo que digan "de la mañana"); si dan una franja ("de 9 a 13,30", "entre las 10 y las 12"), la hora en que empieza; "a la misma hora" es la de la cita que había; si solo quedaron una parte del día, esa; si ninguna, null. Las medidas ("2,10 de largo", "135 x 190") y lo que tarda algo ("unas 4h") no son horas.
- dicho: las palabras del mensaje con el que quedó acordada o anulada, tal cual (20 como mucho); si no, null."""


async def ai_read_visit(transcript: str, today: str, calendar: str, noted: str = "") -> Dict:
    """The visit the chat has agreed: {"cita", "fecha", "hora", "dicho"} - validated by app/visits.py. `noted`: the visit to come that
    we have, in words. Raises Unavailable when the AI can't be asked."""
    parsed = await _ask(_VISIT_PROMPT, f"Hoy es {today}.\nCalendario:\n{calendar}\n"
                        + (f"Cita que tenemos apuntada: {noted}. Sigue acordada hasta que después de apuntarla se anule, o se acuerde otro día u "
                           "otra hora como se dice arriba (nosotros lo damos por hecho, o uno lo pide y el otro dice que sí): pedir un "
                           "cambio no lo acuerda.\n" if noted else "No tenemos ninguna cita apuntada.\n")
                        + f"Conversación:\n{transcript}", "the visit agreed in a chat")
    logger.info("OpenAI read the visit agreed in a chat as %s", json.dumps(parsed, ensure_ascii=False))
    return parsed
