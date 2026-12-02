"""Tests for the Tier-1 runner (replay mode).

Each test builds a frozen gold set and a "source" run whose trials already
have cassettes (as a live run would leave them), then replays it.
No network: replay never calls a vendor.
"""

import json
import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

import searchdrift.runner as runner_module
from searchdrift.cassette import hash_request, record_cassette
from searchdrift.config import Settings
from searchdrift.enums import BudgetPeriod, ErrorKind, LedgerState, RunMode, RunStatus, TrialStatus
from searchdrift.ledger import credits_used
from searchdrift.models import GoldSet, LedgerEntry, Question, Run, Score, Trial, Vendor
from searchdrift.report import (
    ScoreComparison,
    compare_scores,
    comparison_text,
    failures,
    report_text,
    vendor_summary,
)
from searchdrift.runner import (
    RunConfig,
    RunError,
    apply_vendor_settings,
    create_run,
    execute_run,
    replay_run,
)
from searchdrift.score_store import score_run
from searchdrift.vendors import get_adapter

QUESTIONS = {
    # key: (text, gold name)
    "linux-creator": ("Who created Linux?", "Linus Torvalds"),
    "python-creator": ("Who created Python?", "Guido van Rossum"),
}


def _body(vendor_id: str, mention: str) -> str:
    """A minimal response in the vendor's own shape, mentioning `mention`."""
    text = f"This page is about {mention}."
    if vendor_id == "tavily":
        return json.dumps(
            {"results": [{"url": "https://a.example/1", "title": "A", "content": text}]}
        )
    return json.dumps(
        {"results": [{"url": "https://a.example/1", "title": "A", "highlights": [text]}]}
    )


async def _vendors(
    db: AsyncSession,
    *vendor_ids: str,
    enabled: bool = True,
    credits_left: int = 1000,
    rate_limit_per_min: int = 60,
) -> None:
    """Set vendor rows for this test (rolled back after it).

    The budget is set to (credits already used this month + credits_left), so
    tests stay correct after real live runs have spent real credits.
    """
    for vendor_id in vendor_ids:
        await db.execute(
            insert(Vendor)
            .values(
                id=vendor_id,
                enabled=enabled,
                budget_calls=0,
                budget_period="monthly",
                rate_limit_per_min=rate_limit_per_min,
            )
            .on_conflict_do_update(
                index_elements=[Vendor.id],
                set_={
                    "enabled": enabled,
                    "budget_period": "monthly",
                    "rate_limit_per_min": rate_limit_per_min,
                },
            )
        )
        vendor = await db.get(Vendor, vendor_id, populate_existing=True)
        vendor.budget_calls = await credits_used(db, vendor) + credits_left
    await db.flush()


async def _gold_set(db: AsyncSession, version: int, frozen: bool = True) -> GoldSet:
    gold_set = GoldSet(
        version=version,
        description="runner test",
        status="frozen" if frozen else "draft",
        frozen_at=datetime.now(UTC) if frozen else None,
        content_hash="test" if frozen else None,
    )
    db.add(gold_set)
    await db.flush()
    for key, (text, name) in QUESTIONS.items():
        db.add(
            Question(
                gold_set_id=gold_set.id,
                key=key,
                text=text,
                scoring_unit="entities",
                gold=[{"name": name, "aliases": [name]}],
                verification="test",
            )
        )
    await db.flush()
    return gold_set


async def _source_run(db, gold_set, vendors, repeats=1, override=None) -> Run:
    """A finished 'live' run: every trial succeeded with a recorded cassette.

    override[(key, vendor, repeat)] = None        → no cassette (trial failed, timeout)
                                    = (code, body) → that recording instead
    By default repeat 1 mentions the gold name (F1 1.0), repeat 2+ doesn't (F1 0.0),
    so a replay that mixed up repeats would get different scores.
    """
    override = override or {}
    run = await create_run(
        db,
        gold_set.id,
        RunConfig(mode=RunMode.LIVE, vendors=vendors, k=5, repeats=repeats),
        code_version="test",
    )
    rows = (
        await db.execute(
            select(Trial, Question.key, Question.text).join(Question).where(Trial.run_id == run.id)
        )
    ).all()
    for trial, key, text in rows:
        spec = (key, trial.vendor_id, trial.repeat_index)
        default = (
            200,
            _body(trial.vendor_id, QUESTIONS[key][1] if trial.repeat_index == 1 else "nothing"),
        )
        recording = override.get(spec, default)
        if recording is None:
            trial.status, trial.error_kind = TrialStatus.FAILED, ErrorKind.TIMEOUT
            continue
        request = get_adapter(trial.vendor_id).build_request(query=text, k=5)
        cassette = await record_cassette(
            db=db,
            vendor_id=trial.vendor_id,
            request=request,
            request_hash=hash_request(request),
            status_code=recording[0],
            response_body=recording[1],
            latency_ms=100,
        )
        trial.status, trial.cassette_id = TrialStatus.SUCCEEDED, cassette.id
    await db.flush()
    return run


