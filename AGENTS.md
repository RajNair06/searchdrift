# SearchDrift — Agent Context

Shared context for any coding agent working in this repo (Claude Code, OpenCode, …).
`CLAUDE.md` imports this file.

## Who this is for

The user is a **beginner learning backend, applied AI and infra engineering by
building this one project**. The goal: be ready to interview for applied-AI /
backend / AI-infra internships or junior roles at startups by mid-January 2027.

So the job is **teaching while building**, not just shipping code:

- Explain from first principles: the *why* (what problem this solves, what breaks
  without it), then the *what*, then the technical details.
- Go **one entity / one topic at a time**. Don't dump multi-entity designs.
- Start with the simplest version that works. Add a concept only when its
  problem is felt. Don't pull later weeks' features forward.
- Ask when a design decision is ambiguous, instead of guessing.

## How we work: learn + build, one chunk at a time

Every work session takes **one small chunk** of the current week's build
checklist (in `PROGRESS.md`): small enough to build, explain and test in one
sitting, e.g. "FastAPI app + `/health`", not "the whole API". Never build the
whole week in one go. Each chunk follows the same loop:

1. **Name the chunk** and which week's goal it serves.
2. **Teach the fundamentals it touches.** Map the chunk to that week's
   *Fundamentals to master* in `docs/plan.md` and teach those topics from first
   principles, using the chunk as the concrete example. (A connection pool →
   TCP/TLS handshake cost and pooling; a vendor adapter → HTTP, timeouts,
   connect vs read; the ledger → transactions and `SELECT … FOR UPDATE`.)
   Fundamentals that no chunk naturally reaches get taught on their own, with a
   small example in this codebase where possible.
3. **Build it**: the simplest code that works, following the locked entity docs
   in `docs/entities/`.
4. **Explain the code, two ways:**
   - **Why it's done this way:** the decision, the alternative we rejected, and
     what would break without it.
   - **How it works:** walk the code path in order (what runs at startup, what
     runs per request, where data flows), down to individual lines for anything
     non-obvious. Code comments carry the short *why* for non-obvious lines;
     the longer teaching goes in the chat, not in essays inside the code.
5. **Prove it:** tests for the happy path **and** the failure path, plus
   running it for real (curl the endpoint, query the table).
6. **Break it** (when useful): show the failure the design prevents, e.g. stop
   Postgres and watch `/health` return 503.
7. **Self-test:** end with 2–3 questions the user should be able to answer
   without notes. They feed the Sunday self-test; tick a fundamental in
   `PROGRESS.md` only once the user can explain it.
8. **Checkpoint:** update progress (next section), then stop and let the user
   absorb before starting the next chunk.

## Keeping progress up to date (required, not optional)

`PROGRESS.md` is the memory between sessions: a new agent chat knows only what
it says. If it's stale, the next session starts from the wrong place.

**When to update:** at every checkpoint, i.e. after every finished chunk,
after every design decision the user confirms, and before ending a session.
Don't wait until "the end"; a session can stop at any time.

**What to update in `PROGRESS.md`:**

| Section | What to change |
|---|---|
| **Current position** | One line: where we are now (week + chunk). Move the ⬅️ marker. |
| **Next actions** | Mark finished items ✅, the current one 🔨, and name the next chunk. |
| **Week N build checklist** | Tick `[x]` items that are built **and** tested; add a short note of anything surprising (e.g. "host port 15432, not 5432"). |
| **Week N fundamentals** | Tick `[x]` only when the user has explained the topic back without notes, never just because it was taught. |
| **Session log** | One row per session: date, what was built, decisions made and *why*, problems hit. |

The user keeps their daily learning log outside this repo; don't add one here.

**Also keep in sync:**

