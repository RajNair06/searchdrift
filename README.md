<img src="site/assets/logo-tile.png" width="72" height="72" alt="SearchDrift logo: a teal search lens with a white target in its centre and a red handle">

# SearchDrift

**Benchmark search APIs on a frozen question set, reproducibly and within budget.**

📖 **Docs and explainer:** [rajnair06.github.io/searchdrift](https://rajnair06.github.io/searchdrift/)

AI agents and RAG apps build their answers from what a search API returns.
SearchDrift asks every search vendor the same hand-written questions, grades
the results against known correct answers, and stores everything. Runs on
the same frozen question set can be compared with each other.

![The core loop in four steps: a frozen gold set of questions and right answers; a run that asks every question to every vendor and records every response; deterministic scoring with no LLM; and a comparison with 95% intervals, a paired vendor test and pooled recall. Replay re-grades the recorded responses for free.](docs/images/core-loop.png)

## What it does

- **Benchmarks five vendors:** Tavily, Exa, Serper, Firecrawl and Ateve. They sit
  behind one adapter interface, and each gets the question text exactly as
  written.
- **Uses a frozen gold set:** questions whose answers are settled. We publish
  two: `goldsets/v1.yaml` (100 questions) and `goldsets/v2.yaml` (120 questions
  in three search intents, plus 60 rephrasings). The gold set is versioned and locked by a content
  hash, so it can never change under you.
- **Scores deterministically:** precision, recall, F1, hit@k, MRR and nDCG@5
  for each answer, computed from the vendor's results without an LLM.
- **Credits good pages the gold answer misses** (pooled recall): you label
  the extra pages vendors return, once, and each vendor gets credit for them.
- **Shows how sure each score is:** a 95% confidence interval on every
  quality metric, and a paired test that says whether vendor A is measurably
  better than vendor B on your questions, or that you can't tell yet.
- **Records every vendor response** (a "cassette"). Any run can be replayed and
  re-graded for free, with no network and no credits.
- **Never overspends:** before every live call, SearchDrift checks your budget
  and reserves credits for it in one database transaction. A rate limiter
  shared by all workers keeps you under each vendor's per-minute limit.
- **Survives crashes:** if a worker dies, another one takes over its trial. No
  result is lost or stored twice, and no credit goes missing from the books.
- **Has a CLI and an HTTP API** over the same core.

## Quickstart: compare search APIs on your own questions

You need Python 3.12, [uv](https://docs.astral.sh/uv/), Docker, and an API
key for each vendor you want to test.

```bash
uv tool install git+https://github.com/RajNair06/searchdrift

mkdir my-search-eval && cd my-search-eval
searchdrift init                 # vendors.yaml, goldset.yaml, .env.example, compose.yaml, agent skill
docker compose up -d             # Postgres (or point DATABASE_URL at your own)
searchdrift db upgrade           # create the tables

cp .env.example .env             # add your API keys
# edit vendors.yaml: your vendors, prices and budgets
# edit goldset.yaml: your questions and their right answers (see the comments)
searchdrift goldset check goldset.yaml                     # validate; no database needed
searchdrift goldset load goldset.yaml --freeze

searchdrift benchmark --max-usd 2                          # estimate, confirm, run, report
searchdrift run compare-vendors RUN_ID --metric hit_at_1   # who is better, and is it real?
```

`benchmark` shows the cost before it spends anything and asks you to confirm.
Every response is recorded, so reports, replays and comparisons afterwards
are free. No Docker? Point `DATABASE_URL` at any Postgres: see
[Use your own Postgres](#use-your-own-postgres).

The rest of this README works from a clone of this repository (`uv run
searchdrift ...`), which also has our own gold sets.

## Results

**January 2027, by kind of search:** the five vendors on discovery, technical
and multi-condition questions, also asked in other words:
[docs/results/2027-01-v2.md](docs/results/2027-01-v2.md), and
[on the website](https://rajnair06.github.io/searchdrift/results-v2.html) with
every single grade. The only proven difference on hit@5: Exa beats Serper.

**December 2026:** Tavily, Exa, Serper, Firecrawl and Ateve on our 100-question gold set, with
intervals, a paired comparison, latency and cost per hit:
[docs/results/2026-12-v1.md](docs/results/2026-12-v1.md), also
[on the website](https://rajnair06.github.io/searchdrift/results.html) with the
raw data as [JSON](https://rajnair06.github.io/searchdrift/data/results-2026-12-v1.json)
and [CSV](https://rajnair06.github.io/searchdrift/data/results-2026-12-v1.csv).

## How it works

![System diagram. You use the CLI or the HTTP API and your two YAML files; everything goes into Postgres: gold sets, runs and trials (the job queue), cassettes, the credit ledger, scores and labels. Workers claim trials from Postgres with SKIP LOCKED, wait for a rate-limit token, then call the search vendors. The API never calls a vendor.](docs/images/system.png)

Postgres holds all the state, and the trials table is the job queue. Workers
claim trials, spend credits and call vendors; the CLI and the API only create
runs and read results. `benchmark` runs one worker inside the CLI.

![One live trial in five steps: reserve credits in transaction 1, wait for a rate-limit token, call the vendor with no transaction open, record the response and settle the reservation in transaction 2, then score in transaction 3. The reservation ends settled (2xx), released (never sent or a 4xx) or uncertain (sent but no answer, or a 5xx). Replay skips straight from the recorded response to scoring.](docs/images/live-trial.png)

Credits are reserved before a call, in the same transaction that checks the
budget, so parallel workers can't overspend. No transaction stays open during
the HTTP call. A call whose outcome is unknown is held as `uncertain`, never
charged twice.

![Timeline of one trial: worker A claims it, sends heartbeats, then goes silent. Its lease expires, worker B claims the trial and saves the result. Worker A wakes up late and its result is rejected.](docs/images/worker-takeover.png)

A worker holds a trial with a lease it renews by heartbeat. If it goes
silent, the lease expires and another worker takes the trial over; the late
worker's result is rejected, so every trial ends with exactly one result.

## Requirements

- Python 3.12 and [uv](https://docs.astral.sh/uv/)
- Docker (for Postgres and Redis)
- An API key for each vendor you want to call live. Replaying recorded runs
  needs no keys.

## Setup

Run every command from the repository root. The `.env` and `vendors.yaml`
files are read from the current directory.

```bash
git clone https://github.com/RajNair06/searchdrift.git && cd searchdrift
uv sync

docker compose up -d                 # Postgres on :15432, Redis on :16379
docker compose ps                    # wait until both show "healthy"

cp .env.example .env                 # then add the API keys you have
uv run searchdrift db upgrade        # create the database tables

uv run searchdrift vendors sync      # vendors.yaml → database
uv run searchdrift goldset load goldsets/v1.yaml --freeze
```

Check that everything is in place:

```bash
uv run searchdrift vendors list      # cost, budget, credits used / left
uv run searchdrift goldset list      # v1: frozen, 100 questions
```

## Configure your vendors: `vendors.yaml`

This file declares which vendors you benchmark, what one call costs you, and
your own budget. **Every field is required.** A vendor without a cost fails
to load before anything touches the database.

```yaml
vendors:
  - id: firecrawl
    cost: {credits_per_call: 2, usd_per_call: 0.0107}
    budget: {credits: 800, period: monthly}
    rate_limit_per_min: 8
```

| Field | Meaning |
|---|---|
| `id` | `tavily`, `exa`, `serper`, `firecrawl` or `ateve` (a vendor needs an adapter) |
| `cost.credits_per_call` | What one search costs in the vendor's own unit. The ledger reserves this much before each live call. |
| `cost.usd_per_call` | The list price of one search in USD. It makes vendors comparable, and the API's `max_usd` limit is checked against it. It isn't used for billing. |
| `budget.credits` | Your own cap on credits, in the same unit as `credits_per_call`. `0` means no live calls. |
| `budget.period` | `monthly` (resets on the 1st, UTC) or `total` (a one-time grant) |
| `rate_limit_per_min` | Live calls per minute. Keep `rate + rate // 10` at or below your plan's real limit. |

The shipped values match the vendors' free plans. **Check them against your
own plan**, especially `usd_per_call`.

After editing the file, run `uv run searchdrift vendors sync`. Sync makes the
database match the file:

- Listed vendors are created or updated, and enabled.
- Vendors missing from the file are disabled. They are never deleted.
- `benchmark` runs a sync for you before it estimates anything.

The budget only counts calls SearchDrift makes. If you use the same API key
elsewhere, set it lower.

API keys go in `.env` (`TAVILY_API_KEY`, `EXA_API_KEY`, `SERPER_API_KEY`,
`FIRECRAWL_API_KEY`, `ATEVE_API_KEY`), never in `vendors.yaml`, which is committed. To use
another vendors file, set `VENDORS_FILE` or pass `--file`.

## Run a benchmark

### 1. Estimate (spends nothing)

```bash
uv run searchdrift run estimate --vendors tavily,exa --repeats 1
```

This shows, per vendor: calls, credits, credits left, cost in USD, and the
minimum time the rate limits allow.

### 2. Run it live

```bash
uv run searchdrift benchmark --vendors tavily,exa
```

The command runs these steps:

1. Syncs `vendors.yaml`.
2. Shows the estimate and asks you to type `yes`. Nothing is spent before that.
3. Runs every question against every vendor, showing progress every 15
   seconds, and records every response.
4. Prints the report.
5. Replays the run from its recordings and checks that every score is
   identical.

Options:

- `--vendors` (default: every enabled vendor)
- `--goldset N` (default: newest frozen)
- `--k` (results per query, 1–10, default 5)
- `--repeats`

To run without the prompt, for example from a script or cron, give a
spending limit:

```bash
uv run searchdrift benchmark --yes --max-usd 2.00
```

Commit your code before a live run. Each run records the git SHA it ran
with, and uncommitted changes are stored as `<sha>-dirty`.

### 3. Read the results

```bash
uv run searchdrift run report RUN_ID
```

```
vendor     unit      trials   ok fail skip      P      R     F1  hit@1  hit@3  hit@5    MRR nDCG@5
exa        entities      50   50    0    0  …
exa        urls          50   50    0    0  …
exa        ALL          100  100    0    0  …

95% confidence intervals (bootstrap over questions, 2000 resamples):
vendor     unit              P         R        F1     hit@1 …
exa        ALL       0.55-0.70 0.87-0.96 0.62-0.75 0.90-0.98 …

vendor     unit        ok %  p50 ms  p95 ms  ~tokens ~to answer      $/hit
exa        entities   …
```

- **Entity questions** ("Who created Linux?") are scored on whether the
  results mention the answer or one of its aliases.
- **URL questions** ("Where are the official asyncio docs?") are scored on
  whether the results contain the right page. A URL question has one correct
  page, so its precision can't exceed 1/k.
- **hit@k** is the share of questions with a relevant result in the top k.
  **MRR** and **nDCG@5** also reward finding it higher up.
- **~tokens** estimates what your LLM reads per response, and **~to answer**
  how much of it comes before the end of the first relevant result.
- **$/hit** is the list price of the calls divided by the hits. A hit is a call
  with at least one relevant result; it is not a correct final answer.
- `run compare A B` also shows how alike the returned pages are (URL overlap
  and rank-biased overlap). Runs with 2+ repeats show the same between repeats.
- Runs graded before these metrics existed show `-`. `run replay RUN_ID`
  re-grades them for free.
- Failed trials (timeouts, HTTP errors, unreadable responses) are listed
  separately and left out of the averages. A failed trial has no score; it
  doesn't count as 0.

- **Rephrased questions** (`variant_of`) get their own table: does the vendor
  still find the answer when the same thing is asked in other words? Keyword
  queries (no question mark) and full questions are also shown apart.
- **Constraint coverage** is the share of a question's `constraints` that the
  results give evidence for, next to the answer. **All in one** is stricter:
  a single result has evidence for every condition.
- **With answer** counts the different sites whose result contains the answer.

- **Confidence intervals** show how much a score depends on which questions
  happened to be in your gold set. With 100 questions, Tavily's F1 of 0.60 came
  out as 0.52-0.69: on another 100 questions of the same kind it could be
  anywhere in there. Two vendors whose intervals overlap are not proven equal, and with
  few questions the intervals are wide: that is the honest answer, not a bug.
  `--repeats` adds the vendor's run-to-run noise on top. `1.00-1.00` means
  every question was right, not certainty: with 50 questions the true rate
  could still be about 94%.

### Which vendor is better? (free)

```bash
uv run searchdrift run compare-vendors RUN_ID --metric hit_at_1   # --unit urls|entities
```

```
Paired comparison on hit@1, all questions (99.5% intervals: 95% across 10 pairs, 10000 resamples):
better     worse      questions        scores difference        interval  verdict
exa        tavily           100  0.940  0.580     +0.360  +0.230..+0.500  exa better
firecrawl  ateve            100  0.690  0.520     +0.170  +0.010..+0.330  firecrawl better
exa        serper           100  0.940  0.920     +0.020  -0.090..+0.120  no clear difference
…
```

- Both vendors are scored on the **same questions**, so a hard question
  lowers both and cancels out. That makes this test much sharper than
  comparing two intervals by eye: Firecrawl's and Ateve's hit@1 intervals
  overlap, but paired, Firecrawl is better.
- **Pick ONE metric before you look,** the one your use case needs (hit@1
  for an agent that reads the top result, hit@5 for RAG, recall for research).
  Testing every metric and keeping the one that "wins" finds luck.
- The intervals are widened for the number of pairs (10 pairs for 5 vendors),
  so the chance of any false "better" stays at most 5%.
- If your questions have an `intent` (the kind of search), `run report` adds a
  table per intent, and `--intent NAME` narrows both commands to one. The
  intervals are then widened for all your intents too.
- "no clear difference" means your questions can't tell the two apart. It
  doesn't mean they are equal; more questions might.

### Pooled recall: credit for pages the gold answer doesn't list

A URL question's gold answer names one or a few pages. A vendor that returns
another good page (a mirror, the same docs at a new address) gets no credit
for it. Pooled recall fixes that, with your help:

```bash
uv run searchdrift label RUN_ID              # y/n for each page not in the gold answer
uv run searchdrift label RUN_ID --question asyncio-docs   # one question at a time
uv run searchdrift label RUN_ID --review     # go through your labels and correct them
uv run searchdrift run pooled RUN_ID         # the result
```

```
Pooled recall, URL questions: 50 of 50 fully labelled
vendor     questions gold recall pooled recall 95% interval extra pages
…
```

- The **pool** of a question is every page any vendor returned for it. Pages
  that match the gold answer count automatically; you judge the rest.
- Each answer is saved at once: quit with `q` and continue later. A page is
  judged once per question and reused by every run.
- **pooled recall** = relevant pages a vendor returned ÷ relevant pages any
  vendor returned. Questions with a page still unjudged are left out.
- It is **relative**: one vendor finding a new good page lowers the others'
  score. Use it to compare vendors within one run, never to track one over
  time.

### 4. Replay, re-grade and compare (free)

```bash
uv run searchdrift run list                    # past runs and their ids (--mode, --status, -n)
uv run searchdrift run replay RUN_ID           # re-grade from recordings, compare with RUN_ID
uv run searchdrift run compare RUN_A RUN_B     # trial-by-trial exact comparison
uv run searchdrift run show RUN_ID             # status, config, trial counts
```

A replay uses no network and no credits. It exits with code 1 if any score
differs from the source run. That's expected after you change a parser or the
scorer, and a sign of a bug otherwise.

## Use the results in scripts and agents: `--json`

Every command that reads results can print JSON instead of a table:
`goldset list`, `goldset check`, `vendors list`, `run estimate`, `run list`,
`run show`, `run report`, `run pooled`, `run compare-vendors` and
`run compare`.

```bash
uv run searchdrift run report RUN_ID --json > report.json
uv run searchdrift run compare-vendors RUN_ID --metric hit_at_1 --json | jq '.[] | {better, worse, verdict}'
```

- **The same shape as the HTTP API.** `run report RUN_ID --json` prints
  exactly what `GET /runs/{id}/report` returns. Both use the same definitions
  (`views.py`), so a script can switch between the CLI and the API without
  changing its parser.
- **Prices are strings** (`"0.020000"`), so they stay exact. Parse them as
  decimals, not floats.
- **Errors go to stderr only**, with exit code 1. stdout is either one
  complete JSON document or empty.
- `run compare --json` keeps its exit code: 1 if any score differs.

## Stop a vendor immediately

```bash
uv run searchdrift vendors disable firecrawl   # stops its next live call, even mid-run
uv run searchdrift vendors enable firecrawl
```

A disabled vendor stays disabled until the next `vendors sync`.

## HTTP API

```bash
uv run uvicorn searchdrift.api.app:app         # http://localhost:8000/docs
```

| Method | Path | What it does |
|---|---|---|
| GET | `/health` | 200 if Postgres is reachable, 503 if not |
| GET | `/goldsets` | Gold sets with status and question count |
| GET | `/vendors` | Cost, budget, credits used and left, rate limit |
| POST | `/runs/estimate` | What a live run would spend. Spends nothing. |
| POST | `/runs` | Creates a live run. It doesn't execute it (see below). |
| GET | `/runs` | Past runs, newest first (`limit`, `mode`, `status`) |
| GET | `/runs/{id}` | Status, config, trial counts |
| GET | `/runs/{id}/report` | Per-vendor quality, ranking, latency, text size, cost; failures |
| GET | `/runs/{id}/vendor-comparison` | Every vendor pair on one metric (`metric`, `unit`): difference, interval, verdict |
| GET | `/runs/{id}/pool` | Pages of the URL questions and their relevance (`unlabeled_only`) |
| PUT | `/labels` | Judge one page: `{question_id, url, relevant}` |
| GET | `/runs/{id}/pooled-recall` | Pooled recall per vendor |
| GET | `/runs/{a}/compare/{b}` | Trial-by-trial score comparison, and how alike the pages are |

Creating a run needs a spending limit, `max_usd`. A request whose estimate is
above it is refused with 409. If you send an `Idempotency-Key` header,
retrying the same request returns the same run instead of creating a second
one.

```bash
curl -X POST localhost:8000/runs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: my-run-2026-12-06' \
  -d '{"goldset": 1, "vendors": ["tavily", "exa"], "repeats": 1, "max_usd": "2.00"}'
```

The API never calls a vendor. Workers execute the runs:

```bash
uv run searchdrift worker               # any open run, until Ctrl-C
uv run searchdrift run execute RUN_ID   # just this run; also resumes an interrupted one
```

⚠️ A worker starts on every pending run it finds, and live runs spend credits.
If a worker dies, another one takes over its trial after at most 60 seconds.

Ctrl-C lets a worker finish its current trial first. A second Ctrl-C stops it
at once.

**Redis is optional with one worker.** To run more, set `REDIS_URL` in `.env`
for all of them, so that they share their rate limits in Redis. Without it, a
second worker refuses to start. A live `benchmark` or `run execute` counts as
a worker here. Replays don't.

## Run everything in Docker

Do the [Setup](#setup) first: the containers use the same database, but they
don't load your vendors or gold set. Then start the migrations, the API on
port 8000, and three workers:

```bash
export CODE_VERSION=$(git describe --always --dirty --abbrev=40 --exclude "*")    # recorded on every run the API creates
docker compose --profile app up -d --build --scale worker=3
docker compose --profile app logs -f worker
docker compose --profile app down
```

The workers read your API keys from `.env`. A plain `docker compose up -d`
starts only Postgres and Redis, never a worker. Don't run the tests while
workers are running on the same database: they would pick up the tests' runs.

## Write your own gold set

A gold set is a YAML file. `searchdrift init` writes `goldset.yaml`, a
template that explains every field in its comments. Or copy the format of
`goldsets/v1.yaml`:

```yaml
version: 2
description: My questions
questions:
  - key: linux-creator                      # unique within the set
    text: Who created the Linux operating system?
    scoring_unit: entities
    gold:
      - {name: Linus Torvalds, aliases: [Linus Torvalds, Torvalds]}
    verification: https://en.wikipedia.org/wiki/Linux

  - key: python-asyncio-docs
    text: Where is the official Python documentation for asyncio?
    scoring_unit: urls
    gold:
      - {url: "https://docs.python.org/3/library/asyncio.html"}   # add `match: prefix` for a URL prefix
    verification: HTTP 200 (2026-11-28)
```

Then check and load it:

```bash
uv run searchdrift goldset check goldsets/v2.yaml           # validate only; no database needed
uv run searchdrift goldset load goldsets/v2.yaml            # draft: reload as often as you like
uv run searchdrift goldset load goldsets/v2.yaml --freeze   # validate, hash, freeze
```

- Only frozen gold sets can be run.
- **Freezing is one-way.** To fix a frozen set, publish a new version.
- Freezing is refused while any `verification` still contains `UNVERIFIED`.

**Let a coding agent draft it.** `searchdrift init` also writes
`.claude/skills/searchdrift-goldset/SKILL.md`. Claude Code picks it up on its
own; point any other agent at the file. The agent turns your real queries
into questions and answers, marks every answer `UNVERIFIED`, and validates the
file with `goldset check`. You check each answer and freeze the set: the agent
is told never to do either.

## Use your own Postgres

Any Postgres works: a local install, Neon, Supabase, RDS. SearchDrift is
tested on Postgres 17. Put its URL in `.env` and create the tables:

```bash
# .env
DATABASE_URL=postgresql://user:password@db.example.com:5432/searchdrift?sslmode=require
```

```bash
searchdrift db upgrade
```

- Paste the URL your provider gives you. `postgresql://` and `sslmode=` are
  converted to what the asyncpg driver needs (`postgresql+asyncpg://`,
  `ssl=`). Remove `channel_binding=...` if it is there: asyncpg doesn't
  support it, and SearchDrift refuses the URL rather than silently drop it.
- Use the **direct** connection URL, not a pooler's (Neon's `-pooler` host,
  Supabase's transaction pooler on port 6543). SearchDrift holds Postgres
  advisory locks, which a transaction pooler breaks.
- The database holds your budgets, recordings and labels: back it up like
  any other database you care about.
- Redis isn't needed with one worker.

## Add a vendor

A vendor is an adapter: a small class that turns a question into the
vendor's HTTP request, and its JSON response into ranked results. Adding one
needs a clone of this repository.

1. **Write the adapter**, `src/searchdrift/vendors/myvendor.py`. Copy
   `serper.py`, the shortest one:

   | Method | Returns |
   |---|---|
   | `vendor_id` | `"myvendor"`: the id used everywhere else |
   | `build_request(query, k)` | `HttpRequest(method, url, headers, body)`. Send the question text unchanged and ask for `k` results. No API key here: requests are hashed to find recordings, and the key must never be recorded. |
   | `parse_response(json)` | `list[SearchResult(rank, url, title, text)]`. `url` is required (raise `KeyError` without it); a missing title or text becomes `""`, so one odd result doesn't fail the trial. |
   | `add_auth_headers(headers, key)` | The headers with the vendor's API key added. |

   For `text`, ask the vendor for a snippet or extract chosen for the query,
   not the whole page: name answers are found in the title and the first 500
   characters.
2. **Register it** in `_ADAPTERS` in `src/searchdrift/vendors/__init__.py`.
3. **Read its key** from the environment: add
   `myvendor_api_key: SecretStr | None = None` to `Settings` in
   `src/searchdrift/config.py`. The key goes in `.env` as `MYVENDOR_API_KEY`.
4. **Declare it** in `vendors.yaml` (cost, budget, rate limit) and run
   `searchdrift vendors sync`.
5. **Test it with no network:** save one real response as a fixture and
   copy `tests/test_serper_adapter.py`.
6. **Try one live call first:** a gold set with a single question, then
   `searchdrift benchmark --vendors myvendor`. The response is recorded, so
   fixing the parser afterwards costs nothing: `searchdrift run replay RUN_ID`.

## Troubleshooting

| Message | Fix |
|---|---|
| `can't connect … Is docker compose up -d running?` | Start Postgres and Redis: `docker compose up -d`. The ports are 15432 and 16379, not the defaults. |
| `No API key for exa: set EXA_API_KEY in .env` | Add the key to `.env`, or leave that vendor out with `--vendors`. |
| `Vendor 'x' has no cost` | Add it to `vendors.yaml`, then run `uv run searchdrift vendors sync`. |
| `needs N credits … but has M left` / `Over budget` | Fewer `--repeats` or vendors, or raise `budget.credits` (and sync). |
| `No frozen gold set` | `uv run searchdrift goldset load goldsets/v1.yaml --freeze` |
| `Rate limiter unreachable` | Redis isn't running: `docker compose up -d`. With one worker you can also remove `REDIS_URL`. |
| `Another worker is running. Several workers need Redis` | Set `REDIS_URL` for every worker, or stop the other one. |
| A table or column is missing | `uv run searchdrift db upgrade` |
| `asyncpg doesn't support channel_binding` | Remove `channel_binding=...` from `DATABASE_URL`. |

## Development

```bash
docker compose up -d
uv run pytest            # needs Postgres + Redis; never calls a vendor
uv run python chaos/chaos.py   # kills real workers at random, then checks the books (1-2 min)
uv run ruff check src tests chaos
```

The tests and CI run with no API keys and no network access. Vendor calls are
mocked or replayed from recordings.

```
src/searchdrift/
  cli.py            the `searchdrift` command
  api/app.py        the HTTP API
  pipeline.py       the operations both of them call
  runner.py         creates and executes runs, trial by trial
  trial_queue.py    the job queue: claim, lease, heartbeat, reclaim
  vendors/          one adapter per search vendor
  cassette.py       records and replays vendor calls
  ledger.py         budget check + credit reservation
  ratelimit.py      token bucket per vendor: in Redis, or in memory for one worker
  scoring.py        precision / recall / F1, MRR, nDCG, text size
  stats.py          bootstrap confidence intervals, paired vendor comparison
  pooled.py         pooled recall: the pool of pages, your labels
  starter.py        `searchdrift init` (files in templates/)
  migrations/       database migrations (`searchdrift db upgrade`)
  stability.py      how alike two result lists are (URL overlap, RBO)
  vendor_config.py  vendors.yaml loading + sync
  gold.py           gold-set YAML validation (gold_store.py: load + freeze)
chaos/              chaos test and a fake vendor
goldsets/           gold sets (YAML)
vendors.yaml        your vendors, costs and budgets
```

## Stack

Python 3.12 · FastAPI · Typer · SQLAlchemy 2.0 (async) · asyncpg · Alembic ·
PostgreSQL · Redis · httpx · pytest · Docker Compose

## License

MIT. See [LICENSE](LICENSE).