async def _replay_of(db, gold_set, source, vendors, repeats=1) -> Run:
    return await create_run(
        db,
        gold_set.id,
        RunConfig(
            mode=RunMode.REPLAY, replay_from_run_id=source.id, vendors=vendors, repeats=repeats
        ),
        code_version="test",
    )


async def _f1_by_trial(db, run_id) -> dict:
    """{(question_id, vendor, repeat): f1} for the run's scored trials."""
    rows = await db.execute(
        select(Trial.question_id, Trial.vendor_id, Trial.repeat_index, Score.f1)
        .join(Score, Score.trial_id == Trial.id)
        .where(Trial.run_id == run_id)
    )
    return {(q, v, r): f1 for q, v, r, f1 in rows}


async def _trial(db, run_id, key, vendor, repeat=1) -> Trial:
    return await db.scalar(
        select(Trial)
        .join(Question)
        .where(
            Trial.run_id == run_id,
            Question.key == key,
            Trial.vendor_id == vendor,
            Trial.repeat_index == repeat,
        )
    )


# ---------------------------------------------------------------------------
# create_run
# ---------------------------------------------------------------------------


async def test_create_run_makes_every_trial_pending(db):
    await _vendors(db, "tavily", "exa")
    gold_set = await _gold_set(db, 77701)

    run = await create_run(
        db,
        gold_set.id,
        RunConfig(mode=RunMode.LIVE, vendors=["tavily", "exa"], repeats=3),
        code_version="abc123",
    )

    trials = (await db.scalars(select(Trial).where(Trial.run_id == run.id))).all()
    assert len(trials) == 2 * 2 * 3  # questions × vendors × repeats
    assert {t.status for t in trials} == {TrialStatus.PENDING}
    assert sorted({t.repeat_index for t in trials}) == [1, 2, 3]
    assert run.code_version == "abc123"
    assert run.config["vendors"] == ["tavily", "exa"] and run.config["mode"] == "live"


@pytest.mark.parametrize(
    "problem", ["draft", "unknown_vendor", "disabled_vendor", "missing_source"]
)
async def test_create_run_rejects_bad_input(db, problem):
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77702, frozen=problem != "draft")
    config = RunConfig(mode=RunMode.LIVE, vendors=["tavily"])
    if problem == "unknown_vendor":
        config = RunConfig(mode=RunMode.LIVE, vendors=["no-such-vendor"])
    if problem == "disabled_vendor":
        await _vendors(db, "tavily", enabled=False)
    if problem == "missing_source":
        config = RunConfig(mode=RunMode.REPLAY, replay_from_run_id=uuid.uuid4(), vendors=["tavily"])

    with pytest.raises(RunError):
        await create_run(db, gold_set.id, config, code_version="test")


def test_run_config_rules():
    with pytest.raises(ValueError, match="replay_from_run_id"):
        RunConfig(mode=RunMode.REPLAY, vendors=["tavily"])  # replay without a source
    with pytest.raises(ValueError, match="repeat"):
        RunConfig(mode=RunMode.LIVE, vendors=["tavily", "tavily"])
    with pytest.raises(ValueError):
        RunConfig(mode=RunMode.LIVE, vendors=["tavily"], k=0)
    with pytest.raises(ValueError):
        RunConfig(mode=RunMode.LIVE, vendors=["tavily"], kk=5)  # typo'd setting


# ---------------------------------------------------------------------------
# execute_run (replay)
# ---------------------------------------------------------------------------


