"""ORM models: one class per database table.

Every field matches its locked entity doc in docs/entities/. SQLAlchemy
translates these classes into CREATE TABLE statements that Alembic uses to
generate migrations.

Import order matters: models that are referenced by foreign keys from other
models don't need to be defined first — SQLAlchemy resolves string-based
ForeignKey references lazily. But we import them all here so that
alembic/env.py can see every table via Base.metadata.
"""

import uuid
from datetime import datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from searchdrift.db import Base
from searchdrift.enums import (
    BudgetPeriod,
    ErrorKind,
    GoldSetStatus,
    LedgerState,
    RunStatus,
    ScoringUnit,
    TrialStatus,
)

# ---------------------------------------------------------------------------
# Fixed-value columns: Python check + database check
# ---------------------------------------------------------------------------


class EnumText(TypeDecorator):
    """A TEXT column whose values must be members of one StrEnum.

    Writing: the value is converted with enum_cls(value), so an unknown string
    raises ValueError at flush, before any SQL is sent (Python layer).
    Reading: the stored text comes back as the enum member, not a bare str.
    The column in Postgres is plain TEXT; the CHECK below is the database layer.
    """

    impl = Text
    cache_ok = True  # safe: the only state is the enum class, which is immutable

    def __init__(self, enum_cls: type[StrEnum]):
        super().__init__()
        self.enum_cls = enum_cls

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return self.enum_cls(value).value  # ValueError on an unknown value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return self.enum_cls(value)


def check_in(column: str, enum_cls: type[StrEnum], name: str) -> CheckConstraint:
    """CHECK (column IN (...)) built from the enum, so the lists can't differ."""
    values = ", ".join(f"'{member.value}'" for member in enum_cls)
    return CheckConstraint(f"{column} IN ({values})", name=name)


# ---------------------------------------------------------------------------
# GoldSet — one version of the exam (v1, v2, …)
# ---------------------------------------------------------------------------


class GoldSet(Base):
    """A named, numbered collection of Questions.

    Draft GoldSets can be edited freely. Once frozen, nothing changes — ever.
    Every Run points at one frozen GoldSet, so two runs on the same GoldSet
    are comparable.
    """

    __tablename__ = "gold_sets"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(Integer, unique=True)
    description: Mapped[str] = mapped_column(Text)
    status: Mapped[GoldSetStatus] = mapped_column(
        EnumText(GoldSetStatus), server_default=GoldSetStatus.DRAFT.value
    )
    frozen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    content_hash: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    questions: Mapped[list["Question"]] = relationship(
        back_populates="gold_set", cascade="all, delete-orphan"
    )
    runs: Mapped[list["Run"]] = relationship(back_populates="gold_set")

    __table_args__ = (
        CheckConstraint("version > 0", name="ck_gold_sets_version_positive"),
        check_in("status", GoldSetStatus, "ck_gold_sets_status"),
        # frozen ⟺ frozen_at is set
        CheckConstraint(
            "(status = 'frozen') = (frozen_at IS NOT NULL)",
            name="ck_gold_sets_frozen_at",
        ),
        # frozen ⟺ content_hash is set
        CheckConstraint(
            "(status = 'frozen') = (content_hash IS NOT NULL)",
            name="ck_gold_sets_content_hash",
        ),
    )


# ---------------------------------------------------------------------------
# Vendor — one search API we benchmark (tavily, exa, serper)
# ---------------------------------------------------------------------------


class Vendor(Base):
    """A search API vendor: identity, kill switch, and credit budget.

    Uses a natural key ('tavily') instead of a UUID because vendor names are
    short, global, and never change. This makes foreign key values readable
    in other tables without a join.
    """

    __tablename__ = "vendors"

    id: Mapped[str] = mapped_column(Text, primary_key=True)  # natural key: 'tavily'
    enabled: Mapped[bool] = mapped_column(Boolean, server_default="true")
    # Cost and budget come from vendors.yaml (vendor_config.sync_vendors).
    # Budget is in the vendor's OWN unit (credits), the same unit as
    # credits_per_call: Firecrawl charges 2 credits per search.
    credits_per_call: Mapped[int] = mapped_column(Integer)
    # List price in USD: makes vendors comparable. NULL only on rows created
    # before 2026-12-06 and never synced; a live run refuses them.
    usd_per_call: Mapped[Decimal | None] = mapped_column(Numeric(10, 6))
    budget_credits: Mapped[int] = mapped_column(Integer)
    budget_period: Mapped[BudgetPeriod] = mapped_column(EnumText(BudgetPeriod))
    # Max live calls per minute, shared by every worker (Redis token bucket).
    rate_limit_per_min: Mapped[int] = mapped_column(Integer, server_default="60")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    trials: Mapped[list["Trial"]] = relationship(back_populates="vendor")
    cassettes: Mapped[list["Cassette"]] = relationship(back_populates="vendor")
    ledger_entries: Mapped[list["LedgerEntry"]] = relationship(back_populates="vendor")

    __table_args__ = (
        CheckConstraint("budget_credits >= 0", name="ck_vendors_budget_non_negative"),
        CheckConstraint("credits_per_call > 0", name="ck_vendors_credits_per_call_positive"),
        CheckConstraint("usd_per_call >= 0", name="ck_vendors_usd_per_call_non_negative"),
        CheckConstraint("rate_limit_per_min > 0", name="ck_vendors_rate_limit_positive"),
        check_in("budget_period", BudgetPeriod, "ck_vendors_budget_period"),
    )


