"""People who write looking for work, not for a cleaning. The client (2026-12-10): "hay muchas
personas que entran solicitando trabajo, a esas no hay que pedirle foto ni nada" - "debe de
contestar algo como: por favor nos remite su CV a info@srcleaner.com".

They get that line, whatever they send - "Yo busca trabajo", "por acá envío mi currículum", the
CV itself as a file - once a day, and are asked nothing: no request is opened, and neither staff nor Odoo
are told. The AI says whether a message is about a job (app/ai_match.py ai_extract, "empleo");
without it, the words below. For a day after it, what they send next is taken as about the job
too ("tengo experiencia", "¿cuánto pagan?", a photo of a certificate) unless they ask for a
cleaning: never "¿Qué desea lavar?" (app/main.py _about_a_job)."""

import re
import time
from typing import Optional

from app import panel_store
from app.conversation import Conversation
from app.intake import asks_for_quote, plain
from app.services import detect_services

EMAIL = "info@srcleaner.com"
SEND_CV = f"Por favor, remítanos su CV a {EMAIL}."


def email() -> str:
    """Where the CV goes: the address the client set in the admin panel ("Textos generales", in force at once), else EMAIL."""
    said = panel_store.get("cv_email") or ""
    return said.strip() if isinstance(said, str) and said.strip() else EMAIL


def send_cv() -> str:
    return SEND_CV.replace(EMAIL, email())

_STILL_SECONDS = 24 * 3600

# for the AI's reading of what they write next
CONTEXT = " Esta persona ya nos ha escrito buscando trabajo con nosotros."


# ... and for what asks us for a cleaning now (ai_match.ai_read_opening)
STILL_LOOKING = ("Esta persona nos escribió hace unas horas buscando trabajo con nosotros. Lo que siga diciendo de eso (que le "
                 "interesa, su experiencia, dónde vive, cuándo puede empezar, el sueldo) no es pedir que le atendamos: \"pide\" es "
                 "null. Si ahora pide que le limpiemos algo o una limpieza, sí va en \"pide\".")


def looking(conversation: Conversation) -> bool:
    """They've written looking for work within the last day."""
    return time.time() - (conversation.job_seeker_at or 0) < _STILL_SECONDS


def reply(conversation: Conversation) -> str:
    """Where to send the CV - said once a day: what they send after it (the CV, photos of their work, "tengo
    experiencia", "¿cuánto pagan?") gets nothing more, "" - the client (2026-12-12), on the line and another wording of it
    four seconds apart, after two questions and three photos: "Repite dos veces"."""
    if time.time() - (conversation.cv_asked_at or 0) < _STILL_SECONDS:
        return ""
    conversation.cv_asked_at = time.time()
    return send_cv()


# without the AI: how people looking for work say it. "Trabajo" alone isn't enough - "necesito un
# trabajo de limpieza", "¿trabajan los sábados?", "estoy en el trabajo" are customers'
_JOB_RE = re.compile(
    r"\bcurricul\w*|\bcvs?\b|\bhoja de vida\b|\bvacantes?\b|\bempleos?\b|"
    r"\b(?:ofertas?|(?<!mi )puestos?|bolsa|solicitud|entrevista) de trabajo\b|"
    r"\b(?:busco|busca|buscando|buscar|buscamos|encontrar) (?:un |algun |algo de )?trabajo\b|"
    r"\b(?:necesito|quiero) trabajo\b(?! de\b)|"
    r"\b(?:quiero|kiero|quero|queria|quisiera|necesito|me gustaria|me encantaria|me interesa|deseo|desearia|busco|buscando) (?:es )?trabajar\b|"
    r"\binteresad[oa] (?:en|por|para) trabajar\b|"
    r"\b(?:busc\w+|necesit\w+|solicit\w+) (?:\w+ ){0,2}(?:personal|personas|gente|jente|hombres|mujeres|chic[oa]s) para trabajar\b|"
    r"\btrabajar (?:con|para|en) (?:ustedes|usted|vosotros|vosotras|(?:su|la|vuestra) empresa)\b|"
    r"\b(?:tienes?|tienen|teneis|hay|ofrecen|dan) (?:algun |algo de )?trabajo\b(?! de\b)|"
    r"\binteresad[oa] (?:en|por) (?:el |un |este )?(?:trabajo|puesto)\b(?! de limpi)|"
    r"\b(?:necesitan|necesitais|buscan|buscais|contratan|contratais|contratando|hace falta) "
    r"(?:mas )?(?:personal|gente|trabajador\w*|emplead\w*|limpiador\w*|operari\w*)\b|"
    r"\blooking for (?:a )?(?:job|work)\b|\b(?:job|jobs|hiring|vacanc(?:y|ies))\b")
_WANTS_RE = re.compile(r"\b(?:quiero|queria|quisiera|queremos|necesito|necesitamos|me gustaria|deseo|desearia|limpiarme|lavarme)\b")


def says_so(text: str, still: bool = False) -> bool:
    """Whether the message is about a job, by its words - `still`: they've said so before, and
    anything that doesn't ask for a cleaning is ("tengo experiencia limpiando sofás")."""
    said = plain(text)
    if _JOB_RE.search(said):
        return True
    return still and not asks_for_quote(text) and not (detect_services(text) and _WANTS_RE.search(said))


# "CV Laura.pdf", "CurriculumVitae.pdf", "Hoja de vida 2026.docx", "LauraCV.pdf"
_CV_NAME_RE = re.compile(r"(?:^|[^a-z])(?:cv|curricul\w*|vitae|resume|hoja[^a-z]+de[^a-z]+vida)(?:[^a-z]|$)")


def is_cv(filename: Optional[str]) -> bool:
    """A file named as a CV - the bot goes by its name: what's in it isn't read."""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", " ", filename or "")
    return bool(_CV_NAME_RE.search(plain(spaced)))
