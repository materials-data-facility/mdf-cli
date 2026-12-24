"""``mdf ls`` / ``mdf read`` and the MCP folder tools: what they return and what they refuse.

Offline: Globus and the data host are faked at their client seams.
"""

from __future__ import annotations

import io
import json
import zipfile

import httpx
import pytest
from typer.testing import CliRunner

from mdf.cli.main import app
from mdf.core import explore
from mdf.core.backend_client import ApiResult
from mdf.core.exceptions import AuthRequired
from mdf.core.explore import DatasetRoot, ExploreError
from mdf.mcp import server as mcp_server

runner = CliRunner()
NCSA = "globus://82f1b5c6-6e9b-11e5-ba47-22000b92c6ec"
ROOT = DatasetRoot("ds", "1.0", "Title", "/mdf_open/ds/1.0")


class FakeCards:
    """An anonymous API client that knows one public dataset."""

    def __init__(self, sources=(f"{NCSA}/mdf_open/ds/1.0/",)):
        self.sources = list(sources)

    def get_card(self, source_id, version=None, *, track=None):
        assert track is False, "looking inside must not count as a view"
        if source_id != "ds":
            return ApiResult({"error": "Not found"}, status_code=404)
        return ApiResult({"card": {"version": "1.0", "data_sources": self.sources}}, status_code=200)

    def close(self):
        pass


class FakeTransfer:
    def __init__(self, entries=(), error=None):
        self.entries, self.error, self.paths = list(entries), error, []

    def operation_ls(self, collection, path=None, limit=None):
        self.paths.append(path)
        if self.error:
            raise self.error
        return self.entries[:limit]


class GlobusFailure(Exception):
    def __init__(self, http_status, code):
        super().__init__(code)
        self.http_status, self.code = http_status, code


def web(content=b"", status=200, headers=None, seen=None):
    def handler(request):
        if seen is not None:
            seen.append(request)
        sized = {"content-length": str(len(content)), **(headers or {})}
        return httpx.Response(status, content=iter([content]), headers=sized)

    return httpx.Client(transport=httpx.MockTransport(handler))


def refused(kind, call, *args, **kwargs):
    with pytest.raises(ExploreError) as caught:
        call(*args, **kwargs)
    assert caught.value.kind == kind, caught.value
    return caught.value


# -- staying inside the dataset ----------------------------------------------


@pytest.mark.parametrize("path", ["..", "a/../../b", "/etc", "~/x", "a\\..\\b", "a\x00b", "a\nb"])
def test_paths_that_could_leave_the_dataset_are_refused(path):
    refused("validation", explore.clean_path, path)
    transfer, seen = FakeTransfer(), []
    refused("validation", explore.list_folder, transfer, ROOT, path)
    refused("validation", explore.read_file, ROOT, path, http=web(seen=seen))
    assert not transfer.paths and not seen


@pytest.mark.parametrize("path,expected", [(None, ""), ("./a//b/", "a/b"), ("a..b/c", "a..b/c")])
def test_ordinary_paths_are_normalized(path, expected):
    assert explore.clean_path(path) == expected


@pytest.mark.parametrize(
    "sources,expected",
    [
        ([f"{NCSA}//mdf_open/ds/1.0/"], "/mdf_open/ds/1.0"),
        ([f"{NCSA}/some_dataset_v1.1"], "/some_dataset_v1.1"),
        ([f"{NCSA}/mdf_open/ds/a.csv", f"{NCSA}/mdf_open/ds/b/c.csv"], "/mdf_open/ds"),
        # Sharing only the folder where every dataset lives must not expose it.
        ([f"{NCSA}/mdf_open/one/", f"{NCSA}/mdf_open/two/"], None),
        ([f"{NCSA}/"], None),
        ([f"{NCSA}/mdf_open/../secret/"], None),
        (["globus://11111111-e1ce-11e7-8031-0a208f818180/published/x/"], None),
        (["https://example.org/x"], None),
        ([], None),
    ],
)
def test_dataset_folder_comes_from_the_card(sources, expected):
    if expected is None:
        refused("validation", explore.dataset_root, FakeCards(sources), "ds")
    else:
        assert explore.dataset_root(FakeCards(sources), "ds").path == expected


