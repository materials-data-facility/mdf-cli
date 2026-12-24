"""Security and interface hardening tests for MDF CLI, SDK, and MCP server.

Covers all P0 and P1 items from the MDF security & interface hardening sprint:
- S3: Path traversal & arbitrary file write (_safe_join, clone, import)
- S10: Unified hidden-file & symlink filtering (_iter_uploadable_files)
- S5: Eliminate silent ACL drops (dataset_acl, acl:[], --acl, visibility display)
- P0.4: list pagination + --start-key, show --files/--sample + MCP get_sample caps,
  import --submit --json, clone --derive --json, admin approve DOI dict
- S11: HTTPS & trusted-URL enforcement on BackendClient
- URL-encoding source_id across BackendClient & MCP
- Zip bomb member/byte caps in _clone_via_zip
- Logout revocation (app.logout) & 0o700 config dir permissions
- dataset open URLs, login --api-url, keywords alias, preflight globs,
  track=False on probes, non-TTY confirm_or_abort()
"""

from __future__ import annotations

import json
import os
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import httpx
import pytest
from typer.testing import CliRunner

from mdf.auth import globus as globus_auth
from mdf.cli.formatting import EXIT_OK, EXIT_USAGE, confirm_or_abort
from mdf.cli.main import app
from mdf.cli.preflight import run_preflight
from mdf.core import agent as agent_mod
from mdf.core import config as core_config
from mdf.core.agent import (
    MDFAgent,
    _create_zip_archive,
    _ls_recursive,
    _resolve_doi,
    _resolve_globus_files,
    _safe_join,
    _upload_local_files,
)
from mdf.core.backend_client import (
    ALLOW_INSECURE_HTTP_ENV,
    TRUST_API_URL_ENV,
    ApiResult,
    BackendClient,
    _V2_API_URLS,
    _encode_source_id,
    credential_source,
)
from mdf.core.exceptions import AuthRequired
from mdf.core.manifest import load_manifest
from mdf.core.submission import _iter_uploadable_files, build_submission
from mdf.core.validation import validate_manifest
from mdf.mcp import server as mcp_server
from mdf.models.config import DataSource, ManifestConfig
from mdf.models.submission import Submission

runner = CliRunner()
NCSA_UUID = "82f1b5c6-6e9b-11e5-ba47-22000b92c6ec"


# ===========================================================================
# S3 — Path traversal & arbitrary file write
# ===========================================================================


class TestSafeJoinAndPathTraversal:
    @pytest.mark.parametrize(
        "bad_path",
        [
            "",
            "   ",
            ".",
            "./",
            "..",
            "../evil.txt",
            "a/../../evil.txt",
            "/etc/passwd",
            "\\Windows\\System32\\cmd.exe",
            "C:\\evil.txt",
            "C:evil.txt",
            "sub/file\x00.txt",
            "a/..\\../evil.txt",
        ],
    )
    def test_safe_join_rejects_unsafe_paths(self, tmp_path: Path, bad_path: str):
        base = tmp_path / "out"
        base.mkdir()
        with pytest.raises(ValueError):
            _safe_join(base, bad_path)

    def test_safe_join_rejects_escaping_file_and_parent_symlinks(self, tmp_path: Path):
        base = tmp_path / "data"
        base.mkdir()
        sibling = tmp_path / "data_secrets"
        sibling.mkdir()
        secret = sibling / "secret.txt"
        secret.write_text("top-secret")

        # File symlink into sibling-prefix directory
        (base / "link.txt").symlink_to(secret)
        with pytest.raises(ValueError, match="symlink"):
            _safe_join(base, "link.txt")

        # Parent directory symlink into sibling-prefix directory
        (base / "sub").symlink_to(sibling)
        with pytest.raises(ValueError, match="symlink"):
            _safe_join(base, "sub/newfile.txt")

    def test_safe_join_allows_valid_relative_paths(self, tmp_path: Path):
        base = tmp_path / "out"
        base.mkdir()
        dest = _safe_join(base, "nested/dir/file.csv")
        assert dest == base / "nested" / "dir" / "file.csv"

    def test_clone_via_https_blocks_traversal(self, tmp_path: Path, monkeypatch):
        out = tmp_path / "out"
        out.mkdir()
        escaped = tmp_path / "pwned.txt"
        called = []

        def fake_download(url, dest, token, progress_callback=None):
            called.append(dest)
            dest.write_text("bad")
            return dest

        monkeypatch.setattr(agent_mod, "_download_https_file", fake_download)
        agent = MDFAgent()
        res = agent._clone_via_https(
            files=[("https://data.materialsdatafacility.org/x", "../pwned.txt")],
            data_token="tok",
            out=out,
            card={"source_id": "ds1"},
        )
        assert res["success"] is False
        assert res["failed_count"] == 1
        assert not escaped.exists()
        assert called == []

    def test_resolve_globus_files_rejects_traversal_per_file_uri(self):
        with pytest.raises(ValueError, match="traversal"):
            _resolve_globus_files(
                [f"globus://{NCSA_UUID}/mdf_open/ds/../../etc/passwd"],
                transfer_token="",
            )

    def test_ls_recursive_rejects_unsafe_remote_entry_names(self):
        class _BadTransferClient:
            def operation_ls(self, endpoint_id, path):
                return [{"type": "file", "name": "../escape.txt"}]

        with pytest.raises(ValueError, match="Unsafe remote directory entry"):
            _ls_recursive(
                _BadTransferClient(),
                NCSA_UUID,
                "/mdf_open/ds/",
                "/mdf_open/ds/",
                [],
            )

    def test_import_external_rejects_traversal_and_http_and_dot_title(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)

        class _FakeAdapter:
            def name(self):
                return "Zenodo"

        monkeypatch.setattr("mdf.importers.registry.resolve_adapter", lambda _id: _FakeAdapter())

        # 1. Rejects non-HTTPS file URL
        agent = MDFAgent()
        with pytest.raises(ValueError, match="non-HTTPS"):
            agent.import_external(
                "zenodo:123",
                output_dir=str(tmp_path / "dest1"),
                metadata={
                    "title": "Test",
                    "file_urls": [{"url": "http://example.org/a.csv", "filename": "a.csv"}],
                },
            )

        # 2. Rejects traversal filename
        with pytest.raises(ValueError, match="traversal"):
            agent.import_external(
                "zenodo:123",
                output_dir=str(tmp_path / "dest2"),
                metadata={
                    "title": "Test",
                    "file_urls": [{"url": "https://example.org/a.csv", "filename": "../escape.csv"}],
                },
            )

        # 3. Title ".." or "." never becomes output_dir ".." or "."
        res = agent.import_external(
            "zenodo:123",
            metadata={"title": "..", "file_urls": []},
        )
        assert res["success"] is True
        assert Path(res["output_dir"]).name == "import"


# ===========================================================================
# S10 — Unified hidden-file & symlink filtering
# ===========================================================================


