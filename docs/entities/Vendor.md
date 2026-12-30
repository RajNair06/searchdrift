# Vendor

> Status: **locked (2026-11-22)**. Built in week 1 (table + 3 adapters);
> rate-limit field arrives in week 2.

## 1. What it is

A **Vendor** is one search API we benchmark: `tavily`, `exa`, `serper`.

There are two halves, and keeping them apart is the main idea of this doc:

| Half | Where it lives | What it holds |
|---|---|---|
| **Vendor row** (data) | `vendors` table in Postgres | Identity, on/off switch, our credit budget |
| **Vendor adapter** (code) | `searchdrift/vendors/tavily.py`, … | How to build the HTTP request and how to read the response |

The row says **"may we call Tavily, and how much?"**. The adapter says
**"how do we talk to Tavily?"**.

## 2. Why it exists

- **Identity.** Trials, cassettes, ledger entries and drift reports all need to
  say *which* vendor. A table gives them something to point at (a foreign key),
  so a typo like `tavilly` is rejected by the database instead of becoming a
  silent fourth vendor.
- **Budget (the cost constraint).** Free credits are scarce. The credit ledger
  must check "is there budget left?" before every live call. The budget lives
  on the vendor row, and in week 2 that row becomes the thing we **lock** so
  that 50 workers can't all see "1 credit left" and all spend it at once.
- **Kill switch.** If a vendor starts returning garbage or burning credits
  unexpectedly, you flip `enabled = false` and live calls stop immediately —
  no redeploy.

### Why a table and not just a Python config dict?

| | Python config only | Table ✅ |
|---|---|---|
| Foreign keys from trials/ledger | ❌ nothing to point at | ✅ |
| Change budget / kill switch without redeploy | ❌ | ✅ |
| Lock it inside the ledger's transaction (week 2) | ❌ | ✅ |
| Adding a new vendor | edit code | edit code **and** add a row |

Adding a vendor always needs code (a new adapter) anyway, so the extra row
costs almost nothing.

## 3. How it fits the core loop

```
Trial (question × vendor × repeat)
   │
   ▼
adapter.build_request(question.text, k)      ← pure: no network, no secrets
   │
   ▼
cassette key = hash(request)  ── hit? ──► recorded response (free)
   │ miss
   ▼
vendor.enabled?  budget left? (ledger)       ← the vendor ROW is checked here
   │ yes
   ▼
send over HTTP (httpx), record cassette, record ledger entry
   │
   ▼
adapter.parse_response(body) → list[SearchResult]   ← pure again
   │
   ▼
Score
```

**The key design decision: adapters never touch the network.** They only
*translate*: question → HTTP request, HTTP response → results. Sending is done
by one shared gate that runs cassette → kill switch → ledger → send → record.

Why: if each adapter called `httpx` itself, every adapter would have to
remember to check the cassette and the ledger. One forgetful adapter = credits
spent with no record. With a single gate, **it is impossible** for an adapter
to bypass the budget, because adapters have no way to send anything.

## 4. Fields