# ---------------------------------------------------------------------------
# Question — one item on the exam
# ---------------------------------------------------------------------------


class Question(Base):
    """One question with its gold answer and scoring rule.

    Belongs to exactly one GoldSet. The gold answer is stored as JSONB
    because its shape depends on the scoring_unit (entities vs urls),
    and it is always read as a whole — never queried per item.
    """

    __tablename__ = "questions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    gold_set_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("gold_sets.id", ondelete="CASCADE"),
    )
    key: Mapped[str] = mapped_column(Text)  # human-readable ID, e.g. 'python-creator'
    text: Mapped[str] = mapped_column(Text)
    scoring_unit: Mapped[ScoringUnit] = mapped_column(EnumText(ScoringUnit))
    gold: Mapped[dict] = mapped_column(JSONB)
    verification: Mapped[str] = mapped_column(Text)
    # All three are optional, and NULL in gold sets older than 2027-01-01.
    intent: Mapped[str | None] = mapped_column(Text)  # kind of search, e.g. 'discovery'
    # Key (not id) of the question this one rephrases, in the same gold set:
    # keys are in the file and in the content hash; ids differ per database.
    variant_of: Mapped[str | None] = mapped_column(Text)
    # none_as_null: without it None is stored as the JSON value null, which
    # IS NULL does not find.
    constraints: Mapped[list | None] = mapped_column(JSONB(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    gold_set: Mapped["GoldSet"] = relationship(back_populates="questions")
    trials: Mapped[list["Trial"]] = relationship(back_populates="question")

    __table_args__ = (
        # Same key can't appear twice in one GoldSet.
        # Also creates an index starting with gold_set_id for fast lookups.
        UniqueConstraint("gold_set_id", "key", name="uq_questions_gold_set_key"),
        check_in("scoring_unit", ScoringUnit, "ck_questions_scoring_unit"),
    )


# ---------------------------------------------------------------------------
# Run — one sitting of the exam
# ---------------------------------------------------------------------------


class Run(Base):
    """One measurement session: a frozen GoldSet given to N vendors, K results,
    R repeats.

    The API creates Runs and their Trials but never executes them — a separate
    runner process does the vendor calls. This is the control-plane /
    data-plane split.
    """

    __tablename__ = "runs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    gold_set_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("gold_sets.id", ondelete="RESTRICT"),
    )
    config: Mapped[dict] = mapped_column(JSONB)
    # Client-chosen key of the POST /runs request that created this run.
    # UNIQUE: sending the same request twice can't create two runs.
    idempotency_key: Mapped[str | None] = mapped_column(Text)
    code_version: Mapped[str] = mapped_column(Text)  # git SHA
    status: Mapped[RunStatus] = mapped_column(
        EnumText(RunStatus), server_default=RunStatus.PENDING.value
    )
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Relationships
    gold_set: Mapped["GoldSet"] = relationship(back_populates="runs")
    trials: Mapped[list["Trial"]] = relationship(back_populates="run")

    __table_args__ = (
        check_in("status", RunStatus, "ck_runs_status"),
        # Many NULLs are allowed: runs created without a key don't collide.
        UniqueConstraint("idempotency_key", name="uq_runs_idempotency_key"),
    )


# ---------------------------------------------------------------------------
# Cassette — one recorded vendor call
# ---------------------------------------------------------------------------


class Cassette(Base):
    """One recorded vendor call: request, response, latency, timestamp.

    Append-only: a live call always inserts a new row. The same request_hash
    can appear many times (3 repeats in one run, nightly runs over weeks).
    Cassettes are never updated or deleted.
    """

    __tablename__ = "cassettes"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    vendor_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("vendors.id", ondelete="RESTRICT"),
    )
    request_hash: Mapped[str] = mapped_column(Text, index=True)  # indexed, not unique
    request: Mapped[dict] = mapped_column(JSONB)  # method, URL, headers (no API key), body
    status_code: Mapped[int] = mapped_column(Integer)
    response_body: Mapped[str] = mapped_column(Text)  # TEXT not JSONB: preserves exact bytes
    latency_ms: Mapped[int] = mapped_column(Integer)
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    # Relationships
    vendor: Mapped["Vendor"] = relationship(back_populates="cassettes")
    trials: Mapped[list["Trial"]] = relationship(back_populates="cassette")