async def test_replay_reproduces_source_scores(db):
    """Happy path: every trial succeeds, and each gets its source trial's score."""
    await _vendors(db, "tavily", "exa")
    gold_set = await _gold_set(db, 77703)
    source = await _source_run(db, gold_set, ["tavily", "exa"], repeats=2)
    await score_run(db, source.id)
    replay = await _replay_of(db, gold_set, source, ["tavily", "exa"], repeats=2)

    counts = await execute_run(db, replay.id)

    assert counts == {TrialStatus.SUCCEEDED: 8}
    source_f1, replay_f1 = await _f1_by_trial(db, source.id), await _f1_by_trial(db, replay.id)
    assert replay_f1 == source_f1
    assert sorted(set(replay_f1.values())) == [0.0, 1.0]  # repeats 1 and 2 kept apart
    await db.refresh(replay)
    assert replay.status == RunStatus.COMPLETED
    assert replay.started_at is not None and replay.finished_at is not None
    # Replay is free: it never touches the ledger.
    ledger_rows = await db.scalar(
        select(func.count()).select_from(LedgerEntry).join(Trial).where(Trial.run_id == replay.id)
    )
    assert ledger_rows == 0


async def test_replay_miss_fails_one_trial_not_the_run(db):
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77704)
    source = await _source_run(
        db, gold_set, ["tavily"], override={("linux-creator", "tavily", 1): None}
    )
    replay = await _replay_of(db, gold_set, source, ["tavily"])

    counts = await execute_run(db, replay.id)

    assert counts == {TrialStatus.SUCCEEDED: 1, TrialStatus.FAILED: 1}
    trial = await _trial(db, replay.id, "linux-creator", "tavily")
    assert trial.error_kind == ErrorKind.REPLAY_MISS and trial.cassette_id is None
    assert await db.scalar(select(Score).where(Score.trial_id == trial.id)) is None
    await db.refresh(replay)
    assert replay.status == RunStatus.COMPLETED


async def test_unparseable_response_is_a_parse_error(db):
    """A parser exception (here: a result without a URL) is one failed trial,
    not a crashed run. (The week-1 Exa shape, `text` instead of `highlights`,
    no longer raises since the field rule of 2026-12-01: it parses with empty
    text. See the adapters' docstrings for that trade-off.)"""
    await _vendors(db, "exa")
    gold_set = await _gold_set(db, 77705)
    old_shape = json.dumps(
        {"results": [{"title": "A", "highlights": ["Guido"]}]}  # no "url"
    )
    source = await _source_run(
        db, gold_set, ["exa"], override={("python-creator", "exa", 1): (200, old_shape)}
    )
    replay = await _replay_of(db, gold_set, source, ["exa"])

    counts = await execute_run(db, replay.id)

    assert counts == {TrialStatus.SUCCEEDED: 1, TrialStatus.FAILED: 1}
    trial = await _trial(db, replay.id, "python-creator", "exa")
    assert trial.error_kind == ErrorKind.PARSE_ERROR
    assert trial.error == "KeyError: 'url'"
    assert trial.cassette_id is not None  # the evidence is kept


async def test_replayed_http_500_is_an_http_error(db):
    """A recorded 500 replays as http_error (as it was live), not as a parse_error."""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77706)
    source = await _source_run(
        db,
        gold_set,
        ["tavily"],
        override={("python-creator", "tavily", 1): (500, '{"error": "internal"}')},
    )
    replay = await _replay_of(db, gold_set, source, ["tavily"])

    await execute_run(db, replay.id)

    trial = await _trial(db, replay.id, "python-creator", "tavily")
    assert trial.status == TrialStatus.FAILED
    assert trial.error_kind == ErrorKind.HTTP_ERROR
    assert trial.cassette_id is not None


async def test_run_executes_only_once(db):
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77707)
    source = await _source_run(db, gold_set, ["tavily"])
    replay = await _replay_of(db, gold_set, source, ["tavily"])
    await execute_run(db, replay.id)

    with pytest.raises(RunError, match="not pending"):
        await execute_run(db, replay.id)


