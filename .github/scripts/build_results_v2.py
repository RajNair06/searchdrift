"""Build site/results-v2.html and docs/results/2027-01-v2.md from the exported
data in site/data/ (see export_results_v2.py). No database needed.

Prose lives in results_page_v2.html and results_v2.md; every table and every
score in the text is filled in from the data, so neither can be mistyped.
    uv run python .github/scripts/build_results_v2.py
"""

import csv
import json
import re
from html import escape
from pathlib import Path

from searchdrift.gold import load_gold_file

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).parent
DATA = ROOT / "site" / "data"
STEM = "2027-01-v2"
VENDORS = ["exa", "tavily", "ateve", "firecrawl", "serper"]  # by hit@5, then hit@1
INTENTS = ["discovery", "technical", "constraints"]
LABELS = {
    "hit_at_1": "hit@1",
    "hit_at_3": "hit@3",
    "hit_at_5": "hit@5",
    "mrr": "MRR",
    "ndcg_at_5": "nDCG@5",
    "precision": "Precision",
}

data = json.loads((DATA / f"results-{STEM}.json").read_text(encoding="utf-8"))
scores = {(s["vendor"], s["metric"], s["slice"]): s for s in data["scores"]}
operations = {o["vendor"]: o for o in data["operations"]}


def num(x: float) -> str:
    return f"{x:.3f}"


def value(vendor: str, metric: str, slice_: str = "all") -> str:
    return num(scores[vendor, metric, slice_]["value"])


