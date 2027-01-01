# Score

> Status: **locked (2026-11-27)**. Built in week 2 (pure scorer in chunks 3–4,
> table in chunk 5). **Changed 2026-12-21:** ranking, text-size and stability
> metrics built (§4.5, §10); confidence intervals (§4.6, 2026-12-27); paired vendor comparison (§4.7, 2026-12-29); pooled recall (§4.8, 2026-12-29); consumer profiles come with drift in week 5.

## 1. What it is

A **Score** is the grade of one Trial: how good the vendor's results were for
that one question, measured against the question's gold answer.

```
Trial (python-creator × tavily × repeat 1)
   │  cassette: what Tavily returned
   │  question: what we asked + the gold answer
   ▼
Score: precision 0.80 · recall 1.00 · F1 0.89
       matched gold items [0] · relevant result ranks [1, 2, 3, 5]
```

One Trial has **at most one** Score. Only `succeeded` trials get a Score.

## 2. Why it exists

- **It is the number the whole product is built on.** "Vendor X scored 0.71"
  is the average of Score rows. Drift (week 5) compares Score rows.
- **It keeps "what the vendor said" apart from "how we graded it".** The
  Trial and its Cassette hold the vendor's answer. The Score holds our grade.
  If we change the grader, we re-grade. We never call the vendor again.
- **It makes grades queryable.** The raw answer is JSON text that only Python
  can parse and match. A Score row lets SQL compute `avg(f1)` per vendor.

### Why store it at all? (the derived-data rule)

A Score is computed from three things: the cassette (frozen), the question
(frozen) and the scorer code. The rule (AGENTS.md) says: store a computed value
only if its source is immutable **and** the copy enables something the source
can't. Here:

- **Source immutable?** Yes, within one run. A run is scored by its own code
  version (§6), so the inputs never change under a stored Score.
- **Enables something?** Yes. Without the table, every report and every
  drift test re-parses hundreds of JSON responses in Python. With it, they
  are one SQL query (`GROUP BY vendor_id`).

## 3. How it fits the core loop

```
Run ──< Trial ──► Cassette (raw response)
          │
          ├──► Question (text, scoring_unit, gold)
          ▼
   scorer: results = adapter.parse_response(cassette.response_body)
           grade   = score_results(results, question.scoring_unit, question.gold)
          ▼
        Score row (one per succeeded trial)
          ▼
   reports: avg per vendor (week 2) · paired bootstrap vs. baseline (week 5)
```

## 4. How a trial is graded

The matching rules are locked in `Question.md` §5. This section adds only the
decisions that the Question doc left open.

### 4.1 What text is matched (entities questions)

A result is relevant if its **title + first 500 characters of its text**
mention a gold entity.

**Why the title too?** The title is often the strongest evidence
("Guido van Rossum - Brief Bio"). Question.md §5 already says "title/text".

**Principle: each vendor is judged on its own choice of relevant text.**
An agent or RAG app reads the snippet the vendor picked for the query. So we
ask every vendor for a query-relevant snippet, then apply one equal cut.

**The problem we measured** (6 recorded responses, 2026-11-27). Characters of
text per result:

| Vendor | Text per result | What it is |
|---|---|---|
| Serper | 92 – 162 | A Google snippet, chosen for the query |
| Tavily | 380 – 1,507 | An extract, chosen for the query |
| Exa (`contents.text`) | 1,911 – **57,371** | The **whole page**, not chosen for anything |

Two different problems follow from the Exa row:

1. **Length bias.** Searching up to 57,000 characters, almost any page on the
   topic mentions the answer somewhere. Exa would score high for sending more
   text, not for finding better pages.
2. **Position bias.** A plain cut ("first 500 characters") judges Exa on the
   top of the page: titles, menus, headers. In 1 of 10 Exa results the answer
   was first at character 2,318 (the Python FAQ). That judges the page layout,
   not the vendor.

**Decision (2026-11-27): Exa returns highlights, and all text is cut to 500.**

- The Exa adapter requests `"contents": {"highlights": true}` instead of
  `{"text": true}`. Exa then returns query-relevant excerpts (a list of
  strings). The adapter joins them into the result `text`. Now all three
  vendors send a snippet chosen for the query.
- Then the scorer cuts **every** vendor's text to the first 500 characters
  (after Unicode normalisation). This is a safety net for equal length:
  Serper is never cut, and Tavily's longest extracts are.
