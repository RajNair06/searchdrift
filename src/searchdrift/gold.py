"""Load and validate a gold-set YAML file (goldsets/vN.yaml).

The YAML file is the source of a GoldSet (docs/entities/GoldSet.md §8).
Everything is checked here, at the edge, before any row is written: a bad
gold answer caught at load time fails loudly; one caught later silently
lowers scores (Question.md §7 note, §8 rules 7–11).
"""

from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from searchdrift.enums import ScoringUnit
from searchdrift.scoring import mentions, normalize_text

UNVERIFIED = "UNVERIFIED"  # marker in `verification` until a human checks it

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
# A fixed spelling: "Discovery" and "discovery" would be two rows in a report.
Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]

# What a rephrasing takes from its original and may not write itself.
INHERITED_FIELDS = ("scoring_unit", "gold", "intent", "constraints")


def _normalized(aliases: list[str]) -> list[str]:
    normalized = [normalize_text(a) for a in aliases]
    if any(not a for a in normalized):
        # e.g. "!!!" → "" would match every text
        raise ValueError("an alias is empty after normalisation")
    return normalized


class _Strict(BaseModel):
    # forbid: a typo such as "alias:" must fail, not be silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


class GoldEntity(_Strict):
    name: NonEmpty  # display label; only `aliases` are matched
    aliases: list[NonEmpty] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_aliases(self) -> "GoldEntity":
        if normalize_text(self.name) not in _normalized(self.aliases):
            raise ValueError(f"name {self.name!r} is not one of its aliases")
        return self


class GoldConstraint(_Strict):
    """One condition the answer must meet, and the words that prove it."""

    text: NonEmpty  # for people: "released under the MIT license"
    aliases: list[NonEmpty] = Field(min_length=1)  # what is matched: "MIT License"

    @model_validator(mode="after")
    def _check_aliases(self) -> "GoldConstraint":
        _normalized(self.aliases)
        return self


class GoldUrl(_Strict):
    url: NonEmpty
    match: Literal["exact", "prefix"] = "exact"

    @model_validator(mode="after")
    def _check_url(self) -> "GoldUrl":
        parts = urlsplit(self.url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValueError(f"not an absolute http(s) URL: {self.url!r}")
        if self.match == "prefix" and parts.path.strip("/") == "":
            # Rule 8: a prefix at the site root makes every page correct.
            raise ValueError(f"prefix match at a site root: {self.url!r}")
        return self


class _QuestionBase(_Strict):
    key: NonEmpty
    text: NonEmpty
    verification: NonEmpty
    # What kind of search this is ("discovery"). Free text: teams name their own.
    intent: Slug | None = None
    # Key of the question this one rephrases. None = an original.
    variant_of: NonEmpty | None = None

    @property
    def verified(self) -> bool:
        return UNVERIFIED not in self.verification


class EntityQuestion(_QuestionBase):
    scoring_unit: Literal[ScoringUnit.ENTITIES]
    gold: list[GoldEntity] = Field(min_length=1)
    # Only here: a page question has no answer text to find next to the evidence.
    constraints: list[GoldConstraint] | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def _check_no_giveaway(self) -> "EntityQuestion":
        # Pages repeat the words of the query, so an answer inside the question
        # would be "found" in results that answer nothing.
        text = normalize_text(self.text)
        for alias in (a for item in self.gold for a in item.aliases):
            if mentions(text, alias):
                raise ValueError(f"the question text contains its own answer: {alias!r}")
        return self


class UrlQuestion(_QuestionBase):
    scoring_unit: Literal[ScoringUnit.URLS]
    gold: list[GoldUrl] = Field(min_length=1)


# Discriminated union: scoring_unit chooses the class, so the gold shape must
# match the unit, and an error names the exact place ("questions.3.urls.gold.0").
GoldQuestion = Annotated[EntityQuestion | UrlQuestion, Field(discriminator="scoring_unit")]


def variant_problems(questions: Iterable) -> list[str]:
    """Rephrasings that don't point at an original with the same answer.

    Takes validated file questions or database rows: freezing repeats this
    check on the rows, which could have been edited in SQL.
    """
    by_key = {q.key: q for q in questions}
    problems = []
    for q in by_key.values():
        if q.variant_of is None:
            continue
        original = by_key.get(q.variant_of)
        if original is None:
            problems.append(f"{q.key}: variant_of {q.variant_of!r} is not a question here")
        elif original.variant_of is not None:
            # One level only: a group is an original + its rephrasings.
            problems.append(f"{q.key}: variant_of {q.variant_of!r} is itself a variant")
        elif any(getattr(q, f, None) != getattr(original, f, None) for f in INHERITED_FIELDS):
            problems.append(f"{q.key}: differs from {q.variant_of!r} in more than its text")
    return problems


class GoldSetFile(_Strict):
    version: int = Field(gt=0)
    description: NonEmpty
    questions: list[GoldQuestion] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _fill_variants(cls, data: Any) -> Any:
        """Copy the answer of each original into its rephrasings.

        The file states every answer once, so a corrected answer can't be
        forgotten in a rephrasing. Runs on the raw YAML, before the questions
        are validated: without `scoring_unit` they would have no type yet.
        """
        if not isinstance(data, dict) or not isinstance(data.get("questions"), list):
            return data  # the normal validation reports it
        raw = [q for q in data["questions"] if isinstance(q, dict)]
        by_key = {q["key"]: q for q in raw if isinstance(q.get("key"), str)}
        filled = []
        for q in data["questions"]:
            if isinstance(q, dict) and q.get("variant_of") is not None:
                written = [f for f in INHERITED_FIELDS if f in q]
                if written:
                    raise ValueError(
                        f"{q.get('key')}: a variant takes {', '.join(written)} from its original"
                    )
                original = by_key.get(str(q["variant_of"]))
                if original is None or original.get("variant_of") is not None:
                    raise ValueError(
                        f"{q.get('key')}: variant_of {q['variant_of']!r} must be the key of an "
                        "original question in this file"
                    )
                # verification too, unless the variant has its own (UNVERIFIED).
                inherited = {
                    f: original[f] for f in (*INHERITED_FIELDS, "verification") if f in original
                }
                q = inherited | q
            filled.append(q)
        return data | {"questions": filled}

    @model_validator(mode="after")
    def _check_unique(self) -> "GoldSetFile":
        for field in ("key", "text"):
            seen: set[str] = set()
            for q in self.questions:
                value = getattr(q, field)
                if value in seen:
                    # Same text = same cassette key = one question counted twice.
                    raise ValueError(f"duplicate question {field}: {value!r}")
                seen.add(value)
        return self

    def unverified_keys(self) -> list[str]:
        """Keys still marked UNVERIFIED. Freezing requires this to be empty."""
        return [q.key for q in self.questions if not q.verified]


def load_gold_file(path: str | Path) -> GoldSetFile:
    """Parse and validate a gold-set YAML file.

    Raises:
        pydantic.ValidationError: with the location of every problem,
            e.g. "questions.12.gold.0: name 'Linus Torvalds' is not one of
            its aliases".
    """
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f)  # safe_load: never builds Python objects from YAML
    return GoldSetFile.model_validate(data)