class TestUnifiedUploadFiltering:
    def _build_fixture_tree(self, tmp_path: Path) -> Path:
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "good.csv").write_text("a,b\n1,2\n")
        sub = data_dir / "sub"
        sub.mkdir()
        (sub / "nested.json").write_text("{}")

        # Hidden files & control files that MUST be skipped
        (data_dir / ".env").write_text("SECRET=1")
        (data_dir / ".mdfsecrets").write_text("TOKEN=1")
        (data_dir / ".gitignore").write_text("*.pyc\n")
        (data_dir / "mdf.yaml").write_text("title: T\nauthors: [A]\n")
        git_dir = data_dir / ".git"
        git_dir.mkdir()
        (git_dir / "config").write_text("[core]")

        # Sibling-prefix directory symlink attack: /tmp/.../data_secrets starts with /tmp/.../data
        sibling = tmp_path / "data_secrets"
        sibling.mkdir()
        (sibling / "keys.pem").write_text("PRIVATE KEY")
        (data_dir / "sibling_link.pem").symlink_to(sibling / "keys.pem")

        # Internal symlink pointing to hidden .env
        (data_dir / "sneaky_env.txt").symlink_to(data_dir / ".env")

        return data_dir

    def test_iter_uploadable_files_filters_hidden_and_escaping_symlinks(self, tmp_path: Path):
        data_dir = self._build_fixture_tree(tmp_path)
        found = [str(p.relative_to(data_dir)) for p in _iter_uploadable_files(data_dir)]
        assert found == ["good.csv", "sub/nested.json"]

    def test_zip_and_upload_and_preflight_agree_on_files(self, tmp_path: Path, monkeypatch):
        data_dir = self._build_fixture_tree(tmp_path)

        # 1. Zip archive
        zip_path = _create_zip_archive([(data_dir, "")])
        assert zip_path is not None
        try:
            with zipfile.ZipFile(zip_path) as zf:
                assert sorted(zf.namelist()) == ["good.csv", "sub/nested.json"]
        finally:
            zip_path.unlink(missing_ok=True)

        # 2. Direct local upload
        uploaded_paths: List[str] = []

        def fake_put(local_path, dest_path, data_token, progress_callback=None):
            if not dest_path.endswith("/.mdf/data.zip"):
                uploaded_paths.append(dest_path)
            return f"globus://{NCSA_UUID}{dest_path}"

        monkeypatch.setattr(agent_mod, "_https_put_file", fake_put)
        res = _upload_local_files([str(data_dir)], data_token="tok", source_id="ds1")
        assert sorted(uploaded_paths) == ["/mdf_open/ds1/good.csv", "/mdf_open/ds1/sub/nested.json"]
        assert len(res.data_sources) == 2

        # 3. Preflight
        manifest = ManifestConfig(title="T", authors=["A"], data_sources=["."])
        pf = run_preflight(manifest, root=data_dir, service="staging", submit=False)
        assert pf["success"] is True
        assert pf["source_summary"]["files"] == 2

        # 4. build_submission auto-scan (empty data_sources)
        manifest_auto = ManifestConfig(title="T", authors=["A"])
        payload = build_submission(manifest_auto, root=data_dir)
        rels = sorted(str(Path(p).relative_to(data_dir.resolve())) for p in payload["data_sources"])
        assert rels == ["good.csv", "sub/nested.json"]

    @pytest.mark.parametrize("pattern", ["*", "**", "**/*", ".git", ".*"])
    def test_include_globs_never_select_hidden_dirs_or_symlinked_dirs(
        self, tmp_path: Path, pattern: str
    ):
        from mdf.core.submission import _match_data_source_files

        root = tmp_path / "ds"
        (root / ".git").mkdir(parents=True)
        (root / ".git" / "config").write_text("[remote] token=secret")
        (root / "data").mkdir()
        (root / "data" / "a.csv").write_text("x\n1\n")
        (root / "linkdir").symlink_to(root, target_is_directory=True)

        matched = _match_data_source_files(root, DataSource(path=".", include=[pattern]))
        rels = sorted(str(p.relative_to(root)) for p in matched)
        assert not any(r.startswith(".git") for r in rels), rels
        assert not any(r.startswith("linkdir") for r in rels), rels
        if pattern not in (".git", ".*"):
            assert rels == ["data/a.csv"]

    def test_exclude_only_source_keeps_layout_and_never_overwrites(
        self, tmp_path: Path, monkeypatch
    ):
        from mdf.core.submission import _expand_data_source

        data_dir = tmp_path / "data"
        (data_dir / "x").mkdir(parents=True)
        (data_dir / "y").mkdir()
        (data_dir / "x" / "run.csv").write_text("x\n")
        (data_dir / "y" / "run.csv").write_text("y\n")
        (data_dir / "y" / "scratch.tmp").write_text("tmp\n")

        uploaded: List[str] = []

        def fake_put(local_path, dest_path, data_token, progress_callback=None):
            uploaded.append(dest_path)
            return f"globus://{NCSA_UUID}{dest_path}"

        monkeypatch.setattr(agent_mod, "_https_put_file", fake_put)

        sources = _expand_data_source(DataSource(path="data", exclude=["**/*.tmp"]), tmp_path)
        _upload_local_files(sources, data_token="tok", source_id="ds1")
        assert sorted(uploaded) == ["/mdf_open/ds1/x/run.csv", "/mdf_open/ds1/y/run.csv"]

        # A loose file that would land on the same remote path as a file from a
        # directory source is refused before anything is uploaded.
        other = tmp_path / "other"
        other.mkdir()
        (other / "run.csv").write_text("other\n")
        uploaded.clear()
        with pytest.raises(RuntimeError, match="overwrite each other"):
            _upload_local_files(
                [str(data_dir / "x"), str(other / "run.csv")], data_token="tok", source_id="ds1"
            )
        assert uploaded == []


# ===========================================================================
# S5 — Eliminate silent ACL drops
# ===========================================================================


class TestAclHardening:
    def test_empty_acl_not_silently_dropped_from_payloads(self):
        manifest = ManifestConfig(title="T", authors=["A"], acl=[])
        assert manifest.to_metadata_payload()["acl"] == []

        sub = Submission(title="T", acl=[])
        assert sub.to_payload()["acl"] == []

    @pytest.mark.parametrize(
        "kwargs,expected_fragment",
        [
            ({"dataset_acl": ["group-1"]}, "dataset_acl"),
            ({"acl": []}, "cannot be empty"),
            ({"acl": ["   "]}, "whitespace"),
            ({"acl": ["public", "11111111-1111-1111-1111-111111111111"]}, "cannot mix"),
        ],
    )
    def test_validate_manifest_and_build_submission_reject_invalid_acl(
        self, tmp_path: Path, kwargs: Dict[str, Any], expected_fragment: str
    ):
        (tmp_path / "d.csv").write_text("a\n1\n")
        manifest = ManifestConfig(title="T", authors=["A"], data_sources=["d.csv"], **kwargs)
        errors, _warnings = validate_manifest(manifest)
        assert any(expected_fragment in err for err in errors), errors

        pf = run_preflight(manifest, root=tmp_path, service="staging", submit=False)
        assert pf["success"] is False
        assert pf["visibility"]["mode"] == "invalid"

        with pytest.raises(ValueError, match=expected_fragment):
            build_submission(manifest, root=tmp_path)

    def test_publish_direct_mode_acl_flag_and_visibility_display(self, tmp_path: Path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "d.csv").write_text("a\n1\n")
        group_urn = "urn:globus:groups:id:11111111-2222-3333-4444-555555555555"

        # Restricted ACL via --acl with external https:// source (allowed by S4)
        res = runner.invoke(
            app,
            [
                "publish",
                "https://example.org/data.csv",
                "-t",
                "Private Data",
                "-a",
                "Jane",
                "--acl",
                group_urn,
            ],
        )
        assert res.exit_code == EXIT_OK, res.stdout
        assert "Visibility" in res.stdout
        assert "restricted" in res.stdout
        assert group_urn in res.stdout

        # JSON dry-run includes acl in payload and visibility in preflight
        res_json = runner.invoke(
            app,
            [
                "publish",
                "https://example.org/data.csv",
                "-t",
                "Private Data",
                "-a",
                "Jane",
                "--acl",
                group_urn,
                "--json",
            ],
        )
        assert res_json.exit_code == EXIT_OK, res_json.stdout
        body = json.loads(res_json.stdout)
        assert body["payload"]["acl"] == [group_urn]
        assert body["preflight"]["visibility"]["mode"] == "restricted"

        # Default (no --acl) prominently shows public default
        res_pub = runner.invoke(
            app,
            ["publish", "d.csv", "-t", "Public Data", "-a", "Jane"],
        )
        assert res_pub.exit_code == EXIT_OK
        assert "public (default" in res_pub.stdout


# ===========================================================================
# P0.4 — Cross-stack CLI & MCP breakages
# ===========================================================================


