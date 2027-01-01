# SearchDrift — Plan

*Rewritten 2026-12-29 (user): features only. Learning topics, reading, the
daily schedule and self-tests removed; the week-by-week milestones regrouped
into releases. Earlier versions are in git history.*

**Stack:** Python 3.12, FastAPI, Typer, SQLAlchemy 2.0 (async), asyncpg,
Alembic, Postgres, Redis, httpx, pytest, Docker Compose.

**Direction (2026-12-27):** an open-source CLI where a team brings its own
gold set to pick a search API for its own queries: quality with confidence
intervals, cost per hit, a budget guard, replayable recordings. Drift
detection (v0.2) is the reason to keep running it. A public index and a
hosted SaaS are rejected for now.

---

## v0.1 — eval system ✅ (2026-12-29)

**Truth**
- Gold set from YAML: questions with a scoring unit (name answers or page
  answers), versioned, validated, frozen by a content hash. v1 = 100 stable
  questions (50 names, 50 pages).
- `searchdrift goldset check` (validates with no database) and an agent skill
  that drafts a gold set from a team's real queries for a person to verify.

**Execution**
- Four vendors behind one adapter interface: Tavily, Exa, Serper, Firecrawl.
- Cassettes: every vendor call recorded by request hash; replay re-grades for
  free with no network. CI runs on replay only.
- Credit ledger: budget check and reservation in one transaction before every
  live call; unknown outcomes recorded as uncertain, never charged twice.
- Redis token-bucket rate limiter per vendor, shared by all workers; in-memory
  with one worker (Redis optional).
- Postgres job queue: control-plane API + N workers, `FOR UPDATE SKIP LOCKED`
  claims, leases with heartbeats, fencing, reclaim of expired leases, graceful
  shutdown. Chaos test kills real workers.
- Provenance on every run: gold-set version, full config, code version.

**Scoring and reports**
- Deterministic: precision, recall, F1, hit@k, MRR, nDCG@5, text size,
  latency, success rate, $ per hit. URL overlap and RBO between runs.
- Bootstrap 95% confidence intervals over questions.
- Paired vendor comparison on one chosen metric, Bonferroni over pairs.
- Pooled recall with human labels (`searchdrift label`, `run pooled`).

**Interfaces and install**
- `searchdrift` CLI and HTTP API over one shared pipeline.
- `searchdrift init` (vendors.yaml, gold-set template, .env.example,
  Postgres compose file, agent skill), `searchdrift db upgrade`.
- Any Postgres via `DATABASE_URL` (direct URL, not a pooler).
- Dockerfile + compose profile for API and workers.
- MIT license. Published result: `docs/results/2026-12-v1.md`.

**Open:** label the pool of run `6d34bc3a`, then add pooled recall to the
published result.
*(2026-12-30: the published result is now the five-vendor run `430e78da`, so label
that pool instead. Existing labels carry over: they belong to a question and page.)*

## Next — search intents and answerability (2027-01-01, before v0.2)

*Added 2027-01-01 (user): v1 covers only settled facts and known pages, and the
facts are saturated (every vendor finds all 50). This comes before drift.*

Part A, no LLM:
1. ✅ Source diversity, answer in text and $ per answer, from recorded runs.
2. ✅ 2a: gold-set fields `intent`, `variant_of`, `constraints`. ✅ 2b: reports per
   intent. ✅ 2c: phrasing robustness and constraint coverage.
3. (in `goldsets/v2.yaml`: pilot of 30 verified by the user 2027-01-01; 3b, 30 more discovery questions, drafted) Gold set v2: 120 questions (40 each: semantic discovery with a definite
   target, long-tail technical, multiple constraints) + 60 rephrasings.
   Pilot of 10 per intent first.
4. One live run on v2. Main metric, chosen now: hit@5.

Part B, needs an LLM (confirm after part A):

5. Answerability: Gemini reads one response and answers or says "insufficient";
   code grades the answer against gold (a reader, not a judge).
6. Follow-up searches, at most 3 in total: searches, $ and time per answer.

Freshness stays out.

## v0.2 — drift detection

- Freeze a baseline per vendor (fixed, chosen manually).
- Power analysis that sizes question count and repeats.
- Paired bootstrap drift test against the baseline, Holm/BH correction across
  vendors and metrics. One alarm metric, chosen beforehand.
- Per-question and aggregate drift reports.
- Grow the gold set to 150 questions.
- Done when: an injected synthetic regression is detected, and re-running an
  unchanged config is not flagged.
- Queue-table bloat: measure with `pg_stat_user_tables`, tune autovacuum.

## Later

- **LLM router:** one gateway for every LLM call. Fallback chain Gemini → Groq
  → Ollama, retries with backoff, circuit breaker per provider, token and cost
  accounting, model version requested vs. observed. Done when: runs complete
  with the primary provider forced to fail.
- **Tier 2, agent in the loop:** an LLM agent picks queries and tools;
  secondary signal to Tier 1. Provenance adds prompt and model versions.
- **Observability:** OTel trace per trial; metrics for queue depth, lease
  expiries, spend per vendor, p50/p99 latency, fallback rate; Grafana
  dashboard.
- **Local inference fallback:** Ollama/vLLM, benchmarked for throughput and
  latency.
- **LLM judge** as a secondary score, calibrated against about 100 human
  labels (Cohen's kappa). Prompt-injection test suite over vendor results.
- **Scheduled runs:** GitHub Actions workflow template (weekly live run against
  a persistent `DATABASE_URL`, report posted, job fails on significant drift).
- **Public drift index:** per-vendor score ± CI, drift vs. baseline, cost per
  hit, published weekly.
- **Packaging:** PyPI package and release tag; published SearchDrift image.
- Redis failover; a live benchmark dashboard; DESIGN.md and a demo video.
- **Research:** freshness measurement (time-anchored questions), attribution
  experiments, synthetic-question pipeline (position bias, tool-choice
  consistency).

---

## Decisions

| Date | Decision |
|---|---|
| 2026-11-22 | Gold set v1 is stable questions only; fresh, time-anchored questions come after drift (`entities/Question.md` §4). |
| 2026-11-22 | Provenance stores the full config + code version, not a config hash (`entities/Run.md`). |
| 2026-11-27 | Firecrawl added as a 4th vendor. |
| 2026-12-06 | Scripts replaced by the `searchdrift` CLI + API over one core; vendors declared in `vendors.yaml` with compulsory cost (credits for the budget, USD for comparison). The API only creates runs; workers execute them. |
| 2026-12-07 | Redis optional with one worker (in-process limiter + Postgres advisory lock). Scheduled public runs are weekly, not nightly. |
| 2026-12-07, 2026-12-29 | Postgres is the only database; SQLite rejected (no `FOR UPDATE` / `SKIP LOCKED` for the queue and ledger). |
| 2026-12-21 | Retrieval metrics (hit@k, MRR, nDCG@5, text size, URL overlap, RBO) built early. Show many, alarm on one. |
| 2026-12-22, 2026-12-27 | Pooled recall moved into v0.1, with human labels because the LLM judge is cut (`entities/Score.md` §4.8). |
| 2026-12-27 | Scope cut: ship v0.1 as an eval system; drift, LLM router, Tier 2, judge, observability, public index, Actions template and dashboard come later. |
| 2026-12-29 | v0.1 release = MIT license only; no PyPI package or tag for now. README carries no work-in-progress or roadmap text. |
