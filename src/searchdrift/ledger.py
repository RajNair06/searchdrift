"""Credit ledger: budget checking, reservation, and settlement.

Every live vendor call goes through this module:
1. Reserve credits BEFORE the call (check budget + insert entry)
2. Settle them AFTER the call (mark as settled, released, or uncertain)

Amounts are in the vendor's own unit: one call reserves vendor.credits_per_call
(Firecrawl: 2), and the budget (vendor.budget_credits) is in the same unit.

The reservation is atomic: the budget check and the insert happen in the same
database transaction, with a row-level lock on the vendor. This prevents two
concurrent calls from both seeing "1 remaining" and both reserving.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.cassette import ExecuteResult
from searchdrift.enums import BudgetPeriod, LedgerState
from searchdrift.models import LedgerEntry, Vendor

# Entries that count against the budget. RELEASED is the only one that doesn't:
# "when unsure, count it" (LedgerEntry.md §4).
COUNTED_STATES = (LedgerState.RESERVED, LedgerState.SETTLED, LedgerState.UNCERTAIN)


class BudgetExceededError(Exception):
    """Raised when a vendor's credit budget is exhausted.

    The runner aborts the run: run → failed, unfinished trials → skipped.
    """

    def __init__(self, vendor_id: str, used: int, budget: int, needed: int = 1):
        self.vendor_id = vendor_id
        self.used = used
        self.budget = budget
        self.needed = needed
        super().__init__(
            f"Budget exceeded for {vendor_id}: {used}/{budget} credits used, "
            f"a call needs {needed}"
        )


class VendorDisabledError(Exception):
    """The vendor's kill switch is off (vendors.enabled = false).

    Checked on every reservation, so flipping it stops the very next live call,
    even mid-run. The runner aborts the run, like BudgetExceededError.
    """

    def __init__(self, vendor_id: str):
        self.vendor_id = vendor_id
        super().__init__(f"Vendor {vendor_id} is disabled")


async def credits_used(db: AsyncSession, vendor: Vendor) -> int:
    """Credits of this vendor's counted entries in its current budget period."""
    # coalesce: SUM over zero rows is NULL, not 0.
    query = select(func.coalesce(func.sum(LedgerEntry.credits), 0)).where(
        LedgerEntry.vendor_id == vendor.id,
        LedgerEntry.state.in_(COUNTED_STATES),
    )
    if vendor.budget_period == BudgetPeriod.MONTHLY:
        # Calendar month, UTC. (Tavily resets on the billing date; the budget
        # margin absorbs the difference, LedgerEntry.md §7.)
        month_start = datetime.now(UTC).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        query = query.where(LedgerEntry.created_at >= month_start)
    # TOTAL: every entry ever counts.
    return (await db.execute(query)).scalar_one()


async def reserve_credit(
    db: AsyncSession,
    vendor_id: str,
    trial_id: UUID,
    attempt: int = 1,
) -> LedgerEntry:
    """Reserve credits (vendor.credits_per_call) for one live vendor call.

    Checks the vendor's budget and creates a 'reserved' ledger entry.
    The check and insert are atomic: the vendor row is locked with
    SELECT ... FOR NO KEY UPDATE until the caller's transaction commits.

    Args:
        db: Database session (caller manages the transaction)
        vendor_id: Which vendor (e.g., "tavily")
        trial_id: The trial that will make this call
        attempt: Which attempt of the trial. UNIQUE (trial_id, attempt) makes
            reserving twice for the same attempt impossible.

    Returns:
        The created LedgerEntry (state='reserved')

    Raises:
        VendorDisabledError: if the vendor's kill switch is off
        BudgetExceededError: if the vendor's budget is exhausted

    Why the lock:
        Without it, two concurrent reservations could both check the budget,
        both see "999/1000 used", and both reserve — resulting in 1001/1000.
        The lock serializes budget checks for the same vendor.

    Why lock the vendor row (not ledger_entries):
        Row locks on vendor_id='tavily' only block other tavily checks.
        A table lock would block Exa and Serper too.

    Why FOR NO KEY UPDATE, not FOR UPDATE:
        Two reservations still block each other. But inserting a cassette takes
        a FOR KEY SHARE lock on its vendor row (the foreign key), and FOR
        UPDATE would block that: one worker saving a result and another
        reserving would wait on each other, and could even deadlock.
    """
    # Step 1: Lock the vendor row and load enabled + budget. populate_existing:
    # re-read the row from the DB even if this session already holds a copy,
    # so a kill switch or budget change committed a moment ago is seen.
    vendor = await db.get(
        Vendor, vendor_id, with_for_update={"key_share": True}, populate_existing=True
    )

    if vendor is None:
        raise ValueError(f"Vendor '{vendor_id}' not found")

    # Step 2: Kill switch
    if not vendor.enabled:
        raise VendorDisabledError(vendor_id)

    # Step 3: Count what this period has used, and check the budget
    used = await credits_used(db, vendor)
    if used + vendor.credits_per_call > vendor.budget_credits:
        raise BudgetExceededError(
            vendor_id, used, vendor.budget_credits, vendor.credits_per_call
        )

    # Step 4: Create the reservation
    entry = LedgerEntry(
        vendor_id=vendor_id,
        trial_id=trial_id,
        attempt=attempt,
        state=LedgerState.RESERVED,
        credits=vendor.credits_per_call,  # snapshot: a later price change can't alter it
    )
    db.add(entry)
    await db.flush()  # Get the entry.id back

    return entry