class TestP04CrossStackFixes:
    def test_list_keeps_include_counts_consistent_and_supports_start_key(self, monkeypatch):
        calls: List[Dict[str, Any]] = []

        class _PagingClient:
            def close(self):
                return None

            def submissions(self, organization=None, **kwargs):
                calls.append(dict(kwargs))
                if len(calls) == 1:
                    return {
                        "success": True,
                        "submissions": [{"source_id": "s1", "status": "published"}],
                        "next_key": "cursor-page-2",
                    }
                return {
                    "success": True,
                    "submissions": [{"source_id": "s2", "status": "published"}],
                    "next_key": None,
                }

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated", lambda **kwargs: _PagingClient()
        )
        res = runner.invoke(app, ["list", "--json", "--limit", "5", "--start-key", "cursor-page-1"])
        assert res.exit_code == EXIT_OK
        assert calls[0]["start_key"] == "cursor-page-1"
        assert calls[0]["include_counts"] is True
        assert calls[1]["start_key"] == "cursor-page-2"
        assert calls[1]["include_counts"] is True

    def test_show_files_and_sample_together_with_v2_fields_and_track_false(self, monkeypatch):
        seen: List[tuple] = []

        class _Client:
            def close(self):
                return None

            def get_card(self, source_id, version=None, **kwargs):
                seen.append(("get_card", source_id, kwargs))
                return ApiResult({"success": True, "card": {"source_id": source_id, "title": "T"}}, 200)

            def dataset_files(self, source_id, *, track=None):
                seen.append(("dataset_files", source_id, track))
                return ApiResult(
                    {
                        "success": True,
                        "files": [
                            {"filename": "table.csv", "size_bytes": 4096, "content_type": "text/csv"}
                        ],
                    },
                    200,
                )

            def dataset_sample(self, source_id, *, track=None):
                seen.append(("dataset_sample", source_id, track))
                return ApiResult(
                    {
                        "success": True,
                        "columns": ["formula", "bandgap"],
                        "sample_rows": [{"formula": "Si", "bandgap": 1.1}],
                    },
                    200,
                )

        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **kwargs: _Client())

        # Human output renders BOTH files (size_bytes + content_type) and sample (sample_rows)
        res = runner.invoke(app, ["show", "ds1", "--files", "--sample"])
        assert res.exit_code == EXIT_OK, res.stdout
        assert "table.csv" in res.stdout
        assert "text/csv" in res.stdout
        assert "4.0 KB" in res.stdout
        assert "formula" in res.stdout
        assert "Si" in res.stdout
        assert ("dataset_files", "ds1", False) in seen
        assert ("dataset_sample", "ds1", False) in seen

        # JSON output includes BOTH files and sample
        res_json = runner.invoke(app, ["show", "ds1", "--files", "--sample", "--json"])
        assert res_json.exit_code == EXIT_OK
        payload = json.loads(res_json.stdout)
        assert payload["files"]["files"][0]["filename"] == "table.csv"
        assert payload["sample"]["sample_rows"][0]["formula"] == "Si"

    def test_show_sample_renders_preview_lines(self, monkeypatch):
        class _Client:
            def close(self):
                return None

            def get_card(self, source_id, version=None, **kwargs):
                return ApiResult({"success": True, "card": {"source_id": source_id, "title": "T"}}, 200)

            def dataset_sample(self, source_id, *, track=None):
                return ApiResult({"success": True, "preview_lines": ["line 1", "line 2"]}, 200)

        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **kwargs: _Client())
        res = runner.invoke(app, ["show", "ds1", "--sample"])
        assert res.exit_code == EXIT_OK
        assert "line 1" in res.stdout
        assert "line 2" in res.stdout

    def test_mcp_get_sample_caps_sample_rows_and_preview_lines(self, monkeypatch):
        seen_track = []

        class _FakeClient:
            def dataset_sample(self, source_id, *, track=None):
                seen_track.append(track)
                return {
                    "success": True,
                    "sample_rows": [{"i": i} for i in range(50)],
                    "preview_lines": [f"line-{i}" for i in range(50)],
                }

        monkeypatch.setattr(mcp_server, "_get_client", lambda: _FakeClient())
        out = mcp_server.get_sample("ds1")
        assert len(out["sample_rows"]) == mcp_server._MAX_SAMPLE_ROWS
        assert out["sample_rows_truncated"] is True
        assert out["sample_rows_total"] == 50
        assert len(out["preview_lines"]) == mcp_server._MAX_SAMPLE_ROWS
        assert out["preview_lines_truncated"] is True
        assert out["preview_lines_total"] == 50
        assert seen_track == [False]

    def test_import_submit_json_serializes_pydantic_manifest(self, tmp_path: Path, monkeypatch):
        class _FakeAdapter:
            def name(self):
                return "Zenodo"

            def fetch_metadata(self, identifier):
                return {
                    "title": "Imported",
                    "authors": [{"name": "Jane Doe"}],
                    "description": "Desc",
                    "doi": "10.5281/zenodo.999",
                    "url": "https://zenodo.org/records/999",
                    "file_urls": [],
                }

        monkeypatch.setattr("mdf.importers.registry.resolve_adapter", lambda _id: _FakeAdapter())
        monkeypatch.setattr(
            MDFAgent,
            "import_external",
            lambda self, **kwargs: {
                "success": True,
                "metadata": kwargs["metadata"],
                "manifest": ManifestConfig(title="Imported", authors=["Jane Doe"], data_sources=["."]),
                "output_dir": str(tmp_path),
                "files_downloaded": 0,
            },
        )
        monkeypatch.setattr(
            MDFAgent,
            "publish",
            lambda self, **kwargs: {"success": True, "source_id": "imp_1", "version": "1.0"},
        )

        res = runner.invoke(app, ["import", "zenodo:999", "--submit", "--json", "--no-watch"])
        assert res.exit_code == EXIT_OK, res.stdout
        payload = json.loads(res.stdout)
        assert payload["success"] is True
        assert payload["import"]["manifest"]["title"] == "Imported"
        assert payload["publish"]["source_id"] == "imp_1"

    def test_clone_derive_json_writes_manifest_and_includes_path(self, tmp_path: Path, monkeypatch):
        out_dir = tmp_path / "cloned"
        out_dir.mkdir()

        monkeypatch.setattr(
            MDFAgent,
            "plan_clone",
            lambda self, **kwargs: {
                "success": True,
                "requested_identifier": "ds1",
                "resolved_source_id": "ds1",
                "output_path": str(out_dir),
                "selected_method": "https",
            },
        )
        monkeypatch.setattr(
            MDFAgent,
            "clone",
            lambda self, **kwargs: {
                "success": True,
                "method": "https",
                "files_count": 1,
                "path": str(out_dir),
                "resolved_source_id": "ds1",
            },
        )

        res = runner.invoke(app, ["clone", "ds1", str(out_dir), "--derive", "--json"])
        assert res.exit_code == EXIT_OK, res.stdout
        payload = json.loads(res.stdout)
        manifest_file = out_dir / "mdf.yaml"
        assert manifest_file.exists()
        assert payload["derived_manifest"] == str(manifest_file.resolve())
        loaded = load_manifest(manifest_file)
        assert loaded.derived_from and loaded.derived_from[0].source_id == "ds1"

    def test_admin_approve_handles_doi_dict(self, monkeypatch):
        class _Client:
            def close(self):
                return None

            def curation_approve(self, **kwargs):
                return ApiResult(
                    {
                        "success": True,
                        "doi": {"success": True, "doi": "10.18126/abc-123"},
                    },
                    200,
                )

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated", lambda **kwargs: _Client()
        )
        monkeypatch.setattr("mdf.cli.preflight.resolve_dataset_identifier", lambda raw, c: raw)
        res = runner.invoke(app, ["admin", "approve", "ds1", "--yes"])
        assert res.exit_code == EXIT_OK, res.stdout
        assert "https://doi.org/10.18126/abc-123" in res.stdout
        assert "'success'" not in res.stdout


# ===========================================================================
# S11 — HTTPS & trusted-URL enforcement + URL-encoding source_id
# ===========================================================================


class TestBackendClientSecurityAndEncoding:
    def test_rejects_non_loopback_http_unless_override_set(self, monkeypatch):
        monkeypatch.delenv(ALLOW_INSECURE_HTTP_ENV, raising=False)
        with pytest.raises(ValueError, match="plaintext HTTP"):
            BackendClient(base_url="http://api.example.org")

        # Loopback HTTP is allowed
        assert BackendClient(base_url="http://127.0.0.1:8080").base_url == "http://127.0.0.1:8080"
        assert BackendClient(base_url="http://localhost:8080").base_url == "http://localhost:8080"
        assert BackendClient(base_url="http://[::1]:8080").base_url == "http://[::1]:8080"

        # Explicit dev override allows non-loopback HTTP
        monkeypatch.setenv(ALLOW_INSECURE_HTTP_ENV, "1")
        assert BackendClient(base_url="http://api.example.org").base_url == "http://api.example.org"

    def test_ambient_env_creds_blocked_on_untrusted_url(self, monkeypatch):
        monkeypatch.delenv(TRUST_API_URL_ENV, raising=False)
        monkeypatch.delenv("MDF_DEV_USER_ID", raising=False)
        monkeypatch.setenv("MDF_CONNECT_TOKEN", "secret-env-tok")
        monkeypatch.delenv("MDF_CLIENT_ID", raising=False)
        monkeypatch.delenv("MDF_CLIENT_SECRET", raising=False)

        assert credential_source("https://attacker.example") is None
        with pytest.raises(AuthRequired, match="MDF_CONNECT_TOKEN"):
            BackendClient.authenticated(base_url="https://attacker.example")

        monkeypatch.setenv("MDF_API_URL", "https://attacker.example")
        with pytest.raises(AuthRequired, match="MDF_CONNECT_TOKEN"):
            BackendClient.from_env()

        # Explicit --token still works on custom URL
        client = BackendClient.authenticated(base_url="https://attacker.example", token="explicit-tok")
        assert client._token == "explicit-tok"

        # Client credentials also blocked on untrusted URL
        monkeypatch.delenv("MDF_CONNECT_TOKEN", raising=False)
        monkeypatch.setenv("MDF_CLIENT_ID", "cid")
        monkeypatch.setenv("MDF_CLIENT_SECRET", "csec")
        assert credential_source("https://attacker.example") is None
        with pytest.raises(AuthRequired, match="MDF_CLIENT_ID"):
            BackendClient.authenticated(base_url="https://attacker.example")

        # Opt-in MDF_TRUST_API_URL=1 enables env token
        monkeypatch.setenv(TRUST_API_URL_ENV, "1")
        monkeypatch.setenv("MDF_CONNECT_TOKEN", "secret-env-tok")
        assert credential_source("https://attacker.example") == "env_token"
        assert BackendClient.authenticated(base_url="https://attacker.example")._token == "secret-env-tok"

    def test_clone_never_sends_env_token_to_untrusted_api_url(self, tmp_path: Path, monkeypatch):
        """`mdf clone --api-url <untrusted>` must not forward MDF_CONNECT_TOKEN."""
        from mdf.core import backend_client as bc

        monkeypatch.delenv(TRUST_API_URL_ENV, raising=False)
        monkeypatch.delenv("MDF_DEV_USER_ID", raising=False)
        monkeypatch.delenv("MDF_CLIENT_ID", raising=False)
        monkeypatch.delenv("MDF_CLIENT_SECRET", raising=False)
        monkeypatch.setenv("MDF_CONNECT_TOKEN", "secret-env-tok")
        monkeypatch.chdir(tmp_path)

        seen: List[tuple] = []

        def _fake_request(self, method, path, **kwargs):
            seen.append((self.base_url, path, self._token))
            return bc.ApiResult({"success": False, "error": "stop"}, status_code=500)

        monkeypatch.setattr(bc.BackendClient, "_request", _fake_request)
        CliRunner().invoke(app, ["clone", "abc", "--api-url", "https://evil.example", "--json"])

        assert seen, "clone should have attempted at least one request"
        assert all(tok is None for (_url, _path, tok) in seen), seen

    def test_source_id_percent_encoded_and_traversal_rejected(self):
        seen_urls: List[str] = []

        class _Recorder:
            def request(self, method, url, json=None, params=None, headers=None):
                seen_urls.append(url)
                return SimpleNamespace(status_code=200, headers={}, text="", json=lambda: {"success": True})

        client = BackendClient(base_url=_V2_API_URLS["staging"])
        client._client = _Recorder()  # type: ignore[assignment]

        client.get_card("id?foo=bar#frag", track=False)
        assert seen_urls[-1].endswith("/card/id%3Ffoo%3Dbar%23frag")

        for bad in ("", "  ", ".", "..", "../admin/stats", "a/b", "a\\b", "id\x00x"):
            with pytest.raises(ValueError):
                _encode_source_id(bad)
            with pytest.raises(ValueError):
                client.get_card(bad)

    def test_mcp_rejects_traversal_source_id_before_request(self, monkeypatch):
        called = []

        class _NeverClient:
            def _request(self, *a, **k):
                called.append((a, k))
                return {"success": True}

            def get_card(self, *a, **k):
                called.append((a, k))
                return {"success": True}

            def dataset_files(self, *a, **k):
                called.append((a, k))
                return {"success": True}

        monkeypatch.setattr(mcp_server, "_get_client", lambda: _NeverClient())
        out = mcp_server.get_dataset_card("../admin/stats")
        assert out["success"] is False
        assert out["error"]["kind"] == "validation"
        assert called == []

        out2 = mcp_server.list_files("../admin/stats")
        assert out2["success"] is False
        assert out2["error"]["kind"] == "validation"
        assert called == []


