"""Export the published v2 run from the database to site/data/:
    results-2027-01-v2.json   every number on the results page
    results-2027-01-v2.csv    scores, one row per vendor × metric × slice
    pairs-2027-01-v2.csv      every paired comparison
    grades-2027-01-v2.csv     every grade: one row per question × vendor

Needs the database that recorded the run, so the output is committed.
build_results_v2.py turns the JSON into the page; no number is typed by hand.
    uv run python .github/scripts/export_results_v2.py
"""

import asyncio
import csv
import json
import uuid
from collections import defaultdict
from pathlib import Path
from statistics import fmean

from sqlalchemy import select

from searchdrift.config import get_settings
from searchdrift.db import open_database
from searchdrift.models import GoldSet, Question, Run, Score, Trial
from searchdrift.report import CI_METRICS, _results, compare_vendors
from searchdrift.scoring import (
    TEXT_LIMIT,
    _dedupe,
    answering_results,
    constraint_coverage,
    constraints_in_one_result,
)
from searchdrift.views import report_view

RUN = uuid.UUID("400b28cf-18ef-41f9-aa8e-10e511d20438")
REPLAY = "25a77a32-650a-497e-91cd-8fc6ac6d7fd1"
DATA = Path(__file__).resolve().parents[2] / "site" / "data"
STEM = "2027-01-v2"
REPO = "https://github.com/RajNair06/searchdrift/blob/main/"


def r(x):
    return None if x is None else round(float(x), 4)


def interval(ci):
    return {"ci_low": r(ci[0]) if ci else None, "ci_high": r(ci[1]) if ci else None}


