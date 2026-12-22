# Saudi Property Matcher

**نظام المطابقة الذكية بين طلبات الواتساب والعروض العقارية**

Reads property requests written in informal Saudi Arabic, finds live listings on
Saudi portals, and scores each listing against the request, with an Arabic
explanation of why it matched.

**Pipeline:** message in (WhatsApp bridge, Telegram bot or CLI) → Arabic parsing →
polite listing fetch → SQLite → graded MatchScore → reply.

`Python 3.12` · `requests` · `BeautifulSoup` · `RapidFuzz` · `SQLite` · `FastAPI` · `Telegram Bot API` · optional `Claude` fallback

| | |
|---|---|
| Informal Arabic parser | types, cities, districts, areas and prices such as `حده من ستة الى ٧ مليون` |
| One request, end to end | about 10 seconds and 9 HTTP requests |
| Automated tests | 115, no network needed |
| Responsible crawling | robots.txt (RFC 9309), per-host rate limit, backoff, disk cache |

> Personal project, not affiliated with any portal. The messages in `data/` and
> `tests/` are typical broker requests; phone numbers and agent names in them are
> placeholders. Check each portal's terms before running it at any scale.

---

## Quick start

```bash
pip install -r requirements.txt
cp .env.example .env        # only needed for the Telegram bot and the chat model
```

The command-line search below needs no key at all. `.env` is ignored by git; the
entries are explained in [.env.example](.env.example).

**Answer one طلب — the fast path (~10s):**

```bash
python search.py "مطلوب ارض ف الرحمانيه مساحه 400 متر" --city الرياض
```

**Batch-refresh the whole inventory (~8 min):**

```bash
python report_full.py --pages 4 --out exports/full_report.txt
```

Individual stages:

```bash
python run.py parse  --file data/sample_requests.txt
```
```bash
python run.py scrape --city الرياض --district الرحمانية --type land --txn sale --pages 3 --csv exports/riyadh.csv
```
```bash
python run.py match  --file data/sample_requests.txt
```
```bash
python run.py stats
```

Tests:

```bash
python -m unittest discover -s tests -t . -v
```

---

## Verified result

The message that motivated the project:

> مطلوب ارض ف الرحمانيه او السعيد مساحه 400 متر معي المشتري

produces:

```
النوع=land | الأحياء=الرحمانية | المساحة=400م²
← 2 عرض مطابق:
 1. [86%] حي الرحمانية - 400م² - 3,000,368 ريال (7,501/م²)  [aqar]
    الحي مطابق: حي الرحمانية • المساحة مطابقة: 400م²
 2. [77%] حي الرحمانية - 460م² - 4,140,000 ريال (9,000/م²)  [aqar]
```

Independently confirmed against the portal by hand.

---

## Targeted search vs batch crawl

Two modes, and picking the wrong one is the difference between 9 seconds and 9
minutes.

| | `search.py` (one request) | `report_full.py` (batch) |
|---|---|---|
| Wall clock | **9.4 s** | 514 s |
| HTTP requests | **9** | 363 |
| Scope | one طلب, narrowed | every combination in the dump |

Both return the same top match. The batch job is for a nightly refresh; the
targeted search is for answering a broker who just posted a request.

Where the 54x actually comes from, measured rather than assumed:

1. **Scope** - one request instead of 10 requests x 5 candidate cities x districts.
   This dominates.
2. **District routes** - Riyadh has ~7,100 land listings, so paging the city to
   reach one حي is ~355 requests. Aqar's `/حي-الرحمانية` route returns ~10.
3. **Filter push-down** - Aqar honours `?area=gte,380,lte,420` server-side
   (verified: 10 results -> 1, and the JSON-LD reflects it). Decisive on a
   district page, marginal on a city page (77 -> 74), because a whole city has
   plenty of listings in any given size band.

`SearchFilter.from_requirement()` widens the request bounds by the matcher's own
tolerance before querying. Querying the exact range would make the portal
discard rows the scorer would have accepted - the filter must always be at least
as permissive as the thing downstream of it.

