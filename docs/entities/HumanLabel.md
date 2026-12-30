# HumanLabel

> Status: built 2026-12-29 (v0.1 chunk 4). Table `human_labels`, migration
> `e5a364141b24`.

## What it is

A person's verdict on one page for one URL question: is this page a right
answer? `relevant` is yes or no.

## Why it exists

Pooled recall (Score.md §4.8) gives a vendor credit for good pages the gold
answer doesn't list. Code can't decide whether an unknown page is good, and
the LLM judge is cut for v0.1, so a person decides, once.

## How it fits the core loop

Run → `searchdrift label RUN_ID` builds the pool (every page any vendor
returned), skips pages that match the gold answer, and asks about the rest →
`searchdrift run pooled RUN_ID` uses the labels. Labels belong to the
question, not the run: the next run of the same gold set reuses them and only
asks about new pages.

To correct a label: `searchdrift label RUN_ID --review [--question KEY]`
(2026-12-30). It shows the pages a person labelled, with the current verdict,
and saves only a changed answer, so `labeled_at` is the last change.

## Fields

| Field | Type | Why |
|---|---|---|
| `id` | UUID PK | Like every table. |
| `question_id` | UUID FK → questions (RESTRICT) | The question the verdict is about. Questions of a frozen gold set never change, so the label stays valid. |
| `url` | TEXT | `canonical_url()` of the page: one page however a vendor wrote it (www., trailing /, utm_*). |
| `relevant` | BOOLEAN | The verdict. |
| `labeled_at` | TIMESTAMPTZ, default now() | When it was last set. A corrected label changes old runs' pooled recall, so it is worth knowing when. |

UNIQUE (`question_id`, `url`): one verdict per page, and the conflict target
of the upsert that lets a person correct a label.

## API

`GET /runs/{id}/pool?unlabeled_only=true` lists pages to judge;
`PUT /labels {question_id, url, relevant}` saves one (204; 404 for an
unknown question; entity questions are refused).

## Subtleties

- Only URL questions: an entity answer is a fixed name, a pool adds nothing.
- Labels are not versioned: correcting one silently changes the pooled
  recall of every run of that question. Acceptable for a relative,
  compare-within-a-run metric; not for drift.
- Who labelled is not stored (one user per database for now).