async def test_bug_fails_run_keeps_done_trials_skips_rest(db, monkeypatch):
    """An unexpected exception (our bug) fails the RUN. Outcomes are committed
    BEFORE scoring, so the trial whose scoring crashed keeps its (paid) response
    as succeeded-without-score (score_run can fix it); later trials are skipped."""
    await _vendors(db, "tavily", "exa")
    gold_set = await _gold_set(db, 77708)
    source = await _source_run(db, gold_set, ["tavily", "exa"])
    replay = await _replay_of(db, gold_set, source, ["tavily", "exa"])

    real_score_trial, calls = runner_module.score_trial, []

    async def flaky_score_trial(db, trial_id):
        calls.append(trial_id)
        if len(calls) == 2:
            raise RuntimeError("scorer bug")
        return await real_score_trial(db, trial_id)

    monkeypatch.setattr(runner_module, "score_trial", flaky_score_trial)

    with pytest.raises(RuntimeError, match="scorer bug"):
        await execute_run(db, replay.id)

    await db.refresh(replay)
    assert replay.status == RunStatus.FAILED
    assert replay.error == "RuntimeError: scorer bug"
    counts = await runner_module.trial_counts(db, replay.id)
    assert counts == {TrialStatus.SUCCEEDED: 2, TrialStatus.SKIPPED: 2}
    assert len(await _f1_by_trial(db, replay.id)) == 1  # one succeeded trial has no score


# ---------------------------------------------------------------------------
# execute_run (live) — a fake client, never the network
# ---------------------------------------------------------------------------

BOTH_NAMES = "Linus Torvalds and Guido van Rossum"  # relevant to both questions


class FakeClient:
    """Stands in for VendorClient. Each send() returns (status, body, latency)
    or raises, from `responses` (the last one repeats). It records whether a
    DB transaction was open at the moment of each "HTTP call"."""

    def __init__(self, db, *responses, on_send=None):
        self.db, self.responses, self.on_send = db, list(responses), on_send
        self.calls, self.txn_open_during_call = 0, []

    async def send(self, request):
        self.calls += 1
        self.txn_open_during_call.append(self.db.in_transaction())
        if self.on_send:
            await self.on_send()
        item = self.responses[min(self.calls, len(self.responses)) - 1]
        if isinstance(item, Exception):
            raise item
        return item[0], item[1], 42


class FakeLimiter:
    """Stands in for RateLimiter: grants every token at once, records each
    acquire and whether a DB transaction was open while "waiting"."""

    def __init__(self, db, reachable=True):
        self.db, self.reachable = db, reachable
        self.calls, self.txn_open_during_acquire = [], []

    async def ping(self):
        if not self.reachable:
            raise ConnectionError("Redis is down")

    async def acquire(self, key, per_minute):
        self.calls.append((key, per_minute))
        self.txn_open_during_acquire.append(self.db.in_transaction())


async def _live_run(db, gold_set, vendors) -> Run:
    return await create_run(
        db, gold_set.id, RunConfig(mode=RunMode.LIVE, vendors=vendors), code_version="test"
    )


async def _ledger(db, run_id) -> list[LedgerEntry]:
    return (await db.scalars(select(LedgerEntry).join(Trial).where(Trial.run_id == run_id))).all()


async def test_live_run_happy_path(db):
    await _vendors(db, "tavily", rate_limit_per_min=60)
    await _vendors(db, "exa", rate_limit_per_min=300)
    gold_set = await _gold_set(db, 77710)
    run = await _live_run(db, gold_set, ["tavily", "exa"])
    clients = {
        "tavily": FakeClient(db, (200, _body("tavily", BOTH_NAMES))),
        "exa": FakeClient(db, (200, _body("exa", BOTH_NAMES))),
    }
    limiter = FakeLimiter(db)

    counts = await execute_run(db, run.id, clients=clients, limiter=limiter)

    assert counts == {TrialStatus.SUCCEEDED: 4}
    # The core rule: no transaction open during any vendor call.
    assert clients["tavily"].txn_open_during_call == [False, False]
    assert clients["exa"].txn_open_during_call == [False, False]
    # One token per live call, at the vendor's limit read from its DB row,
    # and never with a transaction open while waiting for it.
    assert sorted(limiter.calls) == [("exa", 300)] * 2 + [("tavily", 60)] * 2
    assert limiter.txn_open_during_acquire == [False] * 4
    entries = await _ledger(db, run.id)
    assert len(entries) == 4
    assert {e.state for e in entries} == {LedgerState.SETTLED}
    assert all(e.resolved_at is not None for e in entries)
    assert set((await _f1_by_trial(db, run.id)).values()) == {1.0}
    await db.refresh(run)
    assert run.status == RunStatus.COMPLETED