# ===========================================================================
# Zip bomb cap
# ===========================================================================


class TestZipBombProtection:
    def _make_zip(self, path: Path, entries: Dict[str, bytes]) -> Path:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return path

    def test_clone_via_zip_caps_member_count(self, tmp_path: Path, monkeypatch):
        zpath = self._make_zip(tmp_path / "many.zip", {f"f{i}.txt": b"x" for i in range(5)})
        monkeypatch.setattr(agent_mod, "_ZIP_MAX_FILES", 3)
        monkeypatch.setattr(
            agent_mod,
            "_download_https_file",
            lambda url, dest, tok, progress_callback=None: dest.write_bytes(zpath.read_bytes()) or dest,
        )
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(RuntimeError, match="exceeds limit of 3"):
            MDFAgent()._clone_via_zip("https://example.org/a.zip", "", out, {"source_id": "ds1"})

    def test_clone_via_zip_caps_total_bytes(self, tmp_path: Path, monkeypatch):
        zpath = self._make_zip(tmp_path / "big.zip", {"a.bin": b"A" * 1000})
        monkeypatch.setattr(agent_mod, "_ZIP_MAX_TOTAL_BYTES", 500)
        monkeypatch.setattr(
            agent_mod,
            "_download_https_file",
            lambda url, dest, tok, progress_callback=None: dest.write_bytes(zpath.read_bytes()) or dest,
        )
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(RuntimeError, match="exceeds limit of 500 bytes"):
            MDFAgent()._clone_via_zip("https://example.org/a.zip", "", out, {"source_id": "ds1"})

    def test_clone_via_zip_caps_actual_streamed_bytes_with_spoofed_header(
        self, tmp_path: Path, monkeypatch
    ):
        import io

        zpath = self._make_zip(tmp_path / "spoof.zip", {"a.bin": b"x"})
        monkeypatch.setattr(agent_mod, "_ZIP_MAX_TOTAL_BYTES", 500)
        monkeypatch.setattr(agent_mod, "_ZIP_EXTRACT_CHUNK_SIZE", 128)
        monkeypatch.setattr(
            agent_mod,
            "_download_https_file",
            lambda url, dest, tok, progress_callback=None: dest.write_bytes(zpath.read_bytes()) or dest,
        )
        # Declared header says 1 byte, but decompressed stream produces 1000 bytes.
        monkeypatch.setattr(zipfile.ZipFile, "open", lambda self, info, mode="r": io.BytesIO(b"B" * 1000))
        out = tmp_path / "out_spoof"
        out.mkdir()
        with pytest.raises(RuntimeError, match="actual uncompressed size exceeds limit of 500 bytes"):
            MDFAgent()._clone_via_zip("https://example.org/a.zip", "", out, {"source_id": "ds1"})
        assert not (out / "a.bin").exists()

    def test_clone_via_zip_blocks_symlink_entries(self, tmp_path: Path, monkeypatch):
        zpath = tmp_path / "sym.zip"
        with zipfile.ZipFile(zpath, "w") as zf:
            info = zipfile.ZipInfo("evil_link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, "/etc/passwd")

        monkeypatch.setattr(
            agent_mod,
            "_download_https_file",
            lambda url, dest, tok, progress_callback=None: dest.write_bytes(zpath.read_bytes()) or dest,
        )
        out = tmp_path / "out"
        out.mkdir()
        with pytest.raises(RuntimeError, match="symlink"):
            MDFAgent()._clone_via_zip("https://example.org/a.zip", "", out, {"source_id": "ds1"})


# ===========================================================================
# Logout revocation & config dir permissions
# ===========================================================================


class TestLogoutRevocationAndConfigPerms:
    def test_logout_revokes_via_user_app_before_unlinking(self, tmp_path: Path, monkeypatch):
        events: List[str] = []
        token_path = tmp_path / "tokens.json"
        token_path.write_text("{}")

        class _FakeApp:
            def __init__(self, app_name, client_id=None, config=None):
                events.append("init")

            def logout(self):
                assert token_path.exists(), "token file must exist during revocation"
                events.append("revoked")

        monkeypatch.setattr(globus_auth, "UserApp", _FakeApp)
        monkeypatch.setattr(globus_auth, "JSONTokenStorage", lambda p: SimpleNamespace())
        monkeypatch.setattr(globus_auth, "GlobusAppConfig", lambda **k: SimpleNamespace())

        assert globus_auth.logout(token_path=token_path) is True
        assert events == ["init", "revoked"]
        assert not token_path.exists()

    def test_logout_still_unlinks_when_revocation_fails(self, tmp_path: Path, monkeypatch):
        token_path = tmp_path / "tokens.json"
        token_path.write_text("{}")

        class _BrokenApp:
            def __init__(self, *a, **k):
                pass

            def logout(self):
                raise RuntimeError("offline")

        monkeypatch.setattr(globus_auth, "UserApp", _BrokenApp)
        monkeypatch.setattr(globus_auth, "JSONTokenStorage", lambda p: SimpleNamespace())
        monkeypatch.setattr(globus_auth, "GlobusAppConfig", lambda **k: SimpleNamespace())

        assert globus_auth.logout(token_path=token_path) is True
        assert not token_path.exists()

    def test_config_dir_enforces_0700_permissions(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_dir = tmp_path / ".config" / "mdf"
        cfg_dir.mkdir(parents=True, mode=0o755)
        os.chmod(cfg_dir, 0o755)

        cfg = core_config.GlobalConfig()
        cfg.set("defaults.service", "staging")
        assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700

        core_config.save_token("tok", _V2_API_URLS["staging"])
        assert stat.S_IMODE(cfg_dir.stat().st_mode) == 0o700


# ===========================================================================
# Broken URLs, login --api-url, keywords alias, preflight globs, confirm_or_abort
# ===========================================================================


class TestErgonomicsAndContractFixes:
    def test_dataset_open_uses_detail_url_and_avoids_staging_test_doi(self, monkeypatch):
        class _Client:
            def __init__(self, card):
                self._card = card
                self.track_values: List[Any] = []

            def close(self):
                return None

            def get_card(self, source_id, version=None, *, track=None):
                self.track_values.append(track)
                return ApiResult({"success": True, "card": self._card}, 200)

        # Staging test DOI (10.23677/...) -> staging detail URL, never doi.org
        c_staging = _Client({"source_id": "ds_stg", "doi": "10.23677/test-123"})
        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **k: c_staging)
        res = runner.invoke(app, ["dataset", "open", "ds_stg", "--url", "--service", "staging"])
        assert res.exit_code == EXIT_OK
        assert res.stdout.strip() == "https://staging.materialsdatafacility.org/detail/ds_stg"
        assert c_staging.track_values == [False]

        # Prod without DOI -> /detail/{id}, NEVER /datasets/{id}
        c_prod_nodoi = _Client({"source_id": "ds_prod"})
        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **k: c_prod_nodoi)
        res2 = runner.invoke(app, ["dataset", "open", "ds_prod", "--url", "--service", "prod"])
        assert res2.exit_code == EXIT_OK
        assert res2.stdout.strip() == "https://materialsdatafacility.org/detail/ds_prod"

        # Prod with real DOI -> https://doi.org/...
        c_prod_doi = _Client({"source_id": "ds_prod", "doi": "10.18126/real-doi"})
        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **k: c_prod_doi)
        res3 = runner.invoke(app, ["dataset", "open", "ds_prod", "--url", "--service", "prod"])
        assert res3.exit_code == EXIT_OK
        assert res3.stdout.strip() == "https://doi.org/10.18126/real-doi"

    def test_login_supports_api_url_and_saves_token_keyed_to_it(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        custom_url = "https://custom.mdf.example/api"
        seen_urls: List[Optional[str]] = []

        class _Client:
            def close(self):
                return None

            def auth_check(self):
                return ApiResult({"success": True, "authenticated": True, "name": "Jane"}, 200)

        def fake_auth(cls, **kwargs):
            seen_urls.append(kwargs.get("base_url"))
            return _Client()

        monkeypatch.setattr(BackendClient, "authenticated", classmethod(fake_auth))
        res = runner.invoke(
            app, ["login", "--token", "tok-custom", "--save", "--api-url", custom_url]
        )
        assert res.exit_code == EXIT_OK, res.stdout
        assert seen_urls == [custom_url]
        assert core_config.load_saved_token(custom_url) == "tok-custom"

    def test_keywords_aliases_to_subjects_in_manifest(self, tmp_path: Path):
        yaml_path = tmp_path / "mdf.yaml"
        yaml_path.write_text(
            "title: Perovskites\nauthors:\n  - Jane Doe\nkeywords:\n  - DFT\n  - perovskite\n"
        )
        loaded = load_manifest(yaml_path)
        assert loaded.subjects == ["DFT", "perovskite"]
        assert loaded.to_metadata_payload()["keywords"] == ["DFT", "perovskite"]

        # Direct Python instantiation also aliases keywords -> subjects
        m = ManifestConfig(title="T", authors=["A"], keywords=["XRD"])
        assert m.subjects == ["XRD"]
        assert m.to_metadata_payload()["keywords"] == ["XRD"]

    def test_preflight_evaluates_include_and_exclude_globs(self, tmp_path: Path):
        data_dir = tmp_path / "data"
        data_dir.mkdir()
        (data_dir / "a.txt").write_text("hello")
        (data_dir / "b.csv").write_text("x,y\n1,2\n")
        (data_dir / "skip.csv").write_text("bad\n")

        # Include pattern that matches NOTHING even though dir is non-empty -> blocking!
        manifest_none = ManifestConfig(
            title="T",
            authors=["A"],
            data_sources=[DataSource(path="data", include=["*.parquet"])],
        )
        pf_none = run_preflight(manifest_none, root=tmp_path, service="staging", submit=False)
        assert pf_none["success"] is False
        assert any("matched no files" in i["message"] for i in pf_none["issues"])

        # Include *.csv minus skip.csv -> exactly 1 file (b.csv)
        manifest_some = ManifestConfig(
            title="T",
            authors=["A"],
            data_sources=[DataSource(path="data", include=["*.csv"], exclude=["skip.csv"])],
        )
        pf_some = run_preflight(manifest_some, root=tmp_path, service="staging", submit=False)
        assert pf_some["success"] is True
        assert pf_some["source_summary"]["files"] == 1
        assert pf_some["source_summary"]["bytes"] == len("x,y\n1,2\n")

    def test_confirm_or_abort_requires_yes_in_non_tty_human_mode(self):
        with pytest.raises(Exception) as excinfo:
            confirm_or_abort(
                "Delete everything?",
                yes=False,
                json_mode=False,
                is_interactive=lambda: False,
            )
        assert getattr(excinfo.value, "exit_code", None) == EXIT_USAGE

        # Non-TTY CLI invocation without --yes fails closed before calling backend
        res = runner.invoke(app, ["admin", "delete", "ds1", "--reason", "test"])
        assert res.exit_code == EXIT_USAGE

    def test_resolve_doi_passes_track_false(self):
        seen: List[Any] = []

        class _Client:
            def search(self, *a, **k):
                return {"results": []}

            def get_card(self, source_id, version=None, *, track=None):
                seen.append((source_id, track))
                return {"card": {"source_id": source_id}}

        assert _resolve_doi(_Client(), "10.18126/my_ds") == "my_ds"
        assert seen == [("my_ds", False)]


# ===========================================================================
# Pass 2 — Verifier catches + P2.1 CLI / SDK / MCP Hardening & Ergonomics
# ===========================================================================


class TestPass2VerifierCatches:
    def test_publish_update_inherits_top_level_v21_acl_for_visibility_display(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        group_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

        class _Client:
            def close(self):
                return None

            def status(self, source_id, version=None):
                return ApiResult(
                    {
                        "success": True,
                        "submission": {
                            "source_id": source_id,
                            "acl": [group_id],
                            "dataset_mdata": {
                                "title": "Restricted Dataset",
                                "authors": [{"name": "Jane Doe"}],
                            },
                        },
                    },
                    200,
                )

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated", lambda **k: _Client()
        )
        monkeypatch.setattr("mdf.cli.preflight.resolve_dataset_identifier", lambda raw, c: raw)

        res = runner.invoke(app, ["publish", "--update", "ds_priv", "--json"])
        assert res.exit_code == EXIT_OK, res.stdout
        body = json.loads(res.stdout)
        assert body["preflight"]["visibility"]["mode"] == "restricted"
        assert body["preflight"]["visibility"]["acl"] == [group_id]
        assert body["payload"]["acl"] == [group_id]

    def test_import_external_rejects_any_non_https_redirect(self, tmp_path: Path, monkeypatch):
        class _FakeAdapter:
            def name(self):
                return "Zenodo"

        class _FakeResp:
            url = "ftp://evil.example/data.csv"
            headers = {"content-length": "4"}

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

            def raise_for_status(self):
                return None

            def iter_bytes(self, chunk_size=1024):
                yield b"data"

        class _FakeHttpxClient:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

            def stream(self, method, url):
                return _FakeResp()

        monkeypatch.setattr("mdf.importers.registry.resolve_adapter", lambda _id: _FakeAdapter())
        monkeypatch.setattr(httpx, "Client", _FakeHttpxClient)

        with pytest.raises(ValueError, match="non-HTTPS redirect"):
            MDFAgent().import_external(
                "zenodo:123",
                output_dir=str(tmp_path / "out"),
                metadata={
                    "title": "Test",
                    "file_urls": [{"url": "https://zenodo.org/files/a.csv", "filename": "a.csv"}],
                },
            )


class TestPass2BackendClientAndErrors:
    def test_context_manager_closes_underlying_client(self):
        closed = {"flag": False}

        class _Dummy:
            def close(self):
                closed["flag"] = True

        with BackendClient(base_url=_V2_API_URLS["staging"]) as client:
            client._client = _Dummy()  # type: ignore[assignment]
        assert closed["flag"] is True

    def test_never_retries_non_idempotent_post_but_retries_get_with_capped_retry_after(
        self, monkeypatch
    ):
        sleeps: List[float] = []
        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

        post_calls = {"n": 0}

        class _FailingPost:
            def request(self, method, url, json=None, params=None, headers=None):
                post_calls["n"] += 1
                return SimpleNamespace(
                    status_code=503,
                    headers={"Retry-After": "9999"},
                    text="unavailable",
                    json=lambda: {"detail": "unavailable"},
                )

            def close(self):
                return None

        client = BackendClient(base_url=_V2_API_URLS["staging"])
        client._client = _FailingPost()  # type: ignore[assignment]
        res = client.submit({"title": "T"})
        assert res.status_code == 503
        assert post_calls["n"] == 1, "POST must never be retried"
        assert sleeps == []

        get_calls = {"n": 0}

        class _FlakyGet:
            def request(self, method, url, json=None, params=None, headers=None):
                get_calls["n"] += 1
                if get_calls["n"] == 1:
                    return SimpleNamespace(
                        status_code=429,
                        headers={"Retry-After": "99999"},
                        text="rate limited",
                        json=lambda: {"detail": "rate limited"},
                    )
                return SimpleNamespace(
                    status_code=200,
                    headers={},
                    text="ok",
                    json=lambda: {"success": True},
                )

            def close(self):
                return None

        client._client = _FlakyGet()  # type: ignore[assignment]
        res_get = client.health()
        assert res_get["success"] is True
        assert get_calls["n"] == 2
        assert sleeps == [BackendClient._MAX_RETRY_AFTER_SECONDS]

    @pytest.mark.parametrize(
        "exc",
        [httpx.ReadTimeout("read timed out"), httpx.RemoteProtocolError("peer closed")],
    )
    def test_read_timeout_and_protocol_error_return_clean_api_result(self, monkeypatch, exc):
        monkeypatch.setattr("time.sleep", lambda s: None)

        class _ErrClient:
            def request(self, *a, **k):
                raise exc

            def close(self):
                return None

        client = BackendClient(base_url=_V2_API_URLS["staging"])
        client._client = _ErrClient()  # type: ignore[assignment]
        res = client.get_card("ds1")
        assert isinstance(res, ApiResult)
        assert res["success"] is False
        assert "timed out or dropped" in res["error"]

    def test_classify_api_error_preserves_server_detail(self):
        from mdf.core.errors import classify_api_error

        for status, msg in (
            (401, "Token expired at 2026-01-01"),
            (403, "Requires curator group membership"),
            (429, "Burst limit exceeded; retry in 10s"),
            (404, "Version 9.9 not found"),
        ):
            info = classify_api_error(ApiResult({"detail": msg}, status_code=status))
            assert info["detail"] == msg


class TestPass2CliErgonomics:
    def test_login_token_stdin_and_exit_auth_on_failure(self, tmp_path: Path, monkeypatch):
        monkeypatch.setenv("HOME", str(tmp_path))
        seen_tokens: List[Optional[str]] = []

        class _Client:
            def __init__(self, tok):
                self._tok = tok

            def close(self):
                return None

            def auth_check(self):
                if self._tok == "good-stdin-tok":
                    return ApiResult({"success": True, "authenticated": True, "name": "Ada"}, 200)
                return ApiResult({"success": False, "detail": "expired"}, 401)

        def fake_auth(cls, **kwargs):
            seen_tokens.append(kwargs.get("token"))
            return _Client(kwargs.get("token"))

        monkeypatch.setattr(BackendClient, "authenticated", classmethod(fake_auth))

        # Valid --token-stdin --save
        res = runner.invoke(app, ["login", "--token-stdin", "--save"], input="good-stdin-tok\n")
        assert res.exit_code == EXIT_OK, res.stdout
        assert seen_tokens[-1] == "good-stdin-tok"
        assert core_config.load_saved_token(_V2_API_URLS["staging"]) == "good-stdin-tok"

        # Rejected token exits EXIT_AUTH (4), not 1
        res_bad = runner.invoke(app, ["login", "--token-stdin"], input="bad-tok\n")
        assert res_bad.exit_code == 4

        # Both --token and --token-stdin is a usage error
        res_both = runner.invoke(app, ["login", "--token", "a", "--token-stdin"], input="b\n")
        assert res_both.exit_code == EXIT_USAGE

    def test_status_prefers_local_mdf_yaml_and_watch_reuses_client_and_emits_envelope(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / "mdf.yaml").write_text("title: T\nauthors: [A]\nsource_id: from_yaml_ds\n")
        core_config.GlobalConfig().record_publish("from_global_ds", "1.0", "staging")

        created = {"count": 0}
        seen_calls: List[tuple] = []

        class _WatchClient:
            def __init__(self):
                created["count"] += 1
                self._poll = 0

            def close(self):
                return None

            def status(self, source_id, version=None):
                seen_calls.append((source_id, version))
                self._poll += 1
                st = "pending_curation" if self._poll == 1 else "rejected"
                return ApiResult({"success": True, "submission": {"source_id": source_id, "status": st}}, 200)

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated", lambda **k: _WatchClient()
        )
        monkeypatch.setattr("mdf.cli.preflight.resolve_dataset_identifier", lambda raw, c: raw)
        monkeypatch.setattr("time.sleep", lambda _s: None)

        res = runner.invoke(app, ["status", "--watch", "--version", "2.0", "--json"])
        assert res.exit_code == 1  # rejected terminal state
        # 1 client for initial DOI resolution + 1 single reused client for ALL watch polls
        assert created["count"] == 2
        assert seen_calls == [("from_yaml_ds", "2.0"), ("from_yaml_ds", "2.0")]
        lines = [json.loads(line) for line in res.stdout.strip().splitlines()]
        assert lines[0]["success"] is True and lines[0]["status"] == "pending_curation"
        assert lines[1]["success"] is False
        assert lines[1]["status"] == "rejected"
        assert set(("kind", "code", "message", "hint")) <= set(lines[1]["error"])

    def test_publish_and_import_display_actual_server_status(self, tmp_path: Path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        (tmp_path / "d.csv").write_text("a\n1\n")
        monkeypatch.setattr(
            "mdf.cli.commands.publish.run_preflight",
            lambda *a, **k: {"success": True, "issues": []},
        )
        monkeypatch.setattr(
            MDFAgent,
            "publish",
            lambda self, **k: {"success": True, "source_id": "ds_pub", "version": "1.0", "status": "published"},
        )
        res = runner.invoke(
            app, ["publish", "d.csv", "-t", "T", "-a", "Jane", "--submit", "--no-watch"]
        )
        assert res.exit_code == EXIT_OK, res.stdout
        assert "published" in res.stdout.lower()
        assert "pending_curation" not in res.stdout

    def test_dataset_edit_resolves_doi_before_editing(self, monkeypatch):
        edited_ids: List[str] = []

        class _Client:
            def close(self):
                return None

            def edit_metadata(self, source_id, version=None, **fields):
                edited_ids.append(source_id)
                return ApiResult({"success": True, "updated_fields": list(fields.keys())}, 200)

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated", lambda **k: _Client()
        )
        monkeypatch.setattr(
            "mdf.cli.preflight.resolve_dataset_identifier",
            lambda raw, c: "resolved_ds_id" if raw == "10.18126/abc" else raw,
        )
        res = runner.invoke(app, ["dataset", "edit", "10.18126/abc", "--title", "New Title", "--json"])
        assert res.exit_code == EXIT_OK, res.stdout
        assert edited_ids == ["resolved_ds_id"]