**Wasalt cannot be narrowed this way.** Its `/sale/search` SSR route ignores
every filter param probed (`minArea`, `maxArea`, `areaMin`, `sizeRange`,
`priceRange`, `minPrice`...) because filtering happens client-side through its
own API. `pageSize` is capped too - asking for 100 returns 16. Wasalt rows are
therefore still narrowed locally by the matcher.

## Filling in what the result pages leave out

Search pages give price, area and location. The thing a broker acts on — a
phone number — is a page deeper, and each portal buries it differently.
`src/enrich.py` fetches a listing page for the handful of matches actually
being reported (not the thousands fetched and discarded) and recovers it.

| Portal | Where the number is | Hit rate when enriched |
|---|---|---|
| aqar.fm | `responsible_employee_phone_number` in the page's embedded JSON | ~67% |
| wasalt.sa | only what the advertiser typed into the ad description | ~25% |
| bayut.sa | returned by the search index already | n/a, 100% at fetch |

Before this existed: aqar had a phone on 11% of stored rows, wasalt on **0%** —
its list API returns `contactDetails: {}` and a "log in to contact" block, and
the description that carries the number was never stored.

Nothing here logs in, submits a lead form, or calls a "reveal number" endpoint.
A number the advertiser published in their own ad is public; one behind a login
stays where it is.

Backfill rows fetched before enrichment existed:

```bash
python run.py enrich --source wasalt --limit 100
```

Fetching escalates politely (`src/fetching.py`): `PoliteSession` first — the
only layer that honours robots.txt, the rate limit, jitter and the disk cache —
and only if a page comes back refused or challenged does it retry through
Scrapling. Set `http.stealth_fallback: true` to add a real browser as a third
step; nothing has needed it so far.

## A طلب spread across several messages

The parser reads one message; a conversation does not work that way:

```
👤 الرياض
🤖 تمام، الرياض. وش نوع العقار المطلوب؟
👤 شقة
🤖 [search] ... 3 apartments in جدة and أبها, all scoring 60%
```

"شقة" parses to `type=apartment, city=""`, the city from thirty seconds earlier
is gone, and a location-less search sweeps candidate cities — which is how
someone asking about الرياض got offered جدة.

`src/followup.py` keeps the طلب each contact is building. A new message merges
over it: what it states wins, what it omits is inherited. Naming a new city
drops the old district, because الرحمانية belonged to Riyadh and carrying it
into a Jeddah search matches nothing or, worse, a same-named district in the
wrong city. State expires after `followup_ttl_minutes` (default 30), and
`/reset` clears it.

The second half of the fix: a property type with **no city and no district is
not searched at all**. Asking "في أي مدينة؟" is cheaper and more useful than a
nationwide sweep scored to look like an answer. This also applies to group
messages, which previously did search.

## Telegram bot

`telegram_bot.py` is the same matcher on Telegram's **official** Bot API - no
gateway, no QR pairing, no ToS problem, no ban risk, and anyone can message the
bot without being added to anything. It long-polls, so nothing needs to be
exposed to the internet.

```bash
setx TELEGRAM_BOT_TOKEN "123456:ABC..."     # from @BotFather
setx ANTHROPIC_API_KEY "..."                 # optional: conversational replies
python telegram_bot.py
```

Every message is handled the same way:

* A **طلب** with a recognisable property type → search aqar.fm and wasalt.com,
  reply with the matches. Typing indicator stays up while it scrapes.
* **Anything else** - greeting, vague question, عرض - → the chat model answers
  it, with the last few turns of that person's conversation as context.

`/start` and `/help` print usage, `/reset` clears that person's live context
(the stored transcript is kept).

### Stored conversations

Every message in and every reply out is written to SQLite - both channels, group
and private. `requirements` only holds what parsed as a طلب, which is not a
record of who said what.