| Field | Type | Null? | Why it exists |
|---|---|---|---|
| `id` | TEXT, PK, e.g. `tavily` | no | A short, readable, permanent name. Used as a **natural key** (see below). Matches the adapter's name in code. |
| `enabled` | BOOLEAN, default `true` | no | Kill switch. `false` → no live calls (replay from cassettes still works, since that's free). |
| `budget_calls` | INTEGER, ≥ 0 | no | **Our own** cap on live calls in one budget period. Set well below the vendor's free tier (see §6). |
| `budget_period` | TEXT, CHECK in (`monthly`, `total`) | no | Tavily's credits refresh monthly; Exa's and Serper's are one-time grants, so the cap is lifetime (`total`). |
| `created_at` | TIMESTAMPTZ, default now() | no | Audit field. |
| `rate_limit_per_min` | INTEGER, > 0, default 60 | no | Max live calls per minute, shared by every worker (Redis token bucket, `ratelimit.py`). Set below the vendor's published limit. Added 2026-12-01, see change log. |

### Natural key vs surrogate key (a deliberate difference from Question/GoldSet)

Question and GoldSet use UUIDs (surrogate keys). Vendor uses `'tavily'`
(a natural key). Why the difference?

- A vendor's name is **global, short and never changes**. A question's `key`
  is only unique *within* a GoldSet and could be reused across versions.
- `vendor_id = 'tavily'` in a trial or ledger row is readable in `psql`
  without a join. That's handy when debugging spend at 2am.
- Risk of natural keys: if the "never changes" assumption breaks, renaming
  touches every referencing row. For a vendor slug, that's very unlikely.

### What is deliberately NOT stored

| Not stored | Where it lives instead | Why |
|---|---|---|
| **API key** | `.env` → environment variable (`TAVILY_API_KEY`) | Secrets never go in the database: DB dumps, backups and logs leak. |
| **Spent so far** | Computed from ledger entries | Storing it too would mean two records of the same fact that can disagree. One source of truth: the ledger. (Week 2 may add a cached counter for speed — a lesson in when to break this rule.) |
| Base URL, request options | Adapter code | They're part of *how to talk*, and they end up in the cassette key anyway. |
| Display name ("Tavily") | Code / leaderboard | Not needed by any query. |
| Cost per call | — | v1 counts budget in **calls**: each search we make costs one credit on every vendor (we use the basic search modes). Add `credits_per_call` if we ever use a mode that costs more. |

## 5. The adapter interface (code)

Every vendor adapter implements the same small interface, so the rest of the
system never knows which vendor it's talking to (the **adapter pattern** — an
LLD pattern you'll name in week 7 interviews).

```python
class SearchResult(BaseModel):
    rank: int          # 1 = top result
    url: str
    title: str
    text: str          # snippet / extract, whatever the vendor returns

class HttpRequest(BaseModel):
    method: str
    url: str
    headers: dict[str, str]   # WITHOUT the API key (added by the gate at send time)
    body: dict

class VendorAdapter(Protocol):
    vendor_id: str                                   # "tavily"
    def build_request(self, query: str, k: int) -> HttpRequest: ...
    def parse_response(self, body: dict) -> list[SearchResult]: ...
```

Both methods are **pure functions**: same input → same output, no network, no
clock, no randomness. That makes them trivially testable (feed a recorded JSON
body to `parse_response`, check the results) and makes the cassette key
stable.

### Why the three vendors need adapters at all

Each returns "a list of results", but every vendor names things differently.
Roughly (to be verified against each vendor's docs when we build):

| | Tavily | Exa | Serper |
|---|---|---|---|
| Endpoint | `POST api.tavily.com/search` | `POST api.exa.ai/search` | `POST google.serper.dev/search` |
| Query field | `query` | `query` | `q` |
| Result count | `max_results` | `numResults` | `num` |
| Results list | `results[]` | `results[]` | `organic[]` |
| URL field | `url` | `url` | `link` |
| Text field | `content` | `highlights[]`, joined (only if requested in `contents`; see note 2026-11-27) | `snippet` |

The adapter's whole job is mapping each column into one `SearchResult`.

## 6. Budgets: setting the numbers

Our budget is **our** safety cap, not the vendor's limit. It should be lower,
so we never hit the vendor's wall mid-run.

| Vendor | Free tier | Period | Suggested `budget_calls` | Reasoning |
|---|---|---|---|---|
| `tavily` | 1,000 / month | `monthly` | 600 | Leaves room for manual testing and reset-date mismatch. |
| `exa` | ~~2,500 one-time~~ **$10/month** (≈ 1,428 `auto` searches) | `monthly` | 1,200 | Corrected 2026-11-27, see change log. |
| `serper` | 2,500 one-time | `total` | 2,000 | One-time: once gone, gone. Keep a reserve. |
| `firecrawl` | 1,000 credits / month; **2 credits per search** (≤ 10 results) | `monthly` | 400 | 1,000 credits = 500 calls; cap below that. Added 2026-11-27. |

A rough sense of scale: one Tier-1 run of 150 questions × 3 repeats = **450
calls per vendor**, minus cassette hits. Exa's 2,000 covers about four full
live runs, ever. That's why replay is the default and why a nightly live run
(week 7) must be sized carefully — a power-analysis question for week 5.

## 7. API

Vendors are created by a **seed migration**, not through the API: adding a
vendor needs a new adapter (code), so a "create vendor" endpoint would make
rows that can't do anything.

| Method & path | What it does |
|---|---|
| `GET /vendors` | List vendors with enabled flag, budget, and spent-this-period (computed from the ledger) |
| `PATCH /vendors/{id}` | Change `enabled` or `budget_calls` |

`PATCH` is right here (unlike GoldSet freezing) because these really are
plain field edits, reversible, with no side effects.

## 8. Subtleties

- **API key placement and the cassette key.** The cassette key is a hash of
  the request. If the API key were inside the hashed request, rotating your key
  would change every hash and make the whole cassette library useless — and
  the key would be saved in cassettes on disk. So `build_request` never
  includes the key; the gate adds it just before sending. (Some vendors accept
  the key in the JSON body; we always use the header form.)
- **Comparable requests.** Fairness depends on asking each vendor for the
  same thing: same `k`, and *some* text per result. Exa returns no text unless
  asked, so its adapter must request contents, or every entity question scores
  0 on Exa — an adapter bug that looks like a vendor failure. Check whether
  requesting text costs extra credits.
- **Adapter settings are part of the instrument.** Changing an adapter (say,
  Tavily `search_depth` basic → advanced) changes what we measure *and* the
  cassette keys. That's an instrument change, not vendor drift; the adapter
  settings are recorded in the Run's `config`.
- **Monthly reset dates.** Tavily's credits reset on your billing date, not
  the 1st. Our `monthly` period uses calendar months; the margin in §6 covers
  the mismatch.
- **Disabled ≠ deleted.** Never delete a vendor row: past trials and ledger
  entries point at it. Disable it instead.

> **2026-11-30 note (decided for chunk 8):** vendor state is live data.
> (1) Rows are created by an Alembic data migration (this doc's §7 plan; the
> week-1 `scripts/seed_data.py` gets retired). After creation the DB is the only
> source of truth for `enabled` and `budget_calls`; nothing re-seeds over them.
> (2) `enabled` and the budget are read inside `reserve_credit`, under the
> vendor-row lock, before **every** live call, so a kill switch or budget change
> applies to the very next call, even mid-run. `create_run`'s checks are only a
> fail-fast pre-check. (3) Keep a retired vendor's adapter as well as its row:
> without it, old runs can't be replayed or re-scored.

## 9. Not in this version

| Idea | When |
|---|---|
| `credits_per_call` | Only if we use a vendor mode costing more than 1 credit |
| Firecrawl, SerpApi | After the MVP |
| Mock vendor | It's an adapter, not a row with a budget. Used in automated tests and the week 3 chaos test; never touches the ledger. |

## Change log

- **2026-12-30 — Ateve added as a 5th vendor** (user decision). Adapter:
  `POST api.ateve.ai/v1/search`, body `query` + `max_results` + `safe_search`
  (its default, pinned), results in `results[]`, text = `snippet`, auth
  `Authorization: Bearer`. No `content`: `content.text` returns page text (the
  length bias of Score.md §4.1), and `content.highlights` was nearly the same
  text as `snippet` in one live check. Cost: 1 request per search, list price
  $0.005. Free plan: 1,000 requests/**day**; we have no daily period, so the cap
  is 1,000/month. Rate limit 45/min: a development key allows 50, a production
  key 300. First benchmarked in run `430e78da` (2026-12-30).

- **2026-12-01 — One field rule for all four adapters.** URL required
  (KeyError → the trial's `parse_error`); title and text optional: missing or
  null becomes "" and the result is scored on what it has. Before, each
  adapter's strictness came from its docs: Tavily/Exa/Serper required title
  and text, Firecrawl didn't. In run 7142f320, Serper (15 results) and
  Firecrawl (15) had results without text; Exa had 13 with `"title": ""`.
  Trade-off accepted: a vendor or request change that drops a text field now
  shows as lower scores, not parse errors (e.g. Exa without `highlights`).
  Re-graded by replay 525b4abc: identical to c4ee4d37 (400/400).

- **2026-12-01 — Serper: a result without `snippet` gets empty text.** Serper
  omits `snippet` on video/social results (YouTube Shorts, Facebook, Reddit,
  LinkedIn). The adapter required it, so one such result failed the whole
  trial: 14 of 100 trials in the first v1 live run (7142f320). Now
  `item.get("snippet", "")`, like Firecrawl's missing description; the title
  is still scored. Old cassettes parse the same or better (no response that
  parsed before parses differently). Re-graded by replay run c4ee4d37.

- **2026-12-02 — `rate_limit_per_min` is set from `.env` (user decision).**
  SearchDrift is an open tool: each operator has their own plan and limits,
  so a value hard-coded in a migration can't be right for everyone. The
  operator sets `<VENDOR>_RATE_LIMIT_PER_MIN` in `.env` (defaults in
  `config.py` = the values above). `runner.apply_rate_limits()` copies them
  into the vendor rows before a live run (`run_live.py` step 0); the row
  stays the copy every worker reads per call. Rule for operators:
  `rate + rate // 10 <= plan limit` (burst headroom).
  **Same day: budgets too.** `<VENDOR>_BUDGET_CALLS` (≥ 0; 0 = no live calls)
  and `<VENDOR>_BUDGET_PERIOD` (`monthly` | `total`), defaults = the seed
  migration's values (tavily 1000/monthly, exa 1200/monthly, serper
  2500/total, firecrawl 400/monthly). The function is now
  `runner.apply_vendor_settings()` and copies all three columns. The seed
  migration's numbers are now only the starting row values; `.env` (or its
  defaults) overwrites them before every live run. Reminder for operators:
  the ledger only counts SearchDrift's calls.

- **2026-12-01 — `rate_limit_per_min` added (week 2, chunk 9).** Migration
  `f6a7b8c9d0e1`: INTEGER NOT NULL, default 60, CHECK > 0. Starting values
  sit below each vendor's published limit (checked 2026-11-30): Tavily 60
  (limit 100/min), Exa 300 (10/s), Serper 120 (no published limit for free
  credits; conservative), Firecrawl 8 (10/min on the free plan). Like
  `enabled` and the budget, the DB owns the value after the migration and the
  runner reads it fresh on every live call (right after `reserve_credit`
  re-reads the locked row), so a change applies to the next call. The bucket
  holds 1/10 of a minute's limit (at least 1), so a burst plus a full minute of
  refill stays within 1.1× the limit. A missing Redis fails a live run before
  it starts; replay never uses the limiter.

- **2026-11-27 — Exa requests highlights, not full text.** The Exa adapter now
  sends `"contents": {"highlights": true}` (was `{"text": true}`) and joins the
  returned excerpts into `SearchResult.text`. Reason: `text` returns the whole
  page (up to 57,000 characters), which gives Exa a length advantage in entity
  matching, and the top of a page is often menus. Highlights are chosen for the
  query, like Serper's and Tavily's snippets. Full reasoning: `Score.md` §4.1.
  Effect: new Exa cassette keys; the 2 week-1 Exa cassettes no longer replay.
- **2026-11-27 — Firecrawl added as a 4th vendor** (user decision; was "after
  the MVP"). Adapter: `POST api.firecrawl.dev/v2/search`, body `query` + `limit`
  only, results in `data.web[]`, text = `description` (the query snippet),
  auth `Authorization: Bearer`. No `scrapeOptions`: scraping costs +1 credit
  per page and returns whole pages (the length bias of Score.md §4.1). A
  search costs **2 credits**, so `budget_calls` = 400/month (1,000 credits =
  500 calls). The ledger still counts calls, not credits; `credits_per_call`
  stays deferred while each vendor's cost per call is fixed.
- **2026-11-27 — Pricing checked against official docs; Exa corrected; request
  settings pinned.**
  - Exa's free tier is **$10 of credit that resets monthly**, not 2,500 one-time.
    `auto` search = $7 per 1k requests (highlights included for ≤ 10 results),
    so ≈ 1,428 calls/month. "2,500" is only for `lite` ($4/1k). Row changed to
    `budget_calls` 1,200, `budget_period` `monthly`.
  - Tavily `basic` = 1 credit (confirmed). Serper ≤ 10 results = 1 credit
    (third-party sources only). Firecrawl ≤ 10 results = 2 credits, but its
    docs list highlights as +4 credits/page and say search includes highlights
    by default: real cost to be confirmed on the first live call.
  - **Rule: every request setting that changes price or results is written in
    the request, never left to a vendor default.** A changed default would
    change cost and results silently and look like drift. Exa now sends
    `"type": "auto"`, Tavily `"search_depth": "basic"`. This changes their
    cassette keys (no baseline exists yet, so nothing is lost).
- **2026-12-06: vendors.yaml + compulsory cost (user decision).** Vendor
  settings moved out of `.env`/`config.py` into a committed `vendors.yaml`
  (`src/searchdrift/vendor_config.py`): every field required, validated
  before any DB write. New columns: `credits_per_call` (INTEGER > 0, NOT
  NULL: what one call costs in the vendor's unit; the ledger reserves it) and
  `usd_per_call` (NUMERIC(10,6) ≥ 0: list price, for cross-vendor $ per query
  and the API's `max_usd` guard; NULL only on rows never synced, and a live
  run refuses them). `budget_calls` → `budget_credits` (same unit as
  `credits_per_call`), so Firecrawl is `2` per call and `800` credits instead
  of the hidden "400 calls". Rows are written by `searchdrift vendors sync`:
  listed vendors are created/updated and enabled, unlisted ones disabled
  (never deleted). The kill switch (`searchdrift vendors disable ID`) lasts
  until the next sync. Retired: `Settings.<vendor>_rate_limit_per_min /
  _budget_calls / _budget_period`, `runner.apply_vendor_settings()`, the
  `VENDOR_COST` dict in the old `run_live.py`. Migration `a7b8c9d0e1f2`.
- **2026-12-20: Redis is optional with one worker.** Without `REDIS_URL` the
  same token bucket runs in memory (`LocalRateLimiter`). A Postgres advisory
  lock (exclusive without Redis, shared with it) refuses a second process that
  would make live calls beside it (`pipeline.open_limiter`).