# ---------------------------------------------------------------------------
# Trial — one question × one vendor × one repeat
# ---------------------------------------------------------------------------


class Trial(Base):
    """The smallest unit of work: one question asked to one vendor once.

    In Tier 1, one trial = exactly one vendor call. The trial links to the
    cassette (what the vendor said) and the question (what we asked).

    This table is also the job queue (trial_queue.py): workers claim pending
    trials with SELECT ... FOR UPDATE SKIP LOCKED and hold them with a lease.
    """

    __tablename__ = "trials"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("runs.id", ondelete="RESTRICT"),
    )
    question_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("questions.id", ondelete="RESTRICT"),
    )
    vendor_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("vendors.id", ondelete="RESTRICT"),
    )
    repeat_index: Mapped[int] = mapped_column(Integer)
    status: Mapped[TrialStatus] = mapped_column(
        EnumText(TrialStatus), server_default=TrialStatus.PENDING.value
    )
    cassette_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("cassettes.id", ondelete="RESTRICT"),
    )
    error_kind: Mapped[ErrorKind | None] = mapped_column(EnumText(ErrorKind))
    error: Mapped[str | None] = mapped_column(Text)

    # Queue fields. attempts goes up at every claim, so (lease_owner, attempts)
    # names exactly one claim: it is the fencing token that stops a worker
    # which lost its lease from writing a late result.
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    lease_owner: Mapped[str | None] = mapped_column(Text)
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # last attempt
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Relationships
    run: Mapped["Run"] = relationship(back_populates="trials")
    question: Mapped["Question"] = relationship(back_populates="trials")
    vendor: Mapped["Vendor"] = relationship(back_populates="trials")
    cassette: Mapped["Cassette | None"] = relationship(back_populates="trials")
    ledger_entries: Mapped[list["LedgerEntry"]] = relationship(back_populates="trial")
    score: Mapped["Score | None"] = relationship(back_populates="trial")

    __table_args__ = (
        # A run can never contain the same trial twice.
        UniqueConstraint(
            "run_id",
            "question_id",
            "vendor_id",
            "repeat_index",
            name="uq_trials_run_question_vendor_repeat",
        ),
        # Success always has evidence (a cassette).
        CheckConstraint(
            "status <> 'succeeded' OR cassette_id IS NOT NULL",
            name="ck_trials_succeeded_has_cassette",
        ),
        # Failed ⟺ has a failure category.
        CheckConstraint(
            "(status = 'failed') = (error_kind IS NOT NULL)",
            name="ck_trials_failed_has_error_kind",
        ),
        CheckConstraint(
            "repeat_index >= 1",
            name="ck_trials_repeat_positive",
        ),
        CheckConstraint("attempts >= 0", name="ck_trials_attempts_non_negative"),
        # Running ⟺ leased. A running trial without a lease could never be
        # reclaimed: it would be stuck forever.
        CheckConstraint(
            "(status = 'running') = (lease_owner IS NOT NULL) "
            "AND (lease_owner IS NULL) = (lease_expires_at IS NULL)",
            name="ck_trials_running_has_lease",
        ),
        # Workers only look for open trials. A partial index holds just those,
        # so it stays tiny while finished trials pile up over the months.
        Index(
            "ix_trials_open",
            "run_id",
            postgresql_where=text("status IN ('pending', 'running')"),
        ),
        check_in("status", TrialStatus, "ck_trials_status"),
        check_in("error_kind", ErrorKind, "ck_trials_error_kind"),
    )


# ---------------------------------------------------------------------------
# LedgerEntry — one live vendor call, written in the books
# ---------------------------------------------------------------------------


