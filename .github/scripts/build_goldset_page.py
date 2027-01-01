"""Build the gold sets' pages and downloads from goldsets/v1.yaml and v2.yaml:
    site/goldset.html, site/data/goldset-v1.csv, site/data/goldset-v1.yaml
    site/goldset-v2.html, site/data/goldset-v2.csv, site/data/goldset-v2.yaml

The output is committed: both are frozen, so it changes only when this script does.
    uv run python .github/scripts/build_goldset_page.py
"""

import csv
import json
import re
import shutil
from collections import Counter
from html import escape
from pathlib import Path

from searchdrift.gold import load_gold_file

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "goldsets" / "v1.yaml"
SITE = ROOT / "site"
TEMPLATE = Path(__file__).with_name("goldset_page.html")

# The page questions' topics, as (first key, heading). They follow the section
# comments in v1.yaml, which the YAML parser drops.
PAGE_TOPICS = [
    ("python-asyncio-docs", "Language and library docs"),
    ("rfc-http-semantics", "Standards and papers"),
    ("github-cpython", "Repositories and packages"),
    ("wiki-turing-test", "Reference articles"),
    ("us-constitution-transcript", "Government, health and culture"),
]


def link(url: str, text: str | None = None) -> str:
    return f'<a href="{escape(url)}">{escape(text or url.split("://", 1)[1])}</a>'


def name_answer(gold) -> str:
    others = [a for a in gold.aliases if a != gold.name]
    also = f"<small>also: {escape(', '.join(others))}</small>" if others else ""
    return f"<li><b>{escape(gold.name)}</b>{also}</li>"


def page_answer(gold) -> str:
    under = "<small>and any page under it</small>" if gold.match == "prefix" else ""
    return f"<li>{link(gold.url)}{under}</li>"


def name_source(verification: str) -> str:
    """ "https://… (note)" → a link showing the site's name."""
    url, _, note = verification.partition(" ")
    host = re.sub(r"^(www|en)\.", "", url.split("/")[2])
    return link(url, host) + (f" <small>{escape(note)}</small>" if note else "")


def table(rows: list[tuple], head: list[str]) -> str:
    out = ['<table class="tbl stack gold">', "<thead><tr>"]
    out += [f"<th>{h}</th>" for h in head]
    out.append("</tr></thead>\n<tbody>")
    for number, q, cells in rows:
        tds = "".join(f'<td data-h="{h}">{c}</td>' for h, c in zip(head[1:], cells, strict=True))
        out.append(f'<tr id="{escape(q.key)}"><td>{number}</td>{tds}</tr>')
    out.append("</tbody></table>")
    return "\n".join(out)


def answers(items: list[str]) -> str:
    return f"<ul>{''.join(items)}</ul>"


V2_SECTIONS = {
    "discovery": ("Discovery", "Describes one thing without naming it."),
    "technical": ("Technical", "Asks for the exact name of a setting, option, error or function."),
    "constraints": ("Several conditions", "One answer must meet every condition."),
}


def v2_sources(verification: str) -> str:
    """ "https://a and https://b (note)" → one link per page, then the note."""
    note = re.search(r" (\(.*\))$", verification)
    links = [
        f"<li>{link(url, url.split('/')[2].removeprefix('www.'))}</li>"
        for url in re.findall(r"https?://[^ ]+", verification)
    ]
    return answers(links) + (f"<small>{escape(note[1])}</small>" if note else "")


def v2_condition(condition) -> str:
    words = escape(", ".join(condition.aliases))
    return f"<li><b>{escape(condition.text)}</b><small>evidence: {words}</small></li>"


