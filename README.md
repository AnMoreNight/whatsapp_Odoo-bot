# WhatsApp FAQ Bot (Coexistence, via 360dialog)

Answers FAQs automatically on the client's **existing** WhatsApp Business
numbers, while they keep using the WhatsApp Business App manually whenever
they want — that's what "Coexistence" means: the same number lives on both
the app and the API/bot at once. Two numbers today, same bot code for both.

## How it works

```
Customer message ──► 360dialog ──► POST /webhook/{channel_id} ──► FAQ match ──► reply via 360dialog API
                                          │
Human reply from the Business App ───────┘ (arrives as a separate "echo" event,
                                             pauses the bot for that customer
                                             for HUMAN_PAUSE_MINUTES)
```

- `app/channels.py` — registry of your WhatsApp numbers, loaded from `channels.json`. Each number = one 360dialog channel = one API key.
- `app/main.py` — webhook route `/webhook/{channel_id}`; routes each event by type (customer message / human-app echo / history sync).
- `app/conversation.py` + `app/store.py` — everything the bot knows about one customer (services requested and their details, city, photos, current question, FAQ topic, human-takeover pause...), keyed by phone number and stored in SQLite (`DATABASE_PATH`, default `data/bot.db`) so it survives restarts. Both WhatsApp numbers share the same record.
- `config/services.json` + `app/services.py` — the service catalog: how each service is recognised and which details it needs (see "Services and details" below).
- `app/sizes.py` — how big something is, in the words customers use ("2x3", "200 × 300 cm", "3 metros de largo por 2 de ancho", "12 m2", "1,60 de diámetro"): one reader for the request (is the size told already?) and the price (how many square metres).
- `config/price_list.json` — the client's price table (their price sheet): one row per tariff zone, one column per item (colchón 90…180 cm, sillón, sofá 2/3 plazas with and without chaise longue, rinconera). Prices are changed here.
- `config/pricing.json` + `app/pricing.py` — the client's pricing rules as data: which item of the price table a request's details point to; computes the internal suggested price staff approve (see "Client data" below).
- `config/locations.json`, `config/zones.json` + `app/locations.py` — town / postal code → municipality → province → tariff zone. `zones.json` is the zones of the price sheet (which provinces, their main cities, where there's no service); `locations.json` is the client's postal-code spreadsheets, already converted, and the only copy: towns they send later are added to it directly (`postal_codes`: code → town; `municipalities`: name, province, postal codes; `town_aliases` / `province_aliases`: other names customers use - "Santiago", "Vizcaya", "Mallorca").
- `config/client_reference.json` — what the client told us in the documents they shared, quoted, for the other config files to cite. Not read at runtime.
- `app/quote.py` — the quote request built when the intake is complete: its record, its status lifecycle and the summary card staff review.
- `app/budget.py` — the price staff send the customer (read from their own message) and the customer's answer to it: accepted, thinking about it, rejected (see "The price staff send, and the customer's answer" below).
- `app/staff.py` — tells staff by WhatsApp that a request is waiting for their price (see "Staff are told" below).
- `app/odoo.py` + `app/odoo_sync.py` + `config/odoo.json` — the client's Odoo: each request goes to the customer's contact (found by phone, or created, tagged with the client's own service/province tags) as a note with the card and photos, plus a "Revisar presupuesto" to-do; a company's request also as a CRM opportunity (see "Odoo" below). Off while `ODOO_URL` / `ODOO_API_KEY` are empty.
- `app/background.py` — runs work alongside the conversation (forwarding photos to staff, the Odoo sync) so the customer's reply never waits for it.
- `app/aftercare.py` — what the bot says when it isn't collecting a request, above all while staff have it: "¿Tiene alguna otra pregunta?" after a thanks (asked once), a goodbye after a "no" or the next thanks, "Dígame." to "una consulta", "En breve le confirmaremos el precio." to a price question, "De acuerdo, lo tendremos en cuenta." for anything else (see "While staff have the request" below).
- `app/history.py` — a customer who has talked with us before: what they said, sent and were quoted then, and what they want now (see "What was said and sent before counts" below). The older number's chats are read from Odoo; a 360dialog number's, from the messages the bot logs as they pass (`chat_log` in `bot.db`, kept 400 days).
- `app/whatsapp.py` — sends replies via 360dialog's API. Base URL is per-channel (`channel.api_base_url`), since Sandbox and production use different hosts.
- `app/faq.py` / `faq_data/*.json` — matches text to an answer (one JSON file per service: chinches, colchones, alfombras/moquetas, sofás; `general.json` for company-wide questions).
- `app/topic.py` — spots which FAQ topic a message names, so a generic follow-up resolves against the right one (the topic itself is remembered on the conversation).
- `app/ai_match.py` — optional OpenAI classifier: picks an FAQ entry when the fuzzy matcher can't or isn't sure, reads the services/details/city a customer's message gives us, and what their photo shows (see below). Never writes a message itself, never sets a price.
- `app/jobs.py` — people who write looking for work, not for a cleaning: they're told where to send their CV and asked nothing (see "People looking for work, and work for a specialist" below).
- `app/intake.py` — greeting + the intake: works out what's still missing for each requested service and asks for it (see "Intake" and "Services and details" below).

## Services and details (Phase 3 foundation)

`config/services.json` lists every service the bot can take a request for -
sofá, sillón, sillas, colchón, alfombra, moqueta, limpieza de fin de obra,
chinches, placas solares - with the details each one needs, plus `other` for work
the bot doesn't handle, which goes to a specialist. Adding a service
or a detail is an edit to that file, no code change; the bot checks it at
startup and refuses to start if, say, a required detail is never asked.

```json
"details": {
  "photo":         {"label": "foto", "type": "photo", "required": true, "question": "¿Nos podría mandar una foto del sofá...?"},
  "seats":         {"label": "número de plazas", "type": "integer", "required": true, "from_photo": true, "question": "¿Cuántas plazas tiene el sofá?"},
  "chaise_longue": {"label": "tiene chaise longue", "type": "boolean", "required": true, "from_photo": true, "question": "¿Tiene chaise longue?"},
  "colour":        {"label": "color de la tapicería", "type": "text", "from_photo": true}
},
"ask": [
  {"details": ["photo"]},
  {"details": ["seats", "chaise_longue"], "text": "¿Cuántas plazas tiene el sofá y tiene chaise longue?"}
]
```

- Only `required` details are asked; optional ones (colour, dirt level,
  material, pet urine...) are recorded when the customer mentions them.
- `ask` is the order: the first group with something missing is asked, using
  the group's `text` when all of it is missing, otherwise just the missing
  details' own questions - so a customer who already said "tres plazas" is
  only asked about the chaise longue.
- `without_photo` (the sofa has it): what's asked when the customer has no photo to
  send, for an approximate price - the client's list, one line per detail, with the
  line that opens it and the one that closes it. Its details needn't be `required`.
- Several services in one conversation each get their own block ("un sofá,
  seis sillas y dos colchones" → sofa, chairs ×6, mattresses ×2), each asked
  only for what it's missing.
- Types: `photo` (satisfied by any photo or video received), `integer`,
  `number`, `boolean`, `text`, `choice` (`choices` guide the AI - the mattress
  sizes 90/105/135/150/180, rug materials...; an answer outside them is kept
  as typed and flagged on the summary card).
- A detail's `label` is shown on the summary card and also tells the local
  reader (below) what customers call it - "3 plazas", "sin chaise", "120 m²" -
  so it keeps the customer's own words.
- `from_photo: true` marks a detail a photo can show - how many items, seats,
  chaise longue, colour, upholstery, dirt level, a site's
  condition, solar panels and their access. The AI reads every one it can see in
  the customer's photo (see "Reading the customer's photos" below), and once
  there's a photo of the item none of them is asked: what the AI couldn't read,
  staff see in the photo. Sizes and measurements are left
  unmarked: a photo can't measure, so they're always asked.
- How customers put a detail, for the local reader: `also` (more words for it:
  "tamaño", "mide" for a rug's measurements), `said_as` (other words for a choice:
  "poliéster" is synthetic), `part` (a yes/no about a part of the item however it's
  spelled: "chaselong", "cheslón"), `answer` (what answers a free-text detail: a pattern,
  or `"size"` for any way of saying a size, see `app/sizes.py`), `vague` (words that say
  something of a choice and settle nothing: a mattress "de matrimonio" - noted, the size
  asked once, and the same answer again is enough).
- What the AI reads in a free text is the answer as it gives it, worded as these patterns
  know it or not ("turquesa", "se sube por una trampilla"); a size needs a number in it
  (`services.value_read`).
- `size: true` marks the details that say how big the item is (a rug's measurements, a
  mattress's width, a sofa's seats and chaise longue). Once the customer has told them, a
  photo that cuts the item off isn't noted on the card, and a rug's photo does in place of its
  material. No photo is asked for again for not showing the item whole (since 2026-12-12).
- `human_review: true` (chinches) marks the request for staff review.
- When several items need a photo, one request covers all of them ("¿Nos
  podría mandar fotos de lo que desea lavar (sofá y colchón)...?") instead of
  one question per item.

When everything required is in, the bot sends its closing line and builds a quote
request (see "Client data → config/" below). Details sent after that update the same
request; a new service named after that extends it.

**How a reply is laid out** (client feedback, 2026-12-01: "En el primer párrafo se
podría poner: Buenas noches / En qué ciudad se encuentra? / .... Que sea todo con
enter y no todas las preguntas seguidas"). The bot's own replies put the greeting on a
line of its own and every question on a line of its own - also several asked together:

```
Buenas noches,
¿En qué ciudad se encuentra?
¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?
¿Ha encontrado chinches en más de una habitación?
```

That is the client's own version of the bedbug reply (2026-12-01). The greeting is
"Buenas noches," - the customer's salutation, else Spain's clock - on its own line; it
was "¡Hola! ¡Buenas noches!". A text the client laid out themselves keeps their lines:
"¿Cuántos metros tiene su casa? ¿Y cuántas habitaciones?" is one line, as they wrote it
(`config/services.json`: a "\n" in an ask text).

An opener before a question ("Muy bien.", "De acuerdo.", "¡Gracias!", "A usted.") is a
line too; a sentence after a question starts a new line ("Quedamos a la espera de la
foto..."). Sentences without a question stay together ("Muy bien. Vamos a revisar
disponibilidad..."). One helper does it (`intake.lines`), wherever the bot puts a reply
together: the questions (`intake.next_question`), opener + question (`main._ask_now`),
the greeting (`main._greeted`), the replies after the request and to the price. The
client's FAQ answers and method texts are sent as they wrote them.

**"¿Para cuándo lo necesitaría?" is asked once the customer accepts the price, not
during the intake** (client feedback, 2026-11-21: "se suele preguntar más adelante
cuando ya el cliente acepta la propuesta"). It used to be the intake's last
question, and in the client's test "Depende del precio" to it went unanswered, so
the request never reached staff and an hour later "Buenos días" got the same
question again. Now the request goes to staff once the photo and details are in,
and the question comes after the customer says yes to the price (see "The price
staff send" below). A when the customer gives before ("Es urgente", "Para el
viernes") is kept for the card - also while staff have the request, when it's kept
for them ("De acuerdo, lo tendremos en cuenta.") and noted in Odoo, instead of going
to the FAQ.

**The client's process message.** Once the request is complete (the photo in), the
closing line - then "A continuación le dejo la información de nuestro método de
trabajo." (after a photo, "Gracias por la foto. A continuación le dejo..."), in the
client's words: "La frase de muchas gracias en breve le confirmamos todo no me gusta.
Yo pondría: A continuación le dejo la información de nuestro método de trabajo"
(2026-12-01) - is followed by the client's own message about the cleaning process -
what they send before giving the price: "Después de mandar la foto yo mando esta
información genérica del proceso de limpieza. Y ya le digo el precio". It's their
"Lavado Premium" text, as they send it (emojis, links and all - it's their standard
message, not the bot's wording) - with its spelling and grammar corrected ("toda lo
acumulado", "Antiacaros", "Deodorizacion"...) and in usted like the rest of the bot
(user, 2026-11-26; their originals are quoted in `config/client_reference.json`), for
sofas, mattresses and chairs (user, 2026-11-24;
`config/services.json` "process_info": which services - a list of keys, or `"all"` -
and the lines). A request with any of them gets it, whatever else it has; one without
(only a rug...) doesn't. Once per request: an item added later doesn't repeat it.
Bedbugs get the client's own treatment text instead ("Nuestro proceso: Recupere su
descanso y elimine las chinches de raíz con Sr Cleaner..." - the inspection, dry
superheated steam, the perimeter treatment, and the second visit after about 15/20 days, "en el caso de que se encuentre alguna más"
included): "cuando el cliente mande la información se le pasa como es el
tratamiento" (client, 2026-11-26) - with blank lines between its parts and its key
words in WhatsApp bold (`*Nuestro proceso:*`, `*Inspección a fondo:*`...): "se puede
poner con espacios y negritas?" (2026-12-01).

**Bedbugs** (client feedback, 2026-11-26: "debe de preguntar cuántos metros tiene la
casa"; their own version of the reply, 2026-12-01): the bot asks "¿Cuántos metros tiene
su casa? ¿Y cuántas habitaciones?" (one line, as they wrote it) and "¿Ha encontrado
chinches en más de una habitación?" - a yes/no; it was "¿Y en cuántas habitaciones ya ha
encontrado las chinches?", and before that "¿Cuántas habitaciones o camas están
afectadas...?". Three details (square metres, rooms in total, bedbugs in more than one
room); no photo is asked for. A number answers the yes/no too ("en dos" is yes, "solo
en una" no: `true_over` in services.json). Answers stored for the old question are
dropped when the conversation is loaded (`conversation._current`). Staff still price it
(`human_review`).

**"¿Usted se encuentra en la ciudad o en algún pueblo?"** (client feedback,
2026-11-21: "muchos dicen soy de Málaga pero luego son de un pueblo lejano" - the
price sheet's prices are from its main cities). When the place given is a
province's name ("En Málaga", "Córdoba"), the bot asks that, in the client's words,
with whatever else is missing. "En la ciudad" / "Málaga capital" settles it; "En un
pueblo" gets "¿En qué pueblo se encuentra?"; a town ("Coín") replaces the city. A
province with no city of its name ("Asturias") gets "¿En qué pueblo o ciudad se
encuentra?". Not asked with a postal code, a town of its own ("Dos Hermanas",
"Marbella"), or a shared location. It can be said before it's asked ("Un sofá",
"En Córdoba", "En la ciudad" sent together) (`intake._town_question`,
`intake.read_town_answer`).

**Every message that says something gets an answer - and no question twice in a
row.** A reply that isn't what we asked ("Depende del precio", "Es bastante viejo")
gets "De acuerdo." and what we still need. But a question line the customer has just
read in our last message isn't sent again ("ha repetido eso dos veces", 2026-11-25 -
the audit found the city asked in 5 messages running): a reply asks what's new; a
question asked before comes back only once nothing new is left to ask, if our last
message didn't have it, and twice at most (`main._lines_to_send`). With nothing new to
ask, the reply is the opener alone - "De acuerdo.", "¡Gracias!" for a photo, the
greeting for a greeting ("Buenos días"). Asked twice and still not answered, the
request goes to staff as it is, what's missing listed on the card ("sin respuesta del
cliente: ...") - not asked a third time, and not left waiting; that goes for "¿Usted se
encuentra en la ciudad o en algún pueblo?" too. "No lo sé" to a detail leaves it to staff
("el cliente no lo sabe" on the card, `intake.mark_unknown`) - the detail it names only:
after "No sé de qué material es" the size is still asked. "No
tengo foto" sends the request without it ("sin foto") - of a sofa, once its seats, colour and
dirt are told ("A sofa and no photo of it" below). An acknowledgement ("vale",
"ok") right after our question goes unanswered; later, it gets at most the photo
reminder. A message that crossed our question (below) gets only what's new because of
it. A photo of something else than what was asked for gets the right photo asked for,
and the request waits for it - only a second photo that still doesn't show it is left
to staff.

**Reading the customer's messages.** With an OpenAI key, `ai_match.ai_extract`
reads each intake message against this catalog - services (also ones described
without their keyword, "tengo bichos en la cama"), details, city (official
name, typos corrected) and its province, postal code, when it's needed, and
whether it's really a question. Everything it returns is validated against
`config/services.json` (unknown services/details and badly typed values are dropped;
a city the customer didn't write is ignored: the AI quotes how they say it, "Jerez",
"Sanse", and that has to be in the message, not "Jerez de la Frontera" or "San Sebastián
de los Reyes"). A name that can be several towns ("Alcalá") goes to staff as they say it.
What a message tells is kept also when it asks something: "Mide 2x3, ¿hacéis factura?"
gives the size, and the question its answer (until 2026-12-10 a message with a question
mark was only read as a question in the middle of an intake, so the size was asked again).

Without a key (or when a call fails), `intake.read_locally()` reads by rules,
and only stores what fits:
- services by keyword, counts ("seis sillas"), details stated outright anywhere
  ("sofá de 3 plazas sin chaise", "colchón de 135", "unos 120 m2");
- the town after "en ..." / "vivo en ..." when it's a town in the client's
  files ("en cordoba para el lunes" → Córdoba) or a capitalised name; a known
  town or province after "de" ("somos una empresa de Toledo") or in a short
  part of the message ("Sofá 2 plazas con chaise longue, Huesca", "estoy en
  mallorca"). A town whose name is an everyday word in the bot's own texts
  (camas, tarifa, feria, ronda...) is only taken after "en" or as the answer to
  our city question. Exact names only - no fuzzy guessing ("Mañana" is one
  letter from the town Añana), typos are left to the AI or staff. Only a place
  is a city: a town or province in the client's files (the whole reply first:
  "Jerez de la Frontera", not "Frontera"), a postal code, or - asked where - a name
  written as one ("Villanueva de Algaidas"); never "Es bastante viejo" or "3 plazas
  sin chaise", and a city already given isn't replaced by what isn't a place. With
  two places, the one we know ("Estoy en Sevilla, en Triana": Sevilla - Triana is
  kept for staff as where) and the town over its province ("en Málaga, en Coín").
  "En Málaga" again to "¿ciudad o pueblo?" is the city itself;
- the when before it's asked: a message that's nothing but a when ("Para el viernes",
  "Es urgente", "Lo antes posible") - every word a time word or the small words
  around one, so "Mañana le mando la foto" isn't; after "¿Para cuándo lo
  necesitaría?", any short reply that isn't a question, a thanks or an item;
- the city-or-town answer: "en la ciudad", "capital", "en el centro" / "en un
  pueblo", "en una urbanización"; and, after "¿En qué pueblo se encuentra?", a
  town in the client's files or a name written as one replaces the province's name;
- a free-text detail only takes what answers it (services.json "answer"): the rug's
  measurements "2x3" ("Mide 2x3, es sintética"; "Es de lana" isn't one), the carpet's
  colour, where the solar panels are; a yes/no only from what's said about it - "Sí,
  tiene una mancha de vino" is the stains (urine still asked), "Manchas no, orines sí"
  each its own, "No lo sé" is no answer; a bedbug room count doesn't answer "¿...en
  más de una habitación?" too - that's read from "en dos", "solo en el dormitorio",
  "en todas"; "Dos, uno de 135 y otro de 150" is two mattresses (135, the 150 noted);
  "de matrimonio" is noted ("medida (cm): matrimonio (sin concretar)") and the size asked
  once - staff ask it too, 135 and 150 have different prices - and the same answer again
  leaves it to them; "chinches en el colchón" isn't a mattress to clean, and "no quiero
  limpiar el colchón" takes it out;
- "No lo sé" to a choice that has "no lo sabe" (the rug's material) is that answer;
- a reply as the answer to what we just asked - each sentence about the
  service it names, the rest about what we asked; a number, yes/no or choice
  only when the reply says one (raw words never fill those fields); a part of
  the reply that stated one detail doesn't answer another ("120 metros
  cuadrados, de color gris": the colour is "de color gris"); a price demand
  ("dime el precio ya") answers nothing; a reply that answers nothing and
  names the item is kept as a note and the question stays open. A question
  still records the details it states ("¿cuánto cuesta un sofá de 4 plazas sin
  chaise?").

With no request open, a message that only says where the customer is
("Estoy en Sevilla") or gives the details of the item the last FAQ answer was
about ("De 135, en Sevilla" after an answer about mattresses) starts the
request, instead of going to the FAQ - "Sevilla" alone matched a chinches
answer that names the city.

**Reading the customer's photos.** When a photo arrives, the bot downloads it
from 360dialog and `ai_match.ai_read_photo` (the same model) says what it
shows: which service from the catalog, a one-line description for staff, and
the `from_photo` details it can see clearly - "sofá de cuero beige de tres
plazas" → seats 3, chaise longue no, dirt level bajo. As with messages,
everything is validated against `config/services.json` (unknown services,
details a photo can't show and values outside a detail's choices are dropped).
Then:
- **the photo reading is the main source of the quote's details** - the client:
  "cuando te manda la foto, ya no es necesario preguntar cuántas plazas tiene,
  porque ya en la foto se sabe". The reader is told to take *every* `from_photo`
  detail the photo shows: counts of the items, seats, chaise longue, upholstery,
  colour, the sofa's material, dirt level, solar panels and where they're installed (a
  rug's material is read for staff's summary only - it's always asked). What it
  reads isn't asked and the price is worked out from it; **what it couldn't read
  isn't asked either** - staff see it in the photo, and the card says so ("sofá:
  tiene chaise longue - ver en las fotos"). The reply is "Gracias por la foto. A
  continuación le dejo la información de nuestro método de trabajo." and the method
  text. So with a photo that can't be read, or with the AI off (2026-12-21, "Seen in
  the photo, not asked" below). Sizes and measurements aren't read
  - a photo can't measure;
- the customer's own words always win - said before or after the photo - and
  where they and the photo disagree the card flags it ("sofá: número de plazas
  - el cliente: 2, la foto: 3");
- each item needs a photo of it: when the photos were read and none shows an
  item (the sofa's photo for a sofa and two armchairs, an empty room), the bot
  asks once for one of it ("¡Gracias! ¿Nos podría mandar fotos de lo que desea
  lavar (sillas y colchón)...?"), then leaves it to staff - the card says
  "colchón: ninguna foto lo muestra - ver las fotos en el chat";
- a photo of something that isn't in the request at all is named, so the
  customer knows why it's asked again: "¡Gracias! Parece que nos ha enviado una
  foto de una alfombra, pero nos pidió presupuesto para un colchón. ¿Nos podría
  mandar una foto del colchón para ver su estado?" - or, when it shows nothing
  we clean, "Parece que la foto no es del colchón." (`intake.photo_mismatch`;
  each service's name with its article is `a_label` / `the_label` in
  `config/services.json`);
- an item added later ("y también los sillones, son dos") always gets a reply;
- several photos sent at once - WhatsApp delivers them one by one, seconds apart,
  sometimes several in one webhook (all are handled) - get **one** reply (see
  "Messages sent at once" under "Other message types"). The AI starts reading each
  photo the moment it arrives, alongside the others: read one after the other, an
  album of four took about two minutes before the customer got the next question
  (client feedback, 2026-11-18); now it takes as long as the slowest photo. Before,
  the sofa's photo was also answered with "¿Nos podría mandar una foto del sillón?"
  while the armchair's was on its way, and a request completed by the first photo
  sent staff one notice per photo; now the notice carries all of them;
- a photo sent before saying what it is ("[foto]" as the first message) names
  the service when it shows exactly one thing; otherwise the bot asks;
- the reader counts a sofa's seats without the chaise longue (on an L-shaped
  sofa, the straight part; on a corner or U sofa, all sides), counts items only
  when all of them are in the picture, and leaves out anything it can't see
  clearly - a wrong value is worse than asking. Those are then asked;
- text sent with the photo (a caption, "este es el sofá, estoy en Écija") is
  read like a message.

Only images are read: a video just counts as received, and a file that isn't a
photo (a PDF) doesn't count as one. A photo that can't be downloaded or read (the
Sandbox doesn't serve media) just counts as received, as before, and the card says
to look at it in the chat. A photo takes ~30 s to read, so the "¡Gracias!" after it
comes that much later.
The photos are sent to OpenAI; `PHOTO_ANALYSIS=false` in `.env` turns reading
off (photos then only count as received).

**FAQ in the middle.** A question during an intake is answered from the FAQ,
followed once by what we're still waiting for ("...Cuando pueda, envíenos la
foto para poderle brindar su presupuesto."), so the customer is brought back
without being nagged on every question. What the question tells (where they are, the
size) goes into the request first.

**"¿Trabajáis en Málaga?"** (`main._about_area`). Asking whether we go somewhere tells
where they are: "Sí." when the price sheet has the place, and what's still needed
("¿Qué desea lavar?"); "Lo sentimos, por ahora no damos servicio en Teruel." where there's
no service; for a place it doesn't have, only the questions - staff decide. "¿En qué zonas
trabajáis?" gets "¿En qué ciudad se encuentra?". Whether it costs more there ("¿Sale más caro por
vivir fuera de la capital?") is the FAQ's.

**"¿Limpiáis alfombras?"** (`main._asks_if_we_do`; the AI's field `pregunta_servicio`). Asking
whether we clean something we do clean is a request for it: "Sí." and the questions, as staff
answer ("sii, en q ciudad esta, tendrá foto del sofá"). The FAQ has no such question and gave
the nearest one's answer. What's for a specialist keeps its own line, and how a service works
("¿laváis las alfombras a domicilio?") stays with the FAQ.

## Client data → config/

What the client told us in the documents they shared (FAQ documents aside -
those are `faq_data/`) is kept in **`config/client_reference.json`**, quoted as
given, since the documents themselves aren't stored with the bot. The bot never
reads that file: it runs on the config files built from it, and those cite it
by key (`"_sources": {"rules": "client_reference.json: pricing_rules"}`).

| In `client_reference.json` | Became |
|---|---|
| `service_data` - data needed per service | required details per service in `config/services.json` |
| `process` - the quote lifecycle, price approved before it's sent | statuses in `app/quote.py` |
| `price_list` - the client's price sheet: prices per province/city, the travel and small-job notes, where there's no service | `config/price_list.json`, `config/zones.json` |
| `pricing_rules` - the variables behind each quote | `config/pricing.json` |
| `conversations` - two real staff conversations | how price requests are handled, two replayed test conversations |
| `summary_card` - what the owner wants before approving | the summary card in `app/quote.py`: ciudad, qué desea lavar, foto, para cuándo |
| `zones`, `postal_codes` | `config/zones.json`; `config/locations.json` (the client's postal-code spreadsheets, converted) |
| `wording` - client feedback | no emojis, exact greeting, "Quedamos a la espera de la foto..." |
| `odoo`, `pending` | what's still open with the client (below, and "Next steps") |

**Quote request** (`app/quote.py`). When the intake is complete the bot builds
a request record: customer, location (municipality, province, zone), when it's
needed, each service with its details and notes, photos, the internal estimate,
and empty slots for the human steps - approved price (with the difference from
the suggestion and the reason for any adjustment), the customer's answer, and
the appointment. Statuses: `pending_price_review` → `price_sent` → `accepted` /
`rejected` / `postponed` (reason kept) → `scheduled` → `done` / `cancelled`.
The bot never sends a price itself: the request waits for staff approval.
The card staff see - sent to them by WhatsApp (see "Staff are told" below) and
logged - one line per field, the owner's list, short enough for a phone:

```
Cliente: María López (+34611222333)
Ciudad: Alcalá de Guadaíra, Sevilla - tarifa Sevilla
Qué desea lavar:
  - sofá: 3 plazas, sin chaise longue
  - sillón: 2 sillones - De una plaza
Para cuándo: Cuando tengáis hueco
Fotos: 2 recibida(s), en el chat
Precio sugerido: 260 €
  - 1 x Sofá 3 plazas: 120 €
  - 2 x Sillón individual: 140 €
Revisar:
  - Alcalá de Guadaíra: fuera de Sevilla - el precio puede subir por la distancia
  - sofá: nivel de suciedad (ver foto)
  - sofá: color de la tapicería (ver foto)
  - sillón: nivel de suciedad (ver foto)
  - descuento por varios artículos a criterio (ej.: 190 € -> 170 €)
```

That's the client's real conversation 2 replayed through the bot, priced from
their price sheet (Sevilla: sofá 3 plazas 120 €, sillón individual 70 €).
Without a price for something, "Precio sugerido: sin calcular" lists what's
missing ("falta: sofá (número de plazas: 4, tiene chaise longue: no): no está en
la tabla de precios - a criterio del equipo"). A range on the sheet shows as a
range ("160-170 €"); a surcharge the client hasn't priced yet is added after the
price ("150 € + suciedad alta (sin precio en la tabla)") for staff to add.
"Revisar" lists what needs a decision (the location, an added item) before what
the photo should confirm.

With photo reading on, each photo's description goes under "Fotos", values
read from a photo come after "de la foto:" (each detail in its short form from
`config/services.json` "short" - "3 plazas", "con chaise longue", "150 cm"), and
a photo that disagrees with what the customer said is flagged:

```
Qué desea lavar:
  - sofá: 2 plazas, sin chaise longue; de la foto: color beige, cuero, suciedad: bajo
Fotos: 1 recibida(s), en el chat
  - Sofá de cuero beige de tres plazas, con desgaste y arrugas visibles, sin manchas destacables.
...
Revisar:
  - sofá: número de plazas - el cliente: 2, la foto: 3
```

**Pricing** (`config/price_list.json`, `config/pricing.json`, `app/pricing.py`).
Deterministic rules only - the AI never sets a price. **The prices are the
client's price sheet**, kept in `config/price_list.json` as a table: one row per
tariff zone (Sevilla, Zaragoza, Asturias, Cantabria...), one column per item -
`colchon_90` … `colchon_180`, `sillon`, `sofa_2`, `sofa_3`, `sofa_2_chaise`,
`sofa_3_chaise`, `rinconera`. A value is a price, `[160, 170]` a range (the
sheet's "160/170"), `"depende"` for staff to price case by case; an item missing
from a row hasn't been given for that zone. `config/pricing.json` only says
which column a request's details point to: mattress by size; sofa by seats and
chaise longue (1 plaza = sillón individual, 6 or more = rinconera, 4-5 plazas
aren't on the sheet); sillón per unit; chairs by upholstery and rugs/office
carpet per m² (the sheet has no columns for these yet; the square metres come from
whatever way the size was told, `sizes.square_metres`). When the customer says the items
aren't alike ("uno de 135 y otro de 150"), the price counts them all as the first, and
"Revisar" says so. Surcharges (white/light
colour, high dirt level, pet urine), the chair quantity discounts and the
multi-item discount each have a column too, empty until the client prices them -
an unpriced surcharge doesn't void the price: the card shows the table's price
plus what to add. `manual: true` for fin de obra, chinches and placas solares.
On top of the zone's price, specific towns can add extra euros (`adjustments` in
`config/zones.json` - the client's "10 / 20 euros más" for wealthier towns,
empty until they list them). Everything is checked at startup: an unknown zone,
item or detail, or a malformed price, stops the bot from starting. A detail the
reader couldn't interpret is listed under "Revisar" rather than silently priced
as "no surcharge". Not implemented on purpose: "si se ve casa lujosa, se puede
subir un poco" - the price doesn't depend on how wealthy a customer looks; staff
can still adjust the approved price, with a reason.

**Location** (`app/locations.py`). Postal code first (its first two digits
are the province - the official rule), then the town name in
`config/locations.json` (accents, case, "Sevilla capital", "Alacant /
Alicante", "Albuera (La)", "Santiago", "Vitoria" all handled; exact names
only), then the province the AI read for a town that isn't listed. The province
gives the tariff zone in `config/zones.json`, grouped as the price sheet groups
them - each Andalusian province, Huesca, Zaragoza, Asturias (Oviedo, Gijón,
Avilés), Cantabria (Santander, Torrelavega, Castro-Urdiales), Toledo, Ciudad
Real, Albacete, and the regions the sheet lists without prices yet (Castilla y
León, Cataluña, Comunidad Valenciana, Extremadura, Galicia, Baleares, Canarias,
La Rioja, Madrid, Murcia, País Vasco). The sheet's notes become what the bot
does and what the card says:

| Price sheet | What happens |
|---|---|
| Teruel, Cuenca: "POR AHORA NO DAMOS SERVICIO" | the customer is told "Lo sentimos, por ahora no damos servicio en Teruel." as soon as the town or postal code is known, and the intake ends - only when we're sure of the place; a province the AI guessed goes to staff instead |
| "algunas veces tienen un aumento dependiendo de la distancia a la ciudad principal" | a town that isn't one of the zone's main cities: "Dos Hermanas: fuera de Sevilla - el precio puede subir por la distancia" |
| "a algunas ciudades si es solo una cosa a lavar de poco importe no nos desplazamos" | one item outside the main city: "un solo artículo fuera de la ciudad principal - confirmar que se va por una sola cosa" |
| a region listed without prices | "tarifa Madrid (sin precios aún)" - staff price it |
| a province not on the sheet (Guadalajara, Navarra, Ceuta, Melilla) | "Guadalajara no está en la tabla de precios - acordar si se va y el desplazamiento" |

Chinches are only offered in Málaga, Córdoba and Sevilla (the FAQ says so;
`service_limits` in `config/zones.json`): a chinches request elsewhere is
flagged for staff.

**Still needed from the client** (the structure is ready for each; full list
in `client_reference.json` → `pending`):
- prices the sheet doesn't have yet: the regions listed without prices, Zaragoza's rinconera, 4-5 seat sofas, chairs, rugs, office carpet, the surcharges (white upholstery, dirt level, pet urine), the chair discounts (4 / 6) and the multi-item discount;
- to confirm: Sevilla's sillón individual is 70 € on the sheet, 60 € in Córdoba and Málaga (and 60 € in the real Alcalá de Guadaíra conversation);
- whether they agree to customers' photos being sent to OpenAI to read them (GDPR) - `PHOTO_ANALYSIS=false` turns it off;
- which municipalities get the "+10/20 €" wealthy-town adjustment (`adjustments` in `config/zones.json`);
- whether awnings (toldos) are in scope (until then they go to a specialist);
- whether "que no sea limpieza de tapicería" (2026-12-10) means any work without its own entry, as it's built;
- postal-code data: no Ceuta, Melilla or Navarra; for Cantabria only Santander, Torrelavega and Castro-Urdiales (other Cantabrian towns resolve by postal code or the AI's province); only the main towns of each province (37 in Sevilla, 35 in Córdoba, 22 in Málaga); "Cabanillas de la Sierra" appears under both Cáceres (10134) and Madrid (28721), so it's treated as ambiguous.

## AI fallback matching (optional)

Local fuzzy matching (stemming + fuzzy string comparison) handles the vast
majority of phrasing on its own, instantly and for free. Greetings, thanks and
"quería saber si" are dropped before matching (they frame a question, they
aren't what it's about), and so is "buenas tardes" as a phrase - "tardes" and
"tarda" share a stem, so a request opening with "Buenas tardes" read as "¿cuánto
tarda?". Among the questions that score above the threshold, the one sharing
the most telling words wins (IDF-weighted overlap): "¿El precio incluye el
IVA?" scored the chinches "¿El precio incluye una sola visita...?" as high as
the IVA question and got the chinches answer; "IVA" is in a handful of
questions, "precio" in dozens. But pure text
matching has a real ceiling: it can't bridge a genuine vocabulary gap like
"¿cómo funciona...?" vs "¿qué método utilizan...?" — same meaning, zero
shared words. That's what the OpenAI fallback is for.

It also decides which answer fits. The local score (`token_set_ratio`) compares
letters, and one way only: a message whose words are all inside an FAQ question
counts as a perfect match however much of the question is missing - "Esta semana"
scored 100 against "¿Hacen recogida de alfombras los fines de semana?" -, and
"Quiero consultar disponibilidad y presupuesto para una limpieza a domicilio" was
close enough to a question about travel costs to get its answer (2026-12-17). So a
local match only stands on its own when the message is one of the FAQ's questions
word for word (`faq.as_written`). Any other is a candidate: the AI picks that entry,
another, or none, and is then asked whether the answer does answer them
(`ai_match.ai_select_entry_id`, `ai_answers`). Something the customer
says about their own case that an entry resolves is answered ("Vivo en un tercero
sin ascensor" -> the portable-machines answer, "Es un colchón viscoelástico" ->
the viscoelastic one); a date, a time or an address for the appointment gets
none ("El fin de semana no puedo" is not "¿Trabajan los fines de semana?"), and
while staff have the request it's passed on to them.

The AI picks from a list grouped by service. To someone who hasn't said which one they
mean, an answer written for one service only goes out if it holds for all of them
(how many people come, whether a deposit is needed); otherwise they're asked: "Para
responderle bien, ¿sobre qué es su pregunta: sofás y sillas, colchones…?". "¿El servicio
tiene garantía?" used to get the bedbug treatment's.

Without an API key, or when the AI can't be reached (no credit left, network down:
`ai_match.Unavailable`, which is not the same as the AI finding nothing), the local match
is used: for a question, if most of its words are the entry's (`faq.fits`); for anything
else, if they have the same words both ways (`faq.matches_both_ways`, which compares whole
words, give or take a typo). Messages are then read by the local rules and a photo just
counts as received, so the bot carries on as it does without a key; the log says
`OpenAI ... failed` with the reason (`429 insufficient_quota` = add credit at
platform.openai.com). Checked by running every case with a key out of credit:
the same replies as with no key.

With no entry at all, a question naming something we clean ("¿Hacen limpieza de
colchones a domicilio?") is answered the way staff do: the questions to quote it -
not "no le he entendido". Only a question about nothing we clean
gets that.

**Model** (`.env`): chosen on 2026-12-09 for the client's budget of about $100 a
month, by running the bot's own calls on cases with known answers. Messages and the
FAQ pick use `gpt-6-luna` without reasoning (`OPENAI_MODEL`,
`OPENAI_REASONING_EFFORT=none`): ~2 s, every case right. **Photos** - where most of a
quote's details come from - have their own settings (`OPENAI_PHOTO_MODEL=gpt-6.1-sol`,
`OPENAI_PHOTO_REASONING_EFFORT=high`) and are sent at full resolution: the model first
writes a technician's analysis (type, size, how it counted the seats, material,
condition, what complicates the job), then fills the details from it, in ~30 s. It read
the seven test photos right, twice. For 60 customers a day that's about $50 a month,
nearly all of it photos; `gpt-6-astra`, used before, was estimated at about $1,000. The
photo prompt asks for the model's best reading: an earlier one told it to leave out
anything it couldn't count "without doubt", and got neither the seats nor the chaise
longue of the client's own test photo. The webhook is answered before the AI runs, so a
slow reading never makes WhatsApp re-send the message; the customer gets the next
question once the photo is read. Changing models is only `.env` and a restart.

**How it's scoped, deliberately:**
- **Fallback only** — the FAQ pick is never asked for when local matching already
  found a confident answer.
- **Selection, not generation** — OpenAI is given a list of `{id, question}`
  pairs (never the answer text) and asked to pick one id. The actual reply
  always comes straight from `faq_data/`, verified and unchanged - the model
  cannot phrase, paraphrase, or invent an answer, because it's never shown
  one and never asked to write one. A returned id that isn't in the list it
  was given is rejected outright (logged as a likely hallucination).
- **Same safety net applies regardless of source** — an AI-picked entry
  still goes through the same cross-topic "ambiguous" check as a locally
  matched one (see the topic-memory section above). If a human agent
  wouldn't trust the match without asking which service, neither does the
  bot - AI-sourced or not.
- **Fails safe** — no API key configured, a network error, a rate limit, a
  malformed response: all degrade to "no AI match," same as a local
  no-match. Never crashes the webhook handler, never blocks a reply going
  out.
- **Async all the way through** — a real call routinely takes 2-4s. It's
  properly `await`ed end to end (`AsyncOpenAI`, not the sync client), so
  that delay is only ever felt by the one customer waiting on it - verified
  with a live concurrency test: health checks fired while a slow AI call was
  in flight stayed fast (~0.18s) the whole time, confirming the rest of the
  server keeps serving other customers normally.
- **Scoped by topic when possible, never by a blind pre-filter** — if the
  conversation's topic is already known, it's asked using just that
  service's ~90-100 questions first (measured ~2.7s, faster, with zero
  recall cost since every candidate is already relevant), falling back to
  the full 390-entry catalog (~3.9s) only if that comes back empty. Tried
  shrinking the candidate list with the local fuzzy scorer as a first pass
  to speed this up further - measured it silently dropping genuinely correct
  answers before the AI ever saw them, for the same reason local matching
  needed this fallback in the first place (zero shared vocabulary between a
  question and its own right answer). Topic-scoping is safe because it's
  informed by real conversation context; a blind local score is not.

**To enable it**: set `OPENAI_API_KEY` in `.env` (get one at
https://platform.openai.com/api-keys). Nothing else changes - leave it
blank and the bot runs exactly as before, local matching only.

The same key also powers the intake reader (`ai_match.ai_extract`, see
"Services and details" above) - same rules: classify/extract only, never
write, fall back to local rules on any failure.

## Bare service mentions → intake flow (app/intake.py)

A real customer typed **"Eliminar chinches."** and got back an answer about
egg-protein coagulation temperature - a real FAQ entry, just not an answer
to anything they'd actually asked, because they hadn't asked anything
specific. Forcing a fuzzy match on a 2-word phrase that just restates the
service name is inherently arbitrary; there's no "right" entry for it.

Client feedback (`config/client_reference.json` → `wording`) gave an exact script for this case:
when a customer names something to clean - "deseo lavar un sofá, estoy en
Córdoba", or several at once ("sofa, sillas y colchón") - ask for whatever's
needed to quote it (a photo, a count, a size), tailored per item, instead
of guessing. With the AI on, its reading of the message says whether it asks for a
cleaning or asks a question (`main._asks_for_it`): of 1,167 real first messages naming an
item, 52 were taken for FAQ questions by the word list that decided before. Without the
AI, `services.detect_services()` + `intake.looks_like_order_intent()`
catch this: a message naming an item (sofá/sillón/sillas/colchón/
alfombra-moqueta/chinches) with no recognizable question dimension
(price/process/guarantee/time/...) and no `?`. Deliberately not a "strip
known words, nothing left" check like a plain bare-mention detector would
need - the client's own example includes a city name, and there's no way
to enumerate every Spanish city; an *unrecognized* word must not disqualify
intent, only a *recognized* specific-question word should.

What happens after that first question is described in "Intake: ask only
for what's missing" below.

Extended past the client's two literal examples (sofá/sillas, colchón) to
alfombra/moqueta and chinches, by the same pattern already in their own FAQ
pricing answers - flagged in `app/intake.py`'s own docstring as inference,
not instruction, in case the wording should differ there.

## Greeting detection: absolute edit distance, not ratio (bug fix)

A customer typing just **"chinches"** got stuck in a loop of the greeting
message, over and over, instead of the intake question. Root cause:
`is_greeting_like()` used to fuzzy-match against greeting triggers with
`token_sort_ratio`, a *percentage* that's unstable on short strings -
"chinches" reduces (via the stemming+truncation used for FAQ matching) to
`"chin"`, and `token_sort_ratio("chin", "hi")` scores 67%, just over the old
65 threshold, purely because ratio math on 2-4 character strings swings
wildly on a single shared letter. Every earlier greeting-matching fix had
been another threshold tweak chasing the same underlying instability.

Fixed by replacing the ratio check with absolute Levenshtein distance,
capped relative to each word's own length (`faq.is_greeting_like()`),
on plain cleaned text (lowercase, accents stripped, punctuation dropped -
*not* run through the FAQ stemmer/truncator, which is what collapsed
"chinches" down to something coincidentally close to "hi" in the first
place). A trigger like "hola" (4 letters) only matches within 1 edit;
"chinches" is nowhere close by absolute distance no matter how it's
normalized. This removes the failure mode structurally rather than
patching another one-off threshold - a future short service name won't
coincidentally collide with a short greeting trigger.

Later the check went word by word: a greeting is a message made only of greeting
words, in any combination ("Hola, buenos días", "Muy buenas", "Buenas, ¿qué
tal?", "Holaaa buenas tardes"). Matching the whole message against each trigger
missed every combination - "Hola, buenos días", the most common way to open a
chat in Spain, got "Disculpe, no le he entendido bien". And any message that
opens with a greeting is greeted back, whatever the reply: "Hola, ¿el IVA está
incluido?" -> "Buenas tardes, / ¡Todos nuestros precios...". That includes
mid-request: "Buenas noches, deseo limpiar un colchón" while the sofa's request was
still open got "¡Claro! ¿Qué medida...?" (client feedback, 2026-11-18); it's now
"Buenas noches, / ¿Qué medida tiene el colchón...?". A greeting sent on its own
just before ("Buenas noches", then "Deseo limpiar un colchón") opens the reply to
what follows.

## Intake: ask only for what's missing, confirm only when complete (client feedback)

Client feedback (`config/client_reference.json` → `wording`): after *"Un sofa"* → *"En cordoba"*, the bot
said "En breve le confirmamos todo." - which makes no sense, the photo hadn't
arrived. While waiting for it, the bot says **"Quedamos a la espera de la foto
para poderle brindar su presupuesto."** (the client's wording, without the
"¡Perfecto!" they later asked to drop). The root problem was wider: the old intake treated almost any
text reply as "done", and guessed what a reply meant from word counts -
"Matrimonio" or "Dos habitaciones" were taken as city names, a city sent after
the photo got a random FAQ answer, a plain "vale" closed the conversation.

The bot now keeps an explicit record per customer (`app/conversation.py`):
each requested service with its details, whether a photo arrived, and the
city of the job (cleared when a request is over, so the next request asks it again - the place can change). `intake.next_question()`
builds the next message from whatever is still missing for each service, as
defined in `config/services.json` (see "Services and details" above).

The closing line only goes out once nothing is missing; while a
requested photo is outstanding, the bot uses the client's own wording above.
It never repeats a question within a minute of asking it (customers often send
several messages in a row - "Un saludo, gracias" right after the question
isn't a reason to ask again); if the customer moves on without answering, a
minute or more later, the still-missing part is asked again. An
acknowledgement ("vale", "ok gracias", 👍) gets at most one photo reminder - or
what we still need, if we haven't asked it yet - then no reply. A reply that isn't a question never falls through to the FAQ's
"no te he entendido": a remark ("el sofá no se aprecia bien") is kept as a
note for staff; a change before the closing line ("ah no, estoy en Sevilla")
updates what we have.

**How a reply opens.** Staff don't react to every message, and the client asked
for no "¡Perfecto!" at all ("se usa mucho la palabra perfecto, no poner eso, que
sea más natural") and no "¡Claro!" ("la palabra claro quitar", 2026-11-21), so the
opener follows what the customer just did (`_opener` / `_ask_next` in
`app/main.py`):

| The customer... | The reply opens with |
|---|---|
| greets first | the client's greeting ("Buenas tardes,", on its own line - it was "¡Hola! ¡Buenas tardes!") - with the customer's own "buenos días / buenas tardes" when they said one, else Spain's clock |
| asks for something - names what to clean, a price, adds an item | nothing - the questions are the reply (it was "¡Claro!") |
| says what to clean because we asked ("¿Qué desea lavar?" → "Un sofá") | "Muy bien." |
| describes a pest problem ("tengo bichos en la cama que me pican") | "Entendido." |
| sends a photo or their location | "¡Gracias!" |
| answers our question | nothing - the next question is the reply |
| says something else while we still need the same answer | "De acuerdo." |

The closing is "Muchas gracias. En breve le daremos su presupuesto personalizado." -
or "Gracias por la foto. En breve le daremos su presupuesto personalizado." when the
photo was the last thing missing. When the client's method message follows (sofas,
mattresses, chairs, bedbugs: above), it's "A continuación le dejo la información de
nuestro método de trabajo.", then the method message, then "En breve le daremos su
presupuesto personalizado." on its own - the client's own sequence (2026-12-01:
"Quitar la frase de Muchas gracias en breve le confirmamos todo. Y poner: A
continuación le dejo la información de nuestro método de trabajo ... En breve le
daremos su presupuesto personalizado"). "En breve le confirmamos todo" is gone. A "sí" or
"no" answering a yes/no question is read as the answer, not as an "ok" to let pass,
"3 y sí" answers "¿Cuántas plazas...? ¿Tiene chaise longue?" in one go, and a "No"
to two asked together ("¿Tiene algún tipo de mancha de algún producto a tener en
cuenta? ¿U orín de perro o gato?") is no to both.

**Rugs** (client feedback, 2026-11-21: "cuando es alfombra debe preguntar por las
medidas y el material"): the first question asks for the photo, the measurements
and the material - the material is always asked, even when the photo suggests one
(it decides the price per m², and a photo can't tell wool from synthetic); the
photo's reading stays in its summary for staff. Then, in the client's words, "¿Tiene
algún tipo de mancha de algún producto a tener en cuenta? ¿U orín de perro o gato?"
(stains and pet urine: two details, the urine one with its surcharge).

**While staff have the request** (`app/aftercare.py`). The client's process:
the owner reviews, adjusts and approves the estimate before it's sent - the
price, the customer's answer and the appointment are staff's. That pauses the
*price*, not the conversation: customers keep writing while they wait, and get an
answer like a receptionist's, not silence. The replies never mention a team
("Nuestro equipo ya está revisando...", "se lo pasamos a nuestro equipo" - user
feedback, 2026-11-22): they say what we'll do, in the future tense:

| the customer writes | the bot |
|---|---|
| "Muchas gracias", "ok, gracias" | "A usted. ¿Tiene alguna otra pregunta?" - asked once (see below). *Otra*: they've been helped already - not a fresh "¿En qué le podemos ayudar?" |
| "No, nada más" (to that) | "Muy bien. Que tenga una buena tarde." (buen día / buena tarde / buena noche by Spain's clock) |
| "Sí, una cosa" (to that), "Una consulta" | "Sí, dígame." ("Buenas tardes, / Dígame." when it opens with a greeting) |
| "No, quería saber si hacen factura" | the answer - only a bare sí or no answers our question |
| "Gracias" again, later in the chat | "A usted. Que tenga una buena tarde." - and "A usted." once that's been said too; a further "ok" gets nothing |
| "Gracias, hasta luego" | "A usted. Que tenga una buena tarde." |
| "Hola", "Hola, buenos días" | "Buenas tardes, / Dígame." when they come back an hour later or more, or staff have talked to them; before that, "Buenas tardes, / ¿Tiene alguna otra pregunta?" - the request isn't started over; "Buenas tardes, / Dígame." if they've been asked already, and the greeting alone right after we asked it |
| something only the person dealing with them can answer (their appointment, their job, "prefiero que me llamen") | "En breve un comercial se pondrá en contacto con usted.", and staff are told. Written again with nobody having answered: "Disculpe la espera. En breve un comercial..." (see "What was said and sent before counts") |
| an FAQ question ("¿Cuánto tarda en secarse?"), or something about their case an FAQ answer resolves ("vivo en un tercero sin ascensor") | its answer |
| "¿Cuánto me costaría?", "¿Ya tienen el presupuesto?", "¿Cuánto era?" | "En breve le confirmaremos el precio." - until staff have sent it (also after the request closed unpriced, and while an item is being added); after that, "El precio que le indicamos es de 90 €." - and a question about it ("¿El precio incluye IVA?") gets the FAQ's general answer, never a service's "el precio varía... envíenos una foto" |
| a new item ("También quiero limpiar un colchón") | its details are collected (city, date and the sofa aren't asked again), then the same request is updated and staff are told again - "el cliente ha añadido colchón..." under *Revisar* |
| a photo | read like any photo: something new in it is added as above; another photo of the sofa: "¡Gracias! La tendremos en cuenta." |
| anything else - a date, when they're free, an address, their location | "De acuerdo, lo tendremos en cuenta." (a question: "Lo consultaremos y en breve le responderemos.") - staff see it in the chat |
| their answer to the price staff sent ("Sí, adelante", "Lo pienso", "No, gracias, es caro") | see "The price staff send" below |
| a 👍 or a reaction | nothing |

The same thanks / "¿otra pregunta?" / goodbye replies follow an FAQ answer when
no request is open.

**Asked once** (the client, 2026-12-15, on a customer asked twice in two minutes:
"ha preguntado dos veces si tiene alguna otra pregunta, creo que con una sola vez
sería suficiente"). The bot only remembered having asked until its next reply, so
"Gracias" - "No, espero su presupuesto" - "En breve le confirmaremos el precio." -
"Gracias" had them asked again; it was 5 of the 13 chats where it had asked at all. Now
the record keeps when it asked and when it last said goodbye (`offered_at`,
`goodbye_at`, noted wherever a reply goes out), whatever is said in between:

- the question comes once for a request, also with items added to it, and not again the
  same day for another one; another request on another day can have it again;
- the next thanks gets a goodbye, and the one after that "A usted." - the goodbye isn't
  repeated either, until hours later (`history.OCCASION_SECONDS`) or when they say
  goodbye themselves;
- a request from before this was kept counts as asked: nobody in the middle of a chat
  is asked a second time because of the update.

Found on the way: one "Gracias" in four after "Vamos a revisar disponibilidad y en un
momento le indicamos." was read by the AI as something for staff to answer, and got "De
acuerdo, lo tendremos en cuenta."; a thanks with nothing else in it never is
(`history.understand`). And a thanks for the price staff sent got no answer if the
bot's last reply had been that same goodbye. Checked by `tests/told_once_check.py` (14),
`tests/earlier_chat_check.py` (19), the older number's 166 chats replayed before and
after (2 to 4 times in 12 of them before, never more than once now), and invented chats
with the real AI.

The bot only goes quiet while staff write by hand: each
message they send from the Business App pauses it for that customer for
`HUMAN_PAUSE_MINUTES` (default 60), so it never talks over them - e.g. while they
give the price. Quiet isn't deaf: if staff step in mid-intake, what the customer
tells them (the town, the seats, a photo) still goes into the request, so the bot
doesn't ask it again once it's back - and when that completes the request, staff
get the card (the customer gets no closing message: staff are talking to them).
The request stays with staff until:
- staff type `/bot` in the chat - the request is closed and the next thing the
  customer asks for is a new request (the customer sees the `/bot` message, so it
  can go at the end of a normal reply: "Le esperamos el lunes /bot"); `/bot` also
  ends the pause at once;
- or the chat - customer and staff - has been quiet for `REVIEW_PAUSE_DAYS`
  (default 14, so a job booked a week or two ahead keeps its request).

Closed or not, a request nobody has answered is still waiting for us, for a month (2026-12-18,
`main._unanswered`). With `REVIEW_PAUSE_DAYS=1`, two days later "Hola" got "Dígame." and "Hola,
quiero limpiar un sofá" was read as a yes to a price nobody had given, one time in two. Both now
get "Disculpe la espera. En breve un comercial se pondrá en contacto con usted.", nothing is asked
again, and staff are told with the whole request. "Otro sofá", one of another size or something
else is a new request, about what's new only: "un sofá y una alfombra" asks about the rug - also
with the sofa already priced. "Sí, quiero el servicio" or "¿cuándo podríais venir?" is still about
the day.

**The price staff send, and the customer's answer** (`app/budget.py`). Staff give
the price by hand, from the WhatsApp Business App, as they always have - no
command. With Coexistence, WhatsApp sends the bot a copy of every message they
send, so while a request is with them, a message of theirs that gives the customer
its price is read (by the AI; without it, the plain cases by local rules):

| staff write | the request |
|---|---|
| "El lavado del sofá le saldría por 95 €", "Le podemos dejar todo en 130 euros" | price sent: 95 € / 130 € |
| "El sofá 80 € y la alfombra 60 €" | 140 € (the sum) |
| "El sofá 80/90 € según el estado" | 80-90 € |
| "¿El sofá tiene alguna mancha?", "Podemos pasar el martes 15 a las 10", "El desplazamiento son 15 €" | nothing - not the price of the job |

The request records the amount, staff's own words, and the difference from the
suggested price (to calibrate the price rules); its status becomes "price_sent".
A new or lowered price replaces it. In Odoo: a note "Presupuesto enviado al
cliente: 95 €" with staff's message, and the "Revisar presupuesto" to-do is marked
done. From then on "En breve le confirmaremos el precio." isn't said any more.

**What the customer says next** (`app/main.py` `_follow_up`, `budget.read_follow_up`).
Whatever they write about their last request - while it's with staff, and also days
later, once it has closed (client, 2026-11-24: "muchos clientes cuando reciben el
precio no te dicen que sí al inicio, sino que te contactan un par de días después
para pedirte fecha") - is read by the AI in one go: their answer to the price, when
they need it, and whether they're asking for a date. It's taken also while staff are
writing and the bot is otherwise quiet. A message naming something new to clean is a
new request instead.

| the customer writes | recorded as | the bot says |
|---|---|---|
| "Quisiera confirmar la fecha de la limpieza", "¿Qué día pueden venir?" - before the price, after it, or days later | the date step (below); after the price, accepted too | "Vamos a revisar disponibilidad y en un momento le indicamos. ¿Para cuándo lo necesitaría?" |
| "¿Tienen hueco esta semana?" (the when said) | the date step, with the when | "Vamos a revisar disponibilidad y en un momento le indicamos." |
| "Sí, adelante", "Ok", "Vale", "Sí" (a bare yes to the price - "¿Qué tal 110?" / "ok"), "Vale, gracias" to a price that asked ("¿Le parece bien?") | accepted - the date step | "Muy bien. ¿Para cuándo lo necesitaría?" - even while staff are writing (see below) |
| "Genial, el sábado me viene bien", or a yes after an "Es urgente" earlier | accepted, with the when - the date step | "Muy bien. Vamos a revisar disponibilidad y en un momento le indicamos." |
| "Lo pienso y le digo algo", "Lo consulto con mi pareja" | postponed (with the reason) | "De acuerdo, quedamos a la espera." (not while staff are writing) |
| "No, gracias, es demasiado caro", "Ya lo he encontrado más barato" | rejected (with the reason) | "Entendido. Muchas gracias por su respuesta." (not while staff are writing: what to say to a no is theirs) |
| "Vale perfecto gracias", "Gracias", "Ok, muchas gracias. Felices fiestas" (a thanks, and nothing more) | nothing - not a decision | "Muy bien, muchas gracias. Para cualquier duda nos indica." - once for each price, while staff are writing too (see "A thanks for the price isn't a yes") |
| "¿Incluye IVA?", "Depende de cuándo puedan venir" | nothing - not a decision | the usual reply (above) |
| "Uf, es un poco caro", "¿Me lo dejan en 80?" | nothing - a comment on the price (`sobre_precio`) | "De acuerdo, lo tendremos en cuenta." / "Lo consultaremos y en breve le responderemos." - staff's to answer, maybe with an offer |
| "No" / "Sí" to "¿Tiene alguna otra pregunta?" | nothing - it answers that question, not the price | the goodbye / "Sí, dígame." |

**After a yes, the when.** Staff give the price by hand, and every message they send
pauses the bot for `HUMAN_PAUSE_MINUTES` - so in the client's test ("¿Qué tal 110?",
"ok") nothing followed. The next step is still the bot's: it asks "¿Para cuándo lo
necesitaría?" right away, pause or not - unless the customer said when already (with
the yes, or before), or staff asked it themselves ("Serían 55 €. ¿Para cuándo lo
necesitaría?", "¿Qué día le viene bien?") and are still in the chat. The answer ("La
semana que viene", "¿Puede ser el viernes?", "Cuando puedan, sin prisa", "Me da
igual") gets "Muy bien. Vamos a revisar disponibilidad y en un momento le indicamos." -
or "Muy bien, lo tendremos en cuenta." when that was said already - and goes to staff.
A further date question ("¿Ya tienen fecha?") always gets "Vamos a revisar
disponibilidad...". Staff who give or propose the day themselves ("Le esperamos el
martes a las 10", "¿Le viene bien el jueves?" - with the price or after it) have the
date in hand: the customer's "ok" to it is recorded as the yes, with no "¿Para
cuándo...?" and no notice (`budget.staff_moved_on`); "/bot" or "Un saludo" alone
don't count - the "ok" is still the yes to the price. The date step waits for the
customer's burst like any reply: "Ok" + "Para el viernes" sent together get one reply
and one notice with the when. A greeting and a yes sent together during staff's pause
get a greeted reply.

**The date step: staff give the date.** In the client's test, "Quisiera confirmar la
fecha de la limpieza" got "De acuerdo, lo tendremos en cuenta" and nobody was told -
"su respuesta no es adecuada. Tendría que decir algo como: Vamos a revisar
disponibilidad y en un momento le indicamos. Me debe de avisar a mí para que yo le
diga fecha" (2026-11-24). The flow the client wants: the bot asks by when they need
it, and staff answer with a suitable date, by hand. So when the customer wants it
done - a yes to the price, or asking for a date (before the price, after it, or days
later):
- staff get a WhatsApp notice right away - "Hay que darle fecha al cliente para la
  limpieza" with who it is, what they wrote, the job, the city, the price (sent or
  not, accepted) and when they need it, or that the bot is asking
  (`staff.notify_date_request` - see "Staff are told"); once the customer says when,
  a second notice with it. A further "¿ya tienen fecha?" before staff have written to
  them isn't told again - unless the customer comes back to it after the request
  closed (days later: told again, and "¿Para cuándo...?" asked again if it never got
  an answer, or if that was a week ago or more: "el viernes" was another one. "Para finales
  de enero" stands until January is over: `intake.month_to_come`). Also while an item is being added to the request. "Para cuándo" keeps what
  they add, in their words: "El jueves / Sobre las 12", "el viernes / Mejor el sábado"
  (`intake.when_with`) - until staff speak of the day: what they say then answers staff;
- the bot asks "¿Para cuándo lo necesitaría?" if that isn't known - after "Vamos a
  revisar disponibilidad y en un momento le indicamos." when they asked for a date -
  also while staff are in the chat; with the when known it says "Vamos a revisar
  disponibilidad..." (not while staff are in the chat, unless it answers the bot's
  own question and staff haven't written since);
- Odoo gets a note: the yes ("... y pide fecha para la limpieza"), "El cliente pide
  fecha para la limpieza", and "Para cuándo lo necesita: ...".
Staff who asked the when themselves ("Serían 55 €. ¿Para cuándo lo necesitaría?") and
are in the chat are left to it: no notice, no question.

Each decision is a note in Odoo ("El cliente acepta el presupuesto (95 €).", "El
cliente lo pensará...", "El cliente no acepta el presupuesto...", with their words
and reason). Once accepted, staff's later messages (the appointment, "son 95 €")
aren't read as a new price. An item added after the price was sent puts the
request back to price review, with a new to-do in Odoo - unless staff priced it while
it was being added ("Con el colchón serían 190 € en total"). A price staff give before
the request is complete ("el sofá serían 90 €, mándenos una foto") is kept and becomes
the request's price once it is; a price and `/bot` in one message are both taken; a
second message pricing another item ("Y la alfombra 40 €") adds to the first; without
the AI, a bare amount said as a price ("¿Qué tal 110?") is read too. An item the
customer adds while staff are writing goes into the request quietly, with its photo.

**Staff are told** (`app/staff.py`). When a request is complete - and again when
the customer adds an item to it - each number in `STAFF_NOTIFY_NUMBERS` gets a
WhatsApp message from the business number the customer wrote to (both numbers: see
"Each number tells staff from itself" below): "Solicitud de
presupuesto para revisar. El precio y la cita los dan ustedes; el bot sigue
respondiendo las demás preguntas del cliente.", the summary card above, and
"Cuando ustedes le escriben, el bot deja de contestarle mientras le atienden.
Al terminar con esta solicitud, escriban /bot en su chat." Staff then find the
customer's chat in the Business App by name or number.

**With the customer's photos** (the client asked for them in the notice). A
template carries one image, in an image header, so: the notice goes as
`STAFF_NOTIFY_PHOTO_TEMPLATE` (`solicitud_presupuesto_3`: the same body under
the first photo), and each further photo as `STAFF_EXTRA_PHOTO_TEMPLATE`
(`foto_solicitud_presupuesto`: the photo and "Otra foto que el cliente {{1}} ha
enviado para su solicitud de presupuesto (foto {{2}} de {{3}}). El resto de la
conversación está en su chat."), up to 5 photos per notice. A photo sent while
staff already have the request is forwarded the same way. The bot fetches each
photo from WhatsApp and uploads it again (JPEG/PNG up to 5 MB - videos and
documents stay in the chat); this runs alongside the conversation, so the reply
to the customer doesn't wait. If no photo can be sent, or the photo template is
refused (not approved yet), the notice goes as `STAFF_NOTIFY_TEMPLATE` without
photos - staff are always told. Both photo templates were submitted on
2026-11-15 (Utility, Spanish; the example image is 360dialog's documented sample:
their API takes only a public URL for it).

**A customer who wants a date** (the date step above) is a notice of its own:
`STAFF_DATE_TEMPLATE`, body `DATE_TEMPLATE_BODY` in `app/staff.py` - "Hay que darle
fecha al cliente {{1}} para la limpieza." with their message, the job, the city, the
price and when they need it. Until that template is registered and approved, the
notice goes as the request notice (`STAFF_NOTIFY_TEMPLATE`, already approved) with
"DARLE FECHA PARA LA LIMPIEZA - su mensaje: «...»" first under *Revisar*, the price
sent in the price field and the when in *Para cuándo* - so it's delivered outside the
24 h window too; without either template, as plain text.

**A customer who waits for a person** is told to staff too (`staff.notify_waiting`), with
their message, the job, the city, the price they were given and when, and the photos in
the chat. It goes as the request notice, with the reason first under *Revisar*:

| Headline (plain text) | Under *Revisar* | When |
|---|---|---|
| "Un cliente espera que le escriban. Contéstenle desde su chat." | ESCRIBIRLE, ESPERA RESPUESTA | the bot has said that a "comercial" will write to them, that we'll confirm it, or "Lo consultaremos..." |
| "Un cliente anula o aplaza lo que tenía acordado con ustedes..." | ANULA O APLAZA LO ACORDADO | they call off or put off the appointment they had |
| "Un cliente ha dejado su solicitud a medias: dice que ya no la quiere..." | HA DEJADO LA SOLICITUD A MEDIAS | "Déjelo" in the middle of the questions: staff can still write to them |
| "Un cliente pide que le llamen por teléfono..." | LLAMARLE POR TELÉFONO | "¿Me pueden llamar?" |
| "Un cliente ha dado otro dato de la solicitud que ya tienen ustedes." | OTRO DATO DEL CLIENTE | "Es de 4 plazas", "Perdón, es en Mijas", while staff are pricing it: the card comes with it |
| "Un cliente que ya les ha mandado su solicitud les ha escrito también al otro número de WhatsApp..." | YA TIENEN SU SOLICITUD, HA ESCRITO AL OTRO NÚMERO | they ask for the same on our other number: staff had given one 220 € in one chat and 240 € in the other |

Not told again for each further message: only once an hour has gone by and nobody has
written to them. Another detail is always told, once they stop writing; the other number, once.

**Each number tells staff from itself.** The client (2026-12-17): *"cuando me escriben o de un WhatsApp o del otro, todo me llega a
este número... ¿Podrían llegarme a mi teléfono pero separado?, los del número 644307935 desde este número y los del otro desde el
otro"*. So staff have one chat with each number, with that number's requests only. The older number sends its own templates
through Odoo's WhatsApp composer (`odoo_channel.send_template`): they're registered in Odoo, on that number, with the same names and
the same bodies as the other's (`STAFF_NOTIFY_TEMPLATE`, `STAFF_NOTIFY_PHOTO_TEMPLATE`, `STAFF_EXTRA_PHOTO_TEMPLATE`). What Odoo would
send is read before it goes (its preview): if a field isn't where it should be, it isn't sent. While Meta hasn't approved one, or if Odoo
can't send it, the notice goes out from the number in `notify_via`, as before, and says which one the customer wrote to: "Cliente: Ana
(+34611222333) - escribió al 644 30 79 35". Nothing to change when a template is approved: the bot looks again every ten minutes. The
three were made in the client's Odoo on 2026-12-17; their status there says whether Meta has them yet.

WhatsApp only delivers free text to someone within 24 h of their last message
to the business number, so for production the notice needs an approved
**message template** (`STAFF_NOTIFY_TEMPLATE`). Create it in the 360dialog Hub
(WhatsApp Manager → Message templates) on each business number that should send
it: category **Utility**, language **Spanish (es)**, body exactly
`TEMPLATE_BODY` in `app/staff.py`. On SR Cleaner's number it's submitted as
`solicitud_presupuesto_2` (2026-11-12; the first version, `solicitud_presupuesto`,
said the bot stops answering the customer and was deleted while still pending) -
once Meta approves it, set `STAFF_NOTIFY_TEMPLATE=solicitud_presupuesto_2`:

```
Solicitud de presupuesto para revisar. El precio y la cita los dan ustedes; el bot sigue respondiendo las demás preguntas del cliente.

Cliente: {{1}}
Ciudad: {{2}}
Qué desea lavar: {{3}}
Para cuándo: {{4}}
Fotos: {{5}}
Precio sugerido: {{6}}
Revisar: {{7}}

Cuando ustedes le escriben, el bot deja de contestarle mientras le atienden. Al terminar con esta solicitud, escriban /bot en su chat.
```

Meta reviews it (usually minutes to a day) and charges a small fee per template
message. Template fields can't hold line breaks, so lists are joined with ";" and
long ones are cut to fit WhatsApp's 1024-character limit for the whole filled-in
message: the fixed text takes 358, a field shorter than its share of the rest
passes what it doesn't use to the others ("Para cuándo: Mañana" leaves room for
the item list), and only when the card still doesn't fit are the longest fields
cut with "…" - the full card is in the log. Without a template the notice goes as plain text: fine for testing
(the Sandbox only sends to your own phone, which has written to it), but not
delivered to a staff phone that hasn't written to the business number in the
last 24 h - WhatsApp reports that afterwards, and the bot logs it ("WhatsApp
couldn't deliver a message to ...: 131047 ..."). With `STAFF_NOTIFY_NUMBERS`
empty nobody is told, and the log warns about it.

The staff number has to be a different WhatsApp account from the business
number (the owner's personal number, say): a message from the business number
can't be sent to itself, and sent to our other business number, that number's
bot would answer it. The bot skips any of its own numbers in
`STAFF_NOTIFY_NUMBERS` and logs why. With Coexistence the notice also shows in
the business's WhatsApp Business App, as a message sent to that staff number -
never in the customer's chat. A staff number that writes to the business number
(a reply to the notice, say) is treated like any customer: "ok", "vale",
"gracias" get no answer, anything else does.

**Price requests are quote requests.** "Necesitamos presupuesto para limpieza
de sofá" / "¿qué precio tendría?" naming a service starts the intake - opened
with the questions to quote it (or the greeting first, if the message opens with one) - because
that's how the client's staff answer it in their real conversations: they
collect city, photo and details, then give the price. One that names no
service gets what to clean and where first (see "What a first message asks for" below).

**Reading replies.** What a reply *means* - a city? a detail? actually a
question? - is read by OpenAI (`ai_match.ai_extract`), the same classify-only
pattern as the FAQ fallback; with no API key (or if a call fails) local rules
take over (`intake.read_locally()`). Costs ~2 s per message. Since 2026-12-10
questions are read too, to spot someone looking for work or work for a specialist
(`main._first_look`), and then go to the FAQ - except a price request that names a
new service ("¿y cuánto costaría un colchón?"), which adds it to the quote.

**Other message types.** A photo or video answers the photo request; a
photo is also read (see "Reading the customer's photos"), and text sent with it
is read like a message. A photo out of the blue that shows one thing carries on from there
("¡Gracias! ¿En qué ciudad se encuentra?"), otherwise it gets "¡Gracias! ¿Qué
desea lavar? ¿En qué ciudad se encuentra?". A shared location
answers the city - sent first, it starts the request ("¡Gracias! ¿Qué desea
lavar?"). A voice note (any audio) gets, in the client's words (2026-12-08),
"Disculpe, en este momento no puedo escuchar mensajes de voz. / ¿Me podría llamar o
escribir, por favor?" (every line the bot writes uses "usted", like the
client's own wording). Reactions and
stickers get no reply, and neither does anything else that isn't a text, photo,
location or voice note - in particular the "unsupported" message (error 131051)
WhatsApp sends alongside an album of photos: it used to get "¿me lo podría
escribir?" after every album, which made no sense to the customer (client feedback,
2026-11-18). It's logged with its type. A greeting mid-intake picks up where it left off
instead of starting over. Each customer's messages are processed one at a
time (per-customer lock), so a photo sent while the AI is still reading the
previous text can't overtake it. An unfinished intake untouched for 24h is
dropped - a message after that starts a new one. Since 2026-12-15 it's kept for a week once
the customer has been reminded of it (see "The next day's reminder").

**Messages sent at once.** Customers often send several messages in a row - "Un
sofá", "En córdoba"; "Buenas noches", "Deseo limpiar un colchón"; an album of photos
- and WhatsApp delivers them one by one, seconds apart. Each is taken in as it comes,
but what we still need is asked once none has come for `REPLY_WAIT_SECONDS` (3): one
reply to all of them (`main._hold`). Before, "Un sofá" + "En córdoba" got "Muy bien.
¿En qué ciudad se encuentra? ¿Nos podría mandar una foto del sofá...?" - the city
already on its way - and then "Quedamos a la espera de la foto..." (client feedback,
2026-11-18); now it's "Muy bien. ¿Nos podría mandar una foto del sofá...?". The reply
opens with the greeting if the messages opened with one, else the first opener ("Muy
bien.", "¡Gracias!" for photos). An answer to a question in the run ("Hola" +
"¿Hacen factura?") goes straight away, opened with that greeting; what's still missing
then only comes if that answer didn't already ask it. Staff writing to the customer
meanwhile cancel the held reply. `REPLY_WAIT_SECONDS=0` replies to each message at once.

**Messages that cross our reply.** Some come further apart than that: in the client's
test, "Necesito el servicio de desinfección de chinches" and "he encontrado chinches
en mi casa" were sent 8 s apart, the reply to the first landed on her phone between
them, and the second got the same question again, opened with "De acuerdo." ("ha
repetido eso dos veces", 2026-11-26). A message the customer sent before our last
question reached them didn't answer it - it crossed it - so if what we still need is
that same question, nothing more is sent: it's already on its way. Something new in
it still gets what's still missing; a photo still gets its thanks. When it reached
them is WhatsApp's "delivered" status for that question's message
(`main._note_deliveries`); until that status comes, when it was sent. When they sent
theirs is the message's own timestamp (`main._crossed`). A reply that isn't the
answer after they had the question - "Depende del precio" - still gets "De acuerdo."
and the question.

**Several numbers asked together** ("¿Cuántos metros tiene su casa? ¿Cuántas
habitaciones tiene? ¿Y en cuántas...?"): the AI reads which is which. The local reader
(no AI - `intake._assign_numbers`) gives each number to the open question whose words
are around it in the same line or clause: "90 metros" the metres, "las he encontrado en
2" / "en una" the rooms with bedbugs, "3 habitaciones" - which fits both room questions
- the first asked (the house's). Numbers with nothing around them that tells ("90, 3,
2", "Tres y una") answer in the order asked when there are as many as are open, or the
last open question when only one is. A partial answer fills what it can and only the
rest is asked again ("Tiene 3 habitaciones" -> "¿En cuántas habitaciones ya ha
encontrado las chinches?") - it used to be ignored and both questions asked forever.
"un"/"una" before a word is the article ("es un piso"); a postal code or a phone isn't a
count. Numbers said before we ask ("tengo chinches, la casa tiene 70 metros y 2
habitaciones, las he visto en 1") are read the same way.

**Without the AI, a "when" has to say a time** (`budget.read_when_locally`): "La
semana que viene", "El viernes por la tarde mejor", "Cuando puedan, sin prisa" - not
"No, gracias" to "¿Tiene alguna otra pregunta?" while "¿Para cuándo...?" is still
pending (that's a goodbye), nor a question ("¿Ya tienen fecha?"), nor a lone "ya".

**Also fixed:** the price/time/method keyword set was written as 4-letter
stems and silently stopped matching when FAQ stemming changed (see the data
audit below). Keyword sets are now plain words stemmed at startup by the same
normaliser, so they can't drift again.

## Full FAQ data audit: ids, categories, ambiguity detection (390 entries)

A real customer asked *"¿El IVA está incluido en el presupuesto que me
dan?"* (an exact match for an `alfombras_moquetas.json` entry) and got the
"which service do you mean?" clarification instead of a direct answer.
Investigating this turned up three separate, confirmed bugs across the
whole 390-entry FAQ corpus - not just this one question:

**1. The 4-char stem truncation (added earlier to unify `limpieza`/
`limpiar`) was coincidentally merging unrelated words.** `justo` (just/
right-now) and `justificante` (receipt) both truncated to `"just"`;
`después` (after) and `desplazamiento` (travel fee) both truncated to
`"desp"`. That's what let a totally unrelated chinches question about
*travel fees* get treated as "the same question" as the alfombras IVA
question. Fixed by dropping the blanket truncation in favor of an explicit
4-entry alias map (`_STEM_ALIASES` in `app/faq.py`) covering only the
confirmed real pairs (`limpieza/limpiar`, `tratamiento/tratar`,
`garantía/garantizar`, `servicio/servir`) - nothing else gets merged, so no
more coincidental collisions from vocabulary this dataset hasn't used yet.

**2. Cross-topic ambiguity detection itself was too easily fooled by
shared boilerplate.** Even after fix #1, "¿está incluido en el
*presupuesto*?" alone was enough to flag the IVA question and the
travel-fee question as "the same question," purely because `incluido` and
`presupuesto` are generic words every financial FAQ question in this
dataset uses, regardless of topic. Replaced the plain fuzzy-ratio check
with IDF-weighted cosine similarity (`_build_idf`/`_tfidf_vector`/
`_cosine_similarity` in `app/faq.py`): a word used in nearly every
question (IDF ≈ 0) barely moves the score, a word used in only a couple
(like `iva`, `ascensor`, `justificante`) drives it. No new hand-curated
stopword list to maintain as the FAQ grows - it's computed fresh from
whatever's actually in `faq_data/` at startup. Threshold `0.48`, set just
above the real false-positive's score (0.462); re-running this across all
390 entries dropped flagged cross-topic pairs from 82 to 50, all of which
hold up under manual spot-checking as genuinely similar questions.

**3. 12 ids were duplicated across different topic files** (e.g.
`el-iva-esta-incluido-en-el` existed in both `alfombras_moquetas.json` and
`sofas.json`). Since `app/faq.py` builds one global `id → entry` dict at
startup, the alphabetically-later file silently won every collision. This
is a *second*, independent bug from #1/#2: whenever the OpenAI fallback
picked one of these ids from a topic-scoped candidate list,
`get_entry_by_id()` could return a **different topic's answer entirely** -
confirmed live (asking for an alfombras id returned the sofas entry).
One of the 12 collisions (`que-garantia-tengo-de-que-el`) wasn't even a
near-duplicate question - chinches' "is the technician qualified?" and
colchones' "will the mattress smell bad?" just happened to generate the
same slug from sharing their first few words. Fixed by appending a
topic suffix to all 25 affected entries across the 4 JSON files (e.g.
`el-iva-esta-incluido-en-el-alfombras` / `-sofas`), making every id
globally unique - zero collisions remain.

**Also found and fixed in passing:** two FAQ answers (alfombras and
chinches IVA entries) ended with a literal `"(Respuesta inteligente)"`
tag - looked like a leftover content-generation marker, and would have
been shown verbatim to a customer, directly undermining "customers
shouldn't know it's AI." Stripped from both.

**Follow-up (client decision): IVA and travel fee aren't service-specific
at all.** The client confirmed these two questions apply identically to
every service - there's no reason to ask "which service?" for them, and no
reason to maintain 3-4 slightly-different copies of the same policy
answer. Pulled both into `faq_data/general.json` (`topic: "general"`,
one shared answer each, covering every phrasing that used to be
duplicated per topic) and deleted the old per-topic copies from
`alfombras_moquetas.json`/`chinches.json`/`colchones.json`/`sofas.json`.
`find_entry()` already falls back to the full catalog when a topic-scoped
search finds nothing, so these now answer directly regardless of which
service (if any) is currently established - no matching changes needed.
One addition in `app/main.py`: answering a `general` entry no longer
overwrites an already-established topic (`entry["topic"] != _GENERAL_TOPIC`
guard before `set_topic()`), so asking about IVA mid-conversation about
chinches doesn't make the bot forget it's talking about chinches.

Alfombras' own "¿el servicio de recogida y entrega está incluido?" was
*not* merged in, even though it sounds adjacent - alfombras runs a
pickup/drop-off-to-warehouse model, not an on-site visit, so "is pickup
included" is a genuinely different question from "is the travel fee for
visiting my home included," not just a reworded duplicate.

**Follow-up #2: swept the rest of the catalog for the same pattern.**
Searched all 368 entries by topic/keyword cluster (payment methods,
invoicing, weekend/evening hours, liability insurance, in-house vs
subcontracted staff, booking lead time, cancellation policy, satisfaction
guarantee, official complaint forms) and compared the actual answer text
across topics, not just the question wording - 10 more clusters turned out
to be the same company-wide policy, just reworded per service (several
were already byte-identical in 3 of 4 files). Merged into `general.json`,
removing 27 per-topic duplicates in favor of 10 shared entries (368 total
now, down from 385). One deliberately **not** merged even though every
other topic agrees: alfombras' own weekend/evening-hours answer claims
full night/weekend availability "for offices and businesses" - a
meaningfully different policy than the Mon-Sat answer chinches/colchones/
sofas all give, so it stays topic-specific; a customer asking in generic
terms gets the Mon-Sat general answer, but asking in alfombras' own
context (or with alfombras' exact wording) still correctly gets alfombras'
more specific one. One other inconsistency surfaced and smoothed over
rather than silently picked: colchones' cancellation-notice answer said
"mínimo un día," sofas' said "unas horas" - merged to "con la mayor
antelación posible" (no specific, potentially wrong, number) rather than
guessing which one is the real policy - worth the client confirming the
actual notice period if it matters.

## No "talk to a human" button (client feedback: don't reveal it's a bot)

The "Hablar con alguien" handoff button is gated behind
`settings.enable_buttons` (`ENABLE_BUTTONS` in `.env`, default `false`). The
client's reasoning: a button that offers to connect you to a person is itself
a tell that whatever just replied wasn't one - directly works against
"customers shouldn't know it's AI". `_send_reply()` sends plain text while the
flag is off; flip it on to attach the button to every reply again, no other
code changes needed. (The old price/process quick-reply helpers, unused since
the intake flow replaced them, have been removed.)

## Greeting (client feedback: natural, not self-identifying, time-aware)

Replaced `"¡Hola! Soy el asistente virtual..."` with exactly the client's
own script: **"¡Hola! ¡Buenos días! ¿Qué desea lavar? ¿En qué ciudad se
encuentra?"** - no self-identification, no service bullet list, and no emojis
anywhere the bot speaks (second round of client feedback, `client_reference.json` → `wording`).
Since 2026-12-01 it's laid out as the client now writes it - "Buenos días," on its own line,
no "¡Hola!", then each question on its own line ("How a reply is laid out" above).
A returning customer whose city is already known isn't asked it again.
`intake.spain_salutation()` computes Buenos días/tardes/noches from Spain's
actual clock (`zoneinfo`, `Europe/Madrid` - handles the CET/CEST switch
automatically, no manual DST math) rather than guessing. Needs the `tzdata`
package on Windows (Linux/macOS ship IANA tz data already; added to
`requirements.txt` regardless so this doesn't depend on the OS).

## 0. Dev-only: test with the 360dialog Sandbox first (no client needed)

You don't need the client's numbers connected to start developing. 360dialog's
[Sandbox](https://docs.360dialog.com/docs/get-started/sandbox) gives you a
free test number and API key, no Embedded Signup required:

1. Message `+551146733492` with `START` (or open `https://wa.me/551146733492?text=START`) from your own phone → you get a Sandbox API key back.
2. Add it to `channels.json` (already done for you if you followed along — see below). Note the Sandbox uses a **different base URL** than production (`waba-sandbox.360dialog.io/v1` vs `waba-v2.360dialog.io`), set via `api_base_url` on that channel entry — everything else in the code is identical between Sandbox and real channels.
3. Point the Sandbox's webhook at your running bot (not a debug tool like Pipedream/RequestBin) once you're past just inspecting the payload shape:
   ```powershell
   curl -X POST https://waba-sandbox.360dialog.io/v1/configs/webhook `
     -H "D360-API-KEY: <your sandbox key>" `
     -H "Content-Type: application/json" `
     -d '{"url": "https://herman-doughtier-enzo.ngrok-free.dev/webhook/sandbox"}'
   ```
4. Message the Sandbox number again from your phone → should get an FAQ reply back, logged in your terminal.

**Sandbox limits to keep in mind:** max 200 messages total for the whole test (every request counts, including mark-as-read — that's why the `sandbox` entry in `channels.json` sets `"send_read_receipts": false`), and only one fixed recipient (whichever number sent `START`). Fine for proving the bot logic; move to a real channel before demoing to the client.

## 1. Set up 360dialog + Coexistence (per number)

Reference docs: [Coexistence overview](https://docs.360dialog.com/docs/resources/phone-numbers/coexistence) · [Coexistence onboarding](https://docs.360dialog.com/docs/hub/embedded-signup/coexistence-onboarding)

For **each** of the client's 2 numbers, in the 360dialog Hub:

1. **Add channel → Embedded Signup**, enter the phone number.
2. When asked, choose **"Yes, Business App"** (this is what makes it Coexistence instead of a plain migration).
3. Sign in with Facebook/Meta (required in the EU; some non-EU flows allow WhatsApp login instead) — pick the **Meta Business Portfolio** carefully, it can't be changed later.
4. On the phone that currently runs WhatsApp Business for that number: open the app (make sure it's updated), scan the QR code shown in the browser (or enter the code sent by WhatsApp).
5. Confirm the migration prompt on the phone. You'll be asked whether to sync existing chat history/contacts — enabling it is what triggers the one-time "history" webhook backfill this bot already ignores safely.
6. Once linked, 360dialog gives you a **D360 API key** for that channel — copy it.

Repeat for the second number. You'll end up with 2 API keys.

**Important Coexistence limits to tell the client up front** (confirmed in 360dialog's docs):
- The WhatsApp Business App must be opened at least **once every 13 days**, or the number drops out of Coexistence.
- No green-tick "Official Business Account" — that instead requires applying for **Meta Verified**.
- The **Calling API** isn't supported.
- Other linked companion devices (besides WhatsApp Web/Desktop for Windows and WearOS) get disconnected once Coexistence is enabled.

## 2. Configure the bot with both channels

```powershell
cd "F:\Ongoing\whatsapp Odoo\bot"
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
```

If you already have a `channels.json` from Sandbox testing (step 0), just **add** the two real entries to its `channels` array rather than overwriting it — the sandbox one can stay for regression-testing the bot logic even after the client's channels are live. Otherwise: `copy channels.example.json channels.json` and remove the sandbox entry.

Add one entry per number (production entries can omit `api_base_url` / `send_read_receipts` — they default to the right values):

```json
{
  "channels": [
    { "id": "a7f3c9-store-madrid", "label": "Madrid store", "d360_api_key": "<key 1>", "phone_number": "+34..." },
    { "id": "b1e8d2-store-valencia", "label": "Valencia store", "d360_api_key": "<key 2>", "phone_number": "+34..." }
  ]
}
```

Make `id` long and unguessable (it's part of the webhook URL and your main defense against randoms POSTing to it) — don't use anything like `"store-1"`. `channels.json` is gitignored; never commit real API keys.

**Leave `send_read_receipts` set to `false` for a newly connected number.** Learned the hard way: a brand-new WABA (no messaging quality history yet with Meta) hit `429 Too many requests for one number` the first time it tried to both mark a message read *and* send the reply back to back — two calls fired in immediate succession tripped its (very low, for new numbers) throughput limit, and the customer's reply silently failed to send. Revisit this once the number has some real send history and Meta's raised its limits — for now it's not worth the risk for a purely cosmetic feature (the blue double-check mark).

Edit `.env` if you want to change `HUMAN_PAUSE_MINUTES` (default 60), `REVIEW_PAUSE_DAYS` (default 14 - how long a completed request stays open with staff when the chat goes quiet), set who's told about new requests (`STAFF_NOTIFY_NUMBERS`, `STAFF_NOTIFY_TEMPLATE` - see "Staff are told"), turn off photo reading (`PHOTO_ANALYSIS=false`) or the next day's reminder to who hasn't sent what we asked for (`NEXT_DAY_REMINDER=false`), or set `WEBHOOK_SHARED_SECRET` (only useful if the Hub lets you attach a custom header per webhook — check when you get there).

## 3. Run the server

```powershell
uvicorn app.main:app --reload --port 8000
```

`http://localhost:8000/health` should return `{"status":"ok"}`.

## 4. Expose it and register 2 webhooks

For local dev, tunnel with [ngrok](https://ngrok.com/download). Use the free static dev domain so the webhook URL never changes between restarts:

```powershell
ngrok http --url=https://herman-doughtier-enzo.ngrok-free.dev 8000
```

Run it in a second terminal while uvicorn runs (step 3). The ngrok inspector at `http://127.0.0.1:4040` shows every incoming webhook request.

In the 360dialog Hub, for **each channel separately**, set its webhook URL to:

```
https://herman-doughtier-enzo.ngrok-free.dev/webhook/<that channel's id>
```

e.g. SR Cleaner: `https://herman-doughtier-enzo.ngrok-free.dev/webhook/srcleaner-e835258e9dd1de4c`, Sandbox: `.../webhook/sandbox`.

i.e. the Madrid channel points at `/webhook/a7f3c9-store-madrid`, Valencia at `/webhook/b1e8d2-store-valencia`. This is how the bot tells the two numbers apart — there's no shared/single webhook URL.

## 5. Test it

- Message either number from an external phone → should get the FAQ reply, logged in the terminal as `[channel-id] message from ... matched ...`.
- Reply manually to that same customer from the WhatsApp Business App → terminal logs `human agent messaged ... pausing bot for 60 min`.
- Message again from that customer within the pause window → terminal logs `staff replied to ... by hand recently - bot quiet`, and the bot stays silent so the human can keep handling it.
- Finish a quote request (city, photo, details) → after the closing ("A continuación le dejo la información de nuestro método de trabajo." / "Muchas gracias. En breve le daremos su presupuesto personalizado.") each `STAFF_NOTIFY_NUMBERS` phone gets "Solicitud de presupuesto para revisar..." with the card (terminal: `staff told about request ...`). Then write "gracias" (→ "¿Tiene alguna otra pregunta?"), an FAQ question (→ its answer), "gracias" again (→ a goodbye, not the question), "¿cuánto me costaría?" (→ "En breve le confirmaremos el precio."), the price from the Business App ("Serían 95 €" → terminal `staff sent ... the price (95 €)`), then "Sí, adelante" from the customer (→ `answered the price: accepted`), "también quiero limpiar un colchón" (→ its questions, then the same request updated and staff told again). Type `/bot` in that chat from the Business App to close the request.
- The pause is per customer, not per number: both numbers share one customer record, so pausing a customer on one number pauses them on the other too; other customers aren't affected.

## Customizing the FAQ

Edit the file for the right service in `faq_data/` (`chinches.json`,
`colchones.json`, `alfombras_moquetas.json`, `sofas.json`), or
`general.json` for a question that applies to every service (no "which
service?" clarification, ever - see above). The filename becomes the
entry's topic automatically:

```json
{ "id": "unique-id", "category": "...", "questions": ["a few phrasings"], "answer": "the reply" }
```

Keep `id` unique across *all* files, not just within one - `app/faq.py`
builds one global `id → entry` lookup at startup, and refuses to start
(`RuntimeError`, naming both files) if two entries anywhere in `faq_data/`
reuse the same id. This is enforced, not just a convention: a duplicate id
used to silently misroute the AI fallback to a different service's
answer - see the data audit above.

## Full-flow audit (2026-12-01)

Every flow was replayed - with the real AI and with the local rules - and the findings
fixed (the replays and their checks are kept with the work, outside the repository):

- **After the request:** a "no" or "sí" to "¿Tiene alguna otra pregunta?" isn't an
  answer to the price; an "ok" to the day staff gave isn't a new date step; a date asked
  days later, after a greeting, or while an item is being added is the date step, with
  the notice; a yes during staff's pause is answered also with the when known; a price
  question after the price gets the price; "Es muy caro" goes to staff; the date notice
  shows the whole range ("80-90 €").
- **The intake:** no question line twice in a row, at most twice in all, then to staff
  (above); "No lo sé" and "No tengo foto"; a wrong-item photo waits for the right one;
  "Quiero presupuesto", "Quería información", "¿Qué servicios hacen?" start the request
  ("¿Qué desea lavar? / ¿En qué ciudad se encuentra?"); a clear question no FAQ answer
  covers gets "Lo consultaremos y en breve le responderemos." (not "no le he entendido");
  one reply per burst ("Hola" + "Una consulta": "Buenos días, / Dígame."; "Gracias" +
  "Hasta luego": "A usted. Que tenga un buen día."); the customer's salutation over the
  clock's; a greeting in a photo's caption is returned; a shared location gives its town
  and postal code (Teruel is turned away) and its coordinates are kept; the AI's two
  entries of one service ("dos colchones, uno de 90 y otro de 135") are one item, both
  counted and noted; a province alone ("vivo en un pueblo de Málaga") gets the town
  question; photos asked for in plural for several items, and no "envíenos también
  alguna foto" once one came; the clarify question without the slash.
- **Without the AI** (no credit, expired key - it has happened): the local reader
  rules above (city, free text, yes/no, bedbug numbers, mattress sizes); and an FAQ
  answer only for a match that fits - a question sharing most of its words with the
  entry's, a statement only one matching both ways: "en dos", "La casa tiene 90 metros"
  or "Es grande" no longer get an unrelated answer (with staff: "De acuerdo, lo tendremos
  en cuenta.").

## Customers who come back (2026-12-08)

The client: *"muchos clientes a los dos o tres días te escriben para decirte que sí quieren el
servicio y no queda bien que le pregunte de nuevo qué quiere lavar"*. Before this, a customer
the bot had no record of who wrote "Hola, sí quiero el servicio" got "Disculpe, no le he
entendido bien", and "Buenas, quería el servicio" got "¿Qué desea lavar? / ¿En qué ciudad se
encuentra?" again. `app/returning.py` uses what the bot knows of a customer:

- **their earlier requests**: what was asked for, where, the price, their answer;
- **staff's messages by hand**: that staff wrote to them, and the last thing staff said
  (`staff_last`);
- **the conversation they had with us** (since 2026-12-10): see "What was said and sent before
  counts" below. Where it can be read, it decides; the rest of this section is for when it can't;
- **their contact in the client's Odoo**, looked up by phone with one call, at most once a
  week, and never holding the reply more than 4 s. A contact older than a day is a client
  from before. A contact Odoo's WhatsApp app made at their first message isn't. The city
  and street are kept only if the price sheet can place the town: 2,910 of the 3,127
  contacts with a city.

What the bot does with it:

| The customer writes | The bot |
|---|---|
| "Sí, quiero el servicio" / "Al final sí lo hacemos" / "Vale, adelante", with no request in the bot (they talked to staff by hand, or before the bot) | Opens a request for it (`origin: "chat"`, the items the message names, the place we know) and runs the date step: "Muy bien. / ¿Para cuándo lo necesitaría?". Staff get the date notice: "Qué desea lavar: lo que hablaron antes en el chat", "Precio: lo hablaron en el chat, el bot no lo tiene" |
| "¿Cuándo podrían venir?" from someone we know (staff wrote to them, or a client in Odoo) | "Vamos a revisar disponibilidad y en un momento le indicamos. / ¿Para cuándo lo necesitaría?" + notice. From anyone else it's what a first message asks: "¿Qué desea lavar? / ¿En qué ciudad se encuentra?" (until 2026-12-17 staff were told to give a date for nobody knew what) |
| "Sí" hours after staff priced it by hand ("Serían 90 €, ¿le parece bien?") | The date step; the price staff wrote is put on the request |
| "Vale, adelante" after staff gave the day by hand ("Le esperamos el martes") | Nothing: that "ok" is staff's to answer |
| "Vale, adelante" to a request whose price the bot never read (staff sent a voice note), days later | A yes to it: the date step. The notice says "el bot no lo tiene (sugerido: …)" |
| "Hola, sigo queriendo el servicio" after saying yes before and getting no day | The date step again, and staff are told again |
| "Buenas tardes" from a customer we know | "Buenas tardes, / Dígame." (not the intake questions). What they want comes next |
| A new request from a customer we know | No "¿En qué ciudad...?": it starts from the place of their last request, or of their Odoo contact. The card says "Sevilla (de su solicitud anterior)" / "(de su ficha de Odoo)" and the address. A place they say, or share, replaces it. A place we only knew never gets them turned away ("no damos servicio"): staff judge |

**Not taken as coming back:** a new customer's first messages ("Quería información",
"Quiero pedir cita", "Quiero limpiar un sofá", "¿Hacen factura?", a bare "Vale"). Also any chat staff are typing in
right now: that chat is theirs.

**How it decides:** the AI reads whether a message comes back to something already talked
about (`ya_hablado` in the follow-up reading), knowing what we know of the customer. A cheap
filter (`main._might_continue`) skips plain first-contact messages so they don't cost an AI
call. Without the AI, the local rules accept a yes said in words or a date request.

Checked by `tests/returning_customer_check.py` (18 scenarios, local rules). The same
scenarios pass with the real AI. In a check of 18 first messages, the AI kept all 10 new
customers new and recognised all 8 returning ones.

## Photos that don't serve, no photo, and "¿qué necesitáis saber?" (2026-12-09)

The client's notes on four chats from 2026-12-08, with screenshots:

1. *"Cuando el cliente diga que no puede mandar foto, en ciertos casos como alfombras se le da
   precio sin foto. Tendría que contestar que en breve se le dará su presupuesto."* "Son de lana
   pero enrolladas así que no puedo mandaros fotos" got "Quedamos a la espera de la foto". The
   no-photo check was a regex that didn't know "mandaros".
2. *"Igualmente debería decir en qué ciudad está, qué desea lavar."* "Hola, me gustaría tener un
   presupuesto" + "¿Qué necesitáis saber?" got "Disculpe, no le he entendido bien" and "Lo
   consultaremos". Detecting a request's start used a closed list of words ("tener" wasn't in it).
3. *"El cliente dijo dos sofás. Solo ha mandado una foto. Hay que preguntar si los dos sofás son
   iguales o no."*
4. *"…en la foto que ha mandado no se ve el sofá completo. Debe de pedir foto de los dos sofás y que
   se vea sofá completo para ver las dimensiones."*

**What changed:**

- **The photo reading says whether the photo serves.** For each item, the AI now reports how many
  of it the photo shows, and how many of those it sees whole: end to end, with nothing cut off by
  the frame and not so covered that its size or shape can't be told. Cushions or a blanket on it
  don't count against it. The AI also flags a photo that is too dark or blurry (`enteros`,
  `problema`). `intake.photo_need` turns that into what's still lacking for each item:

| What the photos show | The bot asks |
|---|---|
| one sofa, cut off or covered | nothing more: since 2026-12-12 the photo is taken as it is, and the card says "las fotos no lo muestran completo" |
| too dark / blurry | "¿Nos podría mandar otra foto del sofá con más luz, / más nítida, para ver bien el tejido y el nivel de suciedad?" |
| "dos sofás", one in the photos (whole or not) | "¿Los dos sofás son iguales?" A yes is enough (the card says "todos iguales"). A no gets "¿Nos podría mandar también una foto del otro sofá?" ("…de la otra alfombra", "…fotos de las otras cinco sillas") |
| something else (a mattress for the sofa) | as before: "Parece que nos ha enviado una foto de un colchón, pero…" |

  Since 2026-12-12 no photo has to show the item whole (see "Told once, and phoned when asked" below), and
  what they say after being asked for another counts too: see "Photos: what was told counts" below.
  A photo is asked for again **once**. One sent after that is taken as it is: staff judge it, and
  the card says what's lacking ("las fotos no lo muestran completo", "las fotos muestran 1 de 2;
  no son todos iguales"). "¿…son iguales?" is the yes/no detail `same` in `services.json`, and
  `unit_label` / `plural_label` word these questions. Photos the AI can't read count as before.
  The rule covers the five items that need a photo: sofa, armchair, chairs, mattress and rug.
- **"No puedo mandaros fotos", however it's put**, is read by the AI (`sin_foto`), with a wider
  regex as the fallback. The bot replies "De acuerdo." and asks only what's still missing (for a
  rug, the client's stains / urine question). With nothing missing, it says "Muchas gracias. En
  breve le daremos su presupuesto personalizado." Staff get it marked "sin foto".
- **A request for a quote that names nothing**, worded in any way: "Me gustaría tener un
  presupuesto", "¿Qué necesitáis saber?", "Me pasaron vuestro número, quería saber precios". The
  bot replies "Buenas noches, / ¿Qué desea lavar? / ¿En qué ciudad se encuentra?". Two messages sent
  together get one reply. Asked again after reading the questions, it says them again. Since
  2026-12-17 this is read before the FAQ is looked at: see "What a first message asks for" below.

Checked by `tests/photo_feedback_check.py` (12 scenarios, local rules, the AI's photo readings
faked). The client's four chats were also replayed with the real AI. The photos for that were cut
out of the screenshots, plus public sofa photos for the whole, dark and two-sofa cases.

## People looking for work, and work for a specialist (2026-12-10)

The client's notes on three chats of the older number, with screenshots:

1. *"Hay muchas personas que entran solicitando trabajo, a esas no hay que pedirle foto ni nada"*, and
   *"debe de contestar algo como: por favor nos remite su CV a info@srcleaner.com"*. "Por acá envío mi
   currículum…" got "Disculpe, no le he entendido bien", and the CV, a PDF, was taken for a photo of
   something to clean: "¡Gracias! / ¿Qué desea lavar?…". "Yo busca trabajo" got "De acuerdo.", and their
   next message "¿Qué desea lavar?" again.
2. *"Cuando lleguen peticiones de trabajos a realizar que no sea limpieza de tapicería, que indique algo
   así como: Disculpe le paso con un especialista para que le comente al respecto"*. "Limpiar 6 ventanas,
   los muebles de la cocina por fuera, el horno y la nevera" got only "Buenas tardes", and then "¿Qué desea
   lavar?".

**What the bot does now:**

| The customer writes | The bot |
|---|---|
| "Yo busca trabajo", "¿Necesitan personal?", a file named as a CV | "Por favor, remítanos su CV a info@srcleaner.com." Nothing is asked, no request is opened, and neither staff nor Odoo are told |
| more about the job within a day ("tengo experiencia", "¿cuánto pagan?", a photo) | Nothing: since 2026-12-12 the CV line is said once a day. If they ask for a cleaning, they're a customer like any other |
| "¿Limpian ventanas?", "6 ventanas, el horno y la nevera", "limpieza de oficina", "tapizar un sofá" | "Disculpe, le paso con un especialista para que le comente al respecto." Staff get the usual notice and Odoo note: "otro trabajo: 6 ventanas, el horno y la nevera", with no price |
| "un sofá y las ventanas" | The sofa's questions, then "Para lo demás, le paso con un especialista para que le comente al respecto." Staff are told of the windows at once. The sofa joins that request once it's complete, with its own suggested price |
| "¿Y limpian ventanas?" once staff have the sofa | The specialist line, and the windows are added to the request (or get their own, if staff had closed it). A price already sent still stands, and "Vale, adelante con el sofá" is a yes to it (`main._in_question`) |
| a PDF or other file that isn't a photo | It doesn't answer the photo question or start a request. "Disculpe, en este momento no puedo abrir el archivo." and what we still need, or "¿Me podría escribir qué necesita, por favor?". Staff see its name on the card. A photo sent as a file counts as a photo |

**What goes to a specialist:** any work without its own entry in `services.json`. Mattresses, rugs, moquetas,
end-of-works cleaning, bedbugs and solar panels aren't upholstery either, but the bot has their questions
and keeps asking them. Not for a specialist:

- cushions, a headboard or a pouf asked for along with a sofa or mattress: a note on that item;
- the windows of an end-of-works cleaning, or the curtains the bugs are in: part of that job
  (`whole_place` in `services.json`);
- a question the FAQ answers ("¿Los cojines también se limpian?"): the FAQ's answer. It has to be about
  that same thing: "¿Limpian locales comerciales?" isn't answered with the one about the sofas of a shop.

**Once a specialist has it**, the FAQ only answers general questions (payment, invoices) and those that name
a sofa, a mattress...; the rest is passed on. Where they are isn't asked, but if they say it, it's kept and
not asked when they add a sofa.

**How it decides:** the AI's reading of a message (`ai_match.ai_extract`) also says whether the person is
looking for work (`empleo`) and whether they ask for work that isn't ours (service `other`). Every message
is read for this first (`main._first_look`), and the intake uses the same reading, so it's one call.
Greetings, an "ok" and questions written as in the FAQ skip it. Without the AI, words decide
(`jobs.says_so`, `intake.other_work`). A file's contents are never read or sent to OpenAI: only its name
says whether it's a CV.

**Also fixed:** when the last photo and a question arrived together, the question was answered but the
complete request never went to staff.

Checked by `tests/job_and_other_work_check.py` (20 scenarios, local rules, the AI's readings faked) and
scenario 7 of `tests/odoo_number_check.py` (the screenshots, through Odoo). With the real AI, in four runs:
all 33 messages from people looking for work and all 32 asking for other work went the right way, and so did
326 of 332 readings of ordinary customers' messages that look like them (the other six offered a specialist
for a headboard, or for an unclear sentence about a renovation). None of the FAQ's 387 questions was taken
for either.

## What was said and sent before counts (2026-12-10)

The client, with two chats of the older number:

1. *"Este cliente me escribió en septiembre y le ha vuelto a pedir la foto, ¿cómo podríamos mejorar eso?"*,
   *"se lo ha pedido varias veces"*. They had sent the photo and got the price in September. Now they asked
   "Mañana podrías limpiar el sofá ??", and the bot started over.
2. *"Este igual, ayer hablé con él y le sigue escribiendo. Le debería de decir: en breve un comercial se pone en
   contacto (o algo así)"*.

**What the bot reads** (`app/history.py`):

- **The older number:** the customer's whole WhatsApp chat in Odoo, photos included, also from long before the
  bot (the last 80 messages; the reply never waits more than 8 s for it).
- **A 360dialog number:** WhatsApp gives no past messages, so the bot writes down what passes, theirs and staff's
  (`chat_log`, 400 days). If the same customer has a chat on the older number, it counts too.

Their message is then read with that conversation in front: by the AI (`ai_match.ai_read_in_chat`), or by local
rules without it. What they want decides the reply (`main._back_to_chat`):

| They want | The bot |
|---|---|
| done what they talked about: "¿Mañana podrías limpiar el sofá?" | "Vamos a revisar disponibilidad y en un momento le indicamos." Staff get the date notice with the item, where, the price and the day it was given, and the photos that are in the chat |
| something only the person dealing with them can answer: the quote they were given, their appointment, a complaint | "En breve un comercial se pondrá en contacto con usted." Staff are told. If nobody had answered them before: "Disculpe la espera. En breve un comercial…" |
| to say yes to the day staff proposed, or give the address staff asked for | "Muy bien. En breve se lo confirmaremos." Staff are told |
| to call off or put off what they had agreed | "Entendido. Muchas gracias por su respuesta." / "De acuerdo, quedamos a la espera." Staff are told |
| to go on with a quote left half-way | The questions go on from what they told and sent then: only what's missing is asked. The photos from then are read like new ones, and go to staff with the card |
| something else cleaned | A request like any other, without asking where they are |
| to ask something anyone could ask ("¿Hacen factura?") | The FAQ's answer |
| nothing: a thanks, an "ok" to what staff told them | A goodbye, or nothing |
| so far, only to say hello | "Buenos días, / Dígame." If it's our turn to answer them, the apology |

- **A photo they say they sent** ("Ya os la mandé", "Esa misma, la de arriba") isn't asked for again. The one in
  the chat is taken. If there's none, the request goes to staff: "dice que ya la envió: buscarla en el chat".
- **One job or two:** a month of silence separates them, but what they told, sent and were quoted the time before
  still counts when it's about the same thing.
- **`ODOO_STAFF_CHAT_DAYS`** (7) is how long after staff's last message a conversation still counts as going on
  with them. Until 2026-12-10 the bot stayed out of those chats, unless it had served the customer itself. Now
  only staff typing pauses it.

Checked by `tests/earlier_chat_check.py` (both numbers, against a fake Odoo). Some 1,800 real returns of the
older number were also replayed, on this PC and with the local rules only: no customer's message was sent to
OpenAI for testing. The AI was checked on invented chats.

## Photos: what was told counts (2026-12-10)

The client, on two chats where the bot asked for photo after photo: *"al inicio ya me dice la medida de la
alfombra, y luego más abajo el chat le vuelve a pedir más fotos con las medidas"*, *"las medidas ya están
arriba"*, *"con una foto que se vea el tipo de tejido de la alfombra, y si el cliente ya nos ha dicho las medidas,
no es necesario pedir más fotos"*, *"con eso ya se puede decir precio"*.

| What went wrong | Now |
|---|---|
| Every photo had to show the item whole, also when its size was known | With the size told in words (`size` in `services.json`: a rug's measurements, a mattress's width, a sofa's seats and chaise longue), any clear photo of it is enough. So it is for armchairs and chairs, whose price doesn't depend on their size |
| They answered our request for another photo in words ("¿Más fotos?", "está enrollada"), and the bot kept waiting for the photo | Another photo is asked for once at most. After that, what they say is enough: "Con esa foto es suficiente, disculpe." and the request goes to staff, with what the photos don't show on the card |
| "Quedamos a la espera de la foto…" after each message | Said once, and only while no photo has come |
| A size written another way was thrown away and asked again: "12 m2", "200 × 300", "3 metros de largo por 2 de ancho" (41 of some 310 sizes in the older number's chats) | One reader for all of them (`app/sizes.py`), and what the AI read is kept as it read it |
| A town by the name people use was thrown away, and where they are asked again: "Estoy en Jerez" is Jerez de la Frontera for the AI, and that wasn't in the message (11 of 27 invented ways of saying a place) | What has to be in the message is the customer's own words for it, which the AI quotes |
| "El jueves" + "Sobre las 12": staff were told only the hour | The day and what they add to it, and all the messages of the burst |
| In the middle of the questions, a message with a question mark was only read as a question: "Mide 2x3, ¿hacéis factura?" lost the size, and it was asked again | What a message tells is kept, whatever it asks |
| "No sé de qué material es" was taken as not knowing the size either, so a photo of the whole rug was wanted | "No sé" counts for what it names |
| Some FAQ answers ask for a photo or the measurements themselves ("Nos pasas las medidas (ancho por largo) y te damos presupuesto…") | During a request, the sentence is left out if they've given it (`faq.without_asking`) |
| "Déjelo" got the next question | It ends there: "Entendido. Muchas gracias por su respuesta.", and staff are told, who can still write to them |

Staff's own chats say the same: in the older number's history they asked for a second photo of none of 214 rugs,
33 mattresses, 19 armchairs and 14 chairs, and of 21 of 931 sofas. Until 2026-12-12 a cut-off photo still got another
asked for, once, when the size had to be seen in it. Now it never does (see "Told once, and phoned when asked").

**First messages.** Many customers arrive with a text the website or an advert wrote for them ("Hola SR CLEANER! He
visto vuestra web y quería información sobre el servicio de limpieza en Madrid. ¿Cómo funcionáis?", "Hola! Vi su
anuncio. Me gustaría tener mayor informacion sobre su servicio"). They get the greeting and what's missing: "¿Qué
desea lavar?", and where they are unless the text says it.

Checked by `tests/photo_feedback_check.py` (scenes 13 to 17) and `tests/told_once_check.py` (sizes in customers' words,
first messages, "de matrimonio", "¿limpiáis…?", towns by their everyday names, the day and what's added to it).

## Asked for the cleaning, asked once (2026-12-11)

Two more of the client's notes, on chats of 10 December:

1. *"Tendría que haber dicho en qué ciudad está, de qué medidas son las alfombras y de qué material. No sé por qué
   le ha dicho cómo se lava."* The customer had written "Necesito limpiar varias alfombras y quisiera saber si la
   limpieza se hace en el hogar o en sus instalaciones", and got the FAQ answer on how a rug is washed.
2. *"Solicita la foto varias veces cuando la foto la acaban de mandar."* A 3-seat sofa, and a photo that cut it
   off: the bot asked for another, then "Quedamos a la espera de la foto…". Staff: "Ya la vimos", and quoted it.

| What went wrong | Now |
|---|---|
| A request for the cleaning that also asked something was taken as a question only: the FAQ answered it, and nothing was asked | It's a request: a short answer, if the FAQ has one, then the questions in the same message ("¿En qué ciudad se encuentra?", the measurements, the material). Requests put as questions ("¿Me podríais limpiar una alfombra?") get "Sí." and the questions |
| No FAQ answer says where the cleaning is done, so the nearest one (how a rug is washed) was sent | Four new entries say it: rugs are picked up, washed at the client's premises and brought back; sofas, armchairs, chairs and mattresses are cleaned at home. They're additions: no existing answer was changed. Their example questions all carry a word about the place (domicilio, instalaciones, hogar, nave), so that "¿Van a recoger la alfombra?" about a pickup already agreed still goes to staff |
| A cut-off photo of a sofa whose seats were told was asked for again | With the size told (a sofa's seats, a rug's measurements, a mattress's width), any clear photo will do. Staff get "en las fotos solo se ve completo 1 de 2" when the photos show fewer whole than there are |
| Rugs listed in one message ("una de 180 x 220, otra redonda de 120 de diámetro y otra de 200 x 290"), or one per message, kept only one size | Each one's size is kept. The card says "3 x alfombra: 180 x 220; 120 de diametro; 200 x 290", and the suggested price counts them all as the first, with a note to check |
| With the AI, three rugs listed and then "Son de lana", or "No" to the stains, sometimes became five rugs, or "todos iguales" | With each answer the AI writes back what it already knows, sometimes spelled another way. Once the rugs are listed, only a message that gives a size or how many changes the list, or whether they're alike once that's known. What else the message says goes for all of them |
| "¿Cuánto era?" once staff had sent the price got how sofas are priced (with the AI) or "Lo consultaremos…" (without it): only "¿Cuánto me costaría?" and the like were taken as asking for the price | Asked how much it was ("¿Cuánto era?", "¿Cuánto me dijisteis?", "¿Cuánto le debo?"): "El precio que le indicamos es de 135 €." - before staff send it, "En breve le confirmaremos el precio." |
| With the AI, a bare "No" to the stains and urine questions was now and then read as the rugs again and nothing else (2 readings in 10): the bot said "De acuerdo." and waited, and staff never got the request | A reply to the question just asked is also read by the bot's own rules, as without the AI: an answer the AI leaves out still counts. A reply the AI reads as something else (no photo, a question, giving up) isn't taken as an answer |
| With the AI, "Necesito limpiar varias alfombras y quisiera saber…" sometimes got "¿Nos podría mandar una foto de la alfombra…?": the AI's reading had left the rugs out | Rugs named in so many words count as more than one when the words say so, whatever the AI's reading leaves out: "una foto de las alfombras" |
| With the AI, "¿Me podríais limpiar un colchón?" got the questions without the "Sí." ("¿…una alfombra?" got it): the AI didn't read it as asking whether we do it | Asking whether we can clean something it names ("¿Me podríais limpiar…?") gets "Sí." and the questions, as without the AI. "¿Mañana podríais venir a limpiarlo?" names nothing: it asks for a day |
| A rug's material and size told in words still got a photo asked for | Told what it's made of, a rug is priced without a photo, as the client does. Sent a photo of it, the material isn't asked |
| "¿Cuánto costaría?" in the middle of the questions got only the next question | "En cuanto nos lo diga, le daremos el precio." with what's missing |
| A question no FAQ answers ("¿Tenéis tienda física?") got no answer | "Lo consultaremos y en breve le responderemos.", and staff see it in the chat |
| A label photo with "para que vean el material", everything asked twice already: the bot went on waiting | With nothing left to ask and no photo on its way, the request goes to staff |
| A district for "¿ciudad o pueblo?" ("En el Palo") was taken for a town and asked about again | A district is in the city. Staff get its name |
| Without the AI: "Málaga, medida 195*133" lost the size, "Son los tres iguales" and "Mancha como tal no tiene" weren't understood, "Serían 90 €" was read as a 90 cm mattress | Each read for what it says |

Some 1,790 real returns of the older number were replayed again, on this PC with the local rules only. Five answers
had been taken over by the new FAQ entries: "Solo quería saber si van a recoger la alfombra" was told where rugs are
washed, and "¿Cuánto llevan por limpiar un colchón?" that mattresses are cleaned at home. Those go to staff again, and
"¿cuánto llevan…?" and "¿qué me cobraríais?" are now read as price questions. A "¿Cuándo podrías venir a limpiar…?"
no longer gets "Sí.".

Checked by `tests/told_once_check.py` (part 8: the first chat, rug lists, prices, an unanswered question, requests put
as questions, a district; part 10: a rug list as the AI reads it back; part 11: what the AI's reading left out, "No",
"varias alfombras" and the "Sí." of "¿Me podríais limpiar un colchón?"), `tests/photo_feedback_check.py` (the
cut-off sofa, the rugs with their material told) and `tests/earlier_chat_check.py` (part 18: the price asked again).

## Told once, and phoned when asked (2026-12-12)

The client's notes on four chats of the older number, with screenshots:

1. *"Vuelve a pedir la foto cuando ya la ha mandado."* A sofa, nothing said of its size, and a photo the AI judged not
   whole: "¡Gracias! / ¿Nos podría mandar otra foto donde se vea el sofá completo…?". The customer: "Se ve entero en
   la que os envié".
2. *"Repite el mismo texto."* After the FAQ answer on dog urine, the customer added that the stain comes off but the
   smell stays, and got the same answer again.
3. *"Repite dos veces."* Someone looking for work asked two questions and sent three photos: "Por favor, remítanos su
   CV…", and four seconds later "Muchas gracias. Las solicitudes de empleo las atendemos por correo…".
4. *"Cuando diga algo así de si podemos llamarlo, le tendría que contestar: buenos días, en breve un comercial le
   llamará."* "Me pueden llamar?" had got "Lo consultaremos y en breve le responderemos.", and "¿Qué tienen que
   consultar?" then got "¿Qué desea lavar?".

| What went wrong | Now |
|---|---|
| A photo the AI judged not whole (cut off by the frame, partly covered) was asked for again whenever the size had to be seen in it | Any photo of the item is enough, whole or not: it isn't asked for again. Staff judge it, and the card says "las fotos no lo muestran completo". This replaces the client's note of 8 December ("que se vea sofá completo para ver las dimensiones"), which their notes of 10, 11 and 12 December went against. With several items, "¿Los dos sofás son iguales?" and a photo of the others are asked as before. Only a photo too dark or blurry to see the item is asked for again, once: "¿Nos podría mandar otra foto del sofá con más luz, para ver bien el tejido y el nivel de suciedad?" |
| Found in the runs with the real AI: when a photo cut the sofa off, the AI sometimes couldn't tell the seats or the chaise longue, so the bot asked; "Se ve entero en la que os envié" then got "De acuerdo." and the request waited | Pointing to the photo they sent ("se ve en la foto", "en la que os envié") answers what we asked of it: it isn't asked again, the card says "tiene chaise longue: ver en la foto", and the request goes to staff. Only for what a photo can show (`from_photo` in `services.json`) |
| An FAQ answer could go out twice in a row: to a question, and to what the customer added to it | An FAQ answer goes out once per occasion (6 hours). A message it would answer again is handled as one no answer covers: a question gets "Lo consultaremos y en breve le responderemos." and staff are told. With the request with staff it gets "De acuerdo, lo tendremos en cuenta."; in the middle of the questions, "De acuerdo." and what's missing; with nothing going on, "En breve un comercial se pondrá en contacto con usted." and staff are told |
| The CV line was said again, in other words, to every further message from someone looking for work | It's said once a day. What they send after it (the CV, photos, "¿lo han recibido?") gets no reply; staff see it in the chat |
| "¿Me pueden llamar?" got "Lo consultaremos…", or the questions | Asked to phone them ("¿Me pueden llamar?", "Llámenme", "Prefiero una llamada", "para hablarlo por teléfono"), the bot replies with their greeting and "En breve un comercial le llamará.", with nothing asked after it. Staff get "Un cliente pide que le llamen por teléfono…" and what's known of the job (`staff.CALL`). Asked again right away, nothing more is said. "No me llamen", "Me han llamado" and "Me llamo…" aren't requests (`intake.asks_for_call`) |

Checked by `tests/photo_feedback_check.py` (scenes 7, 8, 9, 14 and 15; 14 also has the photo pointed to),
`tests/job_and_other_work_check.py` (scene 4b: the screenshot), `tests/told_once_check.py` (part 12: an FAQ answer once;
part 13: calls) and `tests/earlier_chat_check.py` (part 3: "Prefiero que me llamen"). With the real AI (gpt-6-luna for
messages, gpt-6.1-sol for photos), invented chats like the four, with public photos, each run at least twice: the cut-off
sofa was never asked for again (6 runs: in 2 the request went straight to staff; in 4 the AI couldn't see the seats or
the chaise longue and the bot asked - in the first of those "se ve en la foto" left it waiting, the row above; in the 3
since, it went on to staff), the dark photo got the one request with more light, the CV line went out once to two
questions and three photos, and "¿Pueden llamarme?" got "En breve un comercial le llamará.".

## A sofa and no photo of it (2026-12-15)

The client's note on a chat of 14 December, and their text for it: a customer with a sofa couldn't send a photo just then
and asked whether an approximate quote was possible. The bot answered with the method text and "En breve le daremos su
presupuesto personalizado.", with nothing to price it by, and staff had to ask by hand. *"Si no tiene foto, hay que
preguntar de qué color es, cuántos asientos tiene, y nivel de suciedad."* For sofas only, word for word:

> Para darle un presupuesto aproximado nos indica por favor:
> - Número de asientos del sofá
> - De qué color es
> - Nivel de suciedad que presenta
>
> Con dicha información le daremos un presupuesto aproximado.

| The customer | The bot |
|---|---|
| Says they've no photo of the sofa, or can't send it now, with or without asking for an approximate quote | The list, instead of the photo question and of "¿Cuántas plazas tiene el sofá y tiene chaise longue?". Only what they haven't told: after "un sofá de 3 plazas", the colour and the dirt |
| Says so in the first message, or before naming the sofa ("No tengo foto pero quiero un presupuesto aproximado") | The same, once they've said it's a sofa: the photo isn't asked for. This goes for every item: "no tengo foto" in the first message used to be missed |
| Asks for an approximate price when the photo was asked for and hasn't come, also if they'd said it would ("Luego te la mando") | The list. "Luego te la mando" alone is still waited for, and so is the photo of any other item |
| Answers part of it | The rest, in its own words ("¿De qué color es el sofá?"), once. What they say they don't know isn't asked again. Still not answered, the request goes to staff with that noted |
| Sends the photo after all | What it shows counts as always, and the closing is the usual one |
| Has a sofa and something else, and no photo of one of them ("Del sofá no tengo foto") | Only that one goes without its photo; the other's is still waited for |

The request then closes with the method text and "En breve le daremos un presupuesto aproximado.". The card says "sin foto -
presupuesto aproximado, con lo que dice el cliente". The chaise longue isn't on the client's list, so it isn't asked; if
the customer doesn't mention it, the card says it's missing, as the price table has one price with it and one without.

The list is data (`without_photo` on the sofa in `services.json`, checked when the bot starts), so another item can get its
own without code. `intake.without_photo` says when it applies, `intake.asks_approximate` what counts as asking for an
approximate price ("aprox", "orientativo", "más o menos cuánto…", not "mide aproximadamente 2 metros"). Without the AI, the
sofa's colour and dirt are read from their answer by the words for them in `services.json` (`answer`, `said_as`), and "hace 5
años" is no longer taken for a number of seats.

**Found on the way, and fixed:**

- "De la alfombra no le puedo enseñar fotos" took the rug out of the request. Any "no" after an item was read as not wanting
  it, with the AI on too, so "el sofá no sé cuánto mide" did the same. `services.declined` now knows what declining looks like
  ("el sofá no", "no hace falta", "no lo quiero"). Over the older number's 1,403 customer messages, only that one is read
  differently now.
- "No dispongo de fotos ahora pero me gustaría un precio orientativo" as a first message got "¿sobre qué es su pregunta:
  sofás y sillas, colchones…?", and then an FAQ answer ending in "…en cuanto nos envíes una foto". It now gets "¿Qué desea
  lavar? / ¿En qué ciudad se encuentra?", like any request.
- The card said "nivel de suciedad (ver foto)" with no photo to see. It now says "sin indicar".

Checked by `tests/no_photo_check.py` (78 checks, local rules, the photo readings faked); its scenes on the new behaviour
fail on the code before this change. With the real AI (gpt-6-luna for messages, gpt-6.1-sol for photos), 20 invented chats,
two of them with public photos of a sofa and one of a mattress, were run twice each, and the bot's replies were the same in
both runs.

## The next day's reminder (2026-12-15)

The client: *"A personas que solicitan información, pero luego no te mandan la información completa: no te mandan las
medidas, la foto, o simplemente clican y ya no te dicen nada más... se le podría poner un recordatorio al día siguiente
que le diga: Buenos días / Buenas tardes, quedamos a la espera de la información solicitada para poderle brindar su
presupuesto personalizado."* It now goes out once per request, from the number the customer wrote to:

> Buenos días,
> Quedamos a la espera de la información solicitada para poderle brindar su presupuesto personalizado.

**When.** The next day, 23 hours after their last message and between 8:00 and 20:00 in Spain: who wrote at 17:00 gets it at
16:00, who wrote at 8:30 gets it at 8:00, who wrote at 22:00 gets it at 20:00. It can't be later: WhatsApp delivers what a
business writes in its own words only within 24 hours of the customer's last message. After that it takes an approved
template, and there's none with this text. So who writes between midnight and 8:10 is reminded at 20:00 that same
day, and who writes on a Saturday, on Sunday. And it isn't earlier (first thing in the morning, say) because of those who
answer "mañana se la mando, con luz del día": they're given the time to.

| The customer | Reminded? |
|---|---|
| Only clicked (the ad's "Hola! Vi su anuncio. Me gustaría tener mayor información sobre su servicio"), or wrote "Hola, me interesa", and nothing more | Yes |
| Told us part of it: the photo, the measurements, the city... are missing | Yes, also for something they're adding to a request staff already have |
| Got an FAQ answer that asks for a photo or the measurements, or "¿sobre qué es su pregunta…?" | Yes. What they send then is taken as a request for a quote |
| Has sent everything, was told someone will write or call, or has staff writing to them by hand | No: it's our turn |
| Told us no ("No, gracias", "Ya he encontrado a otro", "Me he equivocado de número", "Era solo curiosidad"), is looking for work, or lives where we don't go | No |
| Asked something and got the answer, and nothing was asked of them | No |
| Says they'll send it some other day ("El lunes te mando la foto", "Cuando vuelva de viaje…") | No |

What they write to it is read knowing what it answers, for a week (an unfinished request otherwise closes after a day with no
messages):

| They write | The bot |
|---|---|
| What was missing | Goes on from what they'd told, as always |
| "¿Qué información?", "¿De qué presupuesto?", "Sí", "Dígame" | Asks for everything that's missing - the photo as the first time, not "Quedamos a la espera de la foto…" again |
| "¿Quién es?" | "Somos SR Cleaner.", and the same |
| "Luego te la mando", "Ahora no puedo", "Lo estoy pensando" | "De acuerdo.", and asks for nothing |
| "No, gracias", "De momento no", "No me escriban más", "Se ha equivocado de número" | "Entendido. Muchas gracias por su respuesta.", and staff are told if there was a request |

"Lo necesito para mañana", said the day before, isn't passed on as the date any more: it's asked again once they have the price.

How it works (`app/reminder.py`): every minute the bot looks at who has written in the last 24 hours, and `_to_remind` in
`app/main.py` decides whether it's their turn. A reminder that isn't accepted is tried again ten minutes later, while there's
time - not one that got no answer, which may have gone out. If the bot was stopped when it was due, it goes out once it's
running, up to ten minutes before the 24 hours are over and never at night. A reaction (👍) doesn't count as their last
message. `NEXT_DAY_REMINDER=false` in `.env` turns it off. On the 360dialog number a reminder is one more service message,
charged as any other reply of the bot ([360dialog's prices](https://docs.360dialog.com/docs/get-started/pricing): the first
1,000 of each number are free every month).

**Found on the way, and fixed:**

- A first message that names nothing to clean could miss the two questions, and so there was nothing to remind them of:
  "Hola, he visto su anuncio y me interesa" and "Vengo de la web" got "Disculpe, no le he entendido bien.", "Quiero contratar
  sus servicios" got "¿Para cuándo lo necesitaría?" and "Hola, ¿cómo funciona?" got "Lo consultaremos…". They all get "¿Qué
  desea lavar? / ¿En qué ciudad se encuentra?" now.
- "No, gracias", "Me he equivocado de número" and "Era solo curiosidad" to our questions got "Quedamos a la espera de la
  foto…". They now get "Entendido. Muchas gracias por su respuesta." (`intake.turns_down`). "No, gracias" to "¿Tiene algún tipo
  de mancha…?" is still the answer to that.
- "¿Hacen presupuestos enviando fotos por WhatsApp?" gets "¿sobre qué es su pregunta: sofás y sillas, colchones…?", and "Para
  un sofá" then got "Disculpe, no le he entendido bien." when the FAQ had nothing on it. It now starts the request, with the
  city and the photo.
- An FAQ answer could ask for the photo ("Con las medidas aproximadas y una foto… te damos precio cerrado al momento.") and the
  questions after it ask for it again. It's asked for once now, in the questions (`_with_resume`).

Checked by `tests/reminder_check.py` (169 checks on both numbers, local rules, Odoo and 360dialog faked). With the real AI
(gpt-6-luna for messages, gpt-6.1-sol for photos), some 130 invented chats were run twice, three of them with public photos.
What they showed to be wrong was fixed and run again.

## What a first message asks for (2026-12-17)

The client's note on two chats of that day, both opened by the text one of their adverts writes for the customer - "Hola, Sr.
Cleaner. Quiero consultar disponibilidad y presupuesto para una limpieza a domicilio" - and answered with what the FAQ says of
travel costs: *"No ha contestado bien. No ha preguntado que desea lavar . En q ciudad esta"*.

**Why it happened:** three things at once.

- A request that names nothing to clean was told by its words: all of them had to be in a list, and "disponibilidad" wasn't.
- The FAQ was looked at before asking whether the message was a request. The AI had read the message rightly, and the code
  didn't use it at that point.
- The FAQ's local match compares letters. 75 in 100 of them were those of "¿El desplazamiento está incluido…?", which was enough
  to send its answer with no other check.

**Now** what such a message asks for is read by the AI (`ai_match.ai_read_opening`, `intake.Opening`), before the FAQ:

| The message, naming nothing to clean | The bot |
|---|---|
| Asks for a quote, prices, an appointment, availability, information or "una limpieza", however it's worded, or what we clean ("¿Qué limpiáis?") | "Buenos días, / ¿Qué desea lavar? / ¿En qué ciudad se encuentra?" |
| ... and says where, when, or that there's no photo | The same without what it tells, which is kept |
| ... and asks something concrete ("¿hacéis factura?") | The FAQ's answer and the questions. With none, "Lo consultaremos y en breve le responderemos.", staff are told, and the questions. If the answer depends on what they want cleaned, it's given once they say it |
| Only asks something concrete | The FAQ, as before |
| Only says that a question is coming ("Una consulta", "¿Os puedo preguntar algo?") | "Dígame." |
| Asks for it again without answering | "En cuanto nos lo diga, le daremos el precio.", or "De acuerdo. / ¿Qué desea lavar?" |

What has its own reply keeps it: something we clean named, work for a specialist, people looking for work, "¿me pueden llamar?",
"¿Trabajáis en Coín?".

**Someone who has written before** and sends such a text (`main._asked_anew`):

| What there was | The bot |
|---|---|
| Nothing to go back to, or over a month ago; or they say it's another ("quiero presupuesto para otra limpieza") | The questions; the place isn't asked if it's known. But the photo staff asked them for is that quote's, however long ago: "Les envío un vídeo para que me hagan presupuesto", 52 days after "Necesitamos foto de cómo está", gets "¡Gracias! En breve un comercial se pondrá en contacto con usted." and staff are told |
| Our questions, half answered | Goes on from there |
| A request staff haven't priced yet | "Ya tenemos su solicitud. En breve le daremos su presupuesto personalizado."; with nobody having written to them for an hour, "Disculpe la espera. En breve un comercial se pondrá en contacto con usted." and staff are told (see also "One customer, two numbers" below) |
| A price, less than a month ago | "En breve un comercial se pondrá en contacto con usted." and staff are told. Until now an advert's text was taken as a yes to the price ("¿Para cuándo lo necesitaría?") |

"Sí, quiero el servicio", "¿cuándo podríais venir?" and "¿cuánto me costaba?" are still about what they have with us.

**When the AI can't be reached**, the words decide (`intake.opening_from_words`): what's plainly a request gets the questions
before the FAQ is looked at; what may be one, only if the FAQ has nothing on it.

Also found on the way:

- "¿Trabajáis a domicilio?" and other questions close in letters to an entry got that entry's answer unchecked. See "AI fallback
  matching" above: only the FAQ's own questions, word for word, are answered without asking the AI.
- "¿Cuándo podríais venir?", "Quiero pedir cita" or "¿Tenéis hueco mañana?" from someone new got "Vamos a revisar disponibilidad…",
  and staff a notice to give a date for nobody knew what. They get the two questions.
- An answer written for one service went out to someone who hadn't named any: "¿Cuánto tarda en secarse?" got a mattress's, because
  the AI took the service from the answer itself. It now has to copy the words that name it (`lo_nombra` in `ai_match.ai_answers`).
- The same item said twice counted twice: "Quiero limpiar un sofá de 3 plazas" sent again was two sofas, at double the price. Only
  "otro", "también" or another size is one more (`intake.Extraction.anew`).
- "Perdón, es en Marbella" after a postal code kept the old code with the new town, and its tariff. The place they say now replaces
  the old one whole.
- A photo of a sofa and an armchair gets "¿Qué desea lavar?"; "los dos", "todo" or "lo de la foto" is understood now (the AI is told
  what the photo shows).
- "¿Qué más limpiáis?", with a sofa under way, got "Sí." one time in two: the AI read the sofa back with it, as if they asked whether we
  clean sofas. What we know already isn't in a message that doesn't name it (`intake.extraction_from_ai` `known`).

And in their real chats - first messages, and customers coming back - replayed with the local rules before and after (2026-12-18):

- What they named earlier in the same burst is what a question right after it is about: "Ya habéis terminado con el sofá, gracias" +
  "¿Cuánto tarda en secarse?" gets the sofa's answer, also with the AI. It got "¿sobre qué es su pregunta: sofás y sillas...?", and
  "Quería confirmar que os llegaron las alfombras" + "¿Y cuándo estarían de vuelta?", without the AI, how to turn a sofa's cushions over.
- "¿Hacéis limpieza de sofás?" and "Quería saber si limpiáis sofás" get "Sí." and the sofa's questions. Not when they ask for a day
  ("¿Limpiáis sofás este fin de semana?": staff give days, `intake.asks_for_a_day`) or about a material or treatment ("¿Laváis alfombras
  de seda?": the FAQ's).
- Someone who already has an appointment ("Tengo cita mañana", "¿Podéis pasar a cobrar?") gets "En breve un comercial se pondrá en
  contacto con usted." and staff one notice with all they sent; what they add after it, "De acuerdo, lo tendremos en cuenta.".
- An awning or other specialist's work, also in the middle of the questions ("uno de mis toldos"), gets the specialist's line once.
  "Para un toldo, ¿cómo hacemos para una visita?" got how to book the bedbug treatment.
- "Quería saber más información sobre sus servicios, tengo una alfombra" is a request: the rug's questions, not the minimum fee.
- A question asked before they say what it's for isn't lost: "¿Hay que estar en casa? Es un sofá de 3 plazas" gets "Lo consultaremos y
  en breve le responderemos.", staff are told, and the sofa's questions follow.
- "Quiero limpiar mi sofá. ¿Tenéis disponibilidad?", sent together, gets the sofa's questions; asked after them, it's staff's.
  "Me gustaría contratar un servicio" isn't a yes to a price nobody gave.
- "¿Hablo con SR Cleaner?" gets "Dígame.", and staff aren't told.
- "La Costa del Sol" isn't a price ("cuesta"), "Facebook", "Google" or "Ikea" aren't towns, and a "/" ends one.
- "¿Vais a domicilio?" gets where we clean (its wordings added to the FAQ entry, the answer unchanged). "¿Cuándo podríais venir?" in the
  middle of the questions is staff's, not how far ahead to book. Without the AI, a price asked only fits an FAQ question about a price.

Checked by `tests/first_message_check.py` (131 checks: the AI's answers faked, and local rules alone). With the real AI
(gpt-6-luna), 258 invented first messages were run before and after the change. Of the 131 that ask for a quote or information
without naming anything, 62 got the questions before; now all do (two runs) but the one from Cuenca, where there's no service, which is
told so. Another 130, written without seeing the code, and the conversations of the earlier changes were run twice as well and read one
by one. What still varies from one run to the next: a question about how we work that names no service ("¿Le mandáis un aviso el día
antes?") gets its answer, or "¿sobre qué es su pregunta: sofás y sillas, colchones...?" first.

## One customer, two numbers (2026-12-17)

The client, with a screenshot of the new number: *"aquí ha contestado mal"*. Someone had sent their request to the older number minutes
before, wrote to the new one that they needed their sofa cleaned, and got how sofas are priced.

A customer is one, whichever number they write to: what they've told us, sent us and asked for counts on both. What *we've* said isn't in
the other chat, though, so there it's asked and answered as to anyone (`Conversation.on_another_number`).

| On the other number | The bot |
|---|---|
| They ask for what staff already have ("Necesito limpiar mi sofá", an advert's text), or only greet us | "Ya tenemos su solicitud. En breve le daremos su presupuesto personalizado." Nothing is asked. Staff are told, once, that it's the same person (`staff.SAME`) |
| ... with nobody having written to them for an hour | "Disculpe la espera. En breve un comercial se pondrá en contacto con usted.", and staff are told (the first time, that it's the same person) |
| ... and staff have given them a price | "En breve un comercial se pondrá en contacto con usted.", and staff are told. Only a greeting gets "Dígame." |
| They were half-way through our questions | They go on: only what's missing is asked |
| They tell something else of the request ("Es de 4 plazas") | "De acuerdo, lo tendremos en cuenta." It goes on the request, to staff and to Odoo |
| They ask for something more ("también un colchón") | It's added to the request |
| They ask a question | The FAQ's answer |

What they write on one number right after the other doesn't mix: each reply goes out on the number it answers. Who asks for the same
again on the same number gets the same answer ("Ya tenemos su solicitud..."); staff, who have it there, aren't told again.

Checked by `tests/two_numbers_check.py` (both numbers, Odoo and 360dialog faked), and with the real AI on invented chats.

## Where they are, however they put it (2026-12-21)

The client, with a screenshot of the new number: *"Aquí falla. El cliente dice tomares pueblo de Sevilla y el pregunta por el
pueblo"*. The customer had said "Sevilla", was asked "¿Usted se encuentra en la ciudad o en algún pueblo?", answered "Tomares- pueblo
de Sevilla", and got "¿En qué pueblo se encuentra?". The AI couldn't be asked that day (its key had expired), and the local rules saw
a town only as all of a message, a part of it between commas, or after "en"/"de": "de Sevilla" was the place, "pueblo" the answer.

Now every town of `config/locations.json` that the message names counts, wherever it is (`locations.places_named`), and the one that
says best where they are wins (`intake._named_town`):

| They write | Where they are |
|---|---|
| "Tomares- pueblo de Sevilla", "Tomares pueblo de Sevilla", "Sevilla dos hermanas", "En Huelva. Isla Cristina" | the town, not the province or its capital |
| "Alhaurín de la Torre - pueblo de Málaga" | Alhaurín de la Torre, not the "La Torre" in it (a town in Ávila) |
| "Vivo en un pueblo que se llama Bormujos", after "Sevilla" | Bormujos |
| "En un pueblo", "Un pueblo de Sevilla" | asked which one, as before |
| "Sevilla capital, al lado de Tomares" | the city itself |
| "Le paso la foto", "Una alfombra blanca, estoy en Murcia", "Tengo dos hermanas en Sevilla" | not El Paso, Blanca or Dos Hermanas |
| "La Moraleja", "Vivo en la Alameda, Sevilla" | not Moraleja (Cáceres) nor Alameda (Málaga): an article before a name is part of it (2026-12-23) - "en la Puebla del Río", "en el Ejido" are those towns |

A town among other words is taken only with its province: one the message names, the two written alike (both capitalised or neither;
a sentence's first word, as phones capitalise it, either), or the one they told us before we asked "¿ciudad o pueblo?" - words like
"paso", "blanca" or "haría" are towns too. A dash between words parts a message as a comma does ("Camas- pueblo de Sevilla"), not the
one in a name ("Vitoria-Gasteiz"). The AI reads the town itself ("ciudad"); these are the rules for when it can't be asked, and for
earlier chats. A town sent in the same burst as its province counts too: "Una alfombra de salón en sevilla" + "Sanlúcar la mayor"
was asked "¿Usted se encuentra en la ciudad o en algún pueblo?" (the city was Sevilla, the question not sent yet).

Read with the local rules, before and after, on the older number's real customer messages (20,534, on 2026-12-21) as a first message,
as the answer to "¿En qué ciudad...?" and as the answer to "¿ciudad o pueblo?": what changed was a town where the province, its
capital, part of the town's name or nothing had been read ("Málaga Mijas", "Almería, vicar", "Cádiz Chiclana de la frontera" -
"Frontera" before). A part we know before an "en" we don't ("en Elviria, Marbella") still loses the unknown one, now with a dash too.
Checked by `tests/place_answer_check.py`.

## Answers it can't read, photos it can't see (2026-12-21)

The same day, with the AI out of reach (its key had expired), the client sent three more chats:

- a rug: "Malaga / 230x 160 lana", then "Ciudad / No / No" to "¿Usted se encuentra en la ciudad o en algún pueblo? / ¿Tiene algún
  tipo de mancha de algún producto a tener en cuenta? / ¿U orín de perro o gato?" - "De acuerdo.", and the request never went to
  staff: the reply was read as where they are, the two noes as nothing;
- another: "Orina y caca de perro" to the stains and urine - "De acuerdo." again. *"si nos dice las medidas de la alfombra y el
  material ya debería de decir: en breve le daremos su presupuesto, no ha contestado nada, solo ha dicho de acuerdo"*;
- three photos of a sofa, then "¿Cuántas plazas tiene el sofá y tiene chaise longue?": *"el cliente ya había mandado la foto"*. The
  photos couldn't be read, so the bot asked what they show. (On staff's phone that question appeared after their information and
  their price; its time, 6:26, is before theirs, 6:33 and 6:34: it had been sent first.)

| They write | Now |
|---|---|
| "Ciudad / No / No", "No / Sí" - a line for each question | each line answers its own question: in the city, no stains, no urine; no stains, urine |
| "Pis de gato", "Manchas de vino", "No tiene manchas, solo pis del gato" | a yes to what it names, where nothing denies it ("solo pis del gato" was a no) |
| "Orina y caca de perro", "Pis de perro y barro" | the urine; the stains go to staff as they are: "sin respuesta clara del cliente - ver el chat" on the card, and "En breve le daremos su presupuesto personalizado." |
| "La tengo en el salón", "En la ciudad" alone | "De acuerdo.", as before: they've answered none of it, and may well go on |
| three photos the AI can't read (the AI out of reach, or a video) | not asked what they show (seats, chaise longue...): the quote follows, "ver en las fotos" on the card |

A reply is read line by line only when it has a short line for each question we asked, and each line answers its own
(`intake._line_by_line`): "Buenas tardes / Sí, sin problema" doesn't. A yes/no is a yes when the reply names what it's about in a part
that doesn't deny it (`intake._names_it`); as with a "sí" before, "perro" and "gato" name the urine. Part of what we've just asked
answered, and the rest of it left in words the bot can't read, is the last thing it would wait for: the request goes to staff as it
is (`main._answered_unread`) - not when it's "Luego le digo", the photo on its way, a question or the price. What a photo shows
(`services.json` "from_photo") isn't asked while there's one the AI hasn't read, nor once there's one it read (next section). With
the AI, the replies are read by it; these are the rules for when it can't be asked.

Read with the local rules, before and after, on the older number's real customer messages (20,534, on 2026-12-21) as if each answered
the stains and urine questions: 228 readings changed - a stain or urine where the message names one ("de pis", "son manchas de
orina", "No tiene manchas, solo pis del gato"); some only say they have pets ("tengo gatos") and are taken as urine. Sent right after
"Una alfombra en Sevilla": 124 now give a town of Sevilla ("en Camas", "Pilas, Sevilla", "Paradas"); a surname that is also the
name of a town there can be taken for it. Checked by `tests/unread_answer_check.py`; `tests/reminder_check.py` and
`tests/two_numbers_check.py` now leave something else to ask after a photo (whether two sofas are alike; where they are).

## Seen in the photo, not asked (2026-12-21)

Another screenshot that day, of the new number: "¿Qué desea lavar? / ¿En qué ciudad se encuentra?" - "Un sofá que está lleno de
pelos de perro / En Rojales (Alicante)" - the photo question - the photo of a red sofa - "¡Gracias! / ¿Cuántas plazas tiene el sofá y
tiene chaise longue?". The customer answered "2,10" (its length, it seems) and was asked "¿Tiene chaise longue?". The client:
*"si ya ha mandado la foto, no debe de preguntar cuántas plazas tiene y si tiene chaise longue, ya se ve en la foto"* - as on 12
November ("cuando te manda la foto, ya no es necesario preguntar cuántas plazas tiene").

The AI was out of reach, so the section above already stops that question. But a photo the AI did read and couldn't tell the seats
or the chaise longue from (cut off, say) still got them asked: the row of 12 December where "Se ve entero en la que os envié" was the
customer's answer. Now:

| They've sent | Now |
|---|---|
| a photo of the item the AI read, all of it seen | as before: what it shows is on the card, nothing asked |
| one it read that doesn't show the seats or the chaise longue | not asked: the quote follows, and the card says what to look at: "sofá: número de plazas, tiene chaise longue - ver en las fotos" |
| one it hasn't read (the AI out of reach, a video) | the same (section above) |
| photos it read that show something else ("Parece que nos ha enviado una foto de una alfombra...") | the item's photo is asked for once; if what comes still doesn't show it, what it needs is asked in words |
| no photo ("No tengo foto") | the client's list, as before |

That's every detail `services.json` marks "from_photo" and asks for: a sofa's seats and chaise longue, how many armchairs, chairs or
mattresses, an office carpet's colour, the solar panels and their access (`intake.in_photo`).

"2,10" had been read as two seats: a count was the first number in the reply, a measurement's too. Now a count is never read from a
measurement - a decimal ("2,10", "1.60"), a number with its unit ("210 cm", "2 metros"), one side ("uno 80 de largo") or a size
("160x230") (`services.clean_value`, `sizes.lengths_out`); given for a count we asked, it's noted for staff ("número de plazas: 2,10
(sin concretar)") and not asked again. A dot between digits no longer ends a sentence ("2.10" had been "2" and "10").

Read with the local rules, before and after, on the older number's real customer messages (22,377, on 2026-12-21) as answers to
"¿Cuántas plazas tiene el sofá...?": 685 readings changed, nearly all a measurement that had been a count ("1,80", "2 metros", "de 2,5
de largo") and is now a note for staff. Messages with several numbers in them (sizes, hours, addresses) were read wrong before and
still are, a few with another of their numbers (a postal code where a length was). Checked by `tests/seen_in_photo_check.py`;
`tests/photo_feedback_check.py` (the cut-off sofa: no longer asked) and `tests/reminder_check.py` were changed to match.

## The bot's own sends, and the admin panel (2026-12-22)

The client's list of that day, point by point. Their texts are in `config/client_reference.json` (`automations`,
`admin_panel`, `wording.rules`).

**A mattress and no photo of it.** Like the sofa (2026-12-15), in the client's words:

> Para darle un presupuesto aproximado nos indica por favor:
> - Tamaño del colchón
> - Nivel de suciedad (qué tipo de manchas tiene: sudor, orina)
> - ¿Tiene suciedad por ambos lados?
> Con dicha información le daremos un presupuesto aproximado.

Only what they haven't told is listed. A sofa and a mattress, neither with a photo, get one list: one opening, the lines under
"Del sofá:" and "Del colchón:", one closing. Once part of a list is answered, the rest is asked in the list's own words. An
answer is read for the item whose list was asked last, and a run-on one ("Manchas de sudor y por los dos lados") is cut where
another question's answer starts. The card shows only what the list asked: no "nivel de suciedad sin indicar" for a mattress.

**Two items asked about at once.** A reply is read for the item whose questions it can only answer ("de 135" is a mattress's
size), and then as a reply to that item's questions alone: "Unos 80" is the house's square metres, not its rooms too. One that
could answer either ("En dos", "Unos 80", "Solo en una", with the house's metres and rooms and "¿Cuántos colchones...?" both
open) goes to the item asked about last only if it answers more of that item's questions than of the other's; otherwise the
local rules read nothing and leave it to the AI. When the bot's last message asked only for a photo of the item just added, what
the reply states outright of that item ("3 plazas, gris, manchas de comida") is that item's, not answers to the other's list.
A number that is one of a choice's values counts as that choice only said as one ("de 135", "135x190", "135 cm") or as the answer
to the question that offered it: "La casa es de 90" or "Unos 150", after the house's questions, are its metres, not a mattress of
90 or 150, and "Unos 90 metros" never is one. "90m2" and "10 x 12 metros" are the house's surface; "3 plazas" isn't its metres. A
bare count with two items' questions open ("Son 6", "Dos", "3, gris") reads nothing with the local rules: the AI reads it. One
list for two items answered a line or a sentence per item is read item by item. "2,10, beige, poco sucio" to the sofa's list is
its length, noted for staff - not 2 seats, also when the AI writes 2: a count that is only the whole part of a length isn't one.

**The next day's reminder** now says "Quedamos a la espera de la información solicitada para poder remitirle un presupuesto
aproximado.", after "Buenos días," or "Buenas tardes,". One sent in the old wording still counts as the reminder. A text set in the
panel that opens with a greeting of its own ("Buenos días!, quedamos a la espera...") has it changed to the hour's ("Buenas
tardes!, quedamos..."): not a second one in front.

**The follow-up of a price** (`app/followups.py`). Three days after staff's price, if the customer has said neither yes nor no
(nor "lo pienso", which counts as an answer), from 10:00 to 20:00 in Spain:

> Buenos días,
> Le mandamos su presupuesto hace 3 días, nos gustaría saber si llegaron a tomar alguna decisión. Para cualquier duda nos indica y lo conversamos, ¡gracias!

It goes once per request. It doesn't go if staff have written to the customer since the price (they followed it up themselves),
or if the bot is stopped for them. Within 24 hours of the customer's last message it goes as a message of the bot's, with "Buenas
tardes" if it's the afternoon. After that, WhatsApp only takes an approved template: `seguimiento_presupuesto`, made from the
text with "Enviar a Meta" in the panel. Until Meta approves it, the follow-up reaches only those who wrote within the 24 hours.
A day the bot was stopped isn't made up for later.

A greeting is recognised however it's written - "¡Buenos días!", "Hola, buenos días", "buenos dias", "Muy buenos días", or a wording
given in Frases -, both to change it to the hour's in a message of the bot's and to keep a template that opens with another part
of the day's from going. Each send is marked as gone before it goes out, and unmarked if it doesn't go: one cut by a restart while
going (a template through Odoo is several calls) may have gone, and isn't sent twice.

**The visits.** Staff give the day and the customer agrees. Most chats since November go that way, and the bot now keeps the visit
(`app/visits.py`, table `visits`). The AI reads it (since 2026-12-23): when a message may be about the visit (it names a day, an
hour or the visit; a day was said in the last three days; or a visit is coming), the AI gets the last two weeks of the chat, each
message with its day ("martes 2026-12-22"), a calendar and the visit already noted, and says whether a visit is agreed and for
which day and hour, or called off. Its answer is checked before it's kept (a day from today to six months ahead; an hour of the
clock or a part of the day; the same day with no hour keeps the hour noted), and one customer's messages are read one at a time,
in order. A day or hour one side asks for waits for the other side's yes ("Mejor a las 11" - "Vale": 11:00); a yes that waits for
the price ("Vale, ¿y cuánto sería?") or names no day ("Sí, aunque pasado Reyes sería mejor") isn't one; asking to move a visit
("¿Se podría adelantar?") doesn't call it off, "Al final lo dejamos" does; the day we pick up is a visit even with the delivery
time in the same message ("Se puede recoger el lunes. La entrega es de 7 a 10 días"); a window is kept from its start ("de 9 a
13,30": 9:00). Without the AI (no key, no credit, the chat out of reach) the rules below read each message as it comes. The AI's
reading costs an estimated $1–3 a month (one reading is about 2,500 tokens in and 40 out, for each message that may be about a
visit). What's kept, by the AI and by the rules alike:

| In the chat | Kept |
|---|---|
| Staff: "¿Le viene bien el jueves 24 a las 10?" - the customer: "Sí, perfecto" | the visit, Thursday 24 at 10:00 |
| Staff: "Le confirmo la cita para el lunes 28 a las 9" ("queda agendado", "le esperamos el...") | the visit, straight away |
| The customer: "¿Podría ser el viernes por la mañana?" - staff: "Sí, sin problema" | the visit, Friday "por la mañana" |
| The customer: "No puedo ese día, mejor el martes 29" | nothing yet: their day waits for staff's yes |
| "Viernes 18" or "Lunes 26 entonces" as the answer, the day after the visit was talked about | the visit, that day |
| "¿El martes o el jueves?", "la semana que viene", a day months away | nothing |
| "Mañana le llamamos", "Mañana le paso el presupuesto", "¡Hasta mañana!", "Tengo que cancelar la cita de mañana" | nothing |
| "Mañana está completo", "Le confirmo que el lunes no podemos ir", "dame un momento y le confirmo" | nothing |
| "El sofá de 3-4 plazas", "el secado es de 2-4 horas", "portal 1, 8-2" | nothing: not dates |
| Staff: "El jueves a las 10" - the customer: "Sí, pero mejor a las 11" | nothing yet: the hour offered back waits for staff's yes ("Vale": Thursday at 11:00); the same the other way round ("A las 11 no podemos, a las 10") |
| Staff: "¿Le viene bien el jueves a las 10 o no?" - the customer: "Me viene perfecto" ("nos parece bien", "está bien") | the visit: "o no" asks, it doesn't say no |
| Staff: "¿Le viene bien el jueves a las 10?" - the customer: "Vale, hasta el jueves" | the visit: a goodbye, not "del lunes hasta el jueves" |
| "¿Para cuándo lo necesitaría?" (the bot's or staff's) - the customer: "Para el viernes" | nothing: when they need it by, not the visit's day |
| A visit noted, then "Al final lo dejamos", "Cancele la cita, por favor", "El lunes al final no puedo, ya le diré" | with the AI, the visit removed (no reminder for it); without it, it stays until staff remove it in the panel |
| A visit noted, then "¿Se podría adelantar al viernes?" - staff: "Sí, el viernes a las 10" - the customer: "Perfecto" | the visit moved to Friday 25 at 10:00 (with the AI); asked only, it stays as it was |

Without the AI, the rules read each sentence clause by clause (split at commas and at "pero", "aunque"...): a clause that says no, cancels, moves or is
full counts for nothing, nor does one about calling, sending, the price, a photo or the address; a booking word ("agendado",
"le confirmo la cita") makes the day a visit. A yes settles the day offered; a yes that only defers ("lo veo y le confirmo")
doesn't. Days are read: "hoy", "mañana", "pasado mañana", "el martes", "el martes de la semana que viene", "el 23",
"el día 23", "el 23 de diciembre", "23/12". So are hours: "a las 10", "a las 17:30", "a las 5" (17:00), "a las diez y media", "por
la mañana", "a mediodía". A later day moves the visit (and its reminder goes for the new day); it doesn't add a second one; a new
hour alone moves it to that hour, and an hour agreed alone keeps the day agreed. "Sí, pero la semana que viene" ("después de
Reyes", "en enero") doesn't take the day offered; "Le confirmo si pasaremos el jueves" puts the answer off, it doesn't book; an
hour the customer gives for something else ("Estoy en casa hasta las 14:00") isn't an offer; "... o prefiere otro día" at the end still offers the day; "¿Cuándo quiere que
pasemos?" asks for the visit's day, not for when they need it. Replayed
on 863 real chats of the older number (local rules, nothing sent to the AI). The panel lists the visits, where one agreed by phone
can be added and a wrong one corrected or removed.

With the visit kept, two sends are ready: **the reminder the day before** and **the yearly message** a year after. Both are off
until the client gives their texts ("tengo que darte el mensaje a mandar"). So is the **bedbug preparation text**, sent after
staff's price for a bedbug treatment ("PENDIENTE POR MI PARTE PASARTE EL TEXTO"). The client switches each on in the panel once
its text is in. Their texts can use `{fecha}` and `{hora}` (the visit's day and hour) and `{dias}`; a visit corrected while its reminder is going
out isn't marked as reminded, so the reminder goes again with the right day and hour; each needs its template for
outside the 24 hours, made the same way.

**Notices** (`app/notices.py`): "Cerramos del 24 al 26 de diciembre", with a first and a last day. While one is in force, the
first reply the bot sends each customer is followed by the notice, as a message of its own once all of the reply has gone (a
request completed gets its closing, the method and "En breve le daremos su presupuesto personalizado." first; a reply held
while the customer is still writing, once it's sent): once per customer,
and not part of what the bot asked.

**Alerts** (`app/alerts.py`): the AI with no credit (429 "insufficient_quota") or an expired key (401); a 360dialog number whose
key is refused (401/403) or that WhatsApp says can't send (account locked, number not registered, payment) - when a send fails,
and every half hour from WhatsApp's health status of the number (`GET /health_status`: BLOCKED), so a number cut off is noticed
even when nobody writes to it; messages WhatsApp took and didn't deliver for a reason of the number's own (a failed status with
such a code; in Odoo, an account error, or the latest three to two customers or more); the number in Odoo unreadable for ten
minutes. Each shows in the panel while it lasts and goes to `STAFF_NOTIFY_NUMBERS` by WhatsApp when it starts, at most every six
hours - also when it comes and goes. It goes as the template `aviso_bot` from whichever working number has it approved ("Enviar la
plantilla a Meta" on the Alertas page); otherwise as a plain message from the number that staff member wrote to within the last
24 hours - WhatsApp delivers nothing else -, tried again every half hour while nobody could be told. A number that works again
ends its alert; it stays listed as over. In the number in Odoo, a number cut off with nobody writing goes unnoticed: Odoo gives no
health status the bot can read. A reply that WhatsApp or Odoo certainly didn't take is tried once more; if it still doesn't go,
it isn't counted as said (nor as their last reply) and staff get an alert to write to that customer.

**The number in Odoo.** A reply or template whose answer from Odoo was lost (it may have gone) is kept in the database as maybe
the bot's: read back, after a restart or a while with Odoo down too, it is the bot's - once: staff writing the same words after
it are staff, and the bot stops for them. When the bot stops (an update, "Aplicar cambios"), the reader finishes the read under
way, and a message of staff's is marked read only once handled: their price being read when it stopped is read again when it's
back. A notice doesn't go to a customer staff are writing to, or the bot is stopped for: it goes with the next reply it sends.

### The admin panel

At `https://<the bot's ngrok domain>/admin`, in Spanish, behind `ADMIN_PASSWORD` (`.env`). Without the password there's no
panel. It opens on Textos. The client's 13 functions:

| Page | What it changes | In force |
|---|---|---|
| Textos | the method texts (Lavado Premium, chinches) with their links; the CV address | at once |
| Frases | the bot's own phrases (117): greeting, questions, closings, goodbyes. `{items}`-style blanks are the bot's to fill | after "Aplicar cambios" |
| Preguntas | the 372 FAQ entries: search, change, add, take out, back to the original | after "Aplicar cambios" |
| Avisos | temporary notices with a first and a last day | at once |
| Recordatorios | each send on or off, its days, hour and text; its templates' state on each number; "Enviar a Meta". An hour no template that can go fits is refused (one that opens "Buenos días" can't go at 16:00; rejected, paused or missing ones don't count): another hour, or a text for Meta that doesn't open that way. "Enviar a Meta" refuses a text that couldn't go at the hour saved, and the page warns when no template fits it. A send switched off takes any hour | at once |
| Envíos y citas | what goes in the next 7 days, cancelled per customer; the visits, added, corrected, removed | at once |
| Precios | the price table by zone, by hand or as an Excel file (download it, change it, upload it) | after "Aplicar cambios" |
| Recargos | surcharges and discounts by zone (white upholstery, heavy dirt, pet urine, several chairs, several items); extra euros by town, kept under the town's name as the bot reads it ("La Moraleja" as typed, not Moraleja in Cáceres; a town of another zone's province refused; a name the bot reads as a town of the list, "Sevilla centro", refused; one not on the list kept with a note that it applies only when written that way, and which town the bot takes it for as a whole answer, if any: "San Pedro de Alcántara" is Alcántara, in Cáceres) | after "Aplicar cambios" |
| Zonas | where they serve and where not | after "Aplicar cambios" |
| Clientes | the bot stopped or started for one customer (start = staff's /bot, which the customer sees in the chat); the staff pause (60 minutes) | at once |
| Estadísticas | per month (in Spain): customers who wrote, requests, prices sent (also those in a PDF or a photo the customer answered: accepted + rejected + "lo pensarán" + no answer = priced), euros accepted, visits, follow-ups and reminders sent (each one logged); how many customers asked for each thing, from each town and zone, on each number - each once, those who stopped half-way too | - |
| Alertas | what's failing, and what failed | - |
| Registro | every change made in the panel | - |

**Where it's kept.** `data/panel.json` holds the changes, next to the database, and `data/panel_log.jsonl` logs them. Nothing
goes in `config/` or `faq_data/`, so a `git pull` neither loses them nor conflicts with them. Back them up with `data/bot.db`.
Phrases, FAQ, prices and zones are read as the bot starts. While saved ones wait, every page says which, with "Aplicar cambios":
it restarts the bot, and the page comes back once it's up. What's under way
finishes first (a reminder or follow-up being sent goes, and no other starts: cut in the middle, it could go twice), and systemd (`Restart=always`) starts it again within seconds; if something under way holds it open, it exits
90 seconds later all the same. A phrase changed in the panel is still recognised
in its old wording in earlier chats (`panel_store.as_now`), so "asked once" keeps working. What can't be used (a price that
isn't one, an FAQ entry without an answer) is refused when saved; in a file edited by hand, only the part that doesn't hold (one
FAQ entry, one phrase, one zone's field, one price) is skipped and logged, and the bot uses what it ships with there - a price
left out is listed on Precios, and every other page says so. An empty (null) entry is taken as absent; a surcharge or an added FAQ entry without
what it needs is skipped whole.

**Security.** A signed session cookie (12 hours, HttpOnly, SameSite=Strict, Secure over https), signed with the password and a
random secret made on the first start (`data/panel_secret`, kept with the data): changing the password logs everyone out. Every
form carries the session's token. Five wrong passwords from one address make it wait 15 minutes; fifty from anywhere, everyone -
except a browser the password was right in during the last six months (a second cookie), so a guesser can't keep the client out
of their own panel. What's posted is read up to a cap (2 MB a form, 6 MB the Excel), the rest refused unread. Pages aren't cached
and can't be framed. The password is the only lock on a public address: make it long.

**Changing the password.** "Contraseña", next to "Salir": the current password and the new one twice (10 characters at
least, no space at either end). It's in force at once: the browser it was changed in stays in, every other one has to log in
again with the new one. It's kept hashed in `data/panel_password` (PBKDF2-SHA256, 600,000 rounds, salted, with the server's
secret; only the bot's user can read it), and `.env` doesn't change. Wrong current passwords count as the login's do. Registro
says "contraseña cambiada", never the password. Forgotten: put a new `ADMIN_PASSWORD` in the server's `.env` and restart -
that one is in force again, and the one set in the panel is no longer used. Checked by `tests/panel_password_check.py`.

**On the server:**

```bash
sudo -u bot git -C /opt/srcleaner-bot pull
sudo -u bot /opt/srcleaner-bot/.venv/bin/pip install -r /opt/srcleaner-bot/requirements.txt   # openpyxl, for the Excel file
sudo nano /opt/srcleaner-bot/.env        # ADMIN_PASSWORD=<a long password>
sudo systemctl restart srcleaner-bot
```

ngrok's free plan shows its own warning page the first time a browser opens the address ("You are about to visit..."): "Visit
Site" once, and the panel opens.

`FOLLOW_UPS=false` stops all the bot's own sends except the next day's reminder, and its checks of the numbers (for a copy of
the bot used for tests). Checked by `tests/panel_check.py`: 215 checks covering each page, what it saves and when the bot uses it,
the login's lockout, the visits, the sends on their day and their hours, notices, alerts, statistics; and `tests/review_fixes_check.py`:
501 checks on the visits read clause by clause, two items asked about at once, a hand-edited data/panel.json, the statistics,
templates that may have gone, staff told of an alert, the numbers' health and undelivered messages, the sends stopped in between,
greetings however they're written, Odoo's answers and what may have gone through it, the reader at a stop, replies that didn't go,
a stopped customer's file, a notice after a held reply, places named with an article. Nothing is sent: the sends, 360dialog, Odoo
and Meta are faked. The AI's part was checked with the real model (gpt-6-luna) on invented replies, twice.

## Two more reviews (2026-12-23)

A review of the 2026-12-22 work found 36 problems, and a review of their fixes 53 more (shapes the fixes missed, or broke). Each
was reproduced, fixed and checked again: the checks below fail on the code before the fix.

**The visits read from the chat.** The AI reads them now (see "The visits" above); the rules read them as before when it can't
be asked, and better. An agreed day is kept when the yes comes with a goodbye or a wish ("Ok, pues hasta mañana", "¡Felices fiestas
y hasta el lunes!", "así lo tengo limpio para Navidad"), with a question of its own ("Sí, perfecto. ¿Tengo que quitar los
cojines?"), with the hour left for later ("Nos vemos el jueves y le confirmo la hora": Thursday, no hour), with a length or the
time something takes ("El sofá tiene 2.10 de largo", "El secado tarda unas 4h": not hours), or with the customer's own hour ("A las
10 no puedo, a las 11 estoy disponible" + "Perfecto": 11:00; "estoy en casa desde las 12" + "Vale, pues a las 12": 12:00). "A las
10,30" is 10:30. No visit is made from "Mañana le pasaremos el presupuesto", from a day for a call ("¿Cuándo quiere que le
llamemos?" + "Mañana") or for when it must be ready ("¿Para cuándo quiere que esté lista la alfombra?" + "Para el viernes"): a visit
already agreed stays as it was, its reminder too. "Mañana o pasado no podemos, ¿le viene bien el lunes?" + "Sí" is Monday; "El
jueves no puedo, ¿y el lunes?" + "Sí, sin problema" is Monday; "¿Qué día le mando a los chicos?" asks for the visit's day. Checked
with 306 invented chats (177 that the code before read wrong, 129 it read right) and 14 of a visit already noted that the chat
calls off, moves or keeps: the AI (gpt-6-luna) read 306 and 305 of the 306 in two runs, and 14 of the 14 twice (the one miss: "Vale,
pero mejor el lunes" to "el jueves a las 10" kept at 10:00, a reading the case itself allows); the rules alone, 296 of the 306 and
6 of the 14 (they don't call a visit off). The rules replayed on the older number's chats (863, read on this PC only): no visit they
set before is lost, and 5 more are set.

**Numbers go to the item they're said of.** "Un colchón de 150 y tengo chinches en un piso de 90 metros" is one mattress of 150
and a house of 90 m², not two mattresses - and so whatever words come between the house and its number ("tendrá unos 90", "La
casa tendrá 90", "alrededor de 90", "Una casa antigua de 150", "un piso pequeño de 90"). "Mi casa tiene más de 90" is 90 m², not
"in more than one room"; "Tengo chinches desde hace 2 semanas" is a time; "en más de una" is the yes to "¿Ha encontrado chinches en
más de una habitación?", and "Sí, en el colchón y en el sofá" to it is a yes too - no mattress or sofa added to clean. A place said
of an item is the item's ("El de casa es de 135": the mattress's size). With the house's questions waiting, an answer to another
item's ("Son dos, uno de 135 y otro de 90", "2, 135 y 90", "3 plazas, 2,10 de largo y 90 de fondo", "Mide 2 metros", "No tiene
manchas") isn't read as the house's metres, rooms or its no; nor the AI's reading added to with it. "135 x 190" or "135 x 1,90" is
the size, not 190 or 90 mattresses; "Uno de 1,35", one of 135; "colchones, son dos, de 135", two of 135; "Dos, de 135, y otro de
90", three; "Colchón de 135 y sofá", one sofa (not 135). "90,3,si" is 90 m², 3 rooms and yes. A trailing "sí" or "no" answers the
item's own question ("150, pis de gato, sí"): only the other items of the chat can take a word from it. Stains told with "No tengo
foto" are read, not asked. A first message's count goes with the item it's said before ("Tengo chinches y quiero limpiar 2
colchones": no house of 2 m²), and "dos colchones uno de 1,35 y otro de 0,90" is two, of 135 and 90.

**Sending.** A follow-up or reminder that Meta turns down (the account, or the template) isn't marked as sent: it's tried again
ten minutes later, then twenty, then every half hour, so a refusal isn't repeated every minute and one that ends at midday still
lets the day's send go; its template's state is asked once per try. Stopped while Odoo is slow to say which templates it has, a
follow-up isn't marked; stopped once Odoo was asked to send it, it may have gone and is marked (not sent twice). One with nothing to
send it as (no template approved yet; only "Buenos días" in the afternoon) leaves the chat as it was. The bot's question that
WhatsApp or Odoo refused twice isn't counted as asked: the customer's next message gets it; the same for "Vamos a revisar
disponibilidad...", the "¿Para cuándo lo necesitaría?" after it and "En breve un comercial se pondrá en contacto con usted.".
360dialog answering 502 or 504 (its gateway lost Meta's answer) is "may have gone", like a timeout: not sent twice.

**Messages read late.** What Odoo brings after the bot was stopped, or out of reach, goes as it would have gone then: both
directions in the order they were written (a customer's yes after the price staff sent before it accepts that price; a price sent
after the yes comes after it), and each customer message judged as of when it was written: one staff answered meanwhile gets
nothing from the bot (staff are told of what it asks), one written while staff's pause ran is as while staff write, and only one
written once the pause would have ended gets the bot's reply. That holds for every reply: to the request, to a comment on the price
("Es muy caro"), to "Lo pienso y le digo", to a CV, to thanks, to a yes to a price sent as a voice note, and for the panel's notices
after it. Stopped while Odoo brings a customer's message, the bot leaves it unread and answers it after the restart. Staff's
message is dated when they wrote it, to the last millisecond of its second: the pause for their writing ran from then, and "mañana"
in a message sent at 23:59:59 is the day after that day.

**Greetings.** A text opening with both parts' greetings fits any hour, and is sent as written: "Buenos días/tardes", "Buenas
tardes o noches", "Buenos días, buenas tardes, ...", "Buenos días - Buenas tardes", "Buenos días y buenas tardes" ("Buenos días,
buenas noticias" isn't one). A neutral opener ("Buenas,", "¡Buenas!", "Hola,", "Hola buenas", "Muy buenas,") gets the hour's
greeting in its place or after it, never a second line of greeting; a part's greeting after one ("Buenas, buenos días, ...",
"Hola, buenas, buenos días, ...") is changed where it stands, and "¡Hola!" keeps its "!". "Buenas" opens as a greeting only as one:
"Buenas noticias: ..." gets the hour's greeting on a line before it. A part's greeting reworded in the panel ("Hola" for the morning)
doesn't make every "Hola" a morning greeting. The next day's reminder text is sent as the client writes it (blank lines, no
greeting of its own: the hour's is added), and is still recognised as the reminder when the customer answers it. In Recordatorios,
every hour a send may go at is checked, on each number: an hour none of its templates can go at is refused, unless the text being
saved fits it - then it's saved, with a warning that outside the customer's 24 hours it waits for Meta to approve that text, and the
"Enviar este texto a Meta como plantilla" button; a refused save keeps what was typed on the page. An hour at which a send can go
but not later in its window (a visit noted after 14:00 for tomorrow, with only a «Buenos días» template) is warned of; a newer
template that can't go at that hour, while an older one is sent instead, is said. Only approved, pending or in-appeal templates
count (not draft, rejected or paused ones). "Enviar a Meta" refuses a text that couldn't go at the hour saved. The page's note says
what's done with texts opening "Hola,", "Buenas," or "Muy buenas,".

**Places.** A town said with an article its name hasn't is that town where something places them in its province: "El Arahal"
after "Sevilla" (or with Sevilla named, or the AI's Sevilla), "Estoy en El Padul" after "Granada", "En el Rincón de la Victoria"
after "Málaga", "La Cala de Mijas" (Mijas), "En un pueblo, el Arahal" - and only where it's said as a place: "En la ciudad, vivo en
el quinto" after "Zaragoza" is Zaragoza (not Quinto), "La blanca tiene manchas" after "Murcia" isn't Blanca; "La Moraleja" isn't
Moraleja (Cáceres). "Ciudad Real" (or Ciudad Rodrigo) isn't "la ciudad": "¿ciudad o pueblo?" is asked, and "En un pueblo,
Tomelloso" read. A town named with its province, however they're joined ("Priego, Córdoba", "Priego (Córdoba)", "Priego -
Córdoba", "Priego/Córdoba", "priego cordoba", "Priego, provincia de Córdoba"; in a first message too), is the province's town of
that name, or the one whose name begins so: Priego de Córdoba - its surcharge too -, and staff see "el cliente escribió «Priego»:
se toma como Priego de Córdoba - comprobar". Named with a province it isn't in, it's the town in its own province, with a note for
staff: "Benidorm, Valencia" is Benidorm (Alicante), and "Tarancón, Madrid" is told "no damos servicio en Cuenca". A name the files
lack is kept as said, in the province named ("Ciudad Quesada (Alicante)"), with "«Ciudad Quesada» no está en los ficheros de
códigos postales (provincia de Alicante, la que dijo el cliente) - comprobar si es Alicante o un pueblo de la provincia" (or
"comprobar de qué municipio es", in a zone with no main city); a town we don't know, in a province named where the client doesn't
go, is told so (Teruel). The AI's province (it gives one only when sure) picks among towns of a name too. An Odoo contact is kept
as the chat read it ("Ciudad Quesada, Alicante") and read the same way later. "Sevilla" with the postal code 41600 is Arahal (out
of the city), unless they said "Sevilla capital"; with a code the files lack, the capital only when its third digit is 0 (41019),
else "el municipio no se sabe: fuera de Sevilla". A shared location's town is the part with the postal code ("41310 Brenes,
Sevilla": Brenes, even where the files lack it). "Tacoronte" is Tacoronte, not «San Cristóbal de La Laguna / Tacoronte».

**The panel's surcharges and FAQ.** A town's surcharge applies however the town is spelled: "La Almunia de Doña Godina" (the
postal code's) is «Almunia de Doña Godina (La)» (the list's), and Tacoronte's surcharge reaches its postal code 38350 and a customer
who writes "Tacoronte". A name the bot reads as another town of the zone ("El Arahal") is refused ("Póngalo a Arahal"), and so is
"Priego" in zone Córdoba, with "Un cliente que escriba «Priego, Córdoba» queda en Priego de Córdoba: póngalo a Priego de Córdoba.";
one it reads as a town of another province when said alone ("Ciudad Quesada", Quesada in Jaén) is saved as typed, with that said.
An FAQ entry added by hand without a question is left out of the panel's list as the bot leaves it out (it was an error page).

Checked by `tests/review_fixes_check.py` (501 checks), `tests/visits_ai_check.py` (128), `tests/places_r6_check.py`
(83), `tests/intake_r6_check.py` (183) and the checks added to the other test files. Nothing is sent: the sends, 360dialog, Odoo and Meta are faked. The AI's part was checked with the real
model (gpt-6-luna) on invented chats, twice: the visits as above; the places and intake answers on 52 chats.

## A thanks for the price isn't a yes (2026-12-24)

The client: to staff's price, "Vale perfecto gracias" got "Muy bien. ¿Para cuándo lo necesitaría?"; it should get "Muy bien,
muchas gracias. Para cualquier duda nos indica." The AI took "perfecto" for a yes. Now a thanks for the price, and nothing more,
gets that closing: "Vale perfecto gracias", "Gracias", "Ok, muchas gracias. Felices fiestas", "Genial, gracias por la
información". On both numbers, and also with no request in the bot (a price staff wrote in the chat). The wording is in the
panel: Frases → "Cuando la solicitud ya la tienen ustedes" → "Da las gracias por el precio".

- The plain wordings are read by the rules, before the AI is asked: an acknowledgement with a "gracias"
  (`budget.thanks_for_price`). For the rest, the AI's reading of an answer to a price has a decision of its own, `agradece`;
  in a chat with no request, a courtesy that thanks after staff's price gets the closing too.
- Said once for each price (a new price, a new closing), also while staff are writing: their price always starts the pause, and
  the date step is said through it too. Not over anything else in the burst that is for staff ("¿Cómo se paga?"), and not once
  staff have answered it.
- Not a thanks: a bare "Vale" or "Ok" (a yes: the date step, as before); "Vale, gracias" to a price that asked ("¿Le parece
  bien?"); a thanks after staff asked something or put a day forward ("Podemos ir el jueves a las 10"): theirs, as before; "Lo
  pienso, gracias" (postponed); a thanks with a question ("Vale, gracias. ¿Hacen factura?"): the answer.
- Staff get no notice and the request doesn't change. The 3-day follow-up still goes; for a customer who wants it after the
  holidays, staff cancel it in the panel (Envíos y citas → Cancelar), or switch it off for everyone (Recordatorios).

Checked by `tests/price_thanks_check.py` (45 checks). Nothing is sent: the sends, 360dialog and Odoo are faked. The AI's part
was checked with the real model (gpt-6-luna) on invented messages, twice: 36 answers to a price, every decision (before, "Vale
perfecto, gracias y feliz Navidad" was a yes), and 11 chats end to end on both numbers.

## The reply to a no (2026-12-26)

The client: a customer answered the 3-day follow-up with "de momento no me interesa, el precio es elevado, gracias" and got
"Entendido, muchas gracias por consultarnos."; it should be "Entendido. Muchas gracias por su respuesta." That is now the
reply to every no: to the price and its follow-up, to the next day's reminder, half-way through a request ("Ok, déjelo", "No me
escriban más"), or calling off what was agreed. With their greeting as before ("Buenos días," on its own line).

The wording is in the panel: Frases → "Despedida" → "Dice que no". A chat that got the old wording still reads it as this
reply, so a second no isn't answered twice (`panel_store.phrase(..., before=...)`).

Checked by `tests/said_no_check.py`. Nothing is sent: the sends, 360dialog and Odoo are faked.

## Known limits of this version

- Conversation state and seen-message ids live in a local SQLite file, which assumes one server process. Running several workers would need a shared database (e.g. PostgreSQL) and a shared per-customer lock.
- One block per service type: "un sofá de 3 plazas y otro de 2" is one sofa block, whose pieces keep each one's details for the card ("2 x sofá: 3 plazas; 2 plazas"). The suggested price counts them all as the first, with a note to check. "Otro sofá", once staff have the first, is a block of its own.
- A photo is read when it arrives, knowing only what they'd asked for by then. Something at the edge of it that they name afterwards ("el sofá y el sillón") may be asked for in a photo of its own, if the AI took it for background.
- Webhook payload field names (`smb_message_echoes`, `message_echoes`, the `history` event shape) are implemented per 360dialog's current docs — worth a quick sanity check against real payloads in your terminal logs once a channel is live, since BSPs occasionally adjust these.
- Messages are held for `REPLY_WAIT_SECONDS` only: a customer who takes longer to write the next one gets the reply to the first in between (as from a person). The held reply is in memory: a restart in those seconds loses it. Videos and files (a PDF) aren't read, and on the Sandbox no photo is (it can't download media). Whether a photo arrived is counted per request, not per item (a customer may send the sofa and the armchairs before naming the armchairs). The bot can't listen to voice notes. Replies are plain text (buttons are off by default).
- With the AI, the FAQ answer is its pick, checked by a second question to it. Without it, the match is local (stemming + TF-IDF + fuzzy): fine for a focused FAQ set, but it answers less.
- Someone who writes to the wrong number, or to sell us something, is asked what they'd like cleaned, like anyone who names nothing.
- The local reader (no AI) only understands what's stated outright or answers our own question, in words its patterns know: a colour that isn't on its list is asked again (twice at most). With the AI on, this doesn't arise.
- The price is read from staff's text message: a price sent as a photo, PDF or voice note isn't read (the request stays in price review). The customer's yes to it still counts once they come back to it (see "Customers who come back"). The visit is kept when the chat agrees a day ("The visits" above); one agreed by phone, only if it's added in the panel.
- On a 360dialog number, what the customer and staff said before 2026-12-10 isn't available to the bot (WhatsApp gives no past messages). A customer who comes back to that is recognised by what they write, and staff are told to look at the chat. On the number in Odoo, the whole chat is read.
- On a 360dialog number, a photo from long ago can't be downloaded any more (WhatsApp keeps files for a limited time). It counts as sent, and staff see it in the chat.
- A customer who simply stops answering half-way isn't reported to staff (only one who says they give up). They get one reminder the next day; after that, nothing more is sent.
- The AI reads "¿Hacéis limpieza de alfombras a domicilio?" as "¿limpiáis alfombras?": it gets "Sí." and the questions, not where
  rugs are washed (which "¿Laváis las alfombras a domicilio?" gets).
- Two photos of the same sofa from different angles, both whole, count as two sofas shown: each photo is read on its own. Staff see every photo.
- With local rules only (the AI out of credit, or its key expired), some places stay unread or are read as another: a town said
  with an article its name hasn't, with no province anywhere ("en el Rincón de la Victoria" in a first message, "El Ferrol" alone);
  a town missing from the client's files said with its province ("Encinas Reales, Córdoba" is kept as Córdoba, "¿ciudad o pueblo?"
  follows, and "En un pueblo, Encinas Reales" then gets "¿En qué pueblo se encuentra?"); after "Córdoba", "Priego" alone (Priego de
  Córdoba by its everyday name) is Priego, in Cuenca; after "Alicante", "Ciudad Quesada" isn't read (the place stays Alicante);
  "Priego en Córdoba" is Córdoba, and "¿ciudad o pueblo?" follows. The AI reads all of these (checked with the real model,
  twice). An Odoo contact "El Arahal" with no state isn't read, with the AI or without it (staff see the contact).
- With local rules only, a first message's numbers are lost when a size is vague ("Hola, un colchón de matrimonio y dos de 90": one
  mattress of 90) or has no unit ("Mi sofá es de 3 plazas y el de mi madre de 2": one sofa); "90 tiene la casa" (the number before
  the house) is a mattress of 90, and "El piso tiene cerca de 90" reads nothing. The AI reads these.
- With local rules only, a visit called off in the chat stays until staff remove it in the panel (Citas), and these aren't read:
  the hour given as when they're home ("no estoy en casa hasta las 12", "vuelvo a las 6"); an hour said after the day was agreed;
  a yes after a question of theirs, or not at the start ("Y el jueves sí, perfecto"); "a la misma hora" on another day. The AI reads
  them (checked with the real model, twice).
- A visit noted after 14:00 for the next day, when the only template approved for its reminder opens with «Buenos días», gets no
  reminder outside the customer's 24 hours: the panel warns of it when the hour is saved, nothing at the time.
- A text Meta approved as a template on one number counts as sent for both: one approved on «nuevo» but missing or rejected on
  «antiguo» can't be sent again from the panel (Recordatorios).
- Read late from Odoo, a burst of messages is judged as of its latest one: one written while staff wrote and another an hour later,
  read in the same poll, are answered together, as of the later.
- Tests: `python tests/smoke_360dialog_check.py`, `python tests/returning_customer_check.py`, `python tests/photo_feedback_check.py`, `python tests/job_and_other_work_check.py`, `python tests/odoo_number_check.py`, `python tests/earlier_chat_check.py`, `python tests/told_once_check.py`, `python tests/no_photo_check.py`, `python tests/reminder_check.py`, `python tests/first_message_check.py`, `python tests/two_numbers_check.py`, `python tests/place_answer_check.py`, `python tests/unread_answer_check.py`, `python tests/seen_in_photo_check.py`, `python tests/panel_check.py`, `python tests/review_fixes_check.py`, `python tests/visits_ai_check.py`, `python tests/places_r6_check.py`, `python tests/intake_r6_check.py` (local rules, the AI and Odoo faked, nothing sent). They aren't needed on the server, and aren't in the repository: they're only on the PC the bot is written on (`tests/` is in `.gitignore`), to be copied by hand to another.

## Odoo

The client's Odoo is **Odoo Online 19** at `sr-cleaner.odoo.com` (database
`sr-cleaner`), on the **Standard plan** with one user ("Sr Cleaner", admin). They use it for contacts,
Conversaciones and WhatsApp templates - not the CRM for ordinary customers ("la
venta es muy directa. No debe de ir pasando por embudo de venta"), only for
companies' proposals. The older WhatsApp number is connected to Odoo's own
WhatsApp app; the bot's number (360dialog Coexistence) isn't in Odoo.

**What the bot puts in Odoo** (`app/odoo_sync.py`):

| When | In Odoo |
|---|---|
| someone writes to the number on 360dialog for the first time (since 2026-12-17: *"los clientes que están llegando al WhatsApp de este número no se están registrando en ODOO"*) | their **contact**, with their WhatsApp name, their phone and "Contacto creado por el bot de WhatsApp (escribió al 634 01 62 66)". Found by phone (`phone_sanitized`, or the last 9 digits) if there's one already - also one Odoo's WhatsApp app created for the other number, so the two numbers share it. Odoo makes the contacts of its own number by itself. Those who had written before this get theirs when the bot starts, one a second (`odoo_sync.register_all`) |
| a request goes to staff | on that contact, where they live, if it says nothing of it (neither street, city nor postal code: half of one address and half of another is no address), and the country. **Tags**: the client's own, from `config/odoo.json` - the service's ("Individual tapiceria" for sofás/sillones/sillas, "Colchon", "Cliente alfombra", "Limpieza MOQUETAS", "Final de Obra", "Chinches", "Limpieza FOTOVOLTAICAS") and the province's ("Sevilla", "Málaga"... - "La Coruña", "Vizcaya", "Guipúzcoa", "Islas Baleares", "Jaen" where they spell it their way); only tags that exist, only ever added. On it: an **internal note** with the summary card (the same as staff get on WhatsApp) and the customer's photos attached, and a **To-Do "Revisar presupuesto"** for `ODOO_REVIEW_USER`, due today |
| it's a company's request ("somos una empresa", "la oficina", a hotel...; an office carpet; end-of-works of premises or an office) | also a **CRM opportunity** linked to the contact - skipped if the CRM app isn't installed |
| an item is added while staff have it | a note "El cliente ha añadido ... a su solicitud" with the card and that item's photos |
| another photo of what staff have | a note with the photo |
| staff send the customer the price (read from their message, `app/budget.py`) | a note "Presupuesto enviado al cliente: 95 €" with their message; the to-do is marked done |
| the customer answers it | a note: "El cliente acepta el presupuesto (95 €)." / "El cliente lo pensará (95 €)." / "El cliente no acepta el presupuesto (95 €).", with their words and reason (and when, if they say) |
| the customer says when they need it while staff have the request (before the price) | a note "Para cuándo lo necesita: urgente" with their words |
| the customer tells something else of the request staff are pricing ("Es de 4 plazas") | a note "El cliente ha dado otro dato de su solicitud." with their words and the card |
| the customer asks for a date | a note "El cliente pide fecha para la limpieza." (with "Para cuándo"); with a yes in the same message, "El cliente acepta el presupuesto (95 €) y pide fecha para la limpieza." |
| the customer answers "¿Para cuándo lo necesitaría?" | a note "Para cuándo lo necesita: la semana que viene" with their words |
| staff close the request with `/bot` | the to-do is marked done |

The bot's chats stay in the WhatsApp Business App: Odoo's Conversaciones can't
host a number connected through 360dialog (Odoo's WhatsApp app needs its own
direct Meta connection, and since Meta's 2026 account model each conversation
belongs to one provider at a time). Booking the appointment in Odoo is a possible
next step, not done.

**The older number, answered through Odoo** (`app/odoo_channel.py`). The older number
(+34 644 30 79 35) is connected to Odoo's own WhatsApp app, straight to Meta, and stays
that way: staff keep chatting from Odoo's WhatsApp window. It can't be coexistence
(Odoo doesn't support WhatsApp Business App numbers), so the bot works inside Odoo
instead - the same handoff as on the 360dialog number, with Odoo in place of the phone
app:
- every `ODOO_POLL_SECONDS` (3) the bot reads the number's new incoming messages in Odoo
  (`whatsapp.message`: the text, and photos as attachments) and handles them like any
  customer message;
- its replies are posted into the customer's WhatsApp chat in Odoo
  (`discuss.channel.message_post`), and Odoo sends them: staff see the whole
  conversation, the bot's replies included (under the API key's user, "Sr Cleaner").
  WhatsApp's `*bold*` (the method texts) is posted as HTML bold: Odoo's window shows
  asterisks as typed and never bold (client, 2026-12-09), and Odoo turns `<b>` back into
  `*bold*` in the message it sends;
- a post or template Odoo didn't answer (a timeout, a 5xx) may have gone: it counts as sent, so it isn't sent twice, and its
  echo is taken as the bot's own, not as staff writing; one Odoo refused (4xx) or never got (no connection) didn't go, and is
  tried again or told another way;
- an outgoing message the bot didn't post is staff writing from Odoo: the bot pauses
  for that customer, reads the price, and `/bot` hands the chat back - as with a message
  from the WhatsApp Business App;
- staff notices for its requests go out from this number too, as its own templates in Odoo;
  until Meta approves them, or if Odoo can't send one, from the 360dialog number
  (`notify_via`), saying which number the customer wrote to (see "Each number tells staff
  from itself");
- the customer's earlier chat is read with their message, so nothing in it is asked again
  (see "What was said and sent before counts"); nothing older than when the bot started
  reading the number is answered.

It's channels.json's entry with `"provider": "odoo"` and `odoo_account_id` (4: the
"sr cleaner" WhatsApp account in Odoo), live since 2026-12-08; `"enabled": false` and a
restart turn it off. No change in Meta, and no 360dialog for this number. Limits: replies go as
text (no buttons), only within WhatsApp's 24 h since the customer's last message (the
bot answers what they just wrote, and its next-day reminder goes out before they're over), a few seconds later than on the 360dialog
number; it depends on Odoo's external API (see above) and on Odoo's WhatsApp models, so
re-test it after an Odoo upgrade (`python tests/odoo_number_check.py`, against a fake
Odoo).

**How.** Odoo 19's JSON-2 API (`app/odoo.py`): `POST {ODOO_URL}/json/2/<model>/<method>`,
the method's arguments as JSON, `Authorization: bearer <API key>` and
`X-Odoo-Database`. Not XML-RPC/JSON-RPC: Odoo removes them in Odoo Online 21.1.
Field names are checked against the database (`fields_get`) rather than assumed.
Each change is queued on the request (`request["odoo"]["jobs"]`) and worked
through in the background, in order; the customer never waits for Odoo. A job
that fails stays queued - Odoo down, the key expired - and is retried at the
customer's next message and when the bot starts; the log says why
("Odoo rejected the API key - expired..."), never the key itself.

**Set up (2026-11-17).** Odoo's documentation reserves the external API for the
Custom plan, but on the client's Standard plan it works: checked with a read before
anything was set up. If Odoo starts refusing it, every sync fails, waits and is
retried - the customer's conversation never notices - and the client upgrades then.
Before the first write, the client's data was exported read-only to
`../backups/odoo_sr-cleaner_2026-11-17/` (one JSON per model; not the file contents
of attachments, nor secrets) - the full backup with files is "Descargar copia de
seguridad" in the owner's odoo.com database page. The bot's API key **"Bot WhatsApp"**
belongs to the "Sr Cleaner" user (no extra paid user) and is valid 1 year, until
**2027-11-17**: a new one (Preferencias → Seguridad de la cuenta → Nueva clave API)
goes in `ODOO_API_KEY` before then. `.env` has `ODOO_URL=https://sr-cleaner.odoo.com`,
`ODOO_DB=sr-cleaner` and the key; `ODOO_REVIEW_USER` stays empty - the to-dos go to the
key's user, their only one.

**Still open:** which tag marks customers of the bot's number (`source_tag` in
`config/odoo.json` - the client tags sources as "SR CLEANER.COM/ES" / "SR CLEANER.ES");
the client should change the password they shared and turn on two-factor login (the
bot uses the API key, so that doesn't affect it).

## Next steps (toward the Odoo integration)

1. The texts of the visit's reminder, the yearly message and the bedbug preparation, from the client (each is off until then); the visit in Odoo's Calendar.
2. Odoo: live once the bot restarts with the `ODOO_*` settings (see "Odoo" above). Later: a draft quotation from their products once staff approve the price, and the appointment in their Calendar/Appointments.
3. Deploy the server somewhere persistent (small VPS, Render, Fly.io) instead of ngrok, with a real domain + HTTPS.
