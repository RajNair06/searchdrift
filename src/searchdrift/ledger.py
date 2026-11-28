"""Credit ledger: budget checking, reservation, and settlement.

Every live vendor call goes through this module:
1. Reserve a credit BEFORE the call (check budget + insert entry)
2. Settle the credit AFTER the call (mark as settled, released, or uncertain)

The reservation is atomic: the budget check and the insert happen in the same
database transaction, with a row-level lock on the vendor. This prevents two
concurrent calls from both seeing "1 remaining" and both reserving.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from searchdrift.models import LedgerEntry, Vendor


class BudgetExceededError(Exception):
    """Raised when a vendor's credit budget is exhausted.

    The runner catches this and sets the trial status to 'skipped'.
    """

    def __init__(self, vendor_id: str, used: int, budget: int):
        self.vendor_id = vendor_id
        self.used = used
        self.budget = budget
        super().__init__(
            f"Budget exceeded for {vendor_id}: {used}/{budget} credits used"
        )


async def reserve_credit(
    db: AsyncSession,
    vendor_id: str,
    trial_id: UUID,
) -> LedgerEntry:
    """Reserve one credit for a live vendor call.

    Checks the vendor's budget and creates a 'reserved' ledger entry.
    The check and insert are atomic: the vendor row is locked with
    SELECT ... FOR UPDATE until the caller's transaction commits.

    Args:
        db: Database session (caller manages the transaction)
        vendor_id: Which vendor (e.g., "tavily")
        trial_id: The trial that will make this call

    Returns:
        The created LedgerEntry (state='reserved')

    Raises:
        BudgetExceededError: if the vendor's budget is exhausted

    Why the FOR UPDATE lock:
        Without it, two concurrent reservations could both check the budget,
        both see "999/1000 used", and both reserve — resulting in 1001/1000.
        The lock serializes budget checks for the same vendor.

    Why lock the vendor row (not ledger_entries):
        Row locks on vendor_id='tavily' only block other tavily checks.
        A table lock would block Exa and Serper too.
    """
    # Step 1: Lock the vendor row and load budget info
    vendor = await db.get(Vendor, vendor_id, with_for_update=True)

    if vendor is None:
        raise ValueError(f"Vendor '{vendor_id}' not found")

    # Step 2: Calculate the period start based on budget_period
    if vendor.budget_period == "monthly":
        now = datetime.now(UTC)
        period_start = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
    else:
        # "total" — count all entries ever
        period_start = None

    # Step 3: Count entries in the current period
    query = select(func.count()).select_from(LedgerEntry).where(
        LedgerEntry.vendor_id == vendor_id,
        # Count reserved, settled, and uncertain (all count as spent)
        LedgerEntry.state.in_(["reserved", "settled", "uncertain"]),
    )

    if period_start is not None:
        query = query.where(LedgerEntry.created_at >= period_start)

    result = await db.execute(query)
    used = result.scalar_one()

    # Step 4: Check budget
    if used >= vendor.budget_calls:
        raise BudgetExceededError(vendor_id, used, vendor.budget_calls)

    # Step 5: Create the reservation
    entry = LedgerEntry(
        vendor_id=vendor_id,
        trial_id=trial_id,
        state="reserved",
    )
    db.add(entry)
    await db.flush()  # Get the entry.id back

    return entry


async def settle_credit(
    db: AsyncSession,
    trial_id: UUID,
    state: str,
) -> LedgerEntry:
    """Settle a reserved credit after the live call completes.

    Updates the ledger entry's state to 'settled', 'released', or 'uncertain'.

    Args:
        db: Database session
        trial_id: The trial whose credit to settle
        state: One of 'settled', 'released', 'uncertain'
            - 'settled': the call completed (success or failure)
            - 'released': the call was never made (e.g., cassette replay)
            - 'uncertain': the call timed out (we don't know if the vendor charged us)

    Returns:
        The updated LedgerEntry

    Raises:
        ValueError: if no reservation exists for this trial
    """
    query = select(LedgerEntry).where(LedgerEntry.trial_id == trial_id)
    result = await db.execute(query)
    entry = result.scalar_one_or_none()

    if entry is None:
        raise ValueError(f"No ledger entry found for trial {trial_id}")

    entry.state = state
    entry.resolved_at = datetime.now(UTC)

    await db.flush()
    return entry
