"""Load and validate a gold-set YAML file (goldsets/vN.yaml).

The YAML file is the source of a GoldSet (docs/entities/GoldSet.md §8).
Everything is checked here, at the edge, before any row is written: a bad
gold answer caught at load time fails loudly; one caught later silently
lowers scores (Question.md §7 note, §8 rules 7–11).
"""

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from searchdrift.enums import ScoringUnit
from searchdrift.scoring import normalize_text

UNVERIFIED = "UNVERIFIED"  # marker in `verification` until a human checks it

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Strict(BaseModel):
    # forbid: a typo such as "alias:" must fail, not be silently ignored.
    model_config = ConfigDict(extra="forbid", frozen=True)


class GoldEntity(_Strict):
    name: NonEmpty  # display label; only `aliases` are matched
    aliases: list[NonEmpty] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_aliases(self) -> "GoldEntity":
        normalized = [normalize_text(a) for a in self.aliases]
        if any(not a for a in normalized):
            # e.g. "!!!" → "" would match every text
            raise ValueError("an alias is empty after normalisation")
        if normalize_text(self.name) not in normalized:
            raise ValueError(f"name {self.name!r} is not one of its aliases")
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

    @property
    def verified(self) -> bool:
        return UNVERIFIED not in self.verification


class EntityQuestion(_QuestionBase):
    scoring_unit: Literal[ScoringUnit.ENTITIES]
    gold: list[GoldEntity] = Field(min_length=1)


class UrlQuestion(_QuestionBase):
    scoring_unit: Literal[ScoringUnit.URLS]
    gold: list[GoldUrl] = Field(min_length=1)


# Discriminated union: scoring_unit chooses the class, so the gold shape must
# match the unit, and an error names the exact place ("questions.3.urls.gold.0").
GoldQuestion = Annotated[EntityQuestion | UrlQuestion, Field(discriminator="scoring_unit")]


class GoldSetFile(_Strict):
    version: int = Field(gt=0)
    description: NonEmpty
    questions: list[GoldQuestion] = Field(min_length=1)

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
