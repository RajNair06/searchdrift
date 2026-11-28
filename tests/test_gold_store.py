"""Tests for sync_gold_set() / freeze_gold_set() (src/searchdrift/gold_store.py).

Each test uses its own GoldSet version (77701…) inside the savepoint from
the `db` fixture, so nothing persists and the real v1 is never touched.
"""

import pytest
from sqlalchemy import select

from searchdrift.gold import GoldSetFile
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
