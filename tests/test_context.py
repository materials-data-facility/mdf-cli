"""``mdf context`` / ``get_context``: what is read, what is refused, and what is reported. Offline."""

from __future__ import annotations

import json

import httpx
import pytest
from typer.testing import CliRunner

from mdf.cli.main import app
from mdf.core import context, explore
from mdf.core.backend_client import ApiResult
from mdf.core.exceptions import AuthRequired
from mdf.core.explore import DatasetRoot, ExploreError
from mdf.mcp import server as mcp_server

ROOT = DatasetRoot("ds", "1.0", "Title", "/mdf_open/ds/1.0")
CARD = {
    "source_id": "ds", "title": "Aging of a nickel alloy", "keywords": ["alloys"],
    "data_sources": ["globus://82f1b5c6-6e9b-11e5-ba47-22000b92c6ec/mdf_open/ds/1.0/"],
}
FORM = {
    "dc": {"mdf-base:material_composition": "Ni3Al", "dc:description/provenance": "by Pat Doe pat@example.org"},
    "list": [
        {"key": "mdf-base:data_acquisition_method", "value": ["TEM", "ask pat@example.org"]},
        {"key": "globus:publication/submitter", "value": "Pat Doe"},
    ],
}


def entry(name, kind="file"):
    return {"name": name, "type": kind, "size": 1}


class Folders:
    """A Transfer client over ``{path: [entries]}``."""

    def __init__(self, tree):
        self.tree = tree

    def operation_ls(self, collection, path=None, limit=None):
        return self.tree[path.rstrip("/")]


def web(files, seen=None):
    def reply(request):
        if seen is not None:
            seen.append(request)
        body = files.get(request.url.path)
        return httpx.Response(200, stream=httpx.ByteStream(body)) if body else httpx.Response(302)

    return httpx.Client(transport=httpx.MockTransport(reply))


def look(tree, files=(), token=None, card=CARD, seen=None):
    tree = {ROOT.path + path: entries for path, entries in tree.items()}
    files = {f"{ROOT.path}/{name}": body for name, body in dict(files).items()}
    return context.dataset_context(card, ROOT, Folders(tree), token, web(files, seen))


def new(result):
    return {fact["value"] for fact in result["facts"] if fact["new"]}


def test_new_marks_only_what_the_record_leaves_out():
    result = look({"": [entry("README.txt"), entry("POSCAR")]}, {"README.txt": b"Hardness of the nickel alloy"})
    assert {"hardness", "VASP"} == new(result)
    assert "Ni" in {fact["value"] for fact in result["facts"]}
    assert result["looked_at"] == ["record", "folder", "README.txt"]


def test_a_single_wrapper_folder_is_opened():
    result = look(
        {"": [entry("data", "dir"), entry("license.txt")], "/data": [entry("Read Me.md"), entry("XRD.csv")]},
        {"data/Read Me.md": b"creep tests"},
    )
    assert {"X-ray diffraction", "creep testing"} <= new(result)


def test_author_form_gives_descriptive_fields_only():
    seen = []
    files = {"globus_metadata.json": json.dumps(FORM).encode()}
    result = look({"": [entry("globus_metadata.json")]}, files, token="svc", seen=seen)
    assert {"Ni3Al", "transmission electron microscopy"} <= new(result)
    assert "example.org" not in json.dumps(result) and "Pat" not in json.dumps(result)
    assert seen[0].headers["authorization"] == "Bearer svc"


def test_the_token_is_sent_for_the_author_form_only():
    seen = []
    look({"": [entry("README.txt"), entry("globus_metadata.json")]}, {"README.txt": b"x"}, token="svc", seen=seen)
    sent = {request.url.path.rsplit("/", 1)[1]: "authorization" in request.headers for request in seen}
    assert sent == {"globus_metadata.json": True, "README.txt": False}