class Html:
    """Cells and tables as HTML."""

    def vendor(self, v):
        return (
            f'<span class="vname"><img class="vlogo" src="assets/vendors/{v}.png" alt="" '
            f'width="20" height="20">{v.capitalize()}</span>'
        )

    def score(self, s):
        low, high = s["ci_low"], s["ci_high"]
        return f"{num(s['value'])}<br><small>{low:.2f}–{high:.2f}</small>"

    def table(self, head, rows):
        out = ['<div class="scroll"><table class="tbl num">']
        out.append("<thead><tr>" + "".join(f"<th>{h}</th>" for h in head) + "</tr></thead>")
        out.append("<tbody>")
        out += ["<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows]
        out.append("</tbody></table></div>")
        return "\n".join(out)


class Markdown:
    """The same as Markdown."""

    def vendor(self, v):
        return v.capitalize()

    def score(self, s):
        return f"{num(s['value'])} ({s['ci_low']:.2f}-{s['ci_high']:.2f})"

    def table(self, head, rows):
        lines = [head, ["---"] * len(head), *rows]
        return "\n".join("| " + " | ".join(line) + " |" for line in lines)


def score_table(out, columns) -> str:
    """columns: (title, metric, slice)."""
    return out.table(
        ["Vendor", *(title for title, _, _ in columns)],
        [
            [out.vendor(v), *(out.score(scores[v, metric, s]) for _, metric, s in columns)]
            for v in VENDORS
        ],
    )


def pairs_table(out, metric: str, slice_: str) -> str:
    rows = []
    for p in data["pairwise"]:
        if (p["metric"], p["slice"]) != (metric, slice_):
            continue
        better = p["verdict"] == "better"
        verdict = f"{p['better'].capitalize()} better" if better else "No clear difference"
        rows.append(
            [
                out.vendor(p["better"]),
                out.vendor(p["worse"]),
                f"+{num(p['difference'])}",
                f"{p['ci_low']:+.3f} to {p['ci_high']:+.3f}".replace("-0.000", "+0.000"),
                verdict,
            ]
        )
    table = out.table(["Better", "Worse", "Difference", "Interval", "Verdict"], rows)
    table = re.sub(r"<td>(\w+ better)</td>", r'<td class="verdict-yes">\1</td>', table)
    return table.replace("<td>No clear", '<td class="verdict-no">No clear')


def cut_table(out) -> str:
    cut = {c["vendor"]: c for c in data["text_cut"] if c["intent"] == "technical"}
    return out.table(
        ["Vendor", "hit@1: 500 characters", "hit@1: full text", "hit@5: full text"],
        [
            [out.vendor(v)]
            + [num(cut[v][k]) for k in ("hit_at_1", "hit_at_1_full_text", "hit_at_5_full_text")]
            for v in VENDORS
        ],
    )


def speed_table(out) -> str:
    return out.table(
        ["Vendor", "Latency p50", "Latency p95", "~Tokens per response", "$ per hit"],
        [
            [
                out.vendor(v),
                f"{operations[v]['latency_p50_s']:.2f} s",
                f"{operations[v]['latency_p95_s']:.2f} s",
                f"{operations[v]['approx_tokens_per_response']:,}",
                f"${operations[v]['usd_per_hit']:.4f}",
            ]
            for v in VENDORS
        ],
    )


def content_table(out) -> str:
    return out.table(
        ["Vendor", "Answer in text", "$ per answer", "Sites with answer"],
        [
            [
                out.vendor(v),
                value(v, "answer_in_text"),
                f"${operations[v]['usd_per_answer']:.4f}",
                f"{operations[v]['sites_with_answer']:.1f}",
            ]
            for v in VENDORS
        ],
    )


def grades_html() -> str:
    """Three tables of originals and one of rephrasings, folded."""
    questions = load_gold_file(ROOT / "goldsets" / "v2.yaml").questions
    with open(DATA / f"grades-{STEM}.csv", newline="", encoding="utf-8") as f:
        grades = {(g["question"], g["vendor"]): g for g in csv.DictReader(f)}

    def cell(g):
        if g["first_right_rank"]:
            return f"<td>{g['first_right_rank']}</td>"
        kind = "late" if g["first_right_rank_full_text"] else "miss"
        return f'<td class="{kind}">{kind}</td>'

    groups = [(i.capitalize(), [q for q in questions if q.intent == i]) for i in INTENTS]
    groups = [(name, [q for q in qs if not q.variant_of]) for name, qs in groups]
    groups.append(("Rephrasings", [q for q in questions if q.variant_of]))
    assert sum(len(qs) for _, qs in groups) * len(VENDORS) == len(grades)
    out = []
    for name, qs in groups:
        out.append(f'<details class="eng"><summary>{name} ({len(qs)})</summary><div>')
        out.append('<div class="scroll"><table class="tbl grades"><thead><tr><th>Question</th>')
        out.append("".join(f"<th>{v.capitalize()}</th>" for v in VENDORS) + "</tr></thead><tbody>")
        for q in qs:
            anchor = q.variant_of or q.key
            text = f'<a href="goldset-v2.html#{escape(anchor)}">{escape(q.text)}</a>'
            cells = "".join(cell(grades[q.key, v]) for v in VENDORS)
            out.append(f"<tr><td>{text}</td>{cells}</tr>")
        out.append("</tbody></table></div></div></details>")
    return "\n".join(out)


def contest_html() -> str:
    return "\n".join(
        f'        <li><img src="assets/vendors/{v}.png" alt="" width="48" height="48">'
        f"<b>{v.capitalize()}</b><span>hit@5 {value(v, 'hit_at_5')}</span></li>"
        for v in VENDORS
    )


def fill(template: str, out) -> str:
    overlaps = data["phrasing_overlap"].values()
    dash = "–" if isinstance(out, Html) else "-"
    blocks = {
        "quality": lambda: score_table(out, [(t, m, "all") for m, t in LABELS.items()]),
        "intents": lambda metric: score_table(out, [(i.capitalize(), metric, i) for i in INTENTS]),
        "phrasing": lambda: score_table(
            out,
            [
                ("Original", "hit_at_5", "wording:original"),
                ("Keywords", "hit_at_5", "wording:keywords"),
                ("Full question", "hit_at_5", "wording:questions"),
                ("All three wordings", "hit_at_5", "wording:every_wording"),
            ],
        ),
        "constraints": lambda: score_table(
            out,
            [
                ("Coverage", "constraint_coverage", "constraints"),
                ("All in one", "all_conditions_in_one_result", "constraints"),
            ],
        ),
        "pairs": lambda metric, slice_: pairs_table(out, metric, slice_),
        "cut": lambda: cut_table(out),
        "speed": lambda: speed_table(out),
        "content": lambda: content_table(out),
        "overlap": lambda: f"{min(overlaps):.0%}{dash}{max(overlaps):.0%}",
        "s": value,
        "o": lambda v, key: f"{operations[v][key]:.1f}",
        "hash": lambda: data["setup"]["gold_set"]["content_hash"],
        "code": lambda: data["setup"]["live_run"]["code_version"],
        "contest": contest_html,
        "grades": grades_html,
    }
    return re.sub(r"\{\{(\w+)([^}]*)\}\}", lambda m: blocks[m[1]](*m[2].split()), template)


def main() -> None:
    for source, target, out in (
        ("results_page_v2.html", ROOT / "site" / "results-v2.html", Html()),
        ("results_v2.md", ROOT / "docs" / "results" / f"{STEM}.md", Markdown()),
    ):
        text = fill((HERE / source).read_text(encoding="utf-8"), out)
        target.write_text(text, encoding="utf-8")
        print(f"wrote {target.relative_to(ROOT)} ({len(text):,} characters)")


if __name__ == "__main__":
    main()
