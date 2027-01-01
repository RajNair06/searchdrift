"""`searchdrift` command line: a thin front door over pipeline.py.

Each command parses its options, opens the database, calls the pipeline and
prints. No logic of its own: the API calls the same functions.

    searchdrift --help
    searchdrift benchmark --vendors tavily,exa --repeats 1
"""

import asyncio
import logging
import signal
import time
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from decimal import Decimal
from functools import wraps
from pathlib import Path
from typing import Annotated

import typer
import yaml
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from searchdrift import pipeline
from searchdrift.config import get_settings
from searchdrift.db import open_database, upgrade_database
from searchdrift.enums import RunMode, RunStatus, ScoringUnit
from searchdrift.gold import load_gold_file
from searchdrift.gold_store import FreezeValidationError, GoldSetFrozenError
from searchdrift.ledger import BudgetExceededError
from searchdrift.pooled import (
    build_pools,
    labelled,
    pooled_recall,
    pooled_text,
    save_label,
    unlabeled,
)
from searchdrift.report import (
    Metric,
    compare_scores,
    compare_vendors,
    comparison_text,
    ranking_stability,
    report_text,
    stability_text,
    vendor_comparison_text,
)
from searchdrift.runner import RunError, new_worker_id, trial_counts
from searchdrift.starter import write_starter_files
from searchdrift.vendors import adapter_ids
from searchdrift.views import compare_view, dump_json, estimate_view, report_view, vendor_views

app = typer.Typer(no_args_is_help=True, help="Benchmark search APIs against a frozen gold set.")
goldset_app = typer.Typer(no_args_is_help=True, help="Load, freeze and list gold sets.")
vendors_app = typer.Typer(no_args_is_help=True, help="Sync vendors.yaml; kill switch.")
run_app = typer.Typer(no_args_is_help=True, help="List, estimate, execute, replay, inspect runs.")
db_app = typer.Typer(no_args_is_help=True, help="Create or update the database tables.")
app.add_typer(db_app, name="db")
app.add_typer(goldset_app, name="goldset")
app.add_typer(vendors_app, name="vendors")
app.add_typer(run_app, name="run")

# Errors a user can cause and fix: print one line, exit 1. Anything else is
# a bug and keeps its full traceback.
USER_ERRORS = (
    RunError,
    ValidationError,
    FileNotFoundError,
    LookupError,
    GoldSetFrozenError,
    FreezeValidationError,
    BudgetExceededError,
    ValueError,
)


def command(fn: Callable[..., Awaitable[int | None]]) -> Callable[..., None]:
    """Run an async command function with asyncio; turn user errors into exit 1.

    Typer calls plain functions, so each async command is wrapped once here
    instead of writing asyncio.run() in every command.
    """

    @wraps(fn)
    def wrapper(*args, **kwargs) -> None:
        try:
            code = asyncio.run(fn(*args, **kwargs))
        except USER_ERRORS as exc:
            typer.secho(f"Error: {exc}", fg="red", err=True)
            raise typer.Exit(1) from None
        except OSError as exc:  # connection refused: Postgres (or Redis) isn't running
            typer.secho(
                f"Error: can't connect ({exc}). Is `docker compose up -d` running?",
                fg="red",
                err=True,
            )
            raise typer.Exit(1) from None
        if code:
            raise typer.Exit(code)

    return wrapper


@asynccontextmanager
async def _sessions() -> AsyncIterator[async_sessionmaker]:
    async with open_database(get_settings().database_url) as sessionmaker:
        yield sessionmaker


@asynccontextmanager
async def _db() -> AsyncIterator[AsyncSession]:
    async with _sessions() as sessionmaker, sessionmaker() as db:
        yield db


def _vendor_list(value: str | None) -> list[str] | None:
    return [v.strip() for v in value.split(",") if v.strip()] if value else None