@pytest.mark.parametrize(
    ("response", "error_kind", "ledger_state", "has_cassette"),
    [
        (httpx.ConnectError("refused"), ErrorKind.HTTP_ERROR, LedgerState.RELEASED, False),
        (httpx.ConnectTimeout("connect"), ErrorKind.TIMEOUT, LedgerState.RELEASED, False),
        (httpx.ReadTimeout("read"), ErrorKind.TIMEOUT, LedgerState.UNCERTAIN, False),
        (httpx.RemoteProtocolError("dropped"), ErrorKind.HTTP_ERROR, LedgerState.UNCERTAIN, False),
        ((500, '{"error": "boom"}'), ErrorKind.HTTP_ERROR, LedgerState.UNCERTAIN, True),
        ((429, '{"error": "slow down"}'), ErrorKind.HTTP_ERROR, LedgerState.RELEASED, True),
        ((200, '{"unexpected": 1}'), ErrorKind.PARSE_ERROR, LedgerState.SETTLED, True),
    ],
    ids=["connect-error", "connect-timeout", "read-timeout", "dropped", "500", "429", "garbage"],
)
async def test_live_failure_settles_the_right_way(
    db, response, error_kind, ledger_state, has_cassette
):
    """LedgerEntry.md §4: did the request leave our machine? Did the vendor work?"""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77711)
    run = await _live_run(db, gold_set, ["tavily"])

    counts = await execute_run(
        db, run.id, clients={"tavily": FakeClient(db, response)}, limiter=FakeLimiter(db)
    )

    assert counts == {TrialStatus.FAILED: 2}  # failed trials don't fail the run
    trial = await _trial(db, run.id, "python-creator", "tavily")
    assert trial.error_kind == error_kind
    assert (trial.cassette_id is not None) == has_cassette
    assert {e.state for e in await _ledger(db, run.id)} == {ledger_state}
    await db.refresh(run)
    assert run.status == RunStatus.COMPLETED


async def test_budget_lowered_mid_run_aborts_the_run(db):
    """The budget is read at each reservation, not when the run was created."""
    await _vendors(db, "tavily", credits_left=2)
    gold_set = await _gold_set(db, 77712)
    run = await _live_run(db, gold_set, ["tavily"])  # pre-check passes: 2 needed, 2 left
    await _vendors(db, "tavily", credits_left=1)  # someone lowers the budget
    client = FakeClient(db, (200, _body("tavily", BOTH_NAMES)))

    counts = await execute_run(db, run.id, clients={"tavily": client}, limiter=FakeLimiter(db))

    assert counts == {TrialStatus.SUCCEEDED: 1, TrialStatus.SKIPPED: 1}
    assert client.calls == 1  # the second call was never made
    # The abort rolled back, which expires every loaded object: reload before use.
    await db.refresh(run)
    assert len(await _ledger(db, run.id)) == 1
    assert run.status == RunStatus.FAILED and "Budget exceeded" in run.error


async def test_kill_switch_mid_run_stops_the_next_call(db):
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77713)
    run = await _live_run(db, gold_set, ["tavily"])

    async def flip_kill_switch():
        # An operator disables the vendor during call 1, from ANOTHER connection.
        # synchronize_session=False simulates that: the row changes in the DB,
        # but this session's already-loaded Vendor object still says enabled.
        # Only a fresh read under the lock (populate_existing) sees the change.
        await db.execute(
            update(Vendor)
            .where(Vendor.id == "tavily")
            .values(enabled=False)
            .execution_options(synchronize_session=False)
        )

    client = FakeClient(db, (200, _body("tavily", BOTH_NAMES)), on_send=flip_kill_switch)
    # Keep the Vendor object alive in this session, as a long-lived worker would.
    # (The identity map holds objects weakly; unreferenced ones get re-SELECTed
    # anyway, which would hide a stale read.)
    loaded_vendor = await db.get(Vendor, "tavily")  # noqa: F841 (kept alive on purpose)

    counts = await execute_run(db, run.id, clients={"tavily": client}, limiter=FakeLimiter(db))

    assert counts == {TrialStatus.SUCCEEDED: 1, TrialStatus.SKIPPED: 1}
    assert client.calls == 1
    await db.refresh(run)
    assert run.status == RunStatus.FAILED and run.error == "Vendor tavily is disabled"


async def test_create_live_run_rejects_too_small_budget(db):
    await _vendors(db, "tavily", credits_left=1)
    gold_set = await _gold_set(db, 77714)

    with pytest.raises(RunError, match="needs 2 calls but has 1 left"):
        await _live_run(db, gold_set, ["tavily"])