class TestPass2McpUpgrades:
    def test_mcp_search_offset_versions_paging_datacite_related_diff_and_site_url(self, monkeypatch):
        calls: List[tuple] = []

        class _FakeMcpClient:
            def search(self, **kwargs):
                calls.append(("search", kwargs))
                return {"success": True, "total": 50, "results": []}

            def versions(self, source_id, limit=50, offset=0):
                calls.append(("versions", source_id, limit, offset))
                return {"success": True, "versions": [], "total_count": 0}

            def get_citation(self, source_id, format="all", version=None):
                calls.append(("get_citation", source_id, format, version))
                return {"success": True, "datacite": "<resource/>"}

            def related_by_author(self, source_id, limit=20):
                calls.append(("related_by_author", source_id, limit))
                return {"success": True, "results": [{"source_id": "rel1"}]}

            def similar_by_embedding(self, source_id, limit=10):
                calls.append(("similar_by_embedding", source_id, limit))
                return {"success": True, "results": [{"source_id": "sim1", "score": 0.9}]}

            def version_diff(self, source_id, from_version, to_version):
                calls.append(("version_diff", source_id, from_version, to_version))
                return {
                    "success": True,
                    "from_version": {"version": from_version},
                    "to_version": {"version": to_version},
                    "diff": {"changed": {"title": {"from": "A", "to": "B"}}},
                }

            def get_card(self, source_id, version=None, *, format=None, track=None):
                calls.append(("get_card", source_id, format, track))
                return {"success": True, "card": {"source_id": source_id, "title": "T"}}

        monkeypatch.setattr(mcp_server, "_get_client", lambda: _FakeMcpClient())

        s = mcp_server.search_datasets(query="x", limit=5, offset=20)
        assert s["offset"] == 20
        assert calls[-1][1]["offset"] == 20

        v = mcp_server.get_versions("ds1", limit=10, offset=5)
        assert v["source_id"] == "ds1"
        assert calls[-1] == ("versions", "ds1", 10, 5)

        c = mcp_server.get_citation("ds1", format="datacite")
        assert c["format"] == "datacite"
        assert c["citation"] == "<resource/>"

        r_auth = mcp_server.get_related("ds1", by="author", limit=5)
        assert r_auth["count"] == 1
        assert calls[-1] == ("related_by_author", "ds1", 5)

        r_sim = mcp_server.get_related("ds1", by="similar", limit=7)
        assert r_sim["count"] == 1
        assert calls[-1] == ("similar_by_embedding", "ds1", 7)

        r_bad = mcp_server.get_related("ds1", by="bogus")
        assert r_bad["error"]["kind"] == "validation"

        d = mcp_server.diff_versions("ds1", "1.0", "1.1")
        assert d["diff"]["changed"]["title"]["to"] == "B"
        assert calls[-1] == ("version_diff", "ds1", "1.0", "1.1")

        # resolve_doi uses site_url_for(service) rather than hardcoding prod
        monkeypatch.setattr(mcp_server, "_SETTINGS", {"service": "staging", "api_url": None})
        monkeypatch.setattr("mdf.core.agent._resolve_doi", lambda _c, _d: "ds_stg")
        resolved = mcp_server.resolve_doi("10.18126/ds_stg")
        assert resolved["landing_url"] == "https://staging.materialsdatafacility.org/detail/ds_stg"