def write_csv(name: str, rows: list[dict]) -> None:
    with open(DATA / f"{name}-{STEM}.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


async def grades(db) -> list[dict]:
    """One row per trial. Ranks count distinct pages, as the scorer does."""
    found = await _results(db, RUN)
    rows = await db.execute(
        select(Question, Trial, Score)
        .join(Trial, Trial.question_id == Question.id)
        .join(Score, Score.trial_id == Trial.id)
        .where(Trial.run_id == RUN)
        .order_by(Question.key, Trial.vendor_id)
    )
    out = []
    for q, trial, score in rows:
        results = _dedupe(found[q.id, trial.vendor_id, trial.repeat_index])
        answering = answering_results(results, q.gold)
        has = bool(q.constraints)
        rank = round(1 / score.reciprocal_rank) if score.reciprocal_rank else None
        right = results[rank - 1].url if rank else None
        out.append(
            {
                "question": q.key,
                "intent": q.intent,
                "rephrasing_of": q.variant_of,
                "vendor": trial.vendor_id,
                "results": len(results),
                "first_right_rank": rank,
                "first_right_url": right,
                "first_right_rank_full_text": results.index(answering[0]) + 1
                if answering
                else None,
                "conditions": len(q.constraints) if has else None,
                "conditions_met": round(
                    constraint_coverage(results, q.gold, q.constraints) * len(q.constraints)
                )
                if has
                else None,
                "conditions_met_in_one_result": constraints_in_one_result(
                    results, q.gold, q.constraints
                )
                if has
                else None,
            }
        )
    return out


def text_cut(rows: list[dict]) -> list[dict]:
    """hit@1 on the graded 500 characters and on the full text, per intent."""
    groups = defaultdict(list)
    for row in rows:
        if row["rephrasing_of"] is None:
            groups[row["intent"], row["vendor"]].append(row)
    return [
        {
            "intent": intent,
            "vendor": vendor,
            "hit_at_1": r(fmean(g["first_right_rank"] == 1 for g in group)),
            "hit_at_1_full_text": r(fmean(g["first_right_rank_full_text"] == 1 for g in group)),
            "hit_at_5_full_text": r(
                fmean(g["first_right_rank_full_text"] is not None for g in group)
            ),
        }
        for (intent, vendor), group in sorted(groups.items())
    ]


def pair(metric, slice_, c):
    return {
        "metric": metric,
        "slice": slice_,
        "better": c.better,
        "worse": c.worse,
        "difference": r(c.difference),
        "ci_low": r(c.low),
        "ci_high": r(c.high),
        "confidence": r(c.confidence),
        "verdict": "better" if c.low > 0 else "no_clear_difference",
    }


async def main() -> None:
    async with open_database(get_settings().database_url) as sessions, sessions() as db:
        run = await db.get(Run, RUN)
        gold_set = await db.get(GoldSet, run.gold_set_id)
        report = await report_view(db, RUN)
        rows = await grades(db)
        pairs = [pair(m, "all", c) for m in CI_METRICS for c in await compare_vendors(db, RUN, m)]
        for intent in ("discovery", "technical", "constraints"):
            for m in ("hit_at_5", "hit_at_1"):
                found = await compare_vendors(db, RUN, m, None, intent)
                pairs += [pair(m, intent, c) for c in found]

    totals = [v for v in report.vendors if v["scoring_unit"] is None]
    scores = [
        {"vendor": v["vendor_id"], "metric": m, "slice": "all", "value": r(v[m])}
        | interval(v["ci95"][m])
        for v in totals
        for m in CI_METRICS
    ] + [
        {"vendor": i.vendor_id, "metric": m, "slice": i.intent, "value": r(i.means[m])}
        | interval(i.ci95[m])
        for i in report.intents
        for m in CI_METRICS
    ]
    for c in report.content:
        for metric, value, ci in (
            ("answer_in_text", c.answer_in_text, c.answer_ci95),
            ("constraint_coverage", c.constraint_coverage, c.constraint_ci95),
            ("all_conditions_in_one_result", c.one_result, c.one_result_ci95),
        ):
            slice_ = "all" if metric == "answer_in_text" else "constraints"
            scores.append(
                {"vendor": c.vendor_id, "metric": metric, "slice": slice_, "value": r(value)}
                | interval(ci)
            )
    for p in report.phrasing:
        for name in ("original", "keywords", "questions", "worst"):
            label = "every_wording" if name == "worst" else name
            scores.append(
                {
                    "vendor": p.vendor_id,
                    "metric": "hit_at_5",
                    "slice": f"wording:{label}",
                    "value": r(getattr(p, name)),
                }
                | interval(p.ci95[name])
            )

    content = {c.vendor_id: c for c in report.content}
    data = {
        "name": "SearchDrift results: five search APIs on gold set v2",
        "published": "2027-01-01",
        "license": "MIT",
        "source": f"{REPO}docs/results/{STEM}.md",
        "setup": {
            "gold_set": {
                "version": gold_set.version,
                "questions": 180,
                "originals": 120,
                "rephrasings": 60,
                "content_hash": gold_set.content_hash,
                "file": f"{REPO}goldsets/v2.yaml",
            },
            "live_run": {
                "id": str(RUN),
                "date": "2027-01-01",
                "vendors": 5,
                "repeats": 1,
                "k": 5,
                "trials": len(rows),
                "code_version": run.code_version,
            },
            "graded_by_replay": {"id": REPLAY, "date": "2027-01-01", "identical": 900},
            "grading": f"deterministic rules, no LLM judge; title + first {TEXT_LIMIT} characters",
            "main_metric": "hit_at_5, written down before the run (docs/plan.md)",
            "intervals": "95% percentile bootstrap over questions, 2000 resamples",
            "pairwise": "paired bootstrap of per-question difference. Bonferroni within each "
            "metric: over 10 pairs (slice all) or 10 pairs x 3 intents (one intent), "
            "not across metrics",
            "exploratory": [
                "first_right_rank_full_text and everything derived from it",
                "all_conditions_in_one_result",
                "sites_with_answer",
                "wording:keywords and wording:questions",
            ],
            "exploratory_note": "chosen after seeing this run: clues, not findings",
        },
        "scores": scores,
        "operations": [
            {
                "vendor": v["vendor_id"],
                "latency_p50_s": r(v["p50_latency_ms"] / 1000),
                "latency_p95_s": r(v["p95_latency_ms"] / 1000),
                "approx_tokens_per_response": round(v["context_chars"] / 4),
                "usd_per_hit": r(v["usd_per_hit"]),
                "usd_per_answer": r(content[v["vendor_id"]].usd_per_answer),
                "sites_per_response": r(content[v["vendor_id"]].sites),
                "sites_with_answer": r(content[v["vendor_id"]].answer_sites),
            }
            for v in totals
        ],
        "text_cut": text_cut(rows),
        "phrasing_overlap": {p.vendor_id: r(p.url_overlap) for p in report.phrasing},
        "pairwise": pairs,
    }
    (DATA / f"results-{STEM}.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    write_csv("results", scores)
    write_csv("pairs", pairs)
    write_csv("grades", rows)
    print(f"{len(scores)} scores, {len(pairs)} pairs, {len(rows)} grades")


if __name__ == "__main__":
    asyncio.run(main())
