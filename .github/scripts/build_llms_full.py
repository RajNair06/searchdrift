"""Build site/llms-full.txt: the README and the published results as one
Markdown file for LLMs and agents (https://llmstxt.org).

Run by the Pages workflow before upload, so the file always matches the
README on main; it is not committed. Local preview:
    python3 .github/scripts/build_llms_full.py
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
REPO = "https://github.com/RajNair06/searchdrift/blob/main/"
SITE = "https://rajnair06.github.io/searchdrift/"
SOURCES = ["README.md", "docs/results/2027-01-v2.md", "docs/results/2026-12-v1.md"]

IMAGE = re.compile(r"!\[([^\]]*)\]\([^)]*\)")
# A Markdown link whose target is a repo path (not a URL, not an #anchor).
REL_LINK = re.compile(r"\]\((?!https?://|#|mailto:)([^)]+)\)")


def clean(markdown: str) -> str:
    lines = []
    for line in markdown.splitlines():
        if line.lstrip().startswith("<img"):
            continue  # the README's logo: no text for a model to read
        line = IMAGE.sub(lambda m: f"*Figure: {m.group(1)}*", line)
        line = REL_LINK.sub(lambda m: f"]({REPO}{m.group(1)})", line)
        lines.append(line)
    return "\n".join(lines).strip() + "\n"


def main() -> None:
    parts = [
        "# SearchDrift: full documentation\n\n"
        f"> The README and the published results of SearchDrift, an open-source (MIT) "
        f"CLI that benchmarks web search APIs on your own frozen question set. "
        f"Website: {SITE} · Summary: {SITE}llms.txt · Source: {REPO.removesuffix('blob/main/')}\n"
    ]
    for source in SOURCES:
        text = (ROOT / source).read_text(encoding="utf-8")
        parts.append(f"<!-- source: {REPO}{source} -->\n\n{clean(text)}")
    out = ROOT / "site" / "llms-full.txt"
    out.write_text("\n---\n\n".join(parts), encoding="utf-8")
    print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