- 500 is a constant in the scorer code, so a change shows up in
  `Run.code_version`. Re-scoring with a new value costs nothing (§6).

**Rejected:**
- *Full page, no cut:* length bias (problem 1).
- *Full page, first 500:* position bias (problem 2).
- *Remove headers and menus by rules:* guesswork that breaks on new page
  layouts, and hard to keep deterministic.

**Costs we accept:**
- The Exa request changes, so it gets new cassette keys. The 2 Exa cassettes
  recorded in week 1 no longer replay. This is fine because no baseline exists yet.
- Exa decides which sentences are "relevant". That choice is now part of what
  we measure for Exa, as Google's snippet choice is for Serper. If Exa
  changes how it picks highlights, that is a real vendor change.
- `highlights: true` uses Exa's default settings (number and length of
  excerpts). If Exa changes a default, the score can move. We record the
  first highlights response and check the excerpt length (chunk 10).
- Tavily's own extracts sometimes start with a navigation menu (seen once in
  10 results). That is Tavily's choice of snippet, so it counts against
  Tavily. This is fair under the principle above.

### 4.2 What text is matched (urls questions)

Only the result URL. Title and text are not used.

### 4.3 Edge cases

| Case | Score |
|---|---|
| Trial `succeeded`, 0 results | P = 0, R = 0, F1 = 0 (Question.md §11) |
| Same URL twice in the top k | Counted once (the second copy is dropped before scoring) |
| P + R = 0 | F1 = 0 |
| Trial `failed` / `skipped` | **No Score row** (see §4.4) |
| Unknown `scoring_unit` | Error (can't happen: CHECK constraint + Pydantic) |

### 4.4 Failed trials get no Score, not a zero

A failed trial (timeout, HTTP 500, parse error) means **we never got an
answer**. A zero would mean "the vendor answered badly". Mixing the two would
make a vendor's outage look like a quality drop. So a report shows two
separate numbers per vendor: **average F1 over scored trials** and **number of
failed trials**. (Trial.md makes the same split between `failed` and a
`succeeded` trial with 0 results.)

### 4.5 Headline metric

*(Changed 2026-11-28 and 2026-12-21, see §10.)* Each scored trial stores
precision, recall and F1. F1 is the default number until the week 5 baseline.
`entities` and `urls` questions are **reported separately**: with 5 results and
1 gold URL, precision is at most 0.2, so URL-question F1 is only 0 or 0.33.

**Ranking and text-size metrics (built 2026-12-21, see §10):**

| Metric | Definition | Where |
|---|---|---|
| `reciprocal_rank` (mean = MRR) | 1 / rank of the first relevant result, 0 if none | column |
| hit@1, hit@3, hit@5 | is there a relevant result at rank ≤ k? Exactly `reciprocal_rank >= 1/k` | computed in the report |
| `ndcg_at_5` | gain at rank i = gold items found **for the first time** there. DCG = Σ gain/log2(i+1), ranks 1–5. IDCG = g for `entities` (one text can mention all), Σ_{i≤min(g,5)} 1/log2(i+1) for `urls` (one page per rank; gain capped at 1) | column |
| `context_chars` | characters of title + text of all results, **uncut** and with duplicates: what an app pays its LLM to read | column |
| `chars_to_answer` | the same, from the top to the end of the first relevant result; NULL if none | column |
| p95 latency, success rate, $ per hit | per vendor. Success rate = succeeded / (succeeded + failed). $ per hit = price × (succeeded + failed) / hits. A hit = a call with ≥ 1 relevant result among its k (the same yes/no as hit@5 when k = 5) | computed in the report |
| URL overlap, RBO | how alike two result lists are (`stability.py`), between two runs or between repeats of one run | computed from the cassettes |

- **Ranks are the vendor's own**, duplicates included: a repeated page really
  pushes the next one down.
- **Characters, not tokens.** Every LLM splits text its own way, so characters
  are stored (exact) and reports show tokens as characters / 4 (an estimate).
- **`chars_to_answer` averages only trials that found an answer.** Read it next
  to hit@5: a vendor that answers only easy questions looks good on it.
- **$ per hit uses today's price** in the vendor row, also for old
  and replayed runs, and counts failed calls as paid.
- **RBO** here is cut at the longer list and normalised, with p = 0.8. It is not
  the RBO_EXT of other tools.
- **81 of the 100 v1 questions have one gold item.** On those, recall is hit@5
  (at k = 5) and nDCG only depends on the first relevant rank. So these metrics
  are not independent evidence. More questions with 3+ gold items would help.

**Profiles (which metric for which consumer; not in code yet):** RAG = hit@5,
agent that reads the top result = MRR, deep research = recall, voice/chat =
hit@1, high volume = $ per hit. For drift (week 5), two rules apply:

1. **Choose the profile before looking.** Choosing the metric that happens to
   show drift *after* seeing the results gives false alarms.
2. **The correction counts every metric tested** (Holm/BH, week 5). The other
   metrics are shown to explain a change; they don't raise the alarm.

A run graded before 2026-12-21 has NULL in the new columns. A replay run
re-grades the stored responses at no cost (§6).

Precision and recall also explain *why* a metric moved: "Tavily's F1 dropped
because recall fell" is a useful report.

### 4.6 Confidence intervals (2026-12-27, v0.1)

Every quality metric in the report (P, R, F1, hit@1/3/5, MRR, nDCG@5) gets
a 95% confidence interval, per vendor and scoring unit (`stats.py`,
`report.vendor_cis`). Computed when the report is read, never stored
(derived-data rule).

- **Method:** percentile bootstrap, 2,000 resamples, fixed seed 0, so the
  same run always gives the same interval (replay must be exact).
- **The resampled unit is the question,** not the trial. Repeats of one
  question are not independent; resampling trials would make the interval
  too narrow.
- **Trial-weighted:** a resample's value is Σ values ÷ Σ trials over the
  questions it took. So without resampling it equals the plain trial mean
  the table shows, even when some repeats failed.
- **Same rows as the mean:** scored trials only (failed trials have no score,
  §4.4); a metric that is NULL (old grades) has no interval.
- **What it covers:** "which questions happened to be in the set". It does not
  cover gold-answer mistakes (§8) or a vendor's behaviour on other kinds of
  questions.
- **A perfect score gives a zero-width interval** (`1.00-1.00`): every
  resample is all right too. That is a known limit of the percentile
  bootstrap, not certainty. Rule of three: 0 misses in n questions still
  allows a miss rate up to about 3/n (6% for 50).
- **Overlap is not a test.** Two intervals that overlap can still hide a real
  difference; the paired comparison (v0.1 chunk 2) is the test for "is A
  better than B on these questions?".

### 4.7 Paired vendor comparison (2026-12-29, v0.1)

`searchdrift run compare-vendors RUN_ID --metric M [--unit U]` and
`GET /runs/{id}/vendor-comparison` (`stats.paired_bootstrap_ci`,
`report.compare_vendors`). Computed on demand, never stored.

- **Paired:** each resample draws questions once and scores both vendors on
  them, so question difficulty cancels out of the difference. Only questions
  scored for BOTH vendors count; the shown scores are means over those.
- **One metric, chosen before looking.** 6 pairs × 8 metrics would be 48
  tests; some would "win" by luck.
- **Bonferroni over the pairs:** k pairs → each interval at 1 − 0.05/k (99.2%
  for 6 pairs), so P(any false win) ≤ 5%. Simple and conservative; Holm/BH
  stay with drift (v0.2).
- **10,000 resamples** (not 2,000): the corrected tails are 0.42%, and 2,000
  would leave about 8 resamples in each.
- **Verdict:** "<A> better" only if the whole interval is above 0 (an end at
  exactly 0 counts as "no clear difference"). The better vendor is printed
  first, so differences are never negative.
- **Real effect (run `6d34bc3a`):** Firecrawl vs Tavily hit@1 intervals
  overlap (0.70–0.87 vs 0.51–0.70), yet paired Firecrawl is better
  (+0.18, +0.04..+0.33).

### 4.8 Pooled recall (2026-12-29, v0.1)

`searchdrift label RUN_ID`, `searchdrift run pooled RUN_ID`; API
`GET /runs/{id}/pool`, `PUT /labels`, `GET /runs/{id}/pooled-recall`
(`pooled.py`, labels in `human_labels`, see `HumanLabel.md`).

- **Pool:** every distinct page (canonical URL) any vendor returned for a URL
  question in one run, all repeats. Entity questions have none.
- **Relevant:** matches the gold answer (`url_matches`, prefix rules
  included), else a person's label. No LLM judge (cut for v0.1).
- **Per trial:** relevant pages it returned ÷ relevant pages in the pool.
  Vendor = mean over its trials; 95% bootstrap interval over questions.
- **Correct a label:** `searchdrift label RUN_ID --review` (2026-12-30).
- **Left out:** questions with any unjudged page (recall unknown), and
  questions where no vendor returned a relevant page (0 ÷ 0).
- **Shown next to gold recall** (mean `Score.recall` on the same trials) and
  "extra pages": labelled-relevant pages the vendor found that gold misses.
- **Relative, so never a drift metric:** another vendor's new good page
  lowers this vendor's score. A corrected label changes old runs' values too
  (`labeled_at` records when).
- Computed on demand, never stored. First real pool (run `6d34bc3a`): 681
  pages, 105 match gold, 576 to label.

### 4.9 What the responses contain (2027-01-01)

Shown by `searchdrift run report` and as `content` in its JSON
(`report.content_summary`). Read from the recorded responses each time, never
stored, so any recorded run has it without a replay.

| Metric | Definition |
|---|---|
| sites | shown as `4.9/5`: 4.9 sites among 5 results. Distinct hosts in one response (`stability.distinct_sites`), mean per vendor. `www.` is ignored; subdomains count as different sites. |
| with answer | distinct hosts among the results that, each read alone and uncut, mention **every** gold name (`scoring.answering_results`). Mean per response, 0 if none. Name questions only. Added 2027-01-01. Different sites can still copy one text. |
| answer in text | share of responses whose title + text, **uncut**, mention **every** gold name (`scoring.answer_in_text`). Name questions only. 95% interval over questions. |
| $ per answer | price × (succeeded + failed calls) / responses that contain the answer |

- **Why uncut, when grading cuts at 500 characters (§4.1):** grading compares
  vendors on equal text. This asks what an LLM that reads everything could
  find. Longer text has more chances, so the table shows its size beside it.
- **A ceiling, not answerability.** A missing name can't be quoted; a name that
  is present may still sit in a sentence about something else.
- **Sites is descriptive.** Five pages of the official docs can beat five blogs.
- **First result (run `430e78da`):** answer in text is 1.00 for all five
  vendors. The v1 name questions can't separate them on this; v2 is for that.

### 4.10 Intents and rephrasings in reports (2027-01-01)

- **Rephrasings are left out of every average**, interval, comparison, pool and
  cost per hit. A question in three wordings would count three times. They are
  used only by phrasing robustness (chunk 2c). `compare_scores` and the
  stability tables pair single trials, so they keep them. Failures are listed
  for the whole run.
- **By-intent table** (`report.intent_summary`, `intents` in the JSON): hit@1,
  hit@5 and nDCG@5 with 95% intervals, per intent and vendor. No table if the
  gold set has no intents.
- **`--intent X`** on `run report` and `run compare-vendors` (`?intent=` in the
  API). An unknown intent is an error that lists the real ones.
- **Correction:** with `--intent`, Bonferroni counts pairs × ALL intents of the
  run (5 vendors, 3 intents: 30 tests, 99.8% intervals). Someone who checks one
  intent usually checks them all. Without `--intent` nothing changes.
- **Resamples** grow so that each tail keeps at least 25
  (`stats.paired_resamples`): 30 tests use 30,000. Up to 10 tests it stays 10,000.
- **40 questions per intent is few:** only differences of roughly 0.25 or more
  will be clear.

### 4.11 Phrasing robustness and constraint coverage (2027-01-01)

Both are read from the recordings and scores, never stored.

**Phrasing robustness** (`report.phrasing_summary`, `phrasing` in the JSON).
A group = an original question + its rephrasings. Success = hit@5.

| Column | Definition |
|---|---|
| original | hit@5 of the original wording |
| rephrased | hit@5 over the rephrasings |
| keywords / questions | `rephrased` split by style: a rephrasing with no `?` in its text is a keyword query. Read from the text, so it works for any gold set without a new field. `-` if nobody wrote that style. Added 2027-01-01. |
| every wording (`worst`) | share of groups where every wording hits |
| agree | share of groups where all wordings hit or all miss |
| overlap | share of pages in common with the original wording (Jaccard) |

- **Only complete groups:** a group counts for a vendor only where every
  wording has a score. A timeout is not a miss.
- **Wordings are compared within one repeat,** so run-to-run noise between
  repeats is not mistaken for an effect of the wording.
- **The bootstrap draws whole groups.** Wordings of one question are not
  independent, and counting them singly would make the interval too narrow.
- **`worst` is at or below `original` by construction,** also by pure luck.
  Compare it between vendors, not with `original`. For "do other words hurt?",
  read original against rephrased.
- **Noise limit:** with one repeat, a vendor that returns other pages on every
  call looks sensitive to wording. Check against the repeat table.

**Constraint coverage** (`scoring.constraint_coverage`, in `content`). The mean
share of a question's constraints with evidence, over responses to questions
that have constraints. Evidence = ONE result whose full title + text mentions
both a gold answer and one of the constraint's aliases.

- In two different results they prove nothing about the answer.
- **All in one** (`scoring.constraints_in_one_result`, `one_result` in the JSON;
  added 2027-01-01): share of the same responses where a SINGLE result has the
  answer and evidence for every constraint. Coverage may take each constraint
  from another result, which was too kind: on run `400b28cf` Serper has 0.963
  coverage. Added after seeing that run, so its values there are exploratory.
- It matches words, not meaning: "is not public domain" counts too.
- Longer text has more chances; read it next to ~tokens.

## 5. Fields

| Field | Type | Null? | Why it exists | Week |
|---|---|---|---|---|
| `id` | UUID | no | Primary key. | 2 |
| `trial_id` | UUID, FK → trials.id, **UNIQUE** | no | Which trial this grades. UNIQUE = at most one score per trial; it also creates the index used to join trials to scores. | 2 |
| `precision` | DOUBLE PRECISION, CHECK 0–1 | no | Relevant results / results returned. | 2 |
| `recall` | DOUBLE PRECISION, CHECK 0–1 | no | Gold items found / total gold items. | 2 |
| `f1` | DOUBLE PRECISION, CHECK 0–1 | no | Balance of P and R. Stored with P and R because the scorer computes all three together, and `avg(f1)` stays a one-line query. | 2 |
| `reciprocal_rank` | DOUBLE PRECISION, CHECK 0–1 | yes | §4.5. NULL = graded before 2026-12-21 (also for the next two; all three or none, CHECK). | 3 |
| `ndcg_at_5` | DOUBLE PRECISION, CHECK 0–1 | yes | §4.5. | 3 |
| `context_chars` | INTEGER | yes | §4.5. | 3 |
| `chars_to_answer` | INTEGER, CHECK 0–`context_chars` | yes | §4.5. Also NULL when no result was relevant. | 3 |
| `matched` | JSONB | no | The evidence: `{"gold": [0, 2], "ranks": [1, 3, 4]}`. `gold` = indexes into `question.gold` that were found. `ranks` = ranks of the relevant results. Lets a human check a grade and lets week 5 explain per-question drift. Indexes are stable because the gold set is frozen. | 2 |
| `created_at` | TIMESTAMPTZ, default now() | no | When the score was computed. | 2 |

No `vendor_id`, `run_id` or `question_id`: they are on the Trial. Copying them
here would be derived data with no job (a join on `trial_id` is enough).

No `scorer_version`: see §6.

## 6. Re-scoring

**A run is always scored by its own code version (`Run.code_version`).** The
runner scores each trial right after it succeeds, in the same process.

To re-grade old responses with new scorer code (a bug fix, a new text cut),
make a **new `replay` run** of the old run (Run.md §11). It reuses the stored
responses, costs nothing, and gets its own Scores under the new
`code_version`. The old run's Scores stay as they were.

This is also how a baseline is re-graded (week 5): replay it with the new
scorer, and promote the replay run.

Why not overwrite the old run's Scores? Then `Run.code_version` would no
longer describe how its Scores were made. Old reports would change silently.

Writing a Score is still **idempotent**: scoring the same trial twice with the
same code gives the same row (`INSERT … ON CONFLICT (trial_id) DO UPDATE`).
This matters in week 3, when a crashed worker's trial is picked up again.

## 7. API

None in week 2. Reports come from a script (`scripts/run_report.py`, chunk
10). An endpoint such as `GET /runs/{id}/report` comes with the leaderboard.

## 8. Subtleties

- **Averaging.** A vendor's run score = average of per-question F1, where each
  question first averages its repeats. Not a flat average over trials. (With
  equal repeats the two are the same; they differ when some trials failed.)
  The week 5 bootstrap uses the per-question numbers.
- **Precision is per result**, not per entity (Question.md §5). A result that
  mentions one of eight authors is fully "relevant".
- **The 500-character cut is on characters after Unicode normalisation**, so
  the same text always gives the same cut.
- **Gold incompleteness for `urls`** (Question.md §11) lowers precision
  unfairly when a vendor returns a good page we did not list. Keep URL
  questions to cases where the right page is clear-cut.

## 9. Not in this version

| Idea | When / why not |
|---|---|
| R-precision | Rejected 2026-12-21: with one gold item (81 of 100 questions) it is just hit@1. |
| Average precision (MAP) | Rejected 2026-11-28: unclear meaning for entity questions (built for "documents = gold items"); `ndcg_at_5` covers the same need. |
| Graded nDCG (official page = 2, related page = 1) | Needs graded gold: new authoring work for every URL question. |
| LLM judge score | Week 6 stretch. Its own entity (`JudgeVerdict`), never mixed into this table. |
| Pooled recall | **Built 2026-12-29 (§4.8).** Was: v0.1 must-ship with human labels (2026-12-27); week 6 with the LLM judge (2026-12-22). |
| Per-vendor text limits | Rejected: one cut for all vendors (§4.1). Only the request differs: each vendor is asked for its query-relevant snippet. |
| `scorer_version` column | Not needed while every run is scored by its own code (§6). |

## 10. Change log

- **2027-01-01 — phrasing robustness and constraint coverage (§4.11).**
- **2027-01-01 — intents and rephrasings in reports (§4.10).**
- **2027-01-01 — what the responses contain (§4.9):** sites, answer in text,
  $ per answer. Computed from the recordings; no new columns.
- **2026-12-29 — pooled recall (§4.8)** with human labels (`human_labels`,
  migration `e5a364141b24`).
- **2026-12-29 — paired vendor comparison (§4.7).**
- **2026-12-27 — confidence intervals (§4.6).** Bootstrap over questions for
  every quality metric, computed in the report. New dependency: numpy.
- **2026-12-27 — pooled recall moved into v0.1, human labels.** The user cut scope to ship an eval system first (`docs/plan.md`, note above Week 1). The LLM judge is cut, so relevance labels for the pool come from a person. See §9.
- **2026-11-28 — all metrics stored, profiles instead of one headline.**
  Found in chunk 4: with 5 results and 1 gold URL, precision is at most 0.2,
  so URL-question F1 was only 0 or 0.33. After reviewing set-based (P, R, F1,
  Hit@k), rank-aware (P@1, MRR, MAP, nDCG) and graded metrics, the user chose
  to store seven metrics per trial and let each consumer choose a profile in
  advance (§4.5). Added `hit_at_1`, `hit_at_5`, `reciprocal_rank`,
  `ndcg_at_5` (§5). MAP and graded nDCG stay out (§9). Storage is allowed by
  the derived-data rule: the source (cassette + frozen gold) is immutable, and
  the columns enable SQL `avg()` per vendor and metric. Cost: more
  comparisons in a drift report, handled by rule 2 in §4.5.
- **2026-11-28 — `ndcg_at_5` definition corrected (before any code).** The
  first wording ("ideal = min(#gold, 5) gold items, one per rank") could give
  nDCG > 1 for entity questions, because one result can mention several gold
  entities. IDCG now depends on the answer shape (§5).
- **2026-11-28 — scope cut back to P/R/F1 for now (user).** The seven-metric
  table above stays the plan, but chunk 5 builds only precision, recall and
  F1. The four rank metrics moved to §9 with their definitions; they can be
  added later from stored responses at no credit cost.
- **2026-12-21 — ranking, text-size, operations and stability metrics built
  (user).** Definitions in §4.5. Two changes from the 2026-11-28 plan:
  (1) `hit_at_1` / `hit_at_5` are **not columns**: hit@k is exactly
  `reciprocal_rank >= 1/k`, so storing it would break the derived-data rule, and
  any k now works. (2) The new columns are nullable with no backfill, so an old
  run keeps the grade its own code gave it. `compare_scores` compares them only
  when both runs have them.
- **2026-12-21 — `$/correct` renamed `$/hit` (user), API field `usd_per_hit`.**
  "Correct" sounded like a correct final answer. It only means that the call
  returned at least one relevant result.