# Shared option types (Annotated keeps the command signatures short).
GoldsetOpt = Annotated[
    int | None, typer.Option("--goldset", "-g", help="Gold set version (default: newest frozen)")
]
VendorsOpt = Annotated[
    str | None, typer.Option(help="Comma-separated vendor ids (default: every enabled vendor)")
]
KOpt = Annotated[int, typer.Option(help="Results per query (1-10)")]
RepeatsOpt = Annotated[int, typer.Option(help="Repeats per question and vendor")]
JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Print JSON instead of a table: the same shape as the HTTP API"),
]
IntentOpt = Annotated[str | None, typer.Option(help="Only questions with this intent")]
VendorsFileOpt = Annotated[
    str | None, typer.Option("--file", help="Vendors file (default: VENDORS_FILE or vendors.yaml)")
]


# ---------------------------------------------------------------------------
# goldset
# ---------------------------------------------------------------------------


NEXT_STEPS = """
Next:
  1. docker compose up -d               start Postgres (or set DATABASE_URL in .env)
  2. searchdrift db upgrade             create the tables
  3. cp .env.example .env               then add the API keys of your vendors
  4. edit vendors.yaml                  your vendors, prices and budgets
  5. edit goldset.yaml                  your questions and their right answers
                                        (or ask a coding agent: .claude/skills/searchdrift-goldset)
     searchdrift goldset check goldset.yaml
  6. searchdrift goldset load goldset.yaml --freeze
  7. searchdrift benchmark --max-usd 2  estimate, confirm, run live, report
  8. searchdrift run compare-vendors RUN_ID --metric hit_at_1
"""


@app.command("init")
def init(
    folder: Annotated[Path, typer.Argument(help="Where to write the files")] = Path("."),
    force: Annotated[bool, typer.Option(help="Overwrite files that exist")] = False,
) -> None:
    """Write starter files: vendors.yaml, goldset.yaml, .env.example, compose.yaml."""
    for name, written in write_starter_files(folder, force).items():
        typer.echo(f"  wrote {name}" if written else f"  kept  {name} (exists; --force overwrites)")
    typer.echo(NEXT_STEPS)


@db_app.command("upgrade")
def db_upgrade() -> None:
    """Create or update the tables in DATABASE_URL. Safe to run again."""
    try:
        upgrade_database()
    except OSError as exc:  # connection refused
        typer.secho(f"Error: can't connect ({exc}). Is Postgres running?", fg="red", err=True)
        raise typer.Exit(1) from None
    typer.echo("Database is up to date.")


@goldset_app.command("load")
@command
async def goldset_load(
    path: str,
    freeze: Annotated[bool, typer.Option(help="Validate, hash and freeze (one-way)")] = False,
) -> None:
    """Sync a gold-set YAML file into the database (draft), optionally freeze it."""
    async with _db() as db:
        gold_set = await pipeline.load_gold_set(db, path, freeze)
        await db.commit()  # one transaction: sync and freeze land together or not at all
    typer.echo(f"GoldSet v{gold_set.version}: {gold_set.status}")
    if gold_set.content_hash:
        typer.echo(f"content_hash = {gold_set.content_hash}")


@goldset_app.command("check")
def goldset_check(path: str, as_json: JsonOpt = False) -> None:
    """Validate a gold-set YAML file. No database needed: safe to run in a loop."""
    try:
        gold = load_gold_file(path)
    except (ValidationError, FileNotFoundError, yaml.YAMLError) as exc:
        typer.secho(f"Error: {exc}", fg="red", err=True)
        raise typer.Exit(1) from None
    units = Counter(q.scoring_unit.value for q in gold.questions)
    # Originals only: a rephrasing is not one more question of its intent.
    intents = Counter(q.intent for q in gold.questions if q.intent and not q.variant_of)
    variants = sum(1 for q in gold.questions if q.variant_of)
    waiting = gold.unverified_keys()
    if as_json:
        summary = {
            "path": path,
            "valid": True,
            "version": gold.version,
            "questions": len(gold.questions),
            "entity_questions": units["entities"],
            "url_questions": units["urls"],
            "intents": dict(intents),
            "variants": variants,
            "unverified": waiting,  # freezing refuses the file until this is empty
        }
        typer.echo(dump_json(summary))
        return
    typer.echo(
        f"{path}: valid. v{gold.version}, {len(gold.questions)} questions "
        f"({units['entities']} entities, {units['urls']} urls)."
    )
    if intents:
        typer.echo("Intents: " + ", ".join(f"{name} {n}" for name, n in sorted(intents.items())))
    if variants:
        typer.echo(f"{variants} of the questions are rephrasings (variant_of).")
    if waiting:
        typer.echo(f"{len(waiting)} still UNVERIFIED (freezing refuses them): {', '.join(waiting)}")


