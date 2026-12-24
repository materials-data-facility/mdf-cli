"""Tests for dataset cover photo support in mdf_client (manifest, SDK, CLI)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest
from typer.testing import CliRunner

from mdf.cli.main import app
from mdf.core.agent import MDFAgent
from mdf.core.backend_client import ApiResult, BackendClient
from mdf.models.config import CoverPhotoConfig, ManifestConfig

runner = CliRunner()

# Minimal valid 1x1 PNG bytes
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def test_manifest_resolves_local_cover_with_dataset_provenance(tmp_path: Path):
    data_dir = tmp_path / "data"
    fig_dir = data_dir / "figures"
    fig_dir.mkdir(parents=True)
    img_path = fig_dir / "sem.png"
    img_path.write_bytes(_TINY_PNG)

    manifest = ManifestConfig(
        title="Alloy Microstructure",
        authors=["Ada Lovelace"],
        description="Microscopy",
        data_sources=[str(data_dir)],
        cover_photo=CoverPhotoConfig(
            path="figures/sem.png",
            alt="SEM image",
            caption="20 um",
        ),
    )
    agent = MDFAgent(root=tmp_path, manifest=manifest)
    payload = agent.build_submission()

    assert payload["cover_photo"]["local_path"] == str(img_path.resolve())
    assert payload["cover_photo"]["source_path"] == "figures/sem.png"
    assert payload["cover_photo"]["alt"] == "SEM image"
    assert payload["cover_photo"]["caption"] == "20 um"


def test_manifest_resolves_remote_dataset_cover_path(tmp_path: Path):
    manifest = ManifestConfig(
        title="Remote Alloy",
        authors=["Ada Lovelace"],
        description="Remote data",
        data_sources=["https://example.org/datasets/alloy/"],
        cover_photo="figures/cover.png",
    )
    agent = MDFAgent(root=tmp_path, manifest=manifest)
    payload = agent.build_submission()

    assert payload["cover_photo"] == {"dataset_path": "figures/cover.png"}


def test_backend_client_upload_and_set_cover_photo(tmp_path: Path):
    img_path = tmp_path / "hero.png"
    img_path.write_bytes(_TINY_PNG)

    calls: List[Dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append({"method": request.method, "url": str(request.url)})
        if request.method == "POST" and request.url.path == "/covers/upload-url":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "upload_id": "up12345678",
                    "url": "https://s3.example.amazonaws.com/bucket/staging/up12345678",
                    "method": "PUT",
                    "headers": {"Content-Type": "image/png"},
                    "expires_in": 900,
                },
            )
        if request.method == "PUT" and "s3.example.amazonaws.com" in str(request.url):
            assert request.content == _TINY_PNG
            return httpx.Response(200)
        if request.method == "POST" and request.url.path == "/datasets/ds-1/cover":
            body = json.loads(request.content.decode())
            assert body["upload_id"] == "up12345678"
            assert body["alt"] == "Micrograph"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "source_id": "ds-1",
                    "cover_photo": {
                        "status": "ready",
                        "source_kind": "upload",
                        "width": 1,
                        "height": 1,
                        "alt": "Micrograph",
                    },
                },
            )
        if request.method == "DELETE" and request.url.path == "/datasets/ds-1/cover":
            return httpx.Response(200, json={"success": True, "source_id": "ds-1", "removed": True})
        return httpx.Response(404, json={"detail": "not found"})

    client = BackendClient(base_url="https://api.example.org", token="tok")
    client._client = httpx.Client(transport=httpx.MockTransport(_handler))

    up = client.upload_cover_file(img_path)
    assert up["success"] is True
    assert up["upload_id"] == "up12345678"

    res = client.set_cover_photo("ds-1", upload_id=up["upload_id"], alt="Micrograph")
    assert res["success"] is True
    assert res["cover_photo"]["alt"] == "Micrograph"

    rem = client.delete_cover_photo("ds-1")
    assert rem["success"] is True
    assert rem["removed"] is True


def test_backend_client_rejects_svg_upload(tmp_path: Path):
    svg = tmp_path / "bad.svg"
    svg.write_text("<svg></svg>", encoding="utf-8")
    client = BackendClient(base_url="https://api.example.org", token="tok")
    res = client.upload_cover_file(svg)
    assert res["success"] is False
    assert "Unsupported" in res["error"]


def test_cli_dataset_cover_commands(tmp_path: Path, monkeypatch):
    img = tmp_path / "cover.png"
    img.write_bytes(_TINY_PNG)

    recorded: List[Dict[str, Any]] = []

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def upload_cover_file(self, path):
            recorded.append({"op": "upload", "path": str(path)})
            return ApiResult({"success": True, "upload_id": "up99887766"})

        def set_cover_photo(self, source_id, **kwargs):
            recorded.append({"op": "set", "source_id": source_id, **kwargs})
            return ApiResult({
                "success": True,
                "source_id": source_id,
                "cover_photo": {
                    "status": "ready",
                    "source_kind": "dataset" if kwargs.get("dataset_path") else "upload",
                    "source_path": kwargs.get("dataset_path"),
                    "width": 800,
                    "height": 600,
                    "alt": kwargs.get("alt"),
                },
            })

        def delete_cover_photo(self, source_id):
            recorded.append({"op": "delete", "source_id": source_id})
            return ApiResult({"success": True, "source_id": source_id, "removed": True})

        def get_cover_candidates(self, source_id):
            return ApiResult({
                "success": True,
                "source_id": source_id,
                "candidates": [
                    {"path": "figures/sem.png", "filename": "sem.png", "size_bytes": 2048, "format": "png"}
                ],
            })

    monkeypatch.setattr("mdf.cli.dataset_cmd.open_client", lambda **kw: _FakeClient())
    monkeypatch.setattr("mdf.cli.dataset_cmd._resolve_identifier_with_notice", lambda c, sid, **kw: sid)

    # 1. Upload local file
    r1 = runner.invoke(app, ["dataset", "cover", "ds-1", str(img), "--alt", "Alloy SEM", "--json"])
    assert r1.exit_code == 0, r1.output
    data1 = json.loads(r1.output)
    assert data1["success"] is True
    assert recorded[-1]["upload_id"] == "up99887766"

    # 2. Pick from dataset
    r2 = runner.invoke(
        app,
        ["dataset", "cover", "ds-1", "figures/sem.png", "--from-dataset", "--caption", "20 um", "--json"],
    )
    assert r2.exit_code == 0, r2.output
    assert recorded[-1]["dataset_path"] == "figures/sem.png"
    assert recorded[-1]["caption"] == "20 um"

    # 3. Candidates
    r3 = runner.invoke(app, ["dataset", "cover", "ds-1", "--candidates", "--json"])
    assert r3.exit_code == 0, r3.output
    assert json.loads(r3.output)["candidates"][0]["path"] == "figures/sem.png"

    # 4. Remove
    r4 = runner.invoke(app, ["dataset", "cover", "ds-1", "--remove", "--yes", "--json"])
    assert r4.exit_code == 0, r4.output
    assert recorded[-1] == {"op": "delete", "source_id": "ds-1"}


def test_cli_publish_dry_run_includes_cover_flag(tmp_path: Path):
    img = tmp_path / "hero.png"
    img.write_bytes(_TINY_PNG)
    res = runner.invoke(
        app,
        [
            "publish",
            "https://example.org/datasets/alloy/",
            "--title",
            "Alloy Dataset",
            "--author",
            "Ada Lovelace",
            "--cover",
            str(img),
            "--cover-alt",
            "Hero figure",
            "--dry-run",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)
    assert out["payload"]["cover_photo"]["local_path"] == str(img.resolve())
    assert out["payload"]["cover_photo"]["alt"] == "Hero figure"