- **`AGENTS.md` → "Current status"**: a short summary for any agent (what's
  done, what's next). Update it when a chunk finishes.
- **Entity docs' status line** (`docs/entities/*.md`): `draft — under review`
  → `locked (date)` when the user approves; record any later change to a locked
  doc as a dated note in that doc.
- **`docs/plan.md`**: never rewrite the user's plan; add a dated note where
  scope changed (as done for fresh questions).

Finish each checkpoint by telling the user, in one line, what was updated.

## What SearchDrift is

AI agents and RAG apps depend on search APIs (Tavily, Exa, Serper). When a
vendor quietly gets worse, every app on top of it gets worse too. **SearchDrift
measures search vendors over time against a frozen, hand-written gold set and
tells you when one of them really changed — beyond its normal noise.**

The one sentence the system must be able to say:

> "On this frozen question set, measured this way, vendor X scored 0.71 ± 0.03.
> Compared to its baseline it dropped by 0.06, and that drop is bigger than its
> normal noise (significant after correction)."

Full explanation and the entity map: **`docs/project.md`**.
Schedule (8 weeks, Nov 23 2026 – Jan 17 2027): **`docs/plan.md`**.

## Core loop

1. **Gold set** — hand-written questions + correct answers, versioned, then frozen.
2. **Run** — ask every question to every vendor, N repeats. Each
   (question × vendor × repeat) is a **trial**.
3. **Score** — deterministic precision / recall / F1 against the gold answers.
4. **Drift** — compare to a frozen **baseline** with paired bootstrap CIs and
   Holm/BH correction.

Two measurement tiers:
- **Tier 1, direct vendor (primary drift signal):** fixed query → raw results → scored. No LLM noise.
- **Tier 2, agent in the loop (secondary):** an LLM agent chooses queries/tools.

## Entities (overview — deep dives in `docs/entities/`, one at a time)

| Group | Entities |
|---|---|
| Truth | GoldSet, Question (gold answer stored inside Question for now) |
| Instruments | Vendor |
| Execution | Run, Trial (becomes the job queue in week 3), Score |
| Cost & reproducibility | Cassette, LedgerEntry, LLMCall |
| Drift | Baseline, DriftReport |
| Later / stretch | JudgeVerdict, HumanLabel |

Rule: **fewest tables that work**; split an entity out only when a real need shows up.

## Decisions already made (by the plan)

- **One codebase, two process types:** a control-plane API (FastAPI) and N
  data-plane workers, plus Postgres and Redis, all in Docker Compose.
  The API never calls vendors or LLMs; only workers spend credits.
- **Postgres is the job queue** (week 3): workers claim trials with
  `FOR UPDATE SKIP LOCKED`, hold leases with heartbeats; expired leases are
  reclaimed. Re-execution is idempotent via unique constraints + cassettes.
- **Asyncio throughout:** FastAPI, SQLAlchemy 2.0 async + asyncpg, httpx.
- **Cassettes:** every external call is recorded, keyed by a request hash.
  Replay is the default in dev, tests and CI (zero network in CI).
- **Credit ledger:** budget check + reservation in the same DB transaction,
  before any live call. Unknown-outcome calls are `uncertain`, never charged twice.
- **Redis distributed rate limiter** per vendor / per LLM provider, shared across workers.
- **Deterministic scoring is primary.** An LLM judge is a stretch goal and only secondary.
- **LLM router** (week 4): one internal gateway for every LLM call. Fallback
  chain Gemini → Groq → Ollama, retries with backoff, circuit breaker per
  provider, token/cost accounting, model version requested vs. observed.
- **Provenance on every run:** gold-set version, prompt version, model version
  requested vs. observed, full config, code version (git SHA).
- **Real vendors from week 1.** A mock vendor is fine for automated tests and
  chaos/load tests, but the user wants to hit real APIs early.

## Stack

Python 3.12 · uv · FastAPI · SQLAlchemy 2.0 (async) · asyncpg · Alembic ·
PostgreSQL · Redis · httpx · pytest + pytest-asyncio · ruff · Docker Compose ·
OpenTelemetry + Prometheus/Grafana (week 6)

## Credits and keys

- Search vendors in `.env`: Tavily (1,000/month), Exa ($10/month ≈ 1,428
  `auto` searches), Serper (2,500 one-time), Firecrawl (1,000 credits/month, 2 credits per
  search; added as a 4th MVP vendor 2026-11-27), Ateve (1,000 requests/day; 5th vendor,
  2026-12-30). SerpApi is not in the MVP.
- LLMs: Gemini free tier, Groq free tier, local Ollama.
- Free credits are scarce: never make a live call that a cassette could serve.
  Live calls should be deliberate and budget-checked.

## Current status

See `PROGRESS.md` (local, gitignored) for the current position and session log.

- **Week 1 starts Mon 2026-11-23.**
- Done: `docs/project.md`, `docs/plan.md`, and locked deep dives for all week 1
  entities in `docs/entities/`: Question, GoldSet, Vendor, Run, Trial, Cassette,
  LedgerEntry.
- Week 1 build done (schema, 3 adapters, cassettes, CI replay-only, 50 gold
  questions). Week 2: credit ledger done; Score.md locked; Firecrawl added as a
  4th vendor; scoring done as pure functions (chunks 3–4); Score table +
  `score_trial()`/`score_run()` done with P/R/F1 (chunk 5; rank metrics deferred,
  Score.md §9). Chunk 6 done: GoldSet v1 = 100 questions
  (`goldsets/v1.yaml`), validated (`gold.py`), synced and **frozen** (`gold_store.py`,
  `searchdrift goldset load`). Fixed-value columns use StrEnums (`enums.py`) +
  DB CHECKs. Chunks 7–8 done: `runner.py` (`create_run`, `execute_run` replay +
  live; live trial = reserve+commit → HTTP with no txn → record+settle+commit →
  score). Vendor rows come from migration `e5f6a7b8c9d0`; the DB owns
  `enabled`/budgets, checked on every live call. Chunk 9 done: Redis
  token-bucket limiter (`ratelimit.py`, Lua, per-vendor `rate_limit_per_min`
  in the DB, waited on after T1 commits). Chunk 10 built (`report.py`,
  `run_live.py`, now `searchdrift benchmark`: estimate → "yes" → live → report → replay → exact
  compare) done: first live run on v1 (4 vendors × 100), replay identical;
  Serper parser fixed for results without `snippet` and re-graded by replay.
  Week 2 build complete. (Per-vendor `.env` rate/budget settings of 2026-12-02
  were replaced by `vendors.yaml` on 2026-12-06.) Week 3 started with the pipeline refactor (2026-12-06, done and tested): `scripts/` replaced by the `searchdrift` CLI (Typer, `cli.py`) + API endpoints, both thin over `pipeline.py`; vendors declared in `vendors.yaml` (`vendor_config.py`, every field required, `searchdrift vendors sync`), cost = `credits_per_call` + `usd_per_call`, budget in credits, ledger entries store `credits`; `POST /runs` creates only (needs `max_usd`, optional `Idempotency-Key`), `searchdrift run execute` runs it. `.env` = secrets + DB/Redis URLs only. Week 3 Chunk A done (2026-12-20): trials table = job queue (`trial_queue.py`: `SKIP LOCKED` claim, 60 s lease, 20 s heartbeat, fencing on `(lease_owner, attempts)`, reclaim, max 3 attempts; only crashes are retried, vendor failures are final), `searchdrift worker`, `run execute` resumes a run, ledger entry per attempt. Chunk B done (2026-12-20): graceful stop on SIGTERM, Redis optional with one worker (`pipeline.open_limiter`, Postgres advisory lock), Dockerfile + compose `--profile app` (never start workers with a plain `up`), `chaos/chaos.py` (kills real workers against a fake vendor; CI step). More metrics done (2026-12-21, Score.md §4.5): MRR, nDCG@5 and text size stored on `scores` (nullable; old runs need a replay), hit@k / p95 / success rate / $ per hit computed in `report.py`, URL overlap + RBO in `stability.py`. Show many, alarm on ONE chosen beforehand (week 5). Run tests in ONE process (2 GB RAM machine). Scope cut 2026-12-27 (user): ship v0.1 as an eval system first (CIs, paired comparison, pooled recall with human labels, release); drift, LLM router, Tier 2 and judge come later (`docs/plan.md` note above Week 1). Direction: open-source CLI, bring your own gold set, as a vendor-selection tool. Chunk 1 done (2026-12-27): bootstrap CIs over questions in the report (`stats.py`, Score.md §4.6, numpy). Chunks 2–3 done (2026-12-29): paired vendor comparison (`run compare-vendors`, Score.md §4.7; one metric, Bonferroni over pairs) and `get_code_version` fixed (SearchDrift's own SHA, else package version; never raises). Chunks 4–5 done (2026-12-29): pooled recall with human labels (`pooled.py`, `human_labels`, `searchdrift label` / `run pooled`, Score.md §4.8, HumanLabel.md), `searchdrift init` (`starter.py` + `templates/`), README quickstart; migrations moved into the package (`src/searchdrift/migrations`, `searchdrift db upgrade`). Chunks 6–10 done (2026-12-29, one chunk): gold-set skill (`templates/goldset-skill.md`, written by `init` to `.claude/skills/`), `searchdrift goldset check`, README (own Postgres, add a vendor; no WIP/roadmap text), MIT LICENSE, `docs/results/2026-12-v1.md`, fresh-clone test (fixed: provider-style `DATABASE_URL` normalised, blank env values = unset, `benchmark` checks keys before the prompt). No PyPI/tag (user). Postgres stays the only database (SQLite rejected again 2026-12-29). `--json` on every read command (2026-12-29): same shapes as the API via `views.py`. Ateve added as a 5th vendor (2026-12-30: `vendors/ateve.py`, text = `snippet`; published results, site and README now come from the five-vendor run `430e78da`, 2026-12-30). `searchdrift label --review` corrects saved labels (2026-12-30). Left: user labels the pool of `430e78da`, then pooled recall goes into the results doc. **Now (2027-01-01): search intents + answerability, before drift** (`docs/plan.md` "Next"). Chunk 1 done: `report.content_summary` (sites, answer in text, $ per answer; Score.md §4.9), no new columns. Chunk 2a done: nullable `intent`, `variant_of` (a key), `constraints` on questions (migration `f7b8c9d0e1a2`, Question.md rules 12–15); optional fields enter the content hash only when set, so v1's hash is unchanged (tested against the literal). Chunk 2b done: `report.intent_summary`, `--intent` on `run report` / `compare-vendors` (correction = pairs × intents), every average and the label pool leave out variants via `report._originals()` (Score.md §4.10). Chunk 2c done: `report.phrasing_summary` (groups = original + rephrasings, bootstrap by group) and `scoring.constraint_coverage`, both in `run report` + JSON (Score.md §4.11). Chunk 3 started: `goldsets/v2.yaml` holds the 30-question pilot (10 per intent), marked verified by the user (2027-01-01), not loaded into the DB. 3b: 30 more discovery questions, marked verified by the user (2027-01-01; 60 of 120 written). No Wikipedia sources in v2 (Question.md rule 16). 3c: 30 technical + 30 constraints, marked verified by the user (120 of 120 originals). 3d: 60 rephrasings (30 originals × `-kw` and `-alt`). v2 verified by the user, loaded and **frozen** (2027-01-01, 180 questions). v2 live run `400b28cf` done (900/900): on hit@5 only exa > serper is significant; constraints saturated; technical hit@1 gaps come mostly from the 500-character cut (details in PROGRESS.md). Report gained `all in one`, `with answer` and keywords vs questions (2027-01-01, Score.md §4.9, §4.11; lint with `ruff check`, never `ruff format` the whole repo). v2 results are on the docs site (`.github/scripts/export_results_v2.py` then `build_results_v2.py`; edit the templates, not the pages). Next (proposed): a small harder v3, then the reader; user decides ( rules 12–16 in Question.md; never use a benchmarked vendor to find questions). Product direction (2026-12-07): weekly public drift index + open-source CLI with bring-your-own gold set; install path and where each piece is built: `docs/project.md` §9 and the tracker in `PROGRESS.md`. Rule: no code may assume our own gold set, budgets or vendors.

## Docs layout

```
docs/
├── plan.md          # 8-week plan (schedule, fundamentals, deliverables)
├── project.md       # what SearchDrift is + entity map + open questions
└── entities/        # one deep-dive doc per entity, written when we build it
```

Entity deep-dive format (`docs/entities/{Name}.md`): what it is · why it exists ·
how it fits the core loop · every field with type and justification · state
machine (if any) · API endpoints (if any) · subtleties and edge cases. Only the
fields needed now; mark which week later fields arrive in.

## Rules

- **Derived data rule:** store a computed value only if its source is immutable
  *and* the stored copy enables something the source can't (usually an index).
  Example kept: `Cassette.request_hash`. Examples rejected: credits spent
  (source changes), parsed trial results, `Run.config_hash` (no job of its own).

- **Commit only when the user says so.** Docs are currently uncommitted.
- Never commit `.env` (API keys). Gitignored: `.env`, `PROGRESS.md`, `opencode.json`.
- Done means explainable: the user can explain it without notes (Sunday self-test).
- Weeks are targets, not deadlines: don't skip understanding to stay on schedule.
- Project name is **SearchDrift**.