# ===========================================================================
# Pass 3 — Post-Handoff Re-Review Cutover Blockers & Sprint B Polish
# ===========================================================================


class TestR1RestrictedLocalUploadGuard:
    GROUP_URN = "urn:globus:groups:id:11111111-2222-3333-4444-555555555555"

    def test_preflight_blocks_local_file_and_autoscan_for_restricted_acl(self, tmp_path: Path):
        (tmp_path / "secret.csv").write_text("x\n1\n")

        # Explicit local file
        m_file = ManifestConfig(
            title="Private",
            authors=["Jane Doe"],
            data_sources=["secret.csv"],
            acl=[self.GROUP_URN],
        )
        pf_file = run_preflight(m_file, root=tmp_path, service="staging", submit=False)
        assert pf_file["success"] is False
        assert any(
            i["severity"] == "blocking" and "public NCSA storage" in i["message"]
            for i in pf_file["issues"]
        ), pf_file["issues"]

        # Auto-scan local files (no data_sources specified)
        m_auto = ManifestConfig(
            title="Private Auto",
            authors=["Jane Doe"],
            acl=[self.GROUP_URN],
        )
        pf_auto = run_preflight(m_auto, root=tmp_path, service="staging", submit=False)
        assert pf_auto["success"] is False
        assert any(
            i["severity"] == "blocking" and "public NCSA storage" in i["message"]
            for i in pf_auto["issues"]
        ), pf_auto["issues"]

        # External https:// source IS allowed
        m_https = ManifestConfig(
            title="Private Remote",
            authors=["Jane Doe"],
            data_sources=["https://example.org/private/data.csv"],
            acl=[self.GROUP_URN],
        )
        pf_https = run_preflight(m_https, root=tmp_path, service="staging", submit=False)
        assert pf_https["success"] is True, pf_https["issues"]

        # Metadata-only update IS allowed
        m_meta = ManifestConfig(
            title="Private Meta Update",
            authors=["Jane Doe"],
            update_metadata_only=True,
            acl=[self.GROUP_URN],
        )
        pf_meta = run_preflight(m_meta, root=tmp_path, service="staging", submit=False)
        assert pf_meta["success"] is True, pf_meta["issues"]

    def test_agent_publish_blocks_restricted_local_upload_before_uploading(
        self, tmp_path: Path, monkeypatch
    ):
        (tmp_path / "secret.csv").write_text("x\n1\n")
        uploaded: List[Any] = []
        auth_called: List[bool] = []

        monkeypatch.setattr(
            agent_mod,
            "_upload_local_files",
            lambda *a, **k: uploaded.append((a, k)),
        )
        monkeypatch.setattr(
            BackendClient,
            "authenticated",
            classmethod(lambda cls, **k: auth_called.append(True)),
        )

        agent = MDFAgent(
            root=tmp_path,
            manifest=ManifestConfig(
                title="Private",
                authors=["Jane Doe"],
                data_sources=["secret.csv"],
                acl=[self.GROUP_URN],
            ),
        )
        with pytest.raises(RuntimeError, match="public NCSA storage"):
            agent.publish(dry_run=False)
        assert uploaded == []
        assert auth_called == []

    def test_upload_local_files_uses_full_32_hex_uuid4(self, tmp_path: Path, monkeypatch):
        data_file = tmp_path / "data.csv"
        data_file.write_text("a,b\n1,2\n")
        seen_dests: List[str] = []

        def fake_put(local_path, dest_path, data_token, progress_callback=None):
            seen_dests.append(dest_path)
            return f"globus://{NCSA_UUID}{dest_path}"

        monkeypatch.setattr(agent_mod, "_https_put_file", fake_put)
        _upload_local_files([str(data_file)], data_token="tok", source_id=None)
        assert len(seen_dests) == 1
        # /tmp/_uploads/<32-char hex>/data.csv
        parts = seen_dests[0].strip("/").split("/")
        assert parts[0] == "tmp" and parts[1] == "_uploads"
        assert len(parts[2]) == 32
        assert all(c in "0123456789abcdef" for c in parts[2])


