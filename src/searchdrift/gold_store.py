"""Sync a validated gold-set file into the database, and freeze it.

Rules: docs/entities/GoldSet.md §6 (content hash), §7 (freeze), §8 (sync).

Both operations lock the GoldSet row with SELECT … FOR UPDATE first, so a
sync and a freeze can never interleave (a freeze must not hash 100
questions while a sync commits a 101st). The caller owns the transaction:
nothing here commits, and the lock is held until the caller commits.
"""

import hashlib
import json
from datetime import UTC, datetime

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.enums import GoldSetStatus
from searchdrift.gold import UNVERIFIED, GoldQuestion, GoldSetFile, variant_problems
from searchdrift.models import GoldSet, Question

# Fields that define a question's content. Excludes id and created_at, which
# differ between machines even when the exam is identical (GoldSet.md §6).
CONTENT_FIELDS = ("key", "text", "scoring_unit", "gold", "verification")
# Added 2027-01-01, after v1 was frozen. Part of the content only when set:
# hashing "intent": null would change the hash of every older gold set, and a
# frozen exam nobody touched would look edited.
OPTIONAL_FIELDS = ("intent", "variant_of", "constraints")

_question_adapter: TypeAdapter = TypeAdapter(GoldQuestion)


class GoldSetFrozenError(Exception):
    """The GoldSet is frozen: its questions can never change (no unfreeze)."""


class FreezeValidationError(Exception):
    """The GoldSet is not fit to freeze; it stays a draft."""


async def _lock_gold_set(db: AsyncSession, version: int) -> GoldSet | None:
    """Read the GoldSet row and lock it until the transaction ends."""
    stmt = select(GoldSet).where(GoldSet.version == version).with_for_update()
    return await db.scalar(stmt)


async def sync_gold_set(db: AsyncSession, gold_file: GoldSetFile) -> GoldSet:
    """Make the database match the file exactly (GoldSet.md §8).

    1. Create the draft GoldSet if it does not exist.
    2. Upsert every question by key.
    3. Delete draft questions whose key is no longer in the file.

    Running it twice with the same file changes nothing (idempotent).

    Raises:
        GoldSetFrozenError: the GoldSet is frozen.
    """
    gold_set = await _lock_gold_set(db, gold_file.version)
    if gold_set is None:
        gold_set = GoldSet(version=gold_file.version, description=gold_file.description)
        db.add(gold_set)
        await db.flush()
    elif gold_set.status == GoldSetStatus.FROZEN:
        v = gold_file.version
        raise GoldSetFrozenError(f"GoldSet v{v} is frozen; corrections go into v{v + 1}")

    gold_set.description = gold_file.description

    existing = {
        q.key: q
        for q in await db.scalars(select(Question).where(Question.gold_set_id == gold_set.id))
    }
    for q in gold_file.questions:
        values = {
            "text": q.text,
            "scoring_unit": q.scoring_unit,
            # Stored with defaults written out ("match": "exact"), so the
            # stored gold is explicit and the content hash sees every field.
            "gold": [item.model_dump() for item in q.gold],
            "verification": q.verification,
            "intent": q.intent,
            "variant_of": q.variant_of,
            # Page questions have no constraints field at all.
            "constraints": [c.model_dump() for c in getattr(q, "constraints", None) or []] or None,
        }
        row = existing.pop(q.key, None)
        if row is None:
            db.add(Question(gold_set_id=gold_set.id, key=q.key, **values))
        else:
            for field, value in values.items():
                setattr(row, field, value)

    # Whatever is left in `existing` is no longer in the file: delete it.
    # Without this step a removed question would stay in the GoldSet forever.
    for row in existing.values():
        await db.delete(row)

    await db.flush()
    return gold_set


def _content(q: Question) -> dict:
    """What defines this question: every required field + the optional ones in use."""
    content = {field: getattr(q, field) for field in CONTENT_FIELDS}
    for field in OPTIONAL_FIELDS:
        value = getattr(q, field)
        if value is not None:
            content[field] = value
    return content


def compute_content_hash(questions: list[Question]) -> str:
    """SHA-256 of the canonical JSON of all questions, sorted by key.

    Same content → same hash, on any machine: questions sorted by key,
    object keys sorted, no extra whitespace, only _content().
    """
    content = sorted(
        (_content(q) for q in questions),
        key=lambda item: item["key"],
    )
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def _questions_of(db: AsyncSession, gold_set: GoldSet) -> list[Question]:
    stmt = select(Question).where(Question.gold_set_id == gold_set.id)
    return list(await db.scalars(stmt))


async def freeze_gold_set(db: AsyncSession, version: int) -> GoldSet:
    """Validate, hash and freeze a draft GoldSet (GoldSet.md §7). One-way.

    Raises:
        LookupError: no GoldSet with this version.
        GoldSetFrozenError: already frozen.
        FreezeValidationError: no questions, duplicate texts, invalid gold,
            or questions still marked UNVERIFIED. The GoldSet stays a draft.
    """
    gold_set = await _lock_gold_set(db, version)
    if gold_set is None:
        raise LookupError(f"GoldSet v{version} not found")
    if gold_set.status == GoldSetStatus.FROZEN:
        raise GoldSetFrozenError(f"GoldSet v{version} is already frozen")

    questions = await _questions_of(db, gold_set)
    problems = []
    if not questions:
        problems.append("no questions")
    texts = [q.text for q in questions]
    if len(texts) != len(set(texts)):
        problems.append("duplicate question texts")
    for q in questions:
        # Re-check the rows themselves: they could have been edited in SQL
        # after the file was loaded.
        try:
            _question_adapter.validate_python(_content(q))
        except ValidationError as exc:
            problems.append(f"{q.key}: invalid ({exc.error_count()} errors)")
    problems += variant_problems(questions)
    unverified = sorted(q.key for q in questions if UNVERIFIED in q.verification)
    if unverified:
        problems.append(f"{len(unverified)} UNVERIFIED: {', '.join(unverified)}")
    if problems:
        raise FreezeValidationError(f"GoldSet v{version} not frozen: " + "; ".join(problems))

    gold_set.content_hash = compute_content_hash(questions)
    gold_set.frozen_at = datetime.now(UTC)
    gold_set.status = GoldSetStatus.FROZEN
    await db.flush()
    return gold_set


async def content_hash_matches(db: AsyncSession, gold_set: GoldSet) -> bool:
    """Tamper check: does the frozen GoldSet still hash to its stored value?

    Until a DB trigger blocks writes, someone could UPDATE a frozen question
    in psql. Recomputing the hash reveals it (GoldSet.md §6).
    """
    return compute_content_hash(await _questions_of(db, gold_set)) == gold_set.content_hash