async def settle_credit(
    db: AsyncSession,
    trial_id: UUID,
    state: LedgerState,
    attempt: int = 1,
) -> LedgerEntry:
    """Settle a reserved credit after the live call completes.

    Updates the ledger entry's state to 'settled', 'released', or 'uncertain'.
    Use settlement_state() to choose it from the call's outcome.

    Args:
        db: Database session
        trial_id: The trial whose credit to settle
        state: One of 'settled', 'released', 'uncertain'
            - 'settled': the vendor answered and charged (2xx)
            - 'released': provably not charged (never sent, or rejected 4xx)
            - 'uncertain': can't know (5xx, read timeout, dropped connection)
        attempt: Which attempt of the trial made the call

    Returns:
        The updated LedgerEntry

    Raises:
        ValueError: if no reservation exists for this trial, or state is RESERVED
    """
    if state == LedgerState.RESERVED:
        raise ValueError("settle_credit needs a final state, not RESERVED")
    query = select(LedgerEntry).where(
        LedgerEntry.trial_id == trial_id, LedgerEntry.attempt == attempt
    )
    result = await db.execute(query)
    entry = result.scalar_one_or_none()

    if entry is None:
        raise ValueError(f"No ledger entry found for trial {trial_id}, attempt {attempt}")

    entry.state = state
    entry.resolved_at = datetime.now(UTC)

    await db.flush()
    return entry


async def mark_uncertain(db: AsyncSession, trial_id: UUID, attempt: int) -> None:
    """A worker died (or crashed) holding this reservation: did it make the call?

    We can't know, so the credit stays counted. Does nothing if the entry is
    already resolved, or if there is none (replay never touches the ledger).
    """
    await db.execute(
        update(LedgerEntry)
        .where(
            LedgerEntry.trial_id == trial_id,
            LedgerEntry.attempt == attempt,
            LedgerEntry.state == LedgerState.RESERVED,
        )
        .values(state=LedgerState.UNCERTAIN, resolved_at=func.now())
    )


def settlement_state(result: ExecuteResult) -> LedgerState:
    """Which final state a live call's ledger entry gets (LedgerEntry.md §4).

    The line between RELEASED and UNCERTAIN: did the request leave our machine?
    - never sent (connect error / connect timeout)  → RELEASED
    - sent, no answer (read timeout, dropped)       → UNCERTAIN
    - 2xx                                           → SETTLED (even if it won't parse)
    - 4xx: rejected before any search was done      → RELEASED
    - 5xx: the vendor may have done the work        → UNCERTAIN
    """
    if result.cassette is None:
        return LedgerState.UNCERTAIN if result.request_sent else LedgerState.RELEASED
    code = result.cassette.status_code
    if code < 400:
        return LedgerState.SETTLED
    if code < 500:
        # Assumption to verify per vendor (LedgerEntry.md §4): 4xx isn't charged.
        return LedgerState.RELEASED
    return LedgerState.UNCERTAIN