def test_a_dataset_the_public_cannot_see_is_not_found():
    refused("not_found", explore.dataset_root, FakeCards(), "restricted")


# -- listing -----------------------------------------------------------------


def test_listing_is_one_folder_sorted_and_capped(monkeypatch):
    monkeypatch.setattr(explore, "MAX_ENTRIES", 3)
    transfer = FakeTransfer(
        [{"name": n, "type": t, "size": 5} for n, t in [("b.txt", "file"), ("z", "dir"), ("a.txt", "file"), ("c", "file")]]
    )
    result = explore.list_folder(transfer, ROOT, "data")
    assert transfer.paths == ["/mdf_open/ds/1.0/data/"]
    assert [e["name"] for e in result["entries"]] == ["z", "a.txt", "b.txt"]
    assert result["entries"][0]["size"] is None
    assert result["truncated"] is True


@pytest.mark.parametrize(
    "error,kind",
    [
        (GlobusFailure(403, "EndpointPermissionDenied"), "forbidden"),
        (GlobusFailure(404, "ClientError.NotFound"), "not_found"),
        (GlobusFailure(502, "ExternalError.DirListingFailed"), "not_found"),
        (GlobusFailure(500, "Oops"), "server"),
        (TimeoutError("slow"), "network"),
    ],
)
def test_listing_failures_are_classified(error, kind):
    refused(kind, explore.list_folder, FakeTransfer(error=error), ROOT)


def test_a_rejected_login_is_an_auth_error():
    with pytest.raises(AuthRequired):
        explore.list_folder(FakeTransfer(error=GlobusFailure(401, "AuthenticationFailed")), ROOT)


# -- reading -----------------------------------------------------------------


def test_read_is_anonymous_and_encodes_the_path(monkeypatch):
    monkeypatch.setenv("MDF_CONNECT_TOKEN", "secret-token")
    seen = []
    result = explore.read_file(ROOT, "my data/READ ME #1?.txt", http=web(b"hello", seen=seen))
    assert result["text"] == "hello" and result["size"] == 5 and result["truncated"] is False
    assert "authorization" not in seen[0].headers
    assert str(seen[0].url) == (
        "https://data.materialsdatafacility.org/mdf_open/ds/1.0/my%20data/READ%20ME%20%231%3F.txt"
    )


def test_redirects_are_never_followed():
    seen = []
    http = web(status=307, headers={"location": "https://evil.example/x"}, seen=seen)
    refused("forbidden", explore.read_file, ROOT, "a.txt", http=http)
    assert len(seen) == 1


@pytest.mark.parametrize("status,kind", [(401, "forbidden"), (403, "forbidden"), (404, "not_found"), (500, "server")])
def test_read_failures_are_classified(status, kind):
    refused(kind, explore.read_file, ROOT, "a.txt", http=web(status=status))


def test_long_text_is_cut_without_breaking_a_character():
    result = explore.read_file(ROOT, "a.txt", http=web(("x" + "é" * 40000).encode()))
    assert result["truncated"] is True
    assert len(result["text"].encode()) <= explore.MAX_TEXT_BYTES
    assert set(result["text"]) == {"x", "é"}


def test_binary_files_are_refused_whatever_their_name():
    refused("validation", explore.read_file, ROOT, "README.txt", http=web(b"\x89PNG\x00\x01"))
    refused("validation", explore.read_file, ROOT, "x", http=web(bytes(range(1, 256)) * 9))


@pytest.mark.parametrize("raw,text", [("caf\xe9 5\xb0".encode("cp1252"), "café 5°"), ("héllo".encode("utf-16"), "héllo")])
def test_older_encodings_are_read(raw, text):
    assert explore.read_file(ROOT, "a.txt", http=web(raw))["text"] == text


