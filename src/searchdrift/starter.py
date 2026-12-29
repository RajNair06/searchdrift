"""`searchdrift init`: the starter files a new user edits, copied into a folder.

The templates ship inside the package (searchdrift/templates), so they work
from `pip install` with no clone of the repository.
"""

from pathlib import Path

TEMPLATES = Path(__file__).resolve().parent / "templates"

# written as → template. ".env.example" is stored without its dot: some
# packaging tools leave hidden files out.
FILES = {
    "vendors.yaml": "vendors.yaml",
    "goldset.yaml": "goldset.yaml",
    ".env.example": "env.example",
    "compose.yaml": "compose.yaml",
    # Where Claude Code finds skills; any other coding agent can be pointed at it.
    ".claude/skills/searchdrift-goldset/SKILL.md": "goldset-skill.md",
}


def write_starter_files(folder: Path, force: bool = False) -> dict[str, bool]:
    """{file name: written?}. An existing file is kept unless force: never
    overwrite someone's edited gold set by accident."""
    folder.mkdir(parents=True, exist_ok=True)
    written = {}
    for name, template in FILES.items():
        target = folder / name
        written[name] = force or not target.exists()
        if written[name]:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text((TEMPLATES / template).read_text())
    return written
