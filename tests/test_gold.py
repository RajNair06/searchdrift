"""Tests for the gold-set YAML validator (src/searchdrift/gold.py)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from searchdrift.gold import GoldSetFile, load_gold_file
from searchdrift.scoring import mentions, normalize_text, url_matches

V1 = Path(__file__).parent.parent / "goldsets" / "v1.yaml"


def _file(*questions: dict) -> dict:
    return {"version": 1, "description": "test", "questions": list(questions)}


def _entity(key="q1", text="Who created Python?", **gold_item) -> dict:
    item = {"name": "Guido van Rossum", "aliases": ["Guido van Rossum"], **gold_item}
    return {"key": key, "text": text, "scoring_unit": "entities",
            "gold": [item], "verification": "https://example.org"}


def _url(url="https://docs.python.org/3/library/asyncio.html", **extra) -> dict:
    return {"key": "u1", "text": "Where are the asyncio docs?", "scoring_unit": "urls",
            "gold": [{"url": url, **extra}], "verification": "https://example.org"}


def _error(data: dict) -> str:
    with pytest.raises(ValidationError) as exc:
        GoldSetFile.model_validate(data)
    return str(exc.value)


# ---------------------------------------------------------------------------
# The real v1 file
# ---------------------------------------------------------------------------


def test_v1_file_loads():
    gold_set = load_gold_file(V1)
    units = [q.scoring_unit for q in gold_set.questions]
    assert len(units) == 100
    assert units.count("entities") == 50 and units.count("urls") == 50


@pytest.mark.parametrize("path", sorted(V1.parent.glob("*.yaml")), ids=lambda p: p.stem)
def test_every_gold_set_in_the_repo_is_valid(path):
    """A broken edit fails here, not when someone loads the file."""
    assert load_gold_file(path).questions


def test_v1_gold_is_matchable():
    """Every gold item must match itself, or that item could never be found."""
    for q in load_gold_file(V1).questions:
        for item in q.gold:
            if q.scoring_unit == "entities":
                assert mentions(normalize_text(item.name), item.name), q.key
            else:
                assert url_matches(item.url, item.model_dump()), q.key


# ---------------------------------------------------------------------------
# Entity rules
# ---------------------------------------------------------------------------


def test_valid_entity_question():
    GoldSetFile.model_validate(_file(_entity()))


def test_name_not_in_aliases_rejected():
    """The week-1 bug: ["Guido"] only, so the full name was never matched."""
    assert "not one of its aliases" in _error(_file(_entity(aliases=["Guido"])))


def test_name_matches_alias_after_normalisation():
    GoldSetFile.model_validate(_file(_entity(name="J.K. Rowling", aliases=["j k rowling"])))


def test_empty_aliases_rejected():
    _error(_file(_entity(aliases=[])))


def test_alias_empty_after_normalisation_rejected():
    assert "empty after normalisation" in _error(
        _file(_entity(aliases=["Guido van Rossum", "!!!"]))
    )


def test_unknown_field_rejected():
    """A typo ("alias") must fail, not be silently ignored."""
    _error(_file(_entity(alias=["x"])))


# ---------------------------------------------------------------------------
# URL rules
# ---------------------------------------------------------------------------


def test_prefix_below_root_accepted():
    GoldSetFile.model_validate(_file(_url("https://docs.python.org/3/tutorial/", match="prefix")))


def test_prefix_at_site_root_rejected():
    """Rule 8: prefix on github.com/ would make every GitHub page correct."""
    assert "site root" in _error(_file(_url("https://github.com/", match="prefix")))


def test_relative_url_rejected():
    assert "absolute" in _error(_file(_url("docs.python.org/3/")))


def test_unknown_match_mode_rejected():
    _error(_file(_url(match="fuzzy")))


def test_gold_shape_must_match_scoring_unit():
    """URL-shaped gold on an entity question is an error."""
    question = _entity()
    question["gold"] = [{"url": "https://example.org/page"}]
    _error(_file(question))


# ---------------------------------------------------------------------------
# GoldSet-level rules
# ---------------------------------------------------------------------------


def test_duplicate_key_rejected():
    assert "duplicate question key" in _error(_file(_entity(), _entity(text="Other text?")))


def test_duplicate_text_rejected():
    """Same text = same cassette key = one question counted twice."""
    assert "duplicate question text" in _error(_file(_entity(), _entity(key="q2")))


def test_empty_gold_set_rejected():
    _error(_file())


def test_unverified_keys():
    verified = _entity()
    draft = _entity(key="q2", text="Other?")
    draft["verification"] = "UNVERIFIED — https://example.org"
    gold_set = GoldSetFile.model_validate(_file(verified, draft))
    assert gold_set.unverified_keys() == ["q2"]


# ---------------------------------------------------------------------------
# Intent, rephrasings, constraints
# ---------------------------------------------------------------------------

CONSTRAINT = {"text": "is a language", "aliases": ["programming language"]}


def _variant(key="q1-kw", text="python creator", of="q1", **extra) -> dict:
    return {"key": key, "text": text, "variant_of": of, **extra}


def test_new_fields_are_optional():
    [q] = GoldSetFile.model_validate(_file(_entity())).questions
    assert (q.intent, q.variant_of, q.constraints) == (None, None, None)


def test_variant_takes_everything_but_its_text_from_the_original():
    original = _entity() | {"intent": "facts", "constraints": [CONSTRAINT]}
    # The variant comes first: order in the file must not matter.
    variant, q = GoldSetFile.model_validate(_file(_variant(), original)).questions
    assert variant.text == "python creator" and variant.variant_of == "q1"
    for field in ("scoring_unit", "gold", "intent", "constraints", "verification"):
        assert getattr(variant, field) == getattr(q, field), field


def test_variant_can_be_unverified_on_its_own():
    draft = _variant(verification="UNVERIFIED - same meaning?")
    assert GoldSetFile.model_validate(_file(_entity(), draft)).unverified_keys() == ["q1-kw"]


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ([_variant(of="nope")], "must be the key of an original"),
        ([_variant(of="q1-kw")], "must be the key of an original"),  # itself
        ([_variant(), _variant("q2", "x", of="q1-kw")], "must be the key of an original"),
        ([_variant(intent="facts")], "takes intent from its original"),
        ([_variant(text="Who created Python?")], "duplicate question text"),
    ],
)
def test_bad_variant_rejected(extra, message):
    assert message in _error(_file(_entity(), *extra))


@pytest.mark.parametrize("intent", ["Discovery", "long tail", "", "-x"])
def test_intent_must_be_a_slug(intent):
    assert "intent" in _error(_file(_entity() | {"intent": intent}))


def test_constraint_rules():
    _error(_file(_entity() | {"constraints": []}))
    _error(_file(_entity() | {"constraints": [{"text": "no evidence", "aliases": []}]}))
    empty = {"text": "x", "aliases": ["!!!"]}
    assert "empty after normalisation" in _error(_file(_entity() | {"constraints": [empty]}))
    _error(_file(_url() | {"constraints": [CONSTRAINT]}))  # entity questions only


def test_answer_in_its_own_question_rejected():
    giveaway = _entity(text="Is Guido van Rossum the creator of Python?")
    assert "contains its own answer" in _error(_file(giveaway))