```bash
python run.py chats                          # who has talked to the bot
python run.py chats telegram:12345           # the whole thread
python run.py chats telegram:12345 --full    # untruncated
python run.py chats telegram:12345 --csv exports/thread.csv
```

Two tables: `contacts` (channel, handle, display name, first/last seen, message
count) and `conversation` (every turn, tagged `chat` / `search` / `command` /
`error`, with the requirement uid and match count on search replies).

This also survives restarts - on the first message after a restart the bot
reloads that person's recent turns from disk, so nobody has to re-explain what
they were looking for. Search results are stored but deliberately left out of
the model's context: thousands of characters of listings the model does not need
re-sent, and re-feeding stale prices invites it to quote them as current.

Configured under `telegram:` in config.yaml - `allowed_users` (empty = anyone),
`reply_in_groups` (default off), `max_matches`, `min_score`, `workers`. Each
chat is locked so one person's messages are answered in order, while different
people are served in parallel.

### The chat model

`chat.provider: openai_compat` points at any server speaking
`POST {base_url}/v1/chat/completions` - vLLM, LM Studio, OpenRouter. Set `chat.base_url` and `chat.api_key_env`. The
`anthropic` and `openai` providers are still there; switching is a config edit.

With no key set it degrades to fixed Arabic replies rather than silence.

## WhatsApp: groups and direct messages

`service.py` is a FastAPI ingest service. It never touches WhatsApp itself -
JSON in, JSON out - and you connect whichever bridge you choose.

```bash
pip install fastapi uvicorn
python service.py            # http://127.0.0.1:8000
```

```
POST /ingest   -> parse the طلب, search both portals, push matches to your private chat
GET  /health
GET  /recent?limit=20
```

`/ingest` accepts whatever field names your bridge uses - `text` / `body` /
`message` / `content` for the body, `sender` / `from_` / `author` for the
sender, `group` / `chat` / `chatId` / `conversation` for the room, and
`isGroup` / `id` when the bridge sends them. Switching bridge is a config
change, not a code change.

### Two kinds of message, two behaviours

| Arrives from | Reply goes to | Non-طلب messages |
|---|---|---|
| a **group** | `whatsapp.destination`, never the group | ignored, silently |
| a **direct chat** | back to that sender | answered conversationally |

A طلب is handled identically either way: parse, search both portals, send the
matches. The difference is everything that is *not* a طلب. In a group, a
greeting is noise and gets no reply. In a private chat there is a person
waiting, so `src/chat.py` answers it - "السلام عليكم" gets a greeting back, a
vague "عندك شقق في جدة؟" gets asked for the missing details, and the last few
turns of that person's thread are kept as context so follow-ups make sense.

The chat layer is gated on `chat.enabled` and needs an API key (it reuses
`llm.provider` / `llm.model` / `llm.api_key_env` unless you override them under
`chat:`). It is a separate switch from `llm.enabled` because parsing group
traffic and holding conversations are different bills. With no key configured
it degrades to fixed Arabic replies rather than silence.

DM detection is by JID suffix (`@g.us` = group), by an explicit `isGroup` flag
when the bridge sends one, and otherwise by whether the room name is just the
sender again.

Turn it off with `whatsapp.reply_to_private_senders: false`, and restrict who
may DM with `whatsapp.allowed_senders` - empty means anyone, which is what
"reply to anyone" costs: every stranger who finds the number burns a search
and an LLM call.

### Which bridge

| | Reads existing groups? | Notes |
|---|---|---|
| **Meta WhatsApp Cloud API** (official) | ❌ | 1:1 business threads only. No group read capability exists. |
| **Twilio** WhatsApp | ❌ | Its "group messaging" is a *Conversations relay*: participants opt in and message your business number, and Twilio fans messages out. It cannot join or read a native WhatsApp group. |
| **OpenClaw** | ✅ | Self-hosted gateway, WhatsApp Web multi-device protocol. |
| Baileys / WPPConnect / Green API | ✅ | Same protocol, same exposure. |