async def test_live_run_without_client_changes_nothing(db):
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77715)
    run = await _live_run(db, gold_set, ["tavily"])

    with pytest.raises(RunError, match="needs a client for: tavily"):
        await execute_run(db, run.id, clients={}, limiter=FakeLimiter(db))
    await db.refresh(run)
    assert run.status == RunStatus.PENDING


@pytest.mark.parametrize(
    ("limiter", "message"),
    [(None, "needs a rate limiter"), ("down", "Rate limiter unreachable")],
    ids=["no-limiter", "redis-down"],
)
async def test_live_run_without_working_limiter_changes_nothing(db, limiter, message):
    """Checked before the run is claimed: no credit reserved, no call made."""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77716)
    run = await _live_run(db, gold_set, ["tavily"])
    client = FakeClient(db, (200, _body("tavily", BOTH_NAMES)))
    if limiter == "down":
        limiter = FakeLimiter(db, reachable=False)

    with pytest.raises(RunError, match=message):
        await execute_run(db, run.id, clients={"tavily": client}, limiter=limiter)
    await db.refresh(run)
    assert run.status == RunStatus.PENDING
    assert client.calls == 0
    assert await _ledger(db, run.id) == []


async def test_rate_limit_is_read_from_the_vendor_row_per_call(db):
    """Like enabled/budget: the DB owns the limit; a change mid-run applies
    to the next call (no restart, no cached value)."""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77717)
    run = await _live_run(db, gold_set, ["tavily"])

    async def lower_limit():
        await db.execute(
            update(Vendor)
            .where(Vendor.id == "tavily")
            .values(rate_limit_per_min=5)
            .execution_options(synchronize_session=False)  # as if from another connection
        )

    client = FakeClient(db, (200, _body("tavily", BOTH_NAMES)), on_send=lower_limit)
    limiter = FakeLimiter(db)
    loaded_vendor = await db.get(Vendor, "tavily")  # noqa: F841 (kept alive: stale-read trap)

    await execute_run(db, run.id, clients={"tavily": client}, limiter=limiter)

    assert limiter.calls == [("tavily", 60), ("tavily", 5)]


async def test_apply_vendor_settings_copies_env_values_into_vendor_rows(db):
    await _vendors(db, "tavily", "exa", rate_limit_per_min=1)
    await db.execute(
        insert(Vendor)
        .values(id="mockvendor", budget_calls=0, budget_period="total", rate_limit_per_min=7)
        .on_conflict_do_nothing()
    )
    settings = Settings(
        _env_file=None,
        tavily_rate_limit_per_min=90,
        tavily_budget_calls=123,
        tavily_budget_period="total",
    )

    applied = await apply_vendor_settings(db, settings)
    await db.flush()

    assert applied["tavily"] == {
        "rate_limit_per_min": 90,  # from the environment
        "budget_calls": 123,
        "budget_period": BudgetPeriod.TOTAL,
    }
    assert applied["exa"]["rate_limit_per_min"] == 300  # the defaults
    assert applied["exa"]["budget_calls"] == 1200
    assert "mockvendor" not in applied
    rows = {
        v.id: (v.rate_limit_per_min, v.budget_calls, v.budget_period)
        for v in await db.scalars(select(Vendor).execution_options(populate_existing=True))
    }
    assert rows["tavily"] == (90, 123, "total")
    assert rows["exa"] == (300, 1200, "monthly")
    assert rows["mockvendor"] == (7, 0, "total")  # no settings: row keeps its values


async def test_budget_from_env_is_enforced(db):
    """A budget set in .env reaches the ledger: a run that needs more is refused."""
    await _vendors(db, "tavily")
    gold_set = await _gold_set(db, 77718)  # 2 questions → needs 2 calls
    used = await credits_used(db, await db.get(Vendor, "tavily"))
    await apply_vendor_settings(db, Settings(_env_file=None, tavily_budget_calls=used + 1))
    await db.flush()

    with pytest.raises(RunError, match="needs 2 calls but has 1 left"):
        await _live_run(db, gold_set, ["tavily"])


# ---------------------------------------------------------------------------
# Report + replay comparison (the week 2 deliverable's proof)
# ---------------------------------------------------------------------------


