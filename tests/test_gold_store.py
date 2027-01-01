"""Tests for sync_gold_set() / freeze_gold_set() (src/searchdrift/gold_store.py).

Each test uses its own GoldSet version (77701…) inside the savepoint from
the `db` fixture, so nothing persists and the real v1 is never touched.
"""

from pathlib import Path

import pytest
from sqlalchemy import func, select

from searchdrift.gold import GoldSetFile, load_gold_file
from searchdrift.gold_store import (
    FreezeValidationError,
    GoldSetFrozenError,
    compute_content_hash,
    content_hash_matches,
    freeze_gold_set,
    sync_gold_set,
)
from searchdrift.models import GoldSet, Question


def _question(key: str, text: str | None = None, verification: str = "https://example.org") -> dict:
    return {
        "key": key,
        "text": text or f"Question {key}?",
        "scoring_unit": "entities",
        "gold": [{"name": "Ada Lovelace", "aliases": ["Ada Lovelace"]}],
        "verification": verification,
    }


def _file(version: int, *questions: dict) -> GoldSetFile:
    return GoldSetFile.model_validate(
        {"version": version, "description": "test", "questions": list(questions)}
    )


async def _questions(db, gold_set) -> dict[str, Question]:
    rows = await db.scalars(select(Question).where(Question.gold_set_id == gold_set.id))
    return {q.key: q for q in rows}


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


async def test_sync_creates_draft_with_questions(db):
    gold_set = await sync_gold_set(db, _file(77701, _question("a"), _question("b")))

    assert gold_set.status == "draft"
    assert set(await _questions(db, gold_set)) == {"a", "b"}


async def test_sync_twice_changes_nothing(db):
    """Idempotent: same file twice → same rows, same ids."""
    file = _file(77702, _question("a"), _question("b"))
    first = await sync_gold_set(db, file)
    ids_before = {k: q.id for k, q in (await _questions(db, first)).items()}

    second = await sync_gold_set(db, file)

    assert second.id == first.id
    assert {k: q.id for k, q in (await _questions(db, second)).items()} == ids_before


async def test_sync_updates_adds_and_deletes(db):
    await sync_gold_set(db, _file(77703, _question("keep"), _question("drop")))

    gold_set = await sync_gold_set(
        db, _file(77703, _question("keep", text="Edited?"), _question("new"))
    )

    questions = await _questions(db, gold_set)
    assert set(questions) == {"keep", "new"}  # "drop" deleted
    assert questions["keep"].text == "Edited?"


async def test_sync_stores_url_match_explicitly(db):
    url_q = {"key": "u", "text": "Where?", "scoring_unit": "urls",
             "gold": [{"url": "https://example.org/page"}], "verification": "x"}
    gold_set = await sync_gold_set(db, _file(77704, url_q))

    assert (await _questions(db, gold_set))["u"].gold == [
        {"url": "https://example.org/page", "match": "exact"}
    ]


async def test_sync_refuses_frozen_gold_set(db):
    await sync_gold_set(db, _file(77705, _question("a")))
    await freeze_gold_set(db, 77705)

    with pytest.raises(GoldSetFrozenError):
        await sync_gold_set(db, _file(77705, _question("a", text="Changed?")))


# ---------------------------------------------------------------------------
# freeze
# ---------------------------------------------------------------------------


async def test_freeze_sets_status_time_and_hash(db):
    await sync_gold_set(db, _file(77711, _question("a"), _question("b")))

    gold_set = await freeze_gold_set(db, 77711)

    assert gold_set.status == "frozen"
    assert gold_set.frozen_at is not None
    questions = list((await _questions(db, gold_set)).values())
    assert gold_set.content_hash == compute_content_hash(questions)


async def test_freeze_twice_refused(db):
    await sync_gold_set(db, _file(77712, _question("a")))
    await freeze_gold_set(db, 77712)

    with pytest.raises(GoldSetFrozenError):
        await freeze_gold_set(db, 77712)


async def test_freeze_refuses_unverified(db):
    unverified = _question("b", verification="UNVERIFIED — x")
    await sync_gold_set(db, _file(77713, _question("a"), unverified))

    with pytest.raises(FreezeValidationError, match="1 UNVERIFIED: b"):
        await freeze_gold_set(db, 77713)
    gold_set = await db.scalar(select(GoldSet).where(GoldSet.version == 77713))
    assert gold_set.status == "draft"


async def test_freeze_refuses_empty_gold_set(db):
    db.add(GoldSet(version=77714, description="empty"))
    await db.flush()

    with pytest.raises(FreezeValidationError, match="no questions"):
        await freeze_gold_set(db, 77714)


