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
- `config/price_list.json` — the client's price table (their price sheet): one row per tariff zone, one column per item (colchón 90…180 cm, sillón, sofá 2/3 plazas with and without chaise longue, rinconera). Prices are changed here.
- `config/pricing.json` + `app/pricing.py` — the client's pricing rules as data: which item of the price table a request's details point to; computes the internal suggested price staff approve (see "Client data" below).
- `config/locations.json`, `config/zones.json` + `app/locations.py` — town / postal code → municipality → province → tariff zone. `zones.json` is the zones of the price sheet (which provinces, their main cities, where there's no service); `locations.json` is the client's postal-code spreadsheets, already converted, and the only copy: towns they send later are added to it directly (`postal_codes`: code → town; `municipalities`: name, province, postal codes; `town_aliases` / `province_aliases`: other names customers use - "Santiago", "Vizcaya", "Mallorca").
- `config/client_reference.json` — what the client told us in the documents they shared, quoted, for the other config files to cite. Not read at runtime.
- `app/quote.py` — the quote request built when the intake is complete: its record, its status lifecycle and the summary card staff review.
- `app/staff.py` — tells staff by WhatsApp that a request is waiting for their price (see "Staff are told" below).
- `app/odoo.py` + `app/odoo_sync.py` + `config/odoo.json` — the client's Odoo: each request goes to the customer's contact (found by phone, or created, tagged with the client's own service/province tags) as a note with the card and photos, plus a "Revisar presupuesto" to-do; a company's request also as a CRM opportunity (see "Odoo" below). Off while `ODOO_URL` / `ODOO_API_KEY` are empty.
- `app/background.py` — runs work alongside the conversation (forwarding photos to staff, the Odoo sync) so the customer's reply never waits for it.
- `app/aftercare.py` — what the bot says when it isn't collecting a request, above all while staff have it: "¿Tiene alguna otra pregunta?" after a thanks, a goodbye after a "no", "Dígame." to "una consulta", "our team is reviewing it" to a price question, "se lo pasamos a nuestro equipo" for anything else (see "While staff have the request" below).
- `app/whatsapp.py` — sends replies via 360dialog's API. Base URL is per-channel (`channel.api_base_url`), since Sandbox and production use different hosts.
- `app/faq.py` / `faq_data/*.json` — matches text to an answer (one JSON file per service: chinches, colchones, alfombras/moquetas, sofás; `general.json` for company-wide questions).
- `app/topic.py` — spots which FAQ topic a message names, so a generic follow-up resolves against the right one (the topic itself is remembered on the conversation).
- `app/ai_match.py` — optional OpenAI classifier: picks an FAQ entry when the fuzzy matcher can't or isn't sure, reads the services/details/city a customer's message gives us, and what their photo shows (see below). Never writes a message itself, never sets a price.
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
  files ("en cordoba para el lunes" → Córdoba) or a capitalised name; a known
  town or province after "de" ("somos una empresa de Toledo") or in a short
  part of the message ("Sofá 2 plazas con chaise longue, Huesca", "estoy en
  mallorca"). A town whose name is an everyday word in the bot's own texts
  (camas, tarifa, feria, ronda...) is only taken after "en" or as the answer to
  our city question. Exact names only - no fuzzy guessing ("Mañana" is one
  letter from the town Añana), typos are left to the AI or staff. A short
  reply to the city question is the town unless it's something else - a when
  ("Urgente", "A finales de mes"), a sí/no, a thanks, a price question. A
  postal code answers the city question too;
- the when: the reply to "¿Para cuándo lo necesitaría?" unless it's about the
  item ("solo tienen tela en el asiento" - a note); and a message that's
  nothing but a when even if we didn't ask ("Para el viernes" while staff had
  the chat, "Urgente" to the city question) - every word a time word or the
  small words around one, so "Mañana le mando la foto" isn't;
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
  sometimes several in one webhook (all are handled) - get **one** reply: each photo
  is read as it arrives, but the reply waits until none has come for
  `PHOTO_BURST_SECONDS` (3). Before, the sofa's photo was answered with "¿Nos podría
  mandar una foto del sillón?" while the armchair's was on its way, and a request
  completed by the first photo sent staff one notice and the customer "Se la pasamos a
  nuestro equipo" for each of the others; now the notice carries all of them. If the
  customer's next message is answered meanwhile, that reply stands for both;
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
carpet per m² (the sheet has no columns for these yet). Surcharges (white/light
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
- whether awnings (toldos) are in scope;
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

It also decides when the local match isn't sure. The local score
(`token_set_ratio`) rates one way only: a message whose words are all inside an
FAQ question counts as a perfect match however much of the question is missing -
"Esta semana" scored 100 against "¿Hacen recogida de alfombras los fines de
semana?", "El sofá es de piel" matched "¿Tienen servicio de limpieza de sofás?".
So a local match only stands on its own when the message and the question have
the same words both ways (`matches_both_ways`, same threshold); otherwise it's a
candidate and the AI picks that entry, another, or none. Something the customer
says about their own case that an entry resolves is answered ("Vivo en un tercero
sin ascensor" -> the portable-machines answer, "Es un colchón viscoelástico" ->
the viscoelastic one); a date, a time or an address for the appointment gets
none ("El fin de semana no puedo" is not "¿Trabajan los fines de semana?"), and
while staff have the request it's passed on to them. Without an API key the
local match is used as before - and so it is when the AI can't be reached (no
credit left, network down: `ai_match.Unavailable`), which is not the same as the
AI finding nothing. Messages are then read by the local rules and a photo just
counts as received, so the bot carries on as it does without a key; the log says
`OpenAI ... failed` with the reason (`429 insufficient_quota` = add credit at
platform.openai.com). Checked by running every case with a key out of credit:
the same replies as with no key.

With no entry at all, a question naming something we clean ("¿Hacen limpieza de
colchones a domicilio?") is answered the way staff do: "¡Claro!" and the questions
to quote it - not "no le he entendido". Only a question about nothing we clean
gets that.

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
incluido?" -> "¡Hola! ¡Buenas tardes! ¡Todos nuestros precios...".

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
acknowledgement ("vale", "ok gracias", 👍) gets at most one photo reminder - or
what we still need, if we haven't asked it yet - then no reply. A reply that isn't a question never falls through to the FAQ's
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

**While staff have the request** (`app/aftercare.py`). The client's process:
the owner reviews, adjusts and approves the estimate before it's sent - the
price, the customer's answer and the appointment are staff's. That pauses the
*price*, not the conversation: customers keep writing while they wait, and get an
answer like a receptionist's, not silence:

| the customer writes | the bot |
|---|---|
| "Muchas gracias", "ok, gracias" | "A usted. ¿Tiene alguna otra pregunta?" (once - a further "ok" gets nothing). *Otra*: they've been helped already - not a fresh "¿En qué le podemos ayudar?" |
| "No, nada más" (to that) | "Muy bien. Que tenga una buena tarde." (buen día / buena tarde / buena noche by Spain's clock) |
| "Sí, una cosa" (to that), "Una consulta" | "Claro, dígame." ("¡Hola! ¡Buenas tardes! Dígame." when it opens with a greeting) |
| "No, quería saber si hacen factura" | the answer - only a bare sí or no answers our question |
| "Gracias, hasta luego" | "A usted. Que tenga una buena tarde." |
| "Hola", "Hola, buenos días" | "¡Hola! ¡Buenas tardes! ¿Tiene alguna otra pregunta?" - the request isn't started over |
| an FAQ question ("¿Cuánto tarda en secarse?"), or something about their case an FAQ answer resolves ("vivo en un tercero sin ascensor") | its answer |
| "¿Cuánto me costaría?", "¿Ya tienen el presupuesto?" | "Nuestro equipo ya está revisando su solicitud. En breve le confirmamos el precio." |
| a new item ("También quiero limpiar un colchón") | its details are collected (city, date and the sofa aren't asked again), then the same request is updated and staff are told again - "el cliente ha añadido colchón..." under *Revisar* |
| a photo | read like any photo: something new in it is added as above; another photo of the sofa: "¡Gracias! Se la pasamos a nuestro equipo." |
| anything else - a date, when they're free, an address, their location | "De acuerdo, se lo pasamos a nuestro equipo." (a question: "Se lo consultamos a nuestro equipo y en breve le respondemos.") - staff see it in the chat |
| a 👍 or a reaction | nothing |

The same thanks / "¿otra pregunta?" / goodbye replies follow an FAQ answer when
no request is open. The bot only goes quiet while staff write by hand: each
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

Later, the Odoo approval step can close it instead.

**Staff are told** (`app/staff.py`). When a request is complete - and again when
the customer adds an item to it - each number in `STAFF_NOTIFY_NUMBERS` gets a
WhatsApp message from the business number the customer wrote to: "Solicitud de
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

Edit `.env` if you want to change `HUMAN_PAUSE_MINUTES` (default 60), `REVIEW_PAUSE_DAYS` (default 14 - how long a completed request stays open with staff when the chat goes quiet), set who's told about new requests (`STAFF_NOTIFY_NUMBERS`, `STAFF_NOTIFY_TEMPLATE` - see "Staff are told"), turn off photo reading (`PHOTO_ANALYSIS=false`), or set `WEBHOOK_SHARED_SECRET` (only useful if the Hub lets you attach a custom header per webhook — check when you get there).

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
- Finish a quote request (city, photo, details, when) → after "En breve le confirmamos todo" each `STAFF_NOTIFY_NUMBERS` phone gets "Solicitud de presupuesto para revisar..." with the card (terminal: `staff told about request ...`). Then write "gracias" (→ "¿Tiene alguna otra pregunta?"), an FAQ question (→ its answer), "¿cuánto me costaría?" (→ the team is reviewing it), "también quiero limpiar un colchón" (→ its questions, then the same request updated and staff told again). Type `/bot` in that chat from the Business App to close the request.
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
| a request goes to staff | the customer's **contact**, found by phone (`phone_sanitized`, or the last 9 digits) - also one Odoo's WhatsApp app created for the other number, so the two numbers share it - or created once with name, phone, city, postal code and country; an existing contact only gets a city/postal code/country it doesn't have. **Tags**: the client's own, from `config/odoo.json` - the service's ("Individual tapiceria" for sofás/sillones/sillas, "Colchon", "Cliente alfombra", "Limpieza MOQUETAS", "Final de Obra", "Chinches", "Limpieza FOTOVOLTAICAS") and the province's ("Sevilla", "Málaga"... - "La Coruña", "Vizcaya", "Guipúzcoa", "Islas Baleares", "Jaen" where they spell it their way); only tags that exist, only ever added. On it: an **internal note** with the summary card (the same as staff get on WhatsApp) and the customer's photos attached, and a **To-Do "Revisar presupuesto"** for `ODOO_REVIEW_USER`, due today |
| it's a company's request ("somos una empresa", "la oficina", a hotel...; an office carpet; end-of-works of premises or an office) | also a **CRM opportunity** linked to the contact - skipped if the CRM app isn't installed |
| an item is added while staff have it | a note "El cliente ha añadido ... a su solicitud" with the card and that item's photos |
| another photo of what staff have | a note with the photo |
| staff close the request with `/bot` | the to-do is marked done |

The bot's chats stay in the WhatsApp Business App: Odoo's Conversaciones can't
host a number connected through 360dialog (Odoo's WhatsApp app needs its own
direct Meta connection). Approving the price or booking the appointment in Odoo
are possible next steps, not done.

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

1. Price approval by staff from the summary card (approve / adjust with a reason), then the bot sends the approved price; follow-ups for no answer, rejected or postponed requests; scheduling once accepted - the request record already has the fields and statuses for each.
2. Odoo: live once the bot restarts with the `ODOO_*` settings (see "Odoo" above). Later: a draft quotation from their products once staff approve the price, and the appointment in their Calendar/Appointments.
3. Deploy the server somewhere persistent (small VPS, Render, Fly.io) instead of ngrok, with a real domain + HTTPS.