@goldset_app.command("list")
@command
async def goldset_list(as_json: JsonOpt = False) -> None:
    """List gold sets with their status and question count."""
    async with _db() as db:
        rows = await pipeline.list_gold_sets(db)
    if as_json:
        typer.echo(dump_json(rows))
        return
    typer.echo(f"{'version':>7} {'status':<7} {'questions':>9}  description")
    for g in rows:
        typer.echo(f"{g.version:>7} {g.status:<7} {g.questions:>9}  {g.description.strip()[:60]}")


# ---------------------------------------------------------------------------
# vendors
# ---------------------------------------------------------------------------


@vendors_app.command("sync")
@command
async def vendors_sync(file: VendorsFileOpt = None) -> None:
    """Make the vendor rows match vendors.yaml (cost, budget, rate limit)."""
    path = file or get_settings().vendors_file
    async with _db() as db:
        result = await pipeline.sync_vendor_file(db, path)
        await db.commit()
    typer.echo(
        f"Synced {path}: created {result.created or '-'}, updated {result.updated or '-'}, "
        f"disabled {result.disabled or '-'}"
    )


@vendors_app.command("list")
@command
async def vendors_list(as_json: JsonOpt = False) -> None:
    """Every vendor: cost, budget, credits used and left, rate limit."""
    async with _db() as db:
        rows = await pipeline.list_vendors(db)
    if as_json:
        typer.echo(dump_json(vendor_views(rows)))
        return
    typer.echo(
        f"{'vendor':<10} {'on':<3} {'cr/call':>7} {'$/call':>9} {'budget':>7} "
        f"{'period':<8} {'used':>6} {'left':>6} {'rate/min':>8}"
    )
    for v in rows:
        usd = "-" if v.usd_per_call is None else f"{v.usd_per_call:.4f}"
        typer.echo(
            f"{v.id:<10} {'yes' if v.enabled else 'no':<3} {v.credits_per_call:>7} {usd:>9} "
            f"{v.budget_credits:>7} {v.budget_period:<8} {v.credits_used:>6} "
            f"{v.credits_left:>6} {v.rate_limit_per_min:>8}"
        )


@vendors_app.command("disable")
@command
async def vendors_disable(vendor_id: str) -> None:
    """Kill switch: stop a vendor's live calls now, even mid-run."""
    async with _db() as db:
        await pipeline.set_vendor_enabled(db, vendor_id, False)
        await db.commit()
    typer.echo(f"{vendor_id} disabled (until the next `vendors sync`)")