class LedgerEntry(Base):
    """One credit reservation for a live vendor call.

    Created BEFORE the call (reserve), resolved AFTER it (settled / released /
    uncertain). Replay runs never touch the ledger — replay is free.

    The four states handle the hard case: a call that timed out, where we
    can't know if the vendor charged us. 'uncertain' counts it (safe direction).
    """

    __tablename__ = "ledger_entries"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    vendor_id: Mapped[str] = mapped_column(
        Text,
        ForeignKey("vendors.id", ondelete="RESTRICT"),
    )
    trial_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("trials.id", ondelete="RESTRICT"),
    )
    # Which attempt of the trial made this call. A trial reclaimed from a dead
    # worker calls again, and that second call gets its own entry.
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[LedgerState] = mapped_column(
        EnumText(LedgerState), server_default=LedgerState.RESERVED.value
    )
    # Credits reserved for this call: a snapshot of vendor.credits_per_call
    # at reservation time. Not derived data: the price can change later,
    # and what we reserved THEN must not change with it.
    credits: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # Relationships
    vendor: Mapped["Vendor"] = relationship(back_populates="ledger_entries")
    trial: Mapped["Trial"] = relationship(back_populates="ledger_entries")

    __table_args__ = (
        # One entry per attempt: the same call can't be reserved twice.
        UniqueConstraint("trial_id", "attempt", name="uq_ledger_entries_trial_attempt"),
        CheckConstraint("attempt >= 1", name="ck_ledger_entries_attempt_positive"),
        # reserved ⟺ not yet resolved.
        CheckConstraint(
            "(state = 'reserved') = (resolved_at IS NULL)",
            name="ck_ledger_entries_reserved_resolved",
        ),
        check_in("state", LedgerState, "ck_ledger_entries_state"),
        CheckConstraint("credits > 0", name="ck_ledger_entries_credits_positive"),
        # Budget checks count one vendor's entries in a period — this index
        # makes that fast.
        Index("ix_ledger_entries_vendor_created", "vendor_id", "created_at"),
    )


# ---------------------------------------------------------------------------
# Score — the grade of one succeeded trial
# ---------------------------------------------------------------------------


class Score(Base):
    """The grade of one trial against the gold answer (metrics: scoring.ScoreResult).

    Derived from the cassette + frozen question + scorer code. Stored because
    reports and drift tests need SQL aggregates (avg per vendor), not a
    Python re-parse of every response (docs/entities/Score.md §2).

    Only succeeded trials get a Score. A failed trial has no answer to grade.
    """

    __tablename__ = "scores"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # UNIQUE: at most one score per trial. It also creates the index for joins
    # and is the conflict target of the idempotent upsert in scoring.py.
    trial_id: Mapped[uuid.UUID] = mapped_column(
        Uuid,
        ForeignKey("trials.id", ondelete="RESTRICT"),
        unique=True,
    )
    precision: Mapped[float] = mapped_column(Double)
    recall: Mapped[float] = mapped_column(Double)
    f1: Mapped[float] = mapped_column(Double)
    # Added 2026-12-21. NULL = graded before these metrics existed. Old grades
    # are never rewritten: replay the run to get them (Score.md §6).
    reciprocal_rank: Mapped[float | None] = mapped_column(Double)
    ndcg_at_5: Mapped[float | None] = mapped_column(Double)
    context_chars: Mapped[int | None] = mapped_column(Integer)
    chars_to_answer: Mapped[int | None] = mapped_column(Integer)  # also NULL: no answer found
    # Evidence: {"gold": [indexes found], "ranks": [ranks of relevant results]}
    matched: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    trial: Mapped["Trial"] = relationship(back_populates="score")

    __table_args__ = (
        CheckConstraint("precision BETWEEN 0 AND 1", name="ck_scores_precision_range"),
        CheckConstraint("recall BETWEEN 0 AND 1", name="ck_scores_recall_range"),
        CheckConstraint("f1 BETWEEN 0 AND 1", name="ck_scores_f1_range"),
        CheckConstraint("reciprocal_rank BETWEEN 0 AND 1", name="ck_scores_reciprocal_rank_range"),
        CheckConstraint("ndcg_at_5 BETWEEN 0 AND 1", name="ck_scores_ndcg_at_5_range"),
        CheckConstraint(
            "chars_to_answer BETWEEN 0 AND context_chars", name="ck_scores_chars_to_answer_range"
        ),
        # All of the 2026-12-21 metrics or none: a half-graded row is a bug.
        CheckConstraint(
            "num_nulls(reciprocal_rank, ndcg_at_5, context_chars) IN (0, 3)",
            name="ck_scores_rank_metrics_together",
        ),
    )


class HumanLabel(Base):
    """A person's verdict: is this page a right answer to this question?

    Used by pooled recall (Score.md §4.8): pages a vendor returned that are not
    in the gold answer get credit only if a person marked them relevant. One
    label per (question, page), reused by every run of the question: a page is
    never judged twice. Pages that match the gold answer need no label.
    """

    __tablename__ = "human_labels"
    __table_args__ = (
        # One verdict per page. Also the conflict target of the upsert that
        # lets a person correct a label.
        UniqueConstraint("question_id", "url", name="uq_human_labels_question_url"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    question_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("questions.id", ondelete="RESTRICT")
    )
    url: Mapped[str] = mapped_column(Text)  # canonical_url(): one page, however it was written
    relevant: Mapped[bool] = mapped_column(Boolean)
    # When it was last set: a corrected label changes old runs' pooled recall.
    labeled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