def build_v2() -> None:
    source = ROOT / "goldsets" / "v2.yaml"
    questions = load_gold_file(source).questions
    numbers = {q.key: i for i, q in enumerate(questions, start=1)}
    sections = []
    for intent, (title, meaning) in V2_SECTIONS.items():
        rows = []
        for q in questions:
            if q.intent != intent or q.variant_of:
                continue
            others = [escape(v.text) for v in questions if v.variant_of == q.key]
            text = escape(q.text)
            if others:
                text += f'<small class="also">Also asked as:<br>• {"<br>• ".join(others)}</small>'
            cells = [text, answers([name_answer(g) for g in q.gold])]
            if intent == "constraints":
                cells.append(answers([v2_condition(c) for c in q.constraints]))
            rows.append((numbers[q.key], q, [*cells, v2_sources(q.verification)]))
        head = ["#", "Question", "Right answer", "Source"]
        if intent == "constraints":
            head.insert(3, "Conditions")
        sections += [
            f'<h2 class="sub" id="{intent}">{title} <small>({len(rows)})</small></h2>',
            f"<p>{meaning}</p>",
            f'<div class="{"w4" if intent == "constraints" else "w3"}">',
            table(rows, head),
            "</div>",
        ]
    results = json.loads((SITE / "data" / "results-2027-01-v2.json").read_text(encoding="utf-8"))
    page = TEMPLATE.with_name("goldset_page_v2.html").read_text(encoding="utf-8")
    page = page.replace("{{SECTIONS}}", "\n".join(sections))
    page = page.replace("{{HASH}}", results["setup"]["gold_set"]["content_hash"])
    assert "{{" not in page
    (SITE / "goldset-v2.html").write_text(page, encoding="utf-8")

    shutil.copyfile(source, SITE / "data" / "goldset-v2.yaml")
    with open(SITE / "data" / "goldset-v2.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(
            ["number", "key", "intent", "rephrasing_of", "question", "answers", "conditions"]
            + ["verification"]
        )
        for q in questions:
            gold = " | ".join(" = ".join(g.aliases) for g in q.gold)
            conditions = " | ".join(
                f"{c.text}: {' = '.join(c.aliases)}" for c in q.constraints or []
            )
            writer.writerow(
                [numbers[q.key], q.key, q.intent, q.variant_of or "", q.text, gold, conditions]
                + [q.verification]
            )
    print(f"wrote goldset-v2.html and 2 downloads: {len(questions)} questions")


def main() -> None:
    questions = load_gold_file(SOURCE).questions
    names = [q for q in questions if q.scoring_unit == "entities"]
    pages = [q for q in questions if q.scoring_unit == "urls"]
    numbers = {q.key: i for i, q in enumerate(questions, start=1)}

    name_rows = [
        (
            numbers[q.key],
            q,
            [
                escape(q.text),
                answers([name_answer(g) for g in q.gold]),
                name_source(q.verification),
            ],
        )
        for q in names
    ]
    names_html = table(name_rows, ["#", "Question", "Right answer", "Source"])

    starts = [[q.key for q in pages].index(key) for key, _ in PAGE_TOPICS] + [len(pages)]
    assert starts[0] == 0 and starts == sorted(starts)
    sections = []
    for (_, heading), start, end in zip(PAGE_TOPICS, starts, starts[1:], strict=False):
        rows = [
            (numbers[q.key], q, [escape(q.text), answers([page_answer(g) for g in q.gold])])
            for q in pages[start:end]
        ]
        sections.append(f"<h3>{heading} <small>({end - start})</small></h3>")
        sections.append(table(rows, ["#", "Question", "Right page"]))

    sizes = Counter(len(q.gold) for q in questions)
    values = {
        "TOTAL": len(questions),
        "NAMES": len(names),
        "PAGES": len(pages),
        "SINGLE": sizes[1],
        "NAMES_TABLE": names_html,
        "PAGES_TABLES": "\n".join(sections),
    }
    page = TEMPLATE.read_text(encoding="utf-8")
    for key, value in values.items():
        page = page.replace(f"{{{{{key}}}}}", str(value))
    assert "{{" not in page
    (SITE / "goldset.html").write_text(page, encoding="utf-8")

    shutil.copyfile(SOURCE, SITE / "data" / "goldset-v1.yaml")
    with open(SITE / "data" / "goldset-v1.csv", "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f, lineterminator="\n")
        writer.writerow(["number", "key", "question", "answer_type", "answers", "verification"])
        for q in questions:
            if q.scoring_unit == "entities":
                kind, gold = "name", [" = ".join(g.aliases) for g in q.gold]
            else:
                kind = "page"
                gold = [g.url + (" (prefix)" if g.match == "prefix" else "") for g in q.gold]
            writer.writerow([numbers[q.key], q.key, q.text, kind, " | ".join(gold), q.verification])
    print(f"wrote goldset.html and 2 downloads: {len(names)} names, {len(pages)} pages")


if __name__ == "__main__":
    main()
    build_v2()