def test_another_datasets_folder_is_reported_and_not_used():
    foreign = entry("Autonomous_Mapping_via_SAXS_of_Nanoparticle_Film", "dir")
    result = look({"": [foreign, entry("README.txt")]}, {"README.txt": b"graphene"})
    assert new(result) == set() and "other datasets' files" in result["problems"][0]


def test_private_folder_still_gives_the_record(monkeypatch):
    def refuse(*args):
        raise ExploreError("forbidden", "may not list")

    monkeypatch.setattr(explore, "list_folder", refuse)
    result = look({})
    assert result["facts"] and result["structure"] is None and "may not list" in result["not_seen"][0]


@pytest.mark.parametrize(
    "names, expected",
    [
        (["Fig 1/", "Fig 2/", "Table S1/"], "figure"),
        (["train/", "test/"], "train/test split"),
        (["AlCu/", "NiTi/"], "composition"),
        (["XRD/", "SEM/"], "method"),
        (["300K/", "400K/"], "condition"),
        (["all.zip"], "single archive"),
        ([], "empty"),
    ],
)
def test_how_a_folder_is_organized(names, expected):
    entries = [entry(name.rstrip("/"), "dir" if name.endswith("/") else "file") for name in names]
    assert context.structure(entries)["organized_by"] == expected


def test_numbered_series_are_collapsed():
    assert context.structure([entry(f"frame_{i:04}.tif") for i in range(50)])["names"] == ["frame_#.tif (50)"]


def test_key_files_reads_readmes_first_in_any_spelling():
    names = ["notes.txt", "data.csv", "00README.pdf", "Read_Me.txt", "README.txt~", "spreadme.py"]
    assert context.key_files([entry(name) for name in names]) == ["Read_Me.txt", "00README.pdf", "README.txt~"]


class Cards:
    def __init__(self, *args, **kwargs):
        pass

    def get_card(self, source_id, version=None, *, track=None):
        assert track is False, "looking inside must not count as a view"
        return ApiResult({"card": CARD}, status_code=200)

    def close(self):
        pass


def signed_out(**kwargs):
    raise AuthRequired("no login")


def test_agent_tool_without_an_identity_reads_the_record_and_long_lists_are_cut(monkeypatch):
    monkeypatch.setattr(mcp_server, "_CLIENT", Cards())
    monkeypatch.setattr(mcp_server, "_TRANSFER", None)
    monkeypatch.setattr(explore, "transfer_client", signed_out)
    result = mcp_server.get_context("ds")
    assert result["looked_at"] == ["record"] and "no Globus identity" in result["not_seen"][0]
    assert result["facts"]["elements"][0]["value"] == "Ni"

    many = {**result, "facts": [{"field": "materials", "value": str(i), "basis": "", "new": True, "evidence": "",
                                 "source": ""} for i in range(40)]}
    short = context.brief(many)
    assert len(short["facts"]["materials"]) == 25 and short["facts_not_shown"] == {"materials": 15}


def test_locked_server_gives_context_once_and_for_its_dataset(monkeypatch):
    monkeypatch.setattr(mcp_server, "_CLIENT", Cards())
    monkeypatch.setattr(mcp_server, "_TRANSFER", None)
    monkeypatch.setattr(explore, "transfer_client", signed_out)
    mcp_server.lock_to_dataset("ds")
    try:
        assert mcp_server.get_context("other")["error"]["kind"] == "forbidden"
        assert "facts" in mcp_server.get_context("ds")
        assert "already called" in mcp_server.get_context("ds")["error"]["message"]
    finally:
        mcp_server.lock_to_dataset(None)


def test_command_prints_findings_and_json(monkeypatch):
    monkeypatch.setattr("mdf.cli.commands.explore._make_anonymous_client", Cards)
    monkeypatch.setattr(explore, "transfer_client", signed_out)
    shown = CliRunner().invoke(app, ["context", "ds"])
    assert shown.exit_code == 0 and "metal alloy" in shown.output and "Note: folder" in shown.output
    data = json.loads(CliRunner().invoke(app, ["context", "ds", "--json"]).stdout)
    assert data["success"] is True and data["source_id"] == "ds"