async def _live_then_replay(db, version) -> tuple[Run, Run]:
    """A live run (Tavily 2 ok, one relevant; Exa 1 ok + one 500), then its replay."""
    await _vendors(db, "tavily", "exa")
    gold_set = await _gold_set(db, version)
    live = await _live_run(db, gold_set, ["tavily", "exa"])
    # Call order: questions by key (linux-creator, python-creator), vendors inside.
    clients = {
        "tavily": FakeClient(
            db, (200, _body("tavily", BOTH_NAMES)), (200, _body("tavily", "nothing"))
        ),
        "exa": FakeClient(db, (200, _body("exa", BOTH_NAMES)), (500, '{"error": "boom"}')),
    }
    await execute_run(db, live.id, clients=clients, limiter=FakeLimiter(db))
    replay = await _replay_of(db, gold_set, live, ["tavily", "exa"])
    await execute_run(db, replay.id)  # replay: no clients, no limiter, no network
    return live, replay


async def test_vendor_summary_and_failures(db):
    live, _ = await _live_then_replay(db, 77718)

    rows = {(r.vendor_id, r.scoring_unit): r for r in await vendor_summary(db, live.id)}
    # One row per (vendor, unit) + one ROLLUP total per vendor (unit None).
    assert set(rows) == {
        ("exa", "entities"),
        ("exa", None),
        ("tavily", "entities"),
        ("tavily", None),
    }
    tavily = rows[("tavily", None)]
    assert (tavily.trials, tavily.succeeded, tavily.failed, tavily.skipped) == (2, 2, 0, 0)
    assert tavily.f1 == pytest.approx(0.5)  # mean of 1.0 (relevant) and 0.0
    assert tavily.p50_latency_ms == 42
    exa = rows[("exa", None)]
    assert (exa.trials, exa.succeeded, exa.failed) == (2, 1, 1)
    assert exa.f1 == pytest.approx(1.0)  # the failed trial has no score: not a 0
    [failure] = await failures(db, live.id)
    assert (failure.vendor_id, failure.error_kind, failure.count) == ("exa", "http_error", 1)


async def test_replay_gives_identical_scores(db):
    live, replay = await _live_then_replay(db, 77719)

    result = await compare_scores(db, live.id, replay.id)

    # 3 scored trials; the Exa 500 failed in both runs, so nothing to compare.
    assert result == ScoreComparison(identical=3, different=[], only_in_a=0, only_in_b=0)


async def test_compare_scores_catches_a_difference(db):
    """The check must be able to fail: change one replay score, delete another."""
    live, replay = await _live_then_replay(db, 77720)
    changed = await _trial(db, replay.id, "linux-creator", "tavily")
    removed = await _trial(db, replay.id, "linux-creator", "exa")
    await db.execute(update(Score).where(Score.trial_id == changed.id).values(f1=0.9))
    await db.execute(delete(Score).where(Score.trial_id == removed.id))

    result = await compare_scores(db, live.id, replay.id)

    assert result.different == [("linux-creator", "tavily", 1)]
    assert (result.identical, result.only_in_a, result.only_in_b) == (1, 1, 0)


async def test_replay_run_of_a_replay_serves_the_same_recordings(db):
    """replay_run copies the config; a replay's trials point at the same
    cassettes, so replaying a replay reproduces the original scores too."""
    live, first = await _live_then_replay(db, 77721)

    second = await replay_run(db, first.id)

    assert second.status == RunStatus.COMPLETED
    assert RunConfig.model_validate(second.config).replay_from_run_id == first.id
    for a, b in [(live, second), (first, second)]:
        assert await compare_scores(db, a.id, b.id) == ScoreComparison(3, [], 0, 0)


async def test_replay_run_unknown_run(db):
    with pytest.raises(RunError, match="not found"):
        await replay_run(db, uuid.uuid4())


async def test_report_and_comparison_text(db):
    live, replay = await _live_then_replay(db, 77722)

    text = await report_text(db, live.id)
    same = comparison_text(await compare_scores(db, live.id, replay.id), "live", "replay")
    diff = comparison_text(ScoreComparison(1, [("q", "exa", 1)], 2, 0), "live", "replay")

    assert "tavily     ALL" in text and "FAILED exa: 1 × http_error" in text
    assert same == "3 scores identical"
    assert diff.splitlines() == [
        "1 scores identical",
        "MISMATCH: 1 different, 2 only in live, 0 only in replay",
        "  q / exa / repeat 1",
    ]
