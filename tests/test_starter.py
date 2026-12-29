"""searchdrift init: the starter files must be valid, and never clobber edits."""

import yaml
from typer.testing import CliRunner

from searchdrift.cli import app
from searchdrift.config import Settings
from searchdrift.gold import load_gold_file
from searchdrift.starter import FILES, TEMPLATES, write_starter_files
from searchdrift.vendor_config import load_vendor_file


def test_templates_are_valid(tmp_path):
    write_starter_files(tmp_path)

    gold = load_gold_file(tmp_path / "goldset.yaml")
    assert {q.scoring_unit for q in gold.questions} == {"entities", "urls"}  # one example each
    # Freezing refuses UNVERIFIED: the examples can't become a real gold set unchecked.
    assert all("UNVERIFIED" in q.verification for q in gold.questions)

    vendors = load_vendor_file(tmp_path / "vendors.yaml")
    assert {v.id for v in vendors.vendors} == {"tavily", "exa", "serper", "firecrawl"}

    # The compose Postgres, .env.example and the built-in default all agree.
    default_url = Settings.model_fields["database_url"].default
    assert f"DATABASE_URL={default_url}" in (tmp_path / ".env.example").read_text()
    compose = yaml.safe_load((tmp_path / "compose.yaml").read_text())
    assert compose["services"]["postgres"]["ports"] == ["127.0.0.1:15432:5432"]
    assert ":15432/" in default_url


def test_existing_files_are_kept_unless_forced(tmp_path):
    (tmp_path / "goldset.yaml").write_text("my edited gold set")

    written = write_starter_files(tmp_path)

    assert written == {name: name != "goldset.yaml" for name in FILES}
    assert (tmp_path / "goldset.yaml").read_text() == "my edited gold set"
    assert write_starter_files(tmp_path, force=True)["goldset.yaml"]
    assert (tmp_path / "goldset.yaml").read_text() == (TEMPLATES / "goldset.yaml").read_text()


def test_cli_init(tmp_path):
    result = CliRunner().invoke(app, ["init", str(tmp_path / "new")])

    assert result.exit_code == 0
    assert "wrote .env.example" in result.output and "searchdrift db upgrade" in result.output
    assert sorted(p.name for p in (tmp_path / "new").iterdir()) == sorted(FILES)