@vendors_app.command("enable")
@command
async def vendors_enable(vendor_id: str) -> None:
    """Undo the kill switch."""
    async with _db() as db:
        await pipeline.set_vendor_enabled(db, vendor_id, True)
        await db.commit()
    typer.echo(f"{vendor_id} enabled")


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def _print_estimate(estimate: pipeline.RunEstimate) -> None:
    typer.echo(
        f"GoldSet v{estimate.gold_set_version}: "
        f"{estimate.questions} questions × {estimate.repeats} repeat(s)"
    )
    typer.echo(f"{'vendor':<10} {'calls':>6} {'credits':>8} {'left':>7} {'USD':>9} {'min.time':>9}")
    for v in estimate.vendors:
        usd = "-" if v.usd is None else f"{v.usd:.2f}"
        flag = "  ← over budget" if v.credits > v.credits_left else ""
        typer.echo(
            f"{v.vendor_id:<10} {v.calls:>6} {v.credits:>8} {v.credits_left:>7} {usd:>9} "
            f"{v.min_minutes:>7.0f} m{flag}"
        )
    total = estimate.total_usd
    typer.echo(
        f"Total ≈ ${'-' if total is None else f'{total:.2f}'} at list price; "
        f"≥ {estimate.min_minutes:.0f} min (rate limits) plus network time."
    )


@run_app.command("estimate")
@command
async def run_estimate(
    goldset: GoldsetOpt = None,
    vendors: VendorsOpt = None,
    k: KOpt = 5,
    repeats: RepeatsOpt = 1,
    as_json: JsonOpt = False,
) -> None:
    """What a live run would spend. Spends nothing."""
    request = pipeline.RunRequest(
        goldset=goldset, vendors=_vendor_list(vendors), k=k, repeats=repeats
    )
    async with _db() as db:
        gold_set, config = await pipeline.plan_live_run(db, request)
        estimate = await pipeline.estimate_run(db, gold_set, config)
    if as_json:
        typer.echo(dump_json(estimate_view(estimate)))
    else:
        _print_estimate(estimate)


@run_app.command("execute")
@command
async def run_execute(run_id: uuid.UUID) -> int:
    """Execute one run, or resume one that was interrupted. Live runs spend credits."""
    async with _sessions() as sessionmaker:
        return await _execute_with_progress(sessionmaker, run_id)