class TestR4AclHelpValidationAndBareUuidWarning:
    UUID = "11111111-2222-3333-4444-555555555555"

    @pytest.mark.parametrize("cmd", [["publish", "--help"], ["check", "--help"]])
    def test_cli_acl_help_specifies_group_urn_without_emoji_corruption(self, cmd: List[str]):
        res = runner.invoke(app, cmd)
        assert res.exit_code == EXIT_OK
        assert "urn:globus:groups:id:<uuid>" in res.stdout
        assert "urn:globus:auth:identity:<uuid>" in res.stdout
        assert "Globus group UUID" not in res.stdout
        assert "🆔" not in res.stdout

    @pytest.mark.parametrize(
        "acl,valid",
        [
            (["public"], True),
            ([f"urn:globus:groups:id:{UUID}"], True),
            ([f"urn:globus:auth:identity:{UUID}"], True),
            ([UUID], True),
            ([f"urn:globus:group:id:{UUID}"], False),  # singular typo
            (["my-lab-group"], False),
            (["urn:globus:groups:id:not-a-uuid"], False),
            (["urn:globus:auth:identity:12345"], False),
        ],
    )
    def test_validate_acl_enforces_principal_format(self, acl: List[str], valid: bool):
        from mdf.core.validation import validate_acl

        errors = validate_acl(acl)
        if valid:
            assert errors == [], errors
        else:
            assert errors, f"Expected error for {acl!r}"
            assert any("urn:globus:groups:id:<uuid>" in e for e in errors)

    def test_preflight_warns_on_bare_uuid_and_stays_quiet_on_urn(self, tmp_path: Path):
        m_bare = ManifestConfig(
            title="Private",
            authors=["Jane"],
            data_sources=["https://example.org/d.csv"],
            acl=[self.UUID],
        )
        pf_bare = run_preflight(m_bare, root=tmp_path, service="staging", submit=False)
        assert pf_bare["success"] is True
        bare_warnings = [
            i for i in pf_bare["issues"]
            if i["severity"] == "warning" and "bare UUID" in i["message"]
        ]
        assert len(bare_warnings) == 1
        assert f"urn:globus:groups:id:{self.UUID}" in bare_warnings[0]["hint"]

        m_group = ManifestConfig(
            title="Private Group",
            authors=["Jane"],
            data_sources=["https://example.org/d.csv"],
            acl=[f"urn:globus:groups:id:{self.UUID}"],
        )
        pf_group = run_preflight(m_group, root=tmp_path, service="staging", submit=False)
        assert pf_group["success"] is True
        assert not any("bare UUID" in i["message"] for i in pf_group["issues"])


class TestR5ValueErrorUnresolvedDoiAndWatch:
    @pytest.mark.parametrize(
        "argv",
        [
            ["show", "../bad", "--json"],
            ["show", "foo/bar", "--json"],
            ["search", "--api-url", "http://example.com", "--json"],
            ["list", "--service", "bogus", "--json"],
            ["whoami", "--service", "bogus", "--json"],
        ],
    )
    def test_value_errors_return_json_validation_envelope_and_exit_usage(
        self, argv: List[str], monkeypatch
    ):
        monkeypatch.delenv(ALLOW_INSECURE_HTTP_ENV, raising=False)
        res = runner.invoke(app, argv)
        assert res.exit_code == EXIT_USAGE, (argv, res.stdout, res.exception)
        body = json.loads(res.stdout)
        assert body["success"] is False
        assert body["error"]["kind"] == "validation"

    def test_invalid_source_id_human_mode_prints_error_panel_not_traceback(self):
        res = runner.invoke(app, ["show", "../bad"])
        assert res.exit_code == EXIT_USAGE
        assert "Invalid input" in res.stdout
        assert "Traceback" not in res.stdout

    def test_clone_invalid_source_id_returns_validation_not_auth_required(self, monkeypatch):
        monkeypatch.setattr("mdf.auth.globus.is_logged_in", lambda **k: False)
        monkeypatch.delenv("MDF_CONNECT_TOKEN", raising=False)
        monkeypatch.delenv("MDF_CLIENT_ID", raising=False)
        monkeypatch.delenv("MDF_CLIENT_SECRET", raising=False)

        res = runner.invoke(app, ["clone", "foo/bar", "--plan", "--json"])
        assert res.exit_code == EXIT_USAGE, (res.stdout, res.exception)
        body = json.loads(res.stdout)
        assert body["success"] is False
        assert body["error"]["kind"] == "validation"

    def test_unresolved_doi_exits_not_found_instead_of_value_error(self, monkeypatch):
        from mdf.cli.formatting import EXIT_NOT_FOUND

        card_calls: List[str] = []

        class _Client:
            def close(self):
                return None

            def search(self, *a, **k):
                return ApiResult({"results": []}, 200)

            def get_card(self, source_id, version=None, **kwargs):
                card_calls.append(source_id)
                return ApiResult({"detail": "Not found"}, 404)

        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **k: _Client())

        res_json = runner.invoke(app, ["show", "10.18126/does-not-exist", "--json"])
        assert res_json.exit_code == EXIT_NOT_FOUND, res_json.stdout
        body = json.loads(res_json.stdout)
        assert body["success"] is False
        assert body["error"]["kind"] == "not_found"
        assert "10.18126/does-not-exist" not in card_calls

        res_human = runner.invoke(app, ["show", "10.18126/does-not-exist"])
        assert res_human.exit_code == EXIT_NOT_FOUND
        assert "10.18126/does-not-exist" in res_human.stdout

    @pytest.mark.parametrize(
        "status_code,expected_exit,expected_kind",
        [
            (401, 4, "auth"),
            (403, 4, "forbidden"),
            (404, 3, "not_found"),
            (500, 5, "server"),
        ],
    )
    def test_watch_submission_terminates_immediately_on_http_errors(
        self, monkeypatch, capsys, status_code: int, expected_exit: int, expected_kind: str
    ):
        from mdf.cli.commands._shared import _watch_submission

        sleeps: List[float] = []
        polls: List[int] = []
        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

        class _ErrClient:
            def close(self):
                return None

            def status(self, source_id, version=None):
                polls.append(1)
                return ApiResult({"detail": f"HTTP {status_code} failure"}, status_code=status_code)

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated",
            classmethod(lambda cls, **k: _ErrClient()),
        )

        rc = _watch_submission(
            "ds_missing",
            interval=5,
            timeout=1800,
            service="staging",
            api_url=None,
            token="tok",
            dev_user=None,
            json_output=True,
        )
        assert rc == expected_exit
        assert len(polls) == 1
        assert sleeps == []
        out = json.loads(capsys.readouterr().out.strip())
        assert out["success"] is False
        assert out["error"]["kind"] == expected_kind

    def test_watch_submission_propagates_value_error_immediately(self, monkeypatch):
        from mdf.cli.commands._shared import _watch_submission

        sleeps: List[float] = []
        monkeypatch.setattr("time.sleep", lambda s: sleeps.append(s))

        class _BadIdClient:
            def close(self):
                return None

            def status(self, source_id, version=None):
                raise ValueError(f"Invalid source_id: {source_id!r}")

        monkeypatch.setattr(
            "mdf.core.backend_client.BackendClient.authenticated",
            classmethod(lambda cls, **k: _BadIdClient()),
        )

        with pytest.raises(ValueError, match="Invalid source_id"):
            _watch_submission(
                "foo/bar",
                interval=5,
                timeout=1800,
                service="staging",
                api_url=None,
                token="tok",
                dev_user=None,
                json_output=True,
            )
        assert sleeps == []


