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
                                             pauses the bot for that customer)
```

- `app/channels.py` — registry of your WhatsApp numbers, loaded from `channels.json`. Each number = one 360dialog channel = one API key.
- `app/main.py` — webhook route `/webhook/{channel_id}`; routes each event by type (customer message / human-app echo / history sync).
- `app/conversation.py` + `app/store.py` — everything the bot knows about one customer (services requested and their details, city, photos, current question, FAQ topic, human-takeover pause...), keyed by phone number and stored in SQLite (`DATABASE_PATH`, default `data/bot.db`) so it survives restarts. Both WhatsApp numbers share the same record.
- `config/services.json` + `app/services.py` — the service catalog: how each service is recognised and which details it needs (see "Services and details" below).
- `config/pricing.json` + `app/pricing.py` — the client's pricing rules as data; computes the internal suggested price staff approve (see "Client data" below).
- `config/locations.json`, `config/zones.json` + `app/locations.py` — town / postal code → municipality → province → tariff zone. `locations.json` is the client's postal-code spreadsheets, already converted, and the only copy: towns they send later are added to it directly (`postal_codes`: code → town; `municipalities`: name, province, postal codes).
- `config/client_reference.json` — what the client told us in the documents they shared, quoted, for the other config files to cite. Not read at runtime.
- `app/quote.py` — the quote request built when the intake is complete: its record, its status lifecycle and the summary card staff review.
- `app/staff.py` — tells staff by WhatsApp that a request is theirs and the bot has gone quiet for that customer (see "Staff are told" below).
- `app/whatsapp.py` — sends replies via 360dialog's API. Base URL is per-channel (`channel.api_base_url`), since Sandbox and production use different hosts.
- `app/faq.py` / `faq_data/*.json` — matches text to an answer (one JSON file per service: chinches, colchones, alfombras/moquetas, sofás; `general.json` for company-wide questions).
- `app/topic.py` — spots which FAQ topic a message names, so a generic follow-up resolves against the right one (the topic itself is remembered on the conversation).
- `app/ai_match.py` — optional OpenAI classifier: picks an FAQ entry when the fuzzy matcher can't, reads the services/details/city a customer's message gives us, and what their photo shows (see below). Never writes a message itself, never sets a price.
- `app/intake.py` — greeting + the intake: works out what's still missing for each requested service and asks for it (see "Intake" and "Services and details" below).

## Services and details (Phase 3 foundation)

`config/services.json` lists every service the bot can take a request for -
sofá, sillón, sillas, colchón, alfombra, moqueta, limpieza de fin de obra,
chinches, placas solares - with the details each one needs. Adding a service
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
- Several services in one conversation each get their own block ("un sofá,
  seis sillas y dos colchones" → sofa, chairs ×6, mattresses ×2), each asked
  only for what it's missing.
- Types: `photo` (satisfied by any photo/video/file received), `integer`,
  `number`, `boolean`, `text`, `choice` (`choices` guide the AI - the mattress
  sizes 90/105/135/150/180, rug materials...; an answer outside them is kept
  as typed and flagged on the summary card).
- A detail's `label` is shown on the summary card and also tells the local
  reader (below) what customers call it - "3 plazas", "sin chaise", "120 m²" -
  so it keeps the customer's own words.
- `from_photo: true` marks a detail a photo can show - how many items, seats,
  chaise longue, colour, upholstery, a rug's material, dirt level, a site's
  condition, solar panels and their access. The AI reads every one it can see in
  the customer's photo (see "Reading the customer's photos" below) and what it
  read isn't asked; what it couldn't read is. Sizes and measurements are left
  unmarked: a photo can't measure, so they're always asked.
- `human_review: true` (chinches) marks the request for staff review.
- When several items need a photo, one request covers all of them ("¿Nos
  podría mandar fotos de lo que desea lavar (sofá y colchón)...?") instead of
  one question per item.

When everything required is in, the bot asks **"¿Para cuándo lo
necesitaría?"** (last, once the job itself is clear - the owner wants urgent vs.
planned on the card), then sends "En breve le confirmamos todo" and builds a
quote request (see "Client data → config/" below). Details sent after that
update the same request; a new service named after that extends it.

**Reading the customer's messages.** With an OpenAI key, `ai_match.ai_extract`
reads each intake message against this catalog - services (also ones described
without their keyword, "tengo bichos en la cama"), details, city (official
spelling, typos corrected) and its province, postal code, when it's needed, and
whether it's really a question. Everything it returns is validated against
`config/services.json` (unknown services/details and badly typed values are dropped;
a city the customer didn't write is ignored).

Without a key (or when a call fails), `intake.read_locally()` reads by rules,
and only stores what fits:
- services by keyword, counts ("seis sillas"), details stated outright anywhere
  ("sofá de 3 plazas sin chaise", "colchón de 135", "unos 120 m2");
- the town after "en ..." / "vivo en ..." when it's a town in the client's
  files ("en cordoba para el lunes" → Córdoba) or a capitalised name; a town
  written alone ("Alcalá de Guadaira (Sevilla)") when we asked for the city.
  Exact names only - no fuzzy guessing ("Mañana" is one letter from the town
  Añana), typos are left to the AI or staff;
- a reply as the answer to what we just asked - each sentence about the
  service it names, the rest about what we asked; a number, yes/no or choice
  only when the reply says one (raw words never fill those fields); a reply
  that answers nothing and names the item is kept as a note and the question
  stays open.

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
  colour, material, dirt level, solar panels and where they're installed. What it
  reads isn't asked and the price is worked out from it; **only what it couldn't
  read is then asked** (a sofa photo with the seats but no clear chaise longue →
  "¡Gracias! ¿Tiene chaise longue?"; with everything → "¡Gracias! ¿Para cuándo lo
  necesitaría?"). A photo that can't be read (or with the AI off) answers nothing,
  so the missing details are asked as before. Sizes and measurements aren't read
  - a photo can't measure;
- the customer's own words always win - said before or after the photo - and
  where they and the photo disagree the card flags it ("sofá: número de plazas
  - el cliente: 2, la foto: 3");
- each item needs a photo of it: when the photos were read and none shows an
  item (the sofa's photo for a sofa and two armchairs, an empty room), the bot
  asks once for one of it ("¡Gracias! ¿Nos podría mandar fotos de lo que desea
  lavar (sillas y colchón)...?"), then leaves it to staff;
- an item added later ("y también los sillones, son dos") always gets a reply;
- a photo sent before saying what it is ("[foto]" as the first message) names
  the service when it shows exactly one thing; otherwise the bot asks;
- the reader counts a sofa's seats without the chaise longue (on an L-shaped
  sofa, the straight part; on a corner or U sofa, all sides), counts items only
  when all of them are in the picture, and leaves out anything it can't see
  clearly - a wrong value is worse than asking. Those are then asked;
- text sent with the photo (a caption, "este es el sofá, estoy en Écija") is
  read like a message.

Only images are read - videos and documents still just count as received. A
photo that can't be downloaded or read (the Sandbox doesn't serve media) just
counts as received, as before, and the card says to look at it in the chat. A
photo takes ~5-10 s to read, so the "¡Gracias!" after it comes that much later.
The photos are sent to OpenAI; `PHOTO_ANALYSIS=false` in `.env` turns reading
off (photos then only count as received).

**FAQ in the middle.** A question during an intake is answered from the FAQ,
followed once by what we're still waiting for ("...Cuando pueda, envíenos la
foto para poderle brindar su presupuesto."), so the customer is brought back
without being nagged on every question.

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
| `pricing_rules` - the variables behind each quote | `config/pricing.json` |
| `conversations` - two real staff conversations | the known prices (sofá 3 plazas 130 €, sillón 60 €), how price requests are handled, two replayed test conversations |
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
  - sofá (cantidad de sofás: 1, número de plazas: 3, tiene chaise longue: no)
  - sillón (cantidad de sillones: 2) - De una plaza
Para cuándo: Cuando tengáis hueco
Fotos: 2 recibida(s), en el chat
Precio sugerido: 250 €
  - 1 x sofá: 130 €
  - 2 x sillón: 120 €
Revisar:
  - sofá: nivel de suciedad (ver foto)
  - descuento por varios artículos a criterio del equipo (ej.: 190 € -> 170 €, 250 € -> 220 €)
```

That's the client's real conversation 2 replayed through the bot: 250 € is
exactly the staff's total before their discount. Without a price for something,
"Precio sugerido: sin calcular" lists what's missing ("falta: sofá: falta el
precio para número de plazas 3").

With photo reading on, each photo's description goes under "Fotos", values
read from a photo are marked `(foto)`, and a photo that disagrees with what
the customer said is flagged:

```
Qué desea lavar:
  - sofá (cantidad de sofás: 1, número de plazas: 2, tiene chaise longue: no, color de la tapicería: beige (foto), material de la tapicería: cuero (foto), nivel de suciedad: bajo (foto))
Fotos: 1 recibida(s), en el chat
  - Sofá de cuero beige de tres plazas, con desgaste y arrugas visibles, sin manchas destacables.
...
Revisar:
  - sofá: número de plazas - el cliente: 2, la foto: 3
```

**Pricing** (`config/pricing.json`, `app/pricing.py`). Deterministic rules
only - the AI never sets a price. **Prices differ by region**: every price is
given per tariff zone (`{"sevilla": 130, "cordoba": null, "malaga": null}`), and
the estimate uses the customer's zone ("Estimación (tarifa Córdoba)" on the card).
A single number is refused at startup, so one zone's price can't be charged in
another; a town outside every zone, or one we couldn't place, gets no tariff and
staff price it. On top of the zone's price, specific towns can add extra euros
(`adjustments` in `config/zones.json` - the client's "10 / 20 euros más" for
wealthier towns). Base price per unit, by a detail (sofa by
seats, mattress by size, chairs by upholstery), or per m² (rugs by material,
office carpet); surcharges (chaise longue, white/light colour, high dirt level,
pet urine); quantity discounts; multi-item discount; `manual: true` for fin de
obra, chinches and placas solares. **`null` means the client hasn't given that
price yet**: the estimate then has no suggested total and lists exactly what's
missing ("Faltan precios: colchón: falta el precio para medida (cm) 135"), so
staff price it by hand. A detail the reader couldn't interpret is listed under
"Comprobar" rather than silently priced as "no surcharge". Details read from a
photo price like the customer's own - a photo showing "suciedad alta" adds that
surcharge (unpriced for now, so it shows under "Faltan precios"). Not implemented on
purpose: "si se ve casa lujosa, se puede subir un poco" - the price doesn't
depend on how wealthy a customer looks; staff can still adjust the approved
price, with a reason.

**Location** (`app/locations.py`). Postal code first (its first two digits
are the province - the official rule), then the town name in
`config/locations.json` (accents, case, "Sevilla capital", "Alacant /
Alicante", "Albuera (La)" all handled; exact names only), then the province the
AI read for a town that isn't listed. The province gives the tariff zone (`config/zones.json`:
Sevilla, Córdoba, Málaga). Outside those, or unresolved, the request still goes
through and the card says why staff should look ("fuera de la zona habitual
(Madrid) - acordar desplazamiento").

**Still needed from the client** (the structure is ready for each; full list
in `client_reference.json` → `pending`):
- the missing prices (the `null`s in `config/pricing.json`), for each zone, and the multi-item discount rule. Only two Sevilla prices are known (3-seat sofa 130 €, armchair 60 €), so Córdoba and Málaga requests have no suggested total yet; most urgent after those are the dirt surcharges (suciedad media / alta): photos now give the dirt level, and an unpriced surcharge leaves the request without a suggested total;
- whether they agree to customers' photos being sent to OpenAI to read them (GDPR) - `PHOTO_ANALYSIS=false` turns it off;
- which municipalities get the "+10/20 €" wealthy-town adjustment (`adjustments` in `config/zones.json`);
- whether awnings (toldos) are in scope;
- postal-code data: no Cantabria, Ceuta, Melilla or Navarra, and only the main towns (37 in Sevilla, 35 in Córdoba, 22 in Málaga) - other towns resolve through the AI's province; "Cabanillas de la Sierra" appears under both Cáceres (10134) and Madrid (28721), so it's treated as ambiguous.

## AI fallback matching (optional)

Local fuzzy matching (stemming + fuzzy string comparison) handles the vast
majority of phrasing on its own, instantly and for free. But pure text
matching has a real ceiling: it can't bridge a genuine vocabulary gap like
"¿cómo funciona...?" vs "¿qué método utilizan...?" — same meaning, zero
shared words. That's what the OpenAI fallback is for.

**Model** (`.env`): `gpt-6-astra`, OpenAI's flagship, for every AI call - cost
not a factor. Messages and the FAQ pick (`OPENAI_MODEL`, `OPENAI_REASONING_EFFORT=low`;
astra doesn't accept `none`) take ~4 s (up to 12 s). **Photos** - where most of
a quote's details come from - have their own settings (`OPENAI_PHOTO_MODEL`,
`OPENAI_PHOTO_REASONING_EFFORT=high`) and are sent at full resolution: the
model first writes a technician's analysis (type, size, how it counted the
seats, material, condition, what complicates the job), then fills the details
from it. On the client's own test photo (a beige microfibre sofa with chaise
longue, partly taken apart) every GPT-6/5.5/o3 model read 3 seats, chaise longue,
microfibre and medium dirt with this prompt - the earlier prompt, which told the
model to leave out anything it couldn't count "without doubt", got none of the
seats or the chaise; astra with `high` gave the most precise analysis (which side
the chaise is on, pull-out seats, foam exposed, access limited by the table) in
20-50 s. The webhook is answered before the AI runs, so a slow reading never
makes WhatsApp re-send the message; the customer gets the next question once the
photo is read. Faster: `OPENAI_PHOTO_REASONING_EFFORT=low` (~15 s), or
`gpt-6.1-terra` with effort `none` (~5 s, same values on those photos, a shorter
analysis).

**How it's scoped, deliberately:**
- **Fallback only** — it's never called when local matching already found a
  confident answer. Most messages never touch the API at all.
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
of guessing. `services.detect_services()` + `intake.looks_like_order_intent()`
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
capped relative to each trigger's own length (`faq.is_greeting_like()`),
on plain cleaned text (lowercase, accents stripped, punctuation dropped -
*not* run through the FAQ stemmer/truncator, which is what collapsed
"chinches" down to something coincidentally close to "hi" in the first
place). A trigger like "hola" (4 letters) only matches within 1 edit;
"chinches" is nowhere close by absolute distance no matter how it's
normalized. This removes the failure mode structurally rather than
patching another one-off threshold - a future short service name won't
coincidentally collide with a short greeting trigger.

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

"En breve le confirmamos todo" only goes out once nothing is missing; while a
requested photo is outstanding, the bot uses the client's own wording above.
It never repeats a question within a minute of asking it (customers often send
several messages in a row - "Un saludo, gracias" right after the question
isn't a reason to ask again); if the customer moves on without answering, a
minute or more later, the still-missing part is asked again. An
acknowledgement ("vale", "ok gracias", 👍) gets at most one photo reminder,
then no reply. A reply that isn't a question never falls through to the FAQ's
"no te he entendido": a remark ("el sofá no se aprecia bien") is kept as a
note for staff; a change before the closing line ("ah no, estoy en Sevilla")
updates what we have.

**How a reply opens.** Staff don't react to every message, and the client asked
for no "¡Perfecto!" at all ("se usa mucho la palabra perfecto, no poner eso, que
sea más natural"), so the opener follows what the customer just did (`_opener` /
`_ask_next` in `app/main.py`):

| The customer... | The reply opens with |
|---|---|
| greets first | the client's greeting ("¡Hola! ¡Buenas tardes!") - with the customer's own "buenos días / buenas tardes" when they said one, else Spain's clock |
| asks for something - names what to clean, a price, adds an item | "¡Claro!" |
| says what to clean because we asked ("¿Qué desea lavar?" → "Un sofá") | "Muy bien." |
| describes a pest problem ("tengo bichos en la cama que me pican") | "Entendido." |
| sends a photo or their location | "¡Gracias!" |
| answers our question | nothing - the next question is the reply |
| says something else while we still need the same answer | "De acuerdo." |

The closing is "Muchas gracias. En breve le confirmamos todo." - or "Gracias por
la foto. En breve le confirmamos todo." when the photo was the last thing
missing. A "sí" or "no" answering a yes/no question ("¿Tiene orines de perro o
gato?") is read as the answer, not as an "ok" to let pass, and "3 y sí" answers
"¿Cuántas plazas...? ¿Tiene chaise longue?" in one go. After "¿Para cuándo lo
necesitaría?", a reply about the item that says no time ("son 6 plazas", "el
sofá es gris") is read as a detail or a note, not as the date.

**After the closing line the bot steps back.** The client's process: "el bot se
pausa y el propietario revisa, ajusta y aprueba la estimación antes de
enviarla" - and the price, the customer's answer and the appointment are all
staff's. So once the request is complete, the bot sends nothing more to that
customer: a greeting, a question, another photo, a new item, "vale, de acuerdo"
to the price all get no reply (and no read receipt), and staff answer them from
the WhatsApp Business App, where they see the whole chat. The request card isn't
changed by those later messages. The bot comes back when:
- staff type `/bot` in the chat - the next message starts a new request (the
  customer sees the `/bot` message, so it can go at the end of a normal reply:
  "Le esperamos el lunes /bot");
- or the chat - customer and staff - has been quiet for `REVIEW_PAUSE_DAYS`
  (default 14, so a job booked a week or two ahead isn't interrupted).

Later, the Odoo approval step can end it instead, when staff close the request.

**Staff are told** (`app/staff.py`). The moment the bot goes quiet, each number
in `STAFF_NOTIFY_NUMBERS` gets a WhatsApp message from the business number the
customer wrote to: "Nueva solicitud de presupuesto. El bot ha dejado de
contestar a este cliente hasta que ustedes terminen.", the summary card above,
and "Cuando terminen con este cliente, escriban /bot en su chat y el bot volverá
a atenderle." Staff then find the customer's chat in the Business App by name or
number.

WhatsApp only delivers free text to someone within 24 h of their last message
to the business number, so for production the notice needs an approved
**message template** (`STAFF_NOTIFY_TEMPLATE`). Create it in the 360dialog Hub
(WhatsApp Manager → Message templates) on each business number that should send
it: category **Utility**, language **Spanish (es)**, name e.g.
`solicitud_presupuesto`, body exactly `TEMPLATE_BODY` in `app/staff.py`:

```
Nueva solicitud de presupuesto. El bot ha dejado de contestar a este cliente hasta que ustedes terminen.

Cliente: {{1}}
Ciudad: {{2}}
Qué desea lavar: {{3}}
Para cuándo: {{4}}
Fotos: {{5}}
Precio sugerido: {{6}}
Revisar: {{7}}

Cuando terminen con este cliente, escriban /bot en su chat y el bot volverá a atenderle.
```

Meta reviews it (usually minutes to a day) and charges a small fee per template
message. Template fields can't hold line breaks, so lists are joined with ";" and
long ones are cut to fit WhatsApp's 1024-character limit - the full card is in
the log. Without a template the notice goes as plain text: fine for testing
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
with "¡Claro!" (or the greeting, if the first message opens with one) - because
that's how the client's staff answer it in their real conversations: they
collect city, photo and details, then give the price. A price question that
names no service is still answered from the FAQ.

**Reading replies.** What a reply *means* - a city? a detail? actually a
question? - is read by OpenAI (`ai_match.ai_extract`), the same classify-only
pattern as the FAQ fallback; with no API key (or if a call fails) local rules
take over (`intake.read_locally()`). Costs ~2-4s per text reply during an
intake; messages with "?" skip the AI and go straight to the FAQ - except a
price request that names a new service ("¿y cuánto costaría un colchón?"),
which adds it to the quote.

**Other message types.** A photo/video/document answers the photo request; a
photo is also read (see "Reading the customer's photos"), and text sent with it
is read like a message. A photo out of the blue that shows one thing carries on from there
("¡Gracias! ¿En qué ciudad se encuentra?"), otherwise it gets "¡Gracias! ¿Qué
desea lavar? ¿En qué ciudad se encuentra?". A shared location
answers the city - sent first, it starts the request ("¡Gracias! ¿Qué desea
lavar?"). A voice note gets "Disculpe, ¿me lo podría escribir?" (every line the
bot writes uses "usted", like the client's own wording). Reactions and
stickers get no reply. A greeting mid-intake picks up where it left off
instead of starting over. Each customer's messages are processed one at a
time (per-customer lock), so a photo sent while the AI is still reading the
previous text can't overtake it. An unfinished intake untouched for 24h is
dropped - a message after that starts a new one.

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

Edit `.env` if you want to change `HUMAN_PAUSE_MINUTES` (default 60), `REVIEW_PAUSE_DAYS` (default 14 - how long a completed request stays with staff when the chat goes quiet), set who's told about new requests (`STAFF_NOTIFY_NUMBERS`, `STAFF_NOTIFY_TEMPLATE` - see "Staff are told"), turn off photo reading (`PHOTO_ANALYSIS=false`), or set `WEBHOOK_SHARED_SECRET` (only useful if the Hub lets you attach a custom header per webhook — check when you get there).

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
- Message again from that customer within the pause window → terminal logs `bot paused ... skipping auto-reply`, and the bot stays silent so the human can keep handling it.
- Finish a quote request (city, photo, details, when) → after "En breve le confirmamos todo" the bot answers nothing more (`bot paused ... (request with staff for the price)`) until you type `/bot` in that chat from the Business App - and each `STAFF_NOTIFY_NUMBERS` phone gets "Nueva solicitud de presupuesto..." with the card (terminal: `staff told about request ...`).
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

## Known limits of this version

- Conversation state and seen-message ids live in a local SQLite file, which assumes one server process. Running several workers would need a shared database (e.g. PostgreSQL) and a shared per-customer lock.
- One block per service type: "un sofá de 3 plazas y otro de 2" is recorded as one sofa block (the second size goes into its notes), not two.
- Webhook payload field names (`smb_message_echoes`, `message_echoes`, the `history` event shape) are implemented per 360dialog's current docs — worth a quick sanity check against real payloads in your terminal logs once a channel is live, since BSPs occasionally adjust these.
- Photos are read one by one as they arrive: when a customer sends several in a row, a later one can answer what the bot just asked after the first (the customer then gets the next question too). Videos and documents aren't read, and on the Sandbox no photo is (it can't download media). Whether a photo arrived is counted per request, not per item (a customer may send the sofa and the armchairs before naming the armchairs). The bot can't listen to voice notes. Replies are plain text (buttons are off by default).
- FAQ matching is local (stemming + TF-IDF + fuzzy) with the AI as fallback - fine for a focused FAQ set.
- The local reader (no AI) only understands what's stated outright or answers our own question: a remark in reply to "¿Para cuándo?" is stored as the timing, and a free-text detail (colour, measurements) takes whatever the reply says. Staff see it as typed on the card; with the AI on, this doesn't arise.
- Quote requests are built and logged, and the approval/sending steps aren't wired yet (next steps).

## Next steps (toward the Odoo integration)

1. Price approval by staff from the summary card (approve / adjust with a reason), then the bot sends the approved price; follow-ups for no answer, rejected or postponed requests; scheduling once accepted - the request record already has the fields and statuses for each.
2. Odoo: create the contact, the quote and the appointment from the request record (`xmlrpc.client` / `odoorpc`). Two things to settle first (`client_reference.json` → `odoo`): the client uses only Odoo's conversations, contacts and WhatsApp templates today, not the CRM (they'd want it for company proposals), and their plan (Standard) may not allow external API access.
3. Deploy the server somewhere persistent (small VPS, Render, Fly.io) instead of ngrok, with a real domain + HTTPS.
