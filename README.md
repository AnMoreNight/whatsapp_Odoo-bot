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
- `app/state.py` — tracks "a human just replied manually" per customer, so the bot goes quiet for a while instead of talking over them.
- `app/whatsapp.py` — sends replies via 360dialog's API. Base URL is per-channel (`channel.api_base_url`), since Sandbox and production use different hosts.
- `app/faq.py` / `faq_data/*.json` — fuzzy-matches text to an answer (one JSON file per service: chinches, colchones, alfombras/moquetas, sofás).
- `app/topic.py` — remembers which service each customer's conversation is about, so a generic follow-up resolves against the right one.
- `app/ai_match.py` — optional OpenAI fallback for questions the fuzzy matcher can't confidently handle (see below).

## AI fallback matching (optional)

Local fuzzy matching (stemming + fuzzy string comparison) handles the vast
majority of phrasing on its own, instantly and for free. But pure text
matching has a real ceiling: it can't bridge a genuine vocabulary gap like
"¿cómo funciona...?" vs "¿qué método utilizan...?" — same meaning, zero
shared words. That's what the OpenAI fallback is for.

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

## Bare service mentions → intake flow (app/intake.py)

A real customer typed **"Eliminar chinches."** and got back an answer about
egg-protein coagulation temperature - a real FAQ entry, just not an answer
to anything they'd actually asked, because they hadn't asked anything
specific. Forcing a fuzzy match on a 2-word phrase that just restates the
service name is inherently arbitrary; there's no "right" entry for it.

Client feedback (`review faq.docx`) gave an exact script for this case:
when a customer names something to clean - "deseo lavar un sofá, estoy en
Córdoba", or several at once ("sofa, sillas y colchón") - ask for whatever's
needed to quote it (a photo, a count, a size), tailored per item, instead
of guessing. `intake.detect_items()` + `intake.looks_like_order_intent()`
catch this: a message naming an item (sofá/sillón/sillas/colchón/
alfombra-moqueta/chinches) with no recognizable question dimension
(price/process/guarantee/time/...) and no `?`. Deliberately not a "strip
known words, nothing left" check like a plain bare-mention detector would
need - the client's own example includes a city name, and there's no way
to enumerate every Spanish city; an *unrecognized* word must not disqualify
intent, only a *recognized* specific-question word should.

Whatever the customer sends next (a photo, a text description, or a real
follow-up question instead) is handled by `app/main.py`'s awaiting-intake
state: non-text is unambiguous fulfillment; text is only treated as
fulfillment if it isn't itself a new question (no `?`) - otherwise it falls
through to normal answering, so a real follow-up right after an intake
prompt doesn't get silently swallowed into "thanks, got it!".

Extended past the client's two literal examples (sofá/sillas, colchón) to
alfombra/moqueta and chinches, by the same pattern already in their own FAQ
pricing answers - flagged in `app/intake.py`'s own docstring as inference,
not instruction, in case the wording should differ there.

## No "talk to a human" button (client feedback: don't reveal it's a bot)

Every button - the handoff one and the old price/process quick-replies -
is now gated behind `settings.enable_buttons` (`ENABLE_BUTTONS` in `.env`,
default `false`). The client's reasoning: a button that offers to connect
you to a person is itself a tell that whatever just replied wasn't one -
directly works against "customers shouldn't know it's AI". `_send_reply()`
sends plain text while the flag is off; flip it on to restore buttons
everywhere they were used before, no other code changes needed.

## Greeting (client feedback: natural, not self-identifying, time-aware)

Replaced `"¡Hola! Soy el asistente virtual..."` with exactly the client's
own script: a time-of-day salutation + "¿Qué desea lavar? ¿En qué ciudad se
encuentra?" - no self-identification, no service bullet list.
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
     -d '{"url": "https://<your-ngrok-id>.ngrok-free.app/webhook/sandbox"}'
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

Edit `.env` if you want to change `HUMAN_PAUSE_MINUTES` (default 60) or set `WEBHOOK_SHARED_SECRET` (only useful if the Hub lets you attach a custom header per webhook — check when you get there).

## 3. Run the server

```powershell
uvicorn app.main:app --reload --port 8000
```

`http://localhost:8000/health` should return `{"status":"ok"}`.

## 4. Expose it and register 2 webhooks

For local dev, tunnel with [ngrok](https://ngrok.com/download):

```powershell
ngrok http 8000
```

In the 360dialog Hub, for **each channel separately**, set its webhook URL to:

```
https://xxxx.ngrok-free.app/webhook/<that channel's id>
```

i.e. the Madrid channel points at `/webhook/a7f3c9-store-madrid`, Valencia at `/webhook/b1e8d2-store-valencia`. This is how the bot tells the two numbers apart — there's no shared/single webhook URL.

## 5. Test it

- Message either number from an external phone → should get the FAQ reply, logged in the terminal as `[channel-id] message from ... matched ...`.
- Reply manually to that same customer from the WhatsApp Business App → terminal logs `human agent messaged ... pausing bot for 60 min`.
- Message again from that customer within the pause window → terminal logs `bot paused ... skipping auto-reply`, and the bot stays silent so the human can keep handling it.
- Repeat on the second number and confirm it's independent (pausing on one number doesn't affect the other, or other customers).

## Customizing the FAQ

Same as before — edit `faq_data.json`:

```json
{ "id": "unique-id", "questions": ["a few phrasings"], "answer": "the reply" }
```

## Known limits of this version

- In-memory dedupe + human-pause state — resets on restart, and wouldn't be shared if you ever ran multiple server processes (move to Redis/DB first if you scale out).
- Webhook payload field names (`smb_message_echoes`, `message_echoes`, the `history` event shape) are implemented per 360dialog's current docs — worth a quick sanity check against real payloads in your terminal logs once a channel is live, since BSPs occasionally adjust these.
- Text messages only; no buttons/lists/templates yet.
- Still simple fuzzy keyword matching — fine for a focused FAQ set.

## Next steps (toward the Odoo integration)

1. Swap specific FAQ lookups for live Odoo queries (order status, stock, ticket creation) via `xmlrpc.client` or `odoorpc`.
2. Add per-customer conversation state (SQLite/Postgres) once flows need more than one message.
3. Deploy the server somewhere persistent (small VPS, Render, Fly.io) instead of ngrok, with a real domain + HTTPS.
4. Once volume grows, revisit whether the in-memory dedupe/pause state needs to move to Redis.