Everything in the ✅ column drives the WhatsApp Web protocol, which breaches
WhatsApp's Terms of Service. Numbers do get banned and bans are not appealable.
**Use a secondary number.** The QR pairing happens on your phone; this project
never holds a WhatsApp session.

### Safety properties that are not accidental

* **Never replies into a group** - group طلبات are answered to
  `whatsapp.destination`, direct messages to their own sender. A bot
  auto-answering every طلب in a broker group is spam and gets you removed.
* `allowed_groups` is an allowlist for groups; `allowed_senders` for DMs.
  Empty means accept-all in both cases.
* Each message is processed once (by bridge message id, or by text hash within
  a group), each match notified once (`matches.notified`), so a restart does
  not re-blast you. Private chats are not text-deduped - people repeat
  themselves in conversation and going silent reads as a broken bot.
* Offers (عرض) are stored but never answered - only طلبات trigger a search.
* `min_score_to_notify: 0.7` - weak matches stay silent. A noisy feed gets
  muted, and a muted feed is worth nothing.

## How the data is obtained

Neither scraper parses CSS selectors. Both read the **structured payload the
site already publishes for machines**, which is contractually stable because
search engines consume it — portals restyle their cards constantly, but they
do not break their own schema.org output.

| Portal | Source | Path |
|---|---|---|
| **عقار** sa.aqar.fm | JSON-LD | `SearchResultsPage.mainEntity.itemListElement[].item.mainEntity` |
| **وصلت** wasalt.sa | Next.js SSR | `__NEXT_DATA__ → props.pageProps.searchResult.properties[]` |

Aqar yields 20 listings/page with `floorSize`, `geo`, `address`, `price`,
`description`. Wasalt yields 32/page and additionally carries `district`,
`territory`, `streetWidth`, `facing` and coordinates.

### بيوت / Bayut

Bayut is read through the Algolia index its own front end queries
(`src/scrapers/bayut_api.py`) - one JSON request per page, price and area
pushed server-side, no browser.

The old "Bayut blocks us" diagnosis was wrong. Measured 2026-08-16:

| Request | Result |
|---|---|
| this project's `http.user_agent` | **401** |
| a browser User-Agent | **200** |

It is a User-Agent filter, not an anti-bot challenge - no CAPTCHA, no
Cloudflare, no Playwright needed. Every listing page ships the public,
search-only Algolia credentials, which the scraper reads once at startup (so a
key rotation self-heals) and then queries directly. Records carry more than the
HTML does: `contactName`, `ownerAgent`, `phoneNumber`, the REGA brokerage
licence and exact geo.

Nothing here bypasses authentication, and `/property/details*` and `/search/` -
both Disallow in Bayut's robots.txt - are never fetched. The one honest caveat
is that reaching Bayut at all means sending a browser User-Agent, which is not
the "identify yourself honestly" stance the rest of the project takes. That is
why this source is **off by default** (`sources.bayut.enabled: false`).

Category slugs were verified by sampling: land is `residential-lands`
(`land`, `plots`, `residential-plots` all return zero, which would silently
report an empty market).

### بيوت / Bayut browser collector (legacy)

Bayut support is optional and disabled by default. `src/scrapers/bayut.py` opens
a normal persistent Chromium profile, visits public result pages, records JSON
responses already delivered to that browser, excludes agency-search responses,
and normalises genuine property rows into the shared `Listing` model. When no
usable listing JSON is exposed, it falls back to visible public listing cards.

It does **not** solve CAPTCHAs, spoof browser fingerprints, rotate proxies, or
bypass a challenge. If the browser session is refused, it stops. The persistent
profile only exists so an ordinary consent/login step can be completed manually
without putting passwords or exported cookies in source code. Phone fields are
not bulk-collected.

Install and run a one-off JSON search:

```bash
pip install -r requirements.txt
playwright install chromium
python bayut_search.py --city الرياض --type apartment --txn sale --pages 1
```