async def test_freeze_refuses_gold_broken_in_sql(db):
    """A row edited after loading (name no longer in aliases) is caught at freeze."""
    gold_set = await sync_gold_set(db, _file(77715, _question("a")))
    row = (await _questions(db, gold_set))["a"]
    row.gold = [{"name": "Ada Lovelace", "aliases": ["Ada"]}]
    await db.flush()

    with pytest.raises(FreezeValidationError, match="a: invalid"):
        await freeze_gold_set(db, 77715)


async def test_freeze_unknown_version(db):
    with pytest.raises(LookupError):
        await freeze_gold_set(db, 77716)


# ---------------------------------------------------------------------------
# content hash
# ---------------------------------------------------------------------------


async def test_hash_ignores_order_and_ids(db):
    """Same exam → same hash, whatever the insert order or row ids."""
    one = await sync_gold_set(db, _file(77721, _question("a"), _question("b")))
    two = await sync_gold_set(db, _file(77722, _question("b"), _question("a")))

    hash_one = compute_content_hash(list((await _questions(db, one)).values()))
    hash_two = compute_content_hash(list((await _questions(db, two)).values()))
    assert hash_one == hash_two


async def test_tamper_detected_after_freeze(db):
    await sync_gold_set(db, _file(77723, _question("a")))
    gold_set = await freeze_gold_set(db, 77723)
    assert await content_hash_matches(db, gold_set)

    # Someone edits a frozen question directly (e.g. in psql at 2am).
    row = (await _questions(db, gold_set))["a"]
    row.text = "Quietly changed?"
    await db.flush()

    assert not await content_hash_matches(db, gold_set)


# ---------------------------------------------------------------------------
# Optional fields (intent, variant_of, constraints)
# ---------------------------------------------------------------------------

V1 = Path(__file__).parent.parent / "goldsets" / "v1.yaml"
# Stored when v1 was frozen on 2026-11-28. Never update it to make a test pass.
V1_HASH = "c7f369da4c1ff50bb6e7598a5e9a2be4161dc4052241908aeb6e02c65cc0baef"


def _rich(key: str) -> dict:
    evidence = {"text": "wrote notes", "aliases": ["Notes"]}
    return _question(key) | {"intent": "multi", "constraints": [evidence]}


async def test_new_fields_leave_the_frozen_v1_hash_alone(db):
    file = load_gold_file(V1).model_copy(update={"version": 77731})
    gold_set = await sync_gold_set(db, file)
    assert (await freeze_gold_set(db, 77731)).content_hash == V1_HASH
    assert await content_hash_matches(db, gold_set)


async def test_unset_constraints_are_sql_null(db):
    """Not the JSON value null, which IS NULL would miss."""
    gold_set = await sync_gold_set(db, _file(77732, _question("a"), _rich("b")))
    unset = select(func.count()).where(
        Question.gold_set_id == gold_set.id, Question.constraints.is_(None)
    )
    assert await db.scalar(unset) == 1


async def test_optional_fields_are_stored_hashed_and_frozen(db):
    variant = {"key": "b", "text": "a, in other words", "variant_of": "a"}
    gold_set = await sync_gold_set(db, _file(77733, _rich("a"), variant))
    await freeze_gold_set(db, 77733)
    rows = await _questions(db, gold_set)
    assert rows["b"].variant_of == "a" and rows["b"].intent == "multi"
    assert rows["b"].constraints == [{"text": "wrote notes", "aliases": ["Notes"]}]

    for field, value in (("intent", "other"), ("variant_of", None), ("constraints", None)):
        before = getattr(rows["b"], field)
        setattr(rows["b"], field, value)
        await db.flush()
        assert not await content_hash_matches(db, gold_set), field
        setattr(rows["b"], field, before)
        await db.flush()
    assert await content_hash_matches(db, gold_set)


async def test_freeze_refuses_a_variant_with_another_answer(db):
    variant = {"key": "b", "text": "a, in other words", "variant_of": "a"}
    gold_set = await sync_gold_set(db, _file(77734, _question("a"), variant))
    row = (await _questions(db, gold_set))["b"]
    row.gold = [{"name": "Alan Turing", "aliases": ["Alan Turing"]}]
    await db.flush()
    with pytest.raises(FreezeValidationError, match="differs from 'a'"):
        await freeze_gold_set(db, 77734)


async def test_sync_clears_a_removed_field(db):
    await sync_gold_set(db, _file(77735, _rich("a")))
    gold_set = await sync_gold_set(db, _file(77735, _question("a")))
    row = (await _questions(db, gold_set))["a"]
    assert row.intent is None and row.constraints is None
