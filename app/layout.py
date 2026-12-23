"""How the bot lays out its own replies: every question on a line of its own (lines). Kept apart so the panel's phrases
(app/panel_store.py phrase) are read as the bot sends them - a phrase reworded into a question and a sentence goes out on
two lines, and is found on two lines in what the bot said."""

import re

# a question that follows another sentence starts a line of its own, and so does a sentence
# that follows a question: "¿Cuántos metros tiene su casa? ¿Cuántas habitaciones tiene?" ->
# two lines; "Muy bien. Vamos a revisar..." stays one (no question in it)
_QUESTION_BREAK = re.compile(r"(?<=[.?!])[ \t]+(?=¿)|(?<=\?)[ \t]+(?=[A-ZÁÉÍÓÚÑ¡])")


class Line(str):
    """A line as the client wrote it - lines() doesn't split it at its questions."""


def lines(*parts: str) -> str:
    """A reply of ours laid out as the client wants it (2026-12-01: "que sea todo con enter
    y no todas las preguntas seguidas"): each part - the greeting, an opener, a question -
    on its own line, and every question on a line of its own, also inside one part
    ("¿Cuántos metros tiene su casa? ¿Cuántas habitaciones tiene? ..."). A part laid out
    already - with line breaks of its own, as the client wrote the bedbug questions ("¿Cuántos
    metros tiene su casa? ¿Y cuántas habitaciones?" on one line) - keeps its lines. Only for
    the bot's own wording: the client's FAQ answers and texts are sent as written. Laid out
    again, a reply comes out the same."""
    out = []
    for part in parts:
        if not part or not part.strip():
            continue
        if isinstance(part, Line):
            out.append(part.strip())
        elif "\n" in part.strip():
            out.extend(line.strip() for line in part.strip().split("\n") if line.strip())
        else:
            out.extend(piece for piece in _QUESTION_BREAK.split(part.strip()) if piece)
    return "\n".join(out)