Results are written to `exports/bayut_results.json`; captured candidate network
payloads are stored under `exports/bayut_raw/` for debugging. To include Bayut
in `python run.py scrape ...`, set `sources.bayut.enabled: true` in `config.yaml`.

---

## Not getting blocked

The strategy is **cooperation, not evasion.** A crawler that identifies itself,
obeys robots.txt, holds a steady capped pace, backs off when told to,
and caches aggressively is indistinguishable from ordinary traffic *because it
is* ordinary traffic. Measured: both portals absorbed a 5-request burst with
zero 429s, no `Retry-After`, no rate-limit headers.

`src/http_client.py` provides:

- **Per-host token-bucket rate limiting** — 150 req/min default, plus random jitter
  so traffic is not metronomic
- **RFC 9309 robots.txt matching** (see below)
- **Exponential backoff** on 429/503 that honours `Retry-After`
- **No retry on 403** — retrying a soft block is how it becomes a hard one
- **Disk cache** with TTL, so development re-runs cost the sites nothing
- **Resumable crawls** — dedup by stable `source:external_id`

It contains **no** proxy rotation, TLS/JA3 spoofing, header randomisation or
CAPTCHA solving. Reliability here comes from politeness and resumability.

Two exceptions live outside that client and are worth knowing about: the optional
Bayut source sends a browser User-Agent, and if you install Scrapling,
`src/fetching.py` uses it as a second attempt on a page that was refused (never on
one robots.txt disallows).

### robots.txt is parsed by hand, on purpose

Python's stdlib `urllib.robotparser` does **not** implement longest-match
precedence — it returns the first rule matching in file order. Wasalt's group
opens with `Allow: /` and then lists `Disallow: /search`, so the stdlib parser
reports `/search` as **allowed**, silently turning the compliance layer into a
no-op. `RobotsRules` implements correct RFC 9309 precedence (longest pattern
wins; `Allow` breaks ties). Verified:

| URL | Verdict |
|---|---|
| `wasalt.sa/sale/search?…` | ALLOW — different prefix from `/search` |
| `wasalt.sa/search?q=x` | BLOCK |
| `wasalt.sa/cdn-cgi/rum` | BLOCK |
| `sa.aqar.fm/graphql` | BLOCK |
| `sa.aqar.fm/أراضي-للبيع/الرياض` | ALLOW |

Aqar's GraphQL endpoint is disallowed, so it is never touched — only the SEO
category routes are crawled.

---

## Architecture

```
run.py                    CLI: parse | scrape | match | auto | stats
src/
  models.py               Listing, Requirement, Match, enums
  normalize.py            Arabic normalisation + extraction (the crux)
  http_client.py          PoliteSession, RobotsRules, RateLimiter, DiskCache
  scrapers/
    base.py               crawl loop, pagination, dedup
    aqar.py               JSON-LD extraction
    wasalt.py             __NEXT_DATA__ extraction
  parsing/
    rules.py              deterministic Arabic parser + confidence score
    llm.py                LLM fallback, gated on low confidence
  matching.py             hard filters + weighted MatchScore
  storage.py              SQLite (portable SQL, Postgres-ready)
tests/                    115 offline tests: parser, matching, scrapers, bots, chat
```

---

## The Arabic problem

Brokers type fast and informally; portals write canonical forms. Everything is
flattened by `normalize()` before comparison: Arabic-Indic digits (`٤٠٠`→`400`),
diacritics stripped, `ة`→`ه`, `أإآ`→`ا`, `ى`→`ي`, emoji removed.

**This has a sharp edge that cost real debugging time:** since `normalize()`
folds `ى`→`ي`, the word `الى` becomes `الي`. Any regex written with the
natural spelling never fires against normalised text. Every pattern in
`normalize.py` is written in the *normalised* alphabet, and the tests lock this in.

Extraction handles the real shapes:

| Message | Extracted |
|---|---|
| `مساحه 400 متر` | area 400–400 |
| `مساحه 600م الى 1200م` | area 600–1200 |
| `لاتقل مساحتها عن 750م` | area ≥750 |
| `الحد مليار كاش` | price ≤1,000,000,000 + cash flag |
| `حده من ستة الى ٧ مليون` | price 6,000,000–7,000,000 |
| `حدود ٤١٠ الف` | price 369,000–451,000 (approximate band) |
| `قيمتها فوق ١٠٠ مليون` | price ≥100,000,000 |

Money spans are stripped before area parsing, so `فوق ١٠٠ مليون ريال` is never
read as a 100 m² plot.

**Direction detection matters more than it looks.** `مطلوب` (demand) vs `للبيع`
(supply): matching a طلب against another طلب produces confident nonsense, so
offers are excluded from the matching pass.

---

## Matching

**Stage 1 — hard filters.** Property type, transaction, city, area floor,
budget ceiling. These disqualify rather than penalise; one wrong-city result
costs the broker's trust in the whole feed.

**District is a hard filter too, at 0.85 similarity.** Location is the least
substitutable attribute in real estate. The threshold is high deliberately:
normalization already folds genuine spelling variants to an exact 1.00
(`الرحمانية`/`الرحمانيه`, `الشاطئ`/`الشاطي`), so a looser bar buys no typo
tolerance — it only pairs genuinely different districts. Measured: **النهضة vs
النزهة scores 0.75**, two distinct Jeddah districts that a lower gate happily
matched. That regression is pinned in `TestMatchingPrecision`.

**Stage 2 — weighted MatchScore** with graded credit, so a 380 m² plot still
ranks against a 400 m² request:

| Component | Weight |
|---|---|
| District | 0.35 |
| Area | 0.30 |
| Price | 0.25 |
| Extras (commercial, bedrooms, direct-from-owner) | 0.10 |

Every match carries Arabic `reasons` explaining *why* it matched, rather than an
opaque number.

---

## Enabling the LLM

The rule parser runs first on every message and scores its own confidence. The
LLM is a **fallback**, gated on that score, because an API call per message
costs money and latency most messages do not need.

```yaml
llm:
  enabled: true
  provider: anthropic          # or openai
  model: claude-sonnet-5
  api_key_env: ANTHROPIC_API_KEY
  fallback_below_confidence: 0.6
```

```bash
pip install anthropic
export ANTHROPIC_API_KEY=sk-...
```

The prompt in `src/parsing/llm.py` pins the same JSON schema the rules produce,
so both paths are interchangeable downstream. LLM output only overrides fields
where it actually produced a value; on any failure it falls back to the rule
result rather than losing the message.

---

## Known limits

- **Multi-city requests** (`الشرقيه مكة جدة الرياض`) resolve to the first city
  and are flagged `طلب متعدد المدن` in notes. Fanning out per city is a
  straightforward extension.
- **Requests with no city** (`الرحمانيه او السعيد`) are genuinely ambiguous —
  الرحمانية exists in both Riyadh and Jeddah. `auto` only crawls queries that
  name a city; scrape the district explicitly to resolve.
- **`السعيد` does not resolve** to any known district; likely a colloquial form
  of `السعادة`. It is preserved verbatim rather than silently guessed.
- **Wasalt `floorSize` for apartments** sometimes reports plot rather than unit
  area, producing implausible values like a 700 m² flat. Filter on the
  `carpetArea` attribute if unit area is critical.
- **Contact numbers** are login-gated on Aqar and are not collected.

---

## Production notes

`storage.py` uses portable SQL. Moving to PostgreSQL is a
connection-string change plus swapping `INSERT OR REPLACE` for
`INSERT … ON CONFLICT DO UPDATE`. The `matches.notified` column already exists
for the alerting module to drive WhatsApp notifications off.

Scrape on a schedule rather than per request; the cache and the stable
`source:external_id` dedup key make repeated runs cheap and idempotent.