class TestR8ManualHttpsRedirectLoop:
    _REAL_HTTPX_CLIENT = httpx.Client

    @classmethod
    def _patch_mock_httpx(cls, monkeypatch, handler):
        real_client = cls._REAL_HTTPX_CLIENT

        def _make_client(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "Client", _make_client)

    def test_download_https_file_blocks_http_and_file_redirects_before_next_hop(
        self, tmp_path: Path, monkeypatch
    ):
        for bad_target in ("http://evil.example/payload", "file:///etc/passwd"):
            seen_urls: List[str] = []

            def handler(request: httpx.Request, target=bad_target) -> httpx.Response:
                seen_urls.append(str(request.url))
                return httpx.Response(302, headers={"Location": target})

            self._patch_mock_httpx(monkeypatch, handler)
            with pytest.raises(RuntimeError, match="non-HTTPS redirect"):
                agent_mod._download_https_file(
                    "https://zenodo.org/files/a.csv", tmp_path / "a.csv", "tok"
                )
            assert seen_urls == ["https://zenodo.org/files/a.csv"]

    def test_download_https_file_caps_redirects_handles_bad_content_length_and_empty_url(
        self, tmp_path: Path, monkeypatch
    ):
        # Empty URL rejected before any network call
        with pytest.raises(RuntimeError, match="empty URL"):
            agent_mod._download_https_file("", tmp_path / "a.csv", "tok")

        # >5 redirect hops rejected
        hop_count = {"n": 0}

        def loop_handler(request: httpx.Request) -> httpx.Response:
            hop_count["n"] += 1
            return httpx.Response(
                302, headers={"Location": f"https://example.org/hop/{hop_count['n']}"}
            )

        self._patch_mock_httpx(monkeypatch, loop_handler)
        with pytest.raises(RuntimeError, match="Too many redirects"):
            agent_mod._download_https_file(
                "https://example.org/start", tmp_path / "loop.bin", "tok"
            )
        assert hop_count["n"] == 6  # initial + 5 hops, 6th redirect rejected

        # Non-integer Content-Length does not crash
        def weird_cl_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Length": "not-an-int"}, content=b"ok")

        self._patch_mock_httpx(monkeypatch, weird_cl_handler)
        out = agent_mod._download_https_file(
            "https://example.org/file.bin", tmp_path / "weird.bin", "tok"
        )
        assert out.read_bytes() == b"ok"

    def test_import_external_follows_real_https_302_and_blocks_http_downgrade(
        self, tmp_path: Path, monkeypatch
    ):
        class _FakeAdapter:
            def name(self):
                return "Zenodo"

        monkeypatch.setattr("mdf.importers.registry.resolve_adapter", lambda _id: _FakeAdapter())

        # 1. Real HTTPS -> HTTPS 302 succeeds (even with non-int Content-Length)
        visited: List[str] = []

        def ok_redirect(request: httpx.Request) -> httpx.Response:
            visited.append(str(request.url))
            if request.url.host == "zenodo.org":
                return httpx.Response(302, headers={"Location": "https://s3.example.org/data.csv"})
            return httpx.Response(
                200, headers={"Content-Length": "bogus"}, content=b"col1,col2\n1,2\n"
            )

        self._patch_mock_httpx(monkeypatch, ok_redirect)
        res = MDFAgent().import_external(
            "zenodo:123",
            output_dir=str(tmp_path / "ok_import"),
            metadata={
                "title": "Redirected",
                "file_urls": [{"url": "https://zenodo.org/files/data.csv", "filename": "data.csv"}],
            },
        )
        assert res["success"] is True
        assert (tmp_path / "ok_import" / "data.csv").read_bytes() == b"col1,col2\n1,2\n"
        assert visited == [
            "https://zenodo.org/files/data.csv",
            "https://s3.example.org/data.csv",
        ]

        # 2. Real 302 https -> http downgrade blocked BEFORE contacting http host
        downgrade_visited: List[str] = []

        def downgrade_redirect(request: httpx.Request) -> httpx.Response:
            downgrade_visited.append(str(request.url))
            return httpx.Response(302, headers={"Location": "http://insecure.example/data.csv"})

        self._patch_mock_httpx(monkeypatch, downgrade_redirect)
        with pytest.raises(ValueError, match="non-HTTPS redirect"):
            MDFAgent().import_external(
                "zenodo:123",
                output_dir=str(tmp_path / "bad_import"),
                metadata={
                    "title": "Downgraded",
                    "file_urls": [
                        {"url": "https://zenodo.org/files/data.csv", "filename": "data.csv"}
                    ],
                },
            )
        assert downgrade_visited == ["https://zenodo.org/files/data.csv"]

        # 3. Empty url="" rejected
        with pytest.raises(ValueError, match="empty URL"):
            MDFAgent().import_external(
                "zenodo:123",
                output_dir=str(tmp_path / "empty_import"),
                metadata={"title": "Empty", "file_urls": [{"url": "", "filename": "a.csv"}]},
            )


class TestSprintBPolishAndRegressions:
    def test_multi_directory_local_upload_prefixes_dest_path_and_avoids_false_collision(
        self, tmp_path: Path, monkeypatch
    ):
        run1 = tmp_path / "run1"
        run2 = tmp_path / "run2"
        run1.mkdir()
        run2.mkdir()
        (run1 / "data.csv").write_text("run1\n")
        (run2 / "data.csv").write_text("run2\n")

        uploaded_paths: List[str] = []

        def fake_put(local_path, dest_path, data_token, progress_callback=None):
            if not dest_path.endswith("/.mdf/data.zip"):
                uploaded_paths.append(dest_path)
            return f"globus://{NCSA_UUID}{dest_path}"

        monkeypatch.setattr(agent_mod, "_https_put_file", fake_put)
        res = _upload_local_files([str(run1), str(run2)], data_token="tok", source_id="ds1")
        assert sorted(uploaded_paths) == [
            "/mdf_open/ds1/run1/data.csv",
            "/mdf_open/ds1/run2/data.csv",
        ]
        assert len(res.data_sources) == 2

    def test_config_load_and_root_callback_survive_permission_error(self, tmp_path: Path, monkeypatch):
        class _DeniedPath(type(tmp_path)):
            def exists(self, *args, **kwargs):
                raise PermissionError("Operation not permitted")

            def is_symlink(self):
                raise PermissionError("Operation not permitted")

        cfg = core_config.GlobalConfig(path=_DeniedPath(tmp_path / "config.json"))
        assert cfg.data == {}

        monkeypatch.setattr(
            core_config,
            "saved_token_path",
            lambda: _DeniedPath(tmp_path / "access_tokens.json"),
        )
        assert core_config.load_saved_token("https://example.org") is None

        orig_exists = Path.exists

        def _deny_mdf_cfg(self, *args, **kwargs):
            if self.name == "config.json" and self.parent.name == "mdf":
                raise PermissionError("Operation not permitted")
            return orig_exists(self, *args, **kwargs)

        monkeypatch.setattr(Path, "exists", _deny_mdf_cfg)
        res = runner.invoke(app, [])
        assert res.exit_code == EXIT_OK

    def test_search_renders_dict_authors_cleanly(self, monkeypatch):
        class _Client:
            def close(self):
                return None

            def search(self, *a, **k):
                return ApiResult(
                    {
                        "success": True,
                        "total": 1,
                        "results": [
                            {
                                "source_id": "ds_dict_authors",
                                "title": "Dict Authors Dataset",
                                "authors": [
                                    {"name": "Jane Doe", "affiliations": ["MIT"]},
                                    {"given_name": "Alan", "family_name": "Turing"},
                                ],
                            }
                        ],
                    },
                    200,
                )

        monkeypatch.setattr("mdf.cli.formatting.read_client", lambda **k: _Client())
        res = runner.invoke(app, ["search", "dict"])
        assert res.exit_code == EXIT_OK, res.stdout
        assert "Jane Doe; Turing, Alan" in res.stdout
        assert "'affiliations'" not in res.stdout

    def test_mcp_instructions_help_sample_cell_cap_and_custom_api_url_resolve_doi(
        self, monkeypatch
    ):
        # All 9 tools documented in SERVER_INSTRUCTIONS and `mdf mcp serve --help`
        for tool_name in mcp_server.TOOL_NAMES:
            assert tool_name in mcp_server.SERVER_INSTRUCTIONS
        serve_help = runner.invoke(app, ["mcp", "serve", "--help"])
        assert serve_help.exit_code == EXIT_OK
        for tool_name in ("get_related", "diff_versions", "search_datasets", "resolve_doi"):
            assert tool_name in serve_help.stdout

        # get_sample caps per-line and per-cell length
        giant = "A" * 2000

        class _SampleClient:
            def dataset_sample(self, source_id, *, track=None):
                return {
                    "success": True,
                    "preview_lines": [giant],
                    "sample_rows": [{"col": giant, "count": 7}],
                }

        monkeypatch.setattr(mcp_server, "_get_client", lambda: _SampleClient())
        out = mcp_server.get_sample("ds1")
        assert len(out["preview_lines"][0]) <= mcp_server._MAX_SAMPLE_CELL_CHARS
        assert out["preview_lines"][0].endswith("…")
        assert len(out["sample_rows"][0]["col"]) <= mcp_server._MAX_SAMPLE_CELL_CHARS
        assert out["sample_rows"][0]["count"] == 7

        # resolve_doi omits landing_url when site_url_for returns None (custom --api-url)
        class _DoiClient:
            def get_card(self, source_id, *, track=None):
                return {"success": True, "card": {"title": "Custom", "version": "1.0"}}

        monkeypatch.setattr(mcp_server, "_get_client", lambda: _DoiClient())
        monkeypatch.setattr(
            mcp_server,
            "_SETTINGS",
            {"service": None, "api_url": "https://custom.mdf.example/api"},
        )
        monkeypatch.setattr("mdf.core.agent._resolve_doi", lambda _c, _d: "ds_custom")
        resolved = mcp_server.resolve_doi("10.18126/ds_custom")
        assert resolved["source_id"] == "ds_custom"
        assert "landing_url" not in resolved

    def test_backend_client_locks_follow_redirects_false(self):
        with BackendClient(base_url=_V2_API_URLS["staging"]) as client:
            assert client._client.follow_redirects is False