def test_terminal_escape_codes_are_removed():
    result = explore.read_file(ROOT, "a.txt", http=web("a\x1b[31mb\u202ec\r\nd".encode()))
    assert result["text"] == "a[31mbc\nd"
    assert "\x1b" not in explore.display_name("a\x1b[2J\nb")


def test_csv_gives_only_the_first_rows():
    rows = "T (K),E\n" + "\n".join(f"{i},{i}" for i in range(100))
    result = explore.read_file(ROOT, "a.csv", http=web(rows.encode()))
    assert result["text"].splitlines() == ["T (K),E", "0,0", "1,1", "2,2", "3,3"]
    assert result["truncated"] is True and result["format"] == "table"


def _zip(**files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in files.items():
            archive.writestr(name.replace("__", "/") + ".xml", body)
    return out.getvalue()


def test_word_text():
    body = '<w:p><w:r><w:t>Alloy</w:t></w:r><w:r><w:t xml:space="preserve"> A &amp; B</w:t></w:r></w:p><w:p><w:t>x</w:t></w:p>'
    assert explore.read_file(ROOT, "a.docx", http=web(_zip(word__document=body)))["text"] == "Alloy A & B\nx"


def test_excel_gives_sheet_names_and_first_rows():
    openpyxl = pytest.importorskip("openpyxl")
    book = openpyxl.Workbook()
    book.active.title = "Hardness"
    for i in range(20):
        book.active.append(["sample", i, None])
    out = io.BytesIO()
    book.save(out)
    result = explore.read_file(ROOT, "a.xlsx", http=web(out.getvalue()))
    assert result["text"].splitlines() == ["[Sheet: Hardness]"] + [f"sample,{i}" for i in range(5)]
    assert result["truncated"] is True


def test_damaged_oversized_and_bomb_documents_are_refused(monkeypatch):
    refused("validation", explore.read_file, ROOT, "a.docx", http=web(b"not a zip"))
    monkeypatch.setattr(explore, "MAX_UNPACKED_BYTES", 1000)
    refused("validation", explore.read_file, ROOT, "a.docx", http=web(_zip(word__document="x" * 5000)))
    monkeypatch.setattr(explore, "MAX_DOCUMENT_BYTES", 10)
    refused("validation", explore.read_file, ROOT, "a.docx", http=web(b"x" * 11))


def test_rich_text_loses_its_formatting_codes():
    raw = rb"{\rtf1\ansi{\fonttbl\f0 Helvetica;}{\*\x secret}\pard\f0 Fig 1: 5\'b0 \{a\}\par\b bold\b0  text\
end}"
    assert explore.read_file(ROOT, "Readme.rtf", http=web(raw))["text"] == "Fig 1: 5° {a}\nbold text\nend"


def test_a_document_without_text_says_so():
    error = refused("validation", explore.read_file, ROOT, "a.docx", http=web(_zip(word__document="<w:p></w:p>")))
    assert "only images" in str(error)


def test_damaged_pdf_is_refused():
    pytest.importorskip("pypdf")
    refused("validation", explore.read_file, ROOT, "a.pdf", http=web(b"%PDF-1.4 nope"))


# -- identity ----------------------------------------------------------------


def test_a_service_client_asks_only_for_transfer(monkeypatch):
    import globus_sdk

    asked = []
    monkeypatch.setenv("MDF_CLIENT_ID", "id")
    monkeypatch.setenv("MDF_CLIENT_SECRET", "secret")
    monkeypatch.setattr(
        globus_sdk, "ClientCredentialsAuthorizer",
        lambda client, scopes: asked.append(scopes) or globus_sdk.NullAuthorizer(),
    )
    monkeypatch.setattr("mdf.auth.globus.get_authorizer_for_scopes", lambda *a, **k: pytest.fail("used the login"))
    explore.transfer_client()
    assert asked == ["urn:globus:auth:scope:transfer.api.globus.org:all"]


def test_agents_never_get_the_users_login(monkeypatch):
    monkeypatch.delenv("MDF_CLIENT_ID", raising=False)
    monkeypatch.setattr("mdf.auth.globus.get_authorizer_for_scopes", lambda *a, **k: pytest.fail("used the login"))
    monkeypatch.setattr(mcp_server, "_CLIENT", FakeCards())
    monkeypatch.setattr(mcp_server, "_TRANSFER", None)
    assert mcp_server.list_folder("ds")["error"]["kind"] == "auth"


# -- commands ----------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch):
    transfer = FakeTransfer([{"name": "[red]odd.txt", "type": "file", "size": 2048}, {"name": "raw", "type": "dir"}])
    monkeypatch.setattr("mdf.cli.commands.explore._make_anonymous_client", lambda **k: FakeCards())
    monkeypatch.setattr(explore, "transfer_client", lambda **k: transfer)
    monkeypatch.setattr(httpx, "Client", lambda _c=httpx.Client, **k: web(b"[bold]hi[/bold]") if "transport" not in k else _c(**k))
    return transfer


def test_ls_shows_names_literally(cli):
    result = runner.invoke(app, ["ls", "ds"])
    assert result.exit_code == 0, result.output
    assert "raw/" in result.stdout and "[red]odd.txt" in result.stdout and "2.0 KB" in result.stdout


def test_ls_and_read_json(cli):
    listed = json.loads(runner.invoke(app, ["ls", "ds", "--json"]).stdout)
    assert listed["success"] is True and listed["count"] == 2
    assert json.loads(runner.invoke(app, ["read", "ds", "a.txt", "--json"]).stdout)["text"] == "[bold]hi[/bold]"
    assert runner.invoke(app, ["read", "ds", "a.txt"]).stdout == "[bold]hi[/bold]\n"


def test_failures_use_the_shared_envelope_and_exit_codes(cli):
    missing = runner.invoke(app, ["ls", "nope", "--json"])
    assert (missing.exit_code, json.loads(missing.stdout)["error"]["kind"]) == (3, "not_found")
    escape = runner.invoke(app, ["read", "ds", "../x", "--json"])
    assert (escape.exit_code, json.loads(escape.stdout)["error"]["kind"]) == (2, "validation")
    cli.error = GlobusFailure(403, "EndpointPermissionDenied")
    assert runner.invoke(app, ["ls", "ds"]).exit_code == 4


# -- an agent locked to one dataset ------------------------------------------


@pytest.fixture
def locked(monkeypatch):
    monkeypatch.setattr(mcp_server, "_CLIENT", FakeCards())
    monkeypatch.setattr(mcp_server, "_TRANSFER", FakeTransfer([{"name": f"f{i}", "type": "file"} for i in range(300)]))
    monkeypatch.setattr(explore, "read_file", lambda root, path: {"text": path})
    mcp_server.lock_to_dataset("ds")
    yield
    mcp_server.lock_to_dataset(None)


def test_locked_server_limits_dataset_depth_and_calls(locked):
    assert mcp_server.list_folder("other")["error"]["kind"] == "forbidden"
    assert mcp_server.read_file("other", "a")["error"]["kind"] == "forbidden"
    assert mcp_server.list_folder("ds", "a/b/c")["error"]["kind"] == "forbidden"
    first = mcp_server.list_folder("ds", "a/b")
    assert len(first["entries"]) == 200 and first["truncated"] is True and first["count"] == 300
    assert all("entries" in mcp_server.list_folder("ds") for _ in range(4))
    assert "listings are used" in mcp_server.list_folder("ds")["error"]["message"]
    assert all("text" in mcp_server.read_file("ds", "a") for _ in range(4))
    assert "reads are used" in mcp_server.read_file("ds", "a")["error"]["message"]


def test_locked_server_offers_only_the_folder_tools(locked):
    pytest.importorskip("mcp")
    import asyncio

    tools = asyncio.run(mcp_server.create_server().list_tools())
    assert {tool.name for tool in tools} == {"get_context", "list_folder", "read_file"}
