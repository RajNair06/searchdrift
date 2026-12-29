"""`--json` prints exactly what the matching API endpoint returns.

The async command bodies are called directly (`__wrapped__`, under the
asyncio.run wrapper) with `_db` pointed at the test's rolled-back session,
so CLI and API read the same uncommitted rows.
"""

import json
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal

import pytest
from test_api import _body, client  # noqa: F401  (client is a fixture)
from test_runner import _gold_set, _vendors
from typer.testing import CliRunner

from searchdrift import cli
from searchdrift.report import Metric
from searchdrift.starter import write_starter_files


@pytest.fixture
def cli_db(db, monkeypatch):
    @asynccontextmanager
    async def test_db():
        yield db

    monkeypatch.setattr(cli, "_db", test_db)


async def _cli_json(capsys, command, *args, **kwargs):
    """Run one command's async body with --json; return (parsed stdout, exit code)."""
    code = await command.__wrapped__(*args, as_json=True, **kwargs)
    return json.loads(capsys.readouterr().out), code


async def _run(db, client, version: int) -> str:  # noqa: F811
    await _vendors(db, "tavily", usd_per_call="0.01")
    await _gold_set(db, version)
    return (await client.post("/runs", json=_body(version))).json()["id"]


async def test_run_commands_match_the_api(db, client, cli_db, capsys):  # noqa: F811
    run_id = await _run(db, client, 77950)
    rid = uuid.UUID(run_id)

    report, _ = await _cli_json(capsys, cli.run_report, rid)
    show, _ = await _cli_json(capsys, cli.run_show, rid)
    pairs, _ = await _cli_json(
        capsys, cli.run_compare_vendors, rid, metric=Metric.hit_at_1, unit=None
    )
    pooled, _ = await _cli_json(capsys, cli.run_pooled, rid)
    compare, code = await _cli_json(capsys, cli.run_compare, rid, rid)

    assert report == (await client.get(f"/runs/{run_id}/report")).json()
    assert show == (await client.get(f"/runs/{run_id}")).json()
    assert (
        pairs
        == (
            await client.get(f"/runs/{run_id}/vendor-comparison", params={"metric": "hit_at_1"})
        ).json()
    )
    assert pooled == (await client.get(f"/runs/{run_id}/pooled-recall")).json()
    assert compare == (await client.get(f"/runs/{run_id}/compare/{run_id}")).json()
    assert code == 0  # nothing scored yet: nothing differs


async def test_estimate_and_vendors_match_the_api(db, client, cli_db, capsys):  # noqa: F811
    await _vendors(db, "tavily", usd_per_call="0.01")
    await _gold_set(db, 77951)

    estimate, _ = await _cli_json(
        capsys, cli.run_estimate, goldset=77951, vendors="tavily", k=5, repeats=1
    )
    vendors, _ = await _cli_json(capsys, cli.vendors_list)

    api = await client.post("/runs/estimate", json={"goldset": 77951, "vendors": ["tavily"]})
    assert estimate == api.json()
    assert Decimal(estimate["total_usd"]) == Decimal("0.02")  # a string: exact, as in the API
    assert vendors == (await client.get("/vendors")).json()


async def test_run_list_json_is_a_list(db, client, cli_db, capsys):  # noqa: F811
    run_id = await _run(db, client, 77952)

    rows, _ = await _cli_json(capsys, cli.run_list, limit=100, mode=None, status=None)

    assert any(r["id"] == run_id for r in rows)


def test_goldset_check_json(tmp_path):
    write_starter_files(tmp_path)

    ok = CliRunner().invoke(cli.app, ["goldset", "check", str(tmp_path / "goldset.yaml"), "--json"])

    summary = json.loads(ok.stdout)
    assert ok.exit_code == 0
    assert (summary["valid"], summary["questions"], len(summary["unverified"])) == (True, 2, 2)


def test_json_errors_go_to_stderr_only(tmp_path):
    (tmp_path / "bad.yaml").write_text("version: 1\ndescription: x\nquestions: []\n")

    bad = CliRunner().invoke(cli.app, ["goldset", "check", str(tmp_path / "bad.yaml"), "--json"])

    # A script reading stdout never gets half a document: nothing, and exit 1.
    assert bad.exit_code == 1 and bad.stdout == "" and "Error" in bad.stderr