@run_app.command("list")
@command
async def run_list(
    limit: Annotated[int, typer.Option("--limit", "-n", min=1, help="How many runs")] = 20,
    mode: Annotated[RunMode | None, typer.Option(help="Only live or only replay runs")] = None,
    status: Annotated[RunStatus | None, typer.Option(help="Only runs with this status")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Past runs, newest first: find the RUN_ID the other commands need."""
    async with _db() as db:
        rows = await pipeline.list_runs(db, limit, mode, status)
    if as_json:
        typer.echo(dump_json(rows))  # [] when there are none: valid JSON, not a message
        return
    if not rows:
        typer.echo("No runs found.")
        return
    typer.echo(
        f"{'run id':<36}  {'created':<16} {'mode':<6} {'status':<9} {'gold':<5} {'reps':>4} "
        f"{'ok/trials':>9}  {'replay of':<9} vendors"
    )
    for r in rows:
        ok = f"{r.succeeded}/{r.trials}"
        source = str(r.replay_from_run_id)[:8] if r.replay_from_run_id else "-"
        created = f"{r.created_at.astimezone():%Y-%m-%d %H:%M}"  # the reader's own time zone
        typer.echo(
            f"{r.id}{'*' if r.needs_replay else ' '} {created} {r.mode:<6} {r.status:<9} "
            f"{f'v{r.gold_set_version}':<5} {r.repeats:>4} {ok:>9}  {source:<9} "
            f"{','.join(r.vendors)}"
        )
    if any(r.needs_replay for r in rows):
        typer.echo("* no ranking metrics (older grades): `run replay RUN_ID` adds them, free")


@run_app.command("show")
@command
async def run_show(run_id: uuid.UUID, as_json: JsonOpt = False) -> None:
    """A run's status, config and trial counts."""
    async with _db() as db:
        info = await pipeline.get_run(db, run_id)
    if as_json:
        typer.echo(dump_json(info))
        return
    typer.echo(
        f"Run {info.id}: {info.status} (GoldSet v{info.gold_set_version}, {info.code_version})"
    )
    typer.echo(f"config: {info.config}")
    typer.echo(f"trials: {info.trials}")
    if info.error:
        typer.echo(f"error: {info.error}")


@run_app.command("report")
@command
async def run_report(
    run_id: uuid.UUID, intent: IntentOpt = None, as_json: JsonOpt = False
) -> None:
    """Per-vendor quality, ranking, latency, text size, cost and failures of a run."""
    async with _db() as db:
        await pipeline.get_run(db, run_id)  # NotFoundError instead of an empty table
        if as_json:
            typer.echo(dump_json(await report_view(db, run_id, intent)))
        else:
            typer.echo(await report_text(db, run_id, intent))


@run_app.command("replay")
@command
async def run_replay(run_id: uuid.UUID) -> int:
    """Replay a run from its cassettes (free), report it, compare every score.

    Exit 1 if any score differs: expected only after a parser/scorer change.
    """
    async with _db() as db:
        return await _replay_report_compare(db, run_id)


@run_app.command("pooled")
@command
async def run_pooled(run_id: uuid.UUID, as_json: JsonOpt = False) -> None:
    """Pooled recall per vendor: credit for good pages the gold answer doesn't list."""
    async with _db() as db:
        await pipeline.get_run(db, run_id)
        report = pooled_recall(await build_pools(db, run_id))
    typer.echo(dump_json(report) if as_json else pooled_text(report, run_id))


async def _ask(question: str) -> str:
    """y, n, s or q. In a thread: typer.prompt blocks, and commands run in the event loop."""
    while True:
        answer = (await asyncio.to_thread(typer.prompt, question)).strip().lower()
        if answer in ("y", "n", "s", "q"):
            return answer
        typer.echo("Type y, n, s or q.")


def _label_positions(todo: list) -> list[str]:
    """'question 3/50 · page 2/4' for each (question, page) to label.

    todo is grouped question by question (unlabeled() keeps that order), so one
    count over the whole list read like hundreds of pages for one question.
    """
    per_question = Counter(q.key for q, _ in todo)
    order = list(per_question)  # first-seen order = the order they are asked
    seen: Counter = Counter()
    positions = []
    for q, _ in todo:
        seen[q.key] += 1
        positions.append(
            f"question {order.index(q.key) + 1}/{len(order)}"
            f" · page {seen[q.key]}/{per_question[q.key]}"
        )
    return positions


@app.command("label")
@command
async def label(
    run_id: uuid.UUID,
    question: Annotated[str | None, typer.Option(help="Only this question key")] = None,
    review: Annotated[
        bool, typer.Option("--review", help="Go through your saved labels and correct them")
    ] = False,
) -> None:
    """Judge the pages of a run's URL questions: is each one a right answer?

    Each answer is saved at once: stop with q (or Ctrl-C) and continue later.
    A page is judged once per question, for every run: a label corrected with
    --review changes the pooled recall of every run that has the page.
    """
    pick = labelled if review else unlabeled
    async with _db() as db:
        await pipeline.get_run(db, run_id)
        todo = [
            (q, p) for q, p in pick(await build_pools(db, run_id)) if question in (None, q.key)
        ]
        if not todo and review:
            typer.echo(f"No labels to review. Start with: searchdrift label {run_id}")
            return
        if not todo:
            typer.echo(f"Nothing to label. Results: searchdrift run pooled {run_id}")
            return
        saved = 0
        for i, ((q, page), where) in enumerate(zip(todo, _label_positions(todo), strict=True), 1):
            gold = ", ".join(item["url"] for item in q.gold)
            left = len(todo) - i + 1
            typer.echo(
                f"\n[{where} ({left} left)] {q.text}  ({q.key})\n"
                f"  gold:  {gold}\n"
                f"  page:  {page.shown_url}\n"
                f"  title: {page.title}\n"
                f"  text:  {page.text}\n"
                f"  from:  {', '.join(page.vendors)}"
                + (f"\n  now:   {'right' if page.relevant else 'wrong'}" if review else "")
            )
            skip = "keep" if review else "skip"
            answer = await _ask(f"Right answer? y = yes, n = no, s = {skip}, q = quit")
            if answer == "q":
                break
            if answer == "s":
                continue
            if page.relevant is (answer == "y"):
                continue  # same verdict: labeled_at stays the time of the last change
            await save_label(db, q.question_id, page.url, answer == "y")
            await db.commit()  # one by one: quitting never loses an answer
            saved += 1
    done = "changed" if review else "saved"
    typer.echo(f"\n{saved} labels {done}. Results: searchdrift run pooled {run_id}")


@run_app.command("compare-vendors")
@command
async def run_compare_vendors(
    run_id: uuid.UUID,
    metric: Annotated[
        Metric, typer.Option(help="The ONE metric to test; choose it first")
    ] = Metric.f1,
    unit: Annotated[ScoringUnit | None, typer.Option(help="Only this question type")] = None,
    intent: IntentOpt = None,
    as_json: JsonOpt = False,
) -> None:
    """Is vendor A better than B on the same questions? Every pair, one metric."""
    async with _db() as db:
        await pipeline.get_run(db, run_id)
        rows = await compare_vendors(db, run_id, metric, unit, intent)
    typer.echo(dump_json(rows) if as_json else vendor_comparison_text(rows, metric, unit, intent))


@run_app.command("compare")
@command
async def run_compare(run_a: uuid.UUID, run_b: uuid.UUID, as_json: JsonOpt = False) -> int:
    """Compare two runs' scores trial by trial (exact), and the pages they returned.

    Exit 1 if any score differs, also with --json.
    """
    async with _db() as db:
        if as_json:
            view = await compare_view(db, run_a, run_b)
            typer.echo(dump_json(view))
            return 1 if (view.different or view.only_in_a or view.only_in_b) else 0
        result = await compare_scores(db, run_a, run_b)
        stability = await ranking_stability(db, run_a, run_b)
    typer.echo(comparison_text(result, "A", "B"))
    if stability:
        typer.echo("\n" + stability_text(stability, "Same pages in A and B (1 = identical):"))
    return 1 if (result.different or result.only_in_a or result.only_in_b) else 0


async def _replay_report_compare(db: AsyncSession, run_id: uuid.UUID) -> int:
    replay, result = await pipeline.replay_and_compare(db, run_id)
    typer.echo(f"\nReplay run {replay.id} of {run_id}: {replay.status}\n")
    typer.echo(await report_text(db, replay.id))
    typer.echo("\nCompared with the source run: " + comparison_text(result, "source", "replay"))
    return 1 if (result.different or result.only_in_a or result.only_in_b) else 0


async def _execute_with_progress(sessionmaker: async_sessionmaker, run_id: uuid.UUID) -> int:
    async with sessionmaker() as db:
        total = sum((await trial_counts(db, run_id)).values())
        progress = asyncio.create_task(_show_progress(sessionmaker, run_id, total))
        try:
            counts = await pipeline.execute(db, run_id, get_settings())
        finally:
            progress.cancel()
        typer.echo(f"Run {run_id} finished: {dict(counts)}")
        info = await pipeline.get_run(db, run_id)
        if info.error:
            typer.secho(f"Run failed: {info.error}", fg="red")
            return 1
        return 0


async def _show_progress(sessionmaker: async_sessionmaker, run_id: uuid.UUID, total: int) -> None:
    """Print trial counts every 15 s, on its OWN session (the runner's is busy)."""
    start = time.monotonic()
    while True:
        await asyncio.sleep(15)
        async with sessionmaker() as db:
            counts = await trial_counts(db, run_id)
        done = total - counts.get("pending", 0) - counts.get("running", 0)
        typer.echo(f"  [{time.monotonic() - start:5.0f}s] {done}/{total} trials done")


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------


@app.command()
@command
async def worker() -> None:
    """Execute trials of ANY pending or running run, until Ctrl-C.

    ⚠️ Live runs spend credits. With REDIS_URL set, start as many workers as
    you like; without it, only one can run.

    Ctrl-C (or SIGTERM) finishes the current trial first; a second one stops
    at once, and the trial is taken over when its lease expires.
    """
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per request otherwise
    settings = get_settings()
    # Vendors without a key are left out; a live run that needs one is failed
    # with a clear message before it spends anything.
    vendor_ids = [v for v in adapter_ids() if settings.has_api_key(v)]
    worker_id = new_worker_id()
    typer.echo(f"Worker {worker_id}; API keys for: {', '.join(vendor_ids) or 'none'}")
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)

    def request_stop() -> None:
        typer.echo("Stopping after the current trial")
        stop.set()
        for sig in signals:
            loop.remove_signal_handler(sig)  # back to normal: the next one kills

    for sig in signals:
        loop.add_signal_handler(sig, request_stop)
    async with _sessions() as sessionmaker:
        await pipeline.work(sessionmaker, settings, worker_id, vendor_ids, stop)
    typer.echo("Stopped")


# ---------------------------------------------------------------------------
# benchmark: the whole pipeline
# ---------------------------------------------------------------------------


@app.command()
@command
async def benchmark(
    goldset: GoldsetOpt = None,
    vendors: VendorsOpt = None,
    k: KOpt = 5,
    repeats: RepeatsOpt = 1,
    file: VendorsFileOpt = None,
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask; needs --max-usd")] = False,
    # float here (Typer has no Decimal type); converted to Decimal below.
    max_usd: Annotated[
        float | None, typer.Option(help="Refuse if the estimate is above this (USD)")
    ] = None,
) -> int:
    """Live benchmark: sync vendors → estimate → confirm → run → report → replay → compare.

    ⚠️ Spends real credits after confirmation.
    """
    if yes and max_usd is None:
        # Without a person to say "yes", a stated limit is the only guard.
        raise typer.BadParameter("--yes needs --max-usd")
    request = pipeline.RunRequest(
        goldset=goldset, vendors=_vendor_list(vendors), k=k, repeats=repeats
    )
    path = file or get_settings().vendors_file

    async with _sessions() as sessionmaker:
        async with sessionmaker() as db:
            # 1. vendors.yaml → rows, so the estimate and the ledger use YOUR numbers.
            synced = await pipeline.sync_vendor_file(db, path)
            await db.commit()
            typer.echo(f"Vendors synced from {path} (updated: {synced.updated or '-'})\n")

            # 2. Estimate. Nothing is spent before the confirmation.
            gold_set, config = await pipeline.plan_live_run(db, request)
            estimate = await pipeline.estimate_run(db, gold_set, config)
            _print_estimate(estimate)
            if estimate.over_budget:
                typer.secho(f"Over budget: {', '.join(estimate.over_budget)}", fg="red")
                return 1
            await db.rollback()  # end the read transaction before waiting for a person
            # A missing key fails here, before anyone says "yes" and before a run
            # exists: a pending run left behind would be picked up by any worker.
            for vendor_id in config.vendors:
                get_settings().api_key(vendor_id)
            if not yes:
                answer = await asyncio.to_thread(
                    typer.prompt, '\nType "yes" to spend these credits', default="no"
                )
                if answer.strip() != "yes":
                    typer.echo("Nothing spent.")
                    return 0

            # 3. Create (budget pre-check + max_usd), then execute.
            limit = None if max_usd is None else Decimal(str(max_usd))
            run, _ = await pipeline.create_live_run(db, request, max_usd=limit)
            await db.commit()
            run_id = run.id
            typer.echo(f"\nLive run {run_id} ({run.code_version})")

        if await _execute_with_progress(sessionmaker, run_id):
            return 1
        async with sessionmaker() as db:
            typer.echo("\n" + await report_text(db, run_id))
            # 4. Replay right away: proves the recordings reproduce the scores.
            return await _replay_report_compare(db, run_id)


if __name__ == "__main__":
    app()
