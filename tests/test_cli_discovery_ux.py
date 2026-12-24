"""Human CLI output and round trips through the actual command parser."""

import json
import shlex

import pytest
from typer.testing import CliRunner

from mdf.cli.main import app
from mdf.core.backend_client import ApiResult

runner = CliRunner()


class Catalog:
    def __init__(self):
        self.calls = []
        self.total = 25

    def close(self):
        pass

    def search(self, query, **kwargs):
        self.calls.append((query, kwargs))
        hit = {"title": "Measured [Li] transport", "publication_year": 2020, "source_id": "li_1"}
        return ApiResult({
            "query": query, "total": self.total,
            "results": [hit] if kwargs["offset"] < self.total else [],
            "facets": {"Year": [{"value": 2020, "count": 1}]},
        }, status_code=200)

    def get_card(self, source_id, version=None):
        return ApiResult({"card": {"source_id": source_id, "version": version, "title": "Title"}}, status_code=200)

    def dataset_files(self, source_id, track=None):
        return {"success": True, "files": []}


@pytest.fixture
def catalog(monkeypatch):
    client = Catalog()
    monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **kwargs: client)
    return client


def hint(output, label):
    line = next(line for line in output.splitlines() if line.startswith(label))
    return shlex.split(line[len(label):])


def test_next_page_round_trip(catalog):
    args = ["search", "Ward's [Li] sample", "--limit", "1", "--service", "staging",
            "--author", "Ward, Logan", "--author", "Someone, Else", "--year", "2020",
            "--sort", "newest", "--brief"]
    result = runner.invoke(app, [*args, "--token", "never-print"], env={"COLUMNS": "54"})
    assert result.exit_code == 0, result.output
    assert "Showing 1–1" in result.stdout and "Measured [Li] transport" in result.stdout
    assert "Facets" not in result.stdout and "never-print" not in result.stdout
    command = hint(result.stdout, "Next page")
    assert command[:2] == ["mdf", "search"]
    assert "--brief" in command and command[-2:] == ["--service", "staging"]
    assert runner.invoke(app, command[1:]).exit_code == 0
    query, options = catalog.calls[0]
    assert catalog.calls[1] == (query, dict(options, offset=1))


def test_out_of_range_page_keeps_the_query(catalog):
    result = runner.invoke(app, ["search", "Li ion", "--offset", "50", "--year", "2020"])
    assert "No results at offset 50" in result.stdout
    assert "No results found" not in result.stdout
    assert runner.invoke(app, hint(result.stdout, "First page")[1:]).exit_code == 0
    assert catalog.calls[-1][1]["offset"] == 0
    assert catalog.calls[-1][1]["year"] == ["2020"]


@pytest.mark.parametrize("offset", ["-1", "9999"])
def test_invalid_window_returns_validation_before_network(catalog, offset):
    result = runner.invoke(app, ["search", "--offset", offset, "--json"])
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["kind"] == "validation"
    assert not catalog.calls


def test_final_page_hint_fits_backend_window(catalog):
    catalog.total = 20000
    result = runner.invoke(app, ["search", "--offset", "9998", "--limit", "2"])
    command = hint(result.stdout, "Next page")
    assert command[-4:] == ["--limit", "1", "--offset", "9999"]
    assert "Next page" not in runner.invoke(app, command[1:]).stdout


def test_versioned_record_actions_and_unversioned_preview(catalog):
    result = runner.invoke(app, ["show", "li_1", "--version", "1.3", "--service", "prod", "--files"])
    assert result.exit_code == 0, result.output
    assert "latest visible publication" in result.stdout
    assert hint(result.stdout, "Cite") == ["mdf", "cite", "li_1", "--version", "1.3", "--service", "prod"]
    assert hint(result.stdout, "Plan") == ["mdf", "clone", "li_1", "--plan", "--version", "1.3", "--service", "prod"]


def test_dry_run_sets_expectations_before_payload(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MDF_API_URL", raising=False)
    (tmp_path / "data.csv").write_text("x,y\n1,2\n")
    args = ["publish", "data.csv", "--title", "My study", "--author", "Doe, Jane", "--service", "staging"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert result.stdout.index("Nothing uploaded") < result.stdout.index("10.23677") < result.stdout.index('"title"')
    assert "Ready to publish" not in result.stdout
    assert "mdf check" in result.stdout
    payload = json.loads(runner.invoke(app, [*args, "--json"]).stdout)
    assert payload["dry_run"] and payload["payload"]["title"] == "My study"
