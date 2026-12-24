from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from mdf.core.agent import _extract_doi, _resolve_doi
from mdf.core.backend_client import BackendClient, _api_url_for_service, credential_source
from mdf.core.config import resolve_service
from mdf.core.exceptions import DatasetNotFoundError
from mdf.core.submission import (
    _UPLOAD_SKIP_FILENAMES,
    _is_hidden_relative,
    _iter_uploadable_files,
    _match_data_source_files,
)
from mdf.core.validation import (
    RESTRICTED_LOCAL_UPLOAD_ERROR,
    find_bare_uuid_acl_entries,
    validate_acl,
    validate_manifest,
)
from mdf.models.config import DataSource, ManifestConfig


REMOTE_PREFIXES = ("globus://", "https://", "http://", "stream://")
_SKIP_FILENAMES = set(_UPLOAD_SKIP_FILENAMES)


def _iter_visible_files(root: Path) -> Iterable[Path]:
    return _iter_uploadable_files(root)


def effective_visibility(manifest: ManifestConfig) -> Dict[str, Any]:
    """Summarize effective dataset visibility for preflight and dry-run display."""
    acl_errors = validate_acl(manifest.acl, manifest.dataset_acl)
    if acl_errors:
        return {
            "mode": "invalid",
            "acl": manifest.acl,
            "defaulted": False,
            "label": "invalid (blocked by ACL validation)",
        }
    if manifest.acl is None:
        return {
            "mode": "public",
            "acl": ["public"],
            "defaulted": True,
            "label": "public (default — visible to everyone)",
        }
    cleaned = [entry.strip() for entry in manifest.acl]
    if [entry.lower() for entry in cleaned] == ["public"]:
        return {
            "mode": "public",
            "acl": ["public"],
            "defaulted": False,
            "label": "public (visible to everyone)",
        }
    return {
        "mode": "restricted",
        "acl": cleaned,
        "defaulted": False,
        "label": f"restricted ({', '.join(cleaned)})",
    }


def suggest_data_sources(root: Path, limit: int = 3) -> List[str]:
    """Suggest a few data source candidates from a dataset directory."""
    if not root.exists() or not root.is_dir():
        return []

    visible_dirs: List[str] = []
    visible_files: List[str] = []

    for child in sorted(root.iterdir()):
        if child.name.startswith(".") or child.name in _SKIP_FILENAMES:
            continue
        if child.is_dir():
            try:
                has_visible_files = any(_iter_visible_files(child))
            except OSError:
                has_visible_files = False
            if has_visible_files:
                visible_dirs.append(f"./{child.name}")
        elif child.is_file():
            visible_files.append(f"./{child.name}")

    suggestions = visible_dirs[:limit]
    if len(suggestions) < limit:
        suggestions.extend(visible_files[: limit - len(suggestions)])

    if suggestions:
        return suggestions[:limit]

    if any(_iter_visible_files(root)):
        return ["."]
    return []


def auth_ready(
    service: str,
    token: Optional[str] = None,
    dev_user: Optional[str] = None,
    api_url: Optional[str] = None,
) -> bool:
    """Is there a credential the publish path would use? (Local check, no network.)"""
    normalized = resolve_service(service).strip().lower()
    try:
        url = api_url or _api_url_for_service(normalized)
    except ValueError:  # unknown service
        return False
    return credential_source(url, token=token, service_instance=normalized, dev_user_id=dev_user) is not None


def resolve_dataset_identifier(raw_id: str, client: Any) -> str:
    doi = _extract_doi(raw_id)
    if not doi:
        return raw_id
    resolved = _resolve_doi(client, doi)
    if not resolved:
        raise DatasetNotFoundError(
            f"No MDF dataset found for DOI {doi}",
            identifier=doi,
            hint="confirm the DOI, or search with `mdf search <query>`",
        )
    return resolved


def _add_issue(issues: List[Dict[str, str]], severity: str, message: str, hint: Optional[str] = None) -> None:
    issue = {"severity": severity, "message": message}
    if hint:
        issue["hint"] = hint
    issues.append(issue)


def _inspect_local_path(path: Path, root: Path) -> Dict[str, Any]:
    info: Dict[str, Any] = {
        "kind": "local",
        "resolved": str(path),
        "file_count": 0,
        "total_bytes": 0,
        "hidden_skipped": 0,
    }
    if path.is_file():
        info["file_count"] = 1
        info["total_bytes"] = path.stat().st_size
        return info

    visible_files = list(_iter_visible_files(path))
    info["file_count"] = len(visible_files)
    info["total_bytes"] = sum(file_path.stat().st_size for file_path in visible_files)

    hidden_skipped = 0
    external_symlinks_skipped = 0
    path_resolved = path.resolve()
    for file_path in path.rglob("*"):
        if file_path.is_symlink():
            try:
                target = file_path.resolve(strict=True)
                if not target.is_relative_to(path_resolved):
                    external_symlinks_skipped += 1
                    continue
            except OSError:
                external_symlinks_skipped += 1
                continue
        if not file_path.is_file():
            continue
        if file_path.name in _SKIP_FILENAMES or _is_hidden_relative(file_path, path):
            hidden_skipped += 1
    info["hidden_skipped"] = hidden_skipped
    if external_symlinks_skipped:
        info["external_symlinks_skipped"] = external_symlinks_skipped

    if path.is_symlink():
        try:
            resolved = path.resolve()
            if not resolved.is_relative_to(root.resolve()):
                info["outside_root"] = True
        except OSError:
            info["outside_root"] = True
    return info


def run_preflight(
    manifest: ManifestConfig,
    root: Path,
    service: str,
    api_url: Optional[str] = None,
    token: Optional[str] = None,
    dev_user: Optional[str] = None,
    submit: bool = False,
) -> Dict[str, Any]:
    """Run local and optional remote preflight checks for publish/update flows."""
    issues: List[Dict[str, str]] = []
    inspected_sources: List[Dict[str, Any]] = []

    has_visible_root_files = any(_iter_visible_files(root))
    errors, warnings = validate_manifest(manifest, has_data_files=has_visible_root_files)
    for message in errors:
        _add_issue(issues, "blocking", message)
    for message in warnings:
        _add_issue(issues, "warning", message)

    total_files = 0
    total_bytes = 0
    has_local_source = False

    if manifest.data_sources:
        for source in manifest.data_sources:
            if isinstance(source, DataSource):
                source_label = source.path
                base_path = (root / source.path).resolve()
            else:
                source_label = str(source)
                if source_label.startswith(REMOTE_PREFIXES):
                    inspected_sources.append(
                        {
                            "source": source_label,
                            "kind": "remote",
                            "resolved": source_label,
                            "file_count": None,
                            "total_bytes": None,
                        }
                    )
                    continue
                base_path = (root / source_label).resolve()

            has_local_source = True
            if not base_path.exists():
                _add_issue(
                    issues,
                    "blocking",
                    f"Data source does not exist: {source_label}",
                    "Fix the path in mdf.yaml or pass an existing file/directory to the command.",
                )
                continue

            info = _inspect_local_path(base_path, root)
            info["source"] = source_label

            if isinstance(source, DataSource) and (source.include or source.exclude):
                matched_files = _match_data_source_files(base_path, source)
                info["file_count"] = len(matched_files)
                info["total_bytes"] = sum(file_path.stat().st_size for file_path in matched_files)
                if source.include:
                    info["include_patterns"] = list(source.include)
                if source.exclude:
                    info["exclude_patterns"] = list(source.exclude)
                if len(matched_files) == 0:
                    msg = (
                        f"Data source include patterns matched no files: {source_label}"
                        if source.include
                        else f"Data source has no files remaining after exclude patterns: {source_label}"
                    )
                    _add_issue(
                        issues,
                        "blocking",
                        msg,
                        "Update the include/exclude rules or point at a directory with visible files.",
                    )
            elif base_path.is_dir() and info["file_count"] == 0:
                _add_issue(
                    issues,
                    "blocking",
                    f"Data source directory is empty: {source_label}",
                    "Add visible files to the directory or remove it from data_sources.",
                )

            if info.get("hidden_skipped"):
                _add_issue(
                    issues,
                    "info",
                    f"{info['hidden_skipped']} hidden file(s) will be skipped under {source_label}",
                )
            if info.get("external_symlinks_skipped"):
                _add_issue(
                    issues,
                    "warning",
                    f"{info['external_symlinks_skipped']} symlink(s) resolving outside {source_label} will be skipped",
                )
            if info.get("outside_root"):
                _add_issue(
                    issues,
                    "warning",
                    f"Symlinked source resolves outside the dataset root: {source_label}",
                    "Verify that the resolved target is intended before submitting.",
                )

            total_files += int(info["file_count"] or 0)
            total_bytes += int(info["total_bytes"] or 0)
            inspected_sources.append(info)
    elif manifest.update_metadata_only:
        _add_issue(
            issues,
            "info",
            "No data sources: metadata-only update; the new version keeps the previous version's files.",
        )
    elif has_visible_root_files:
        has_local_source = True
        auto_files = list(_iter_visible_files(root))
        total_files = len(auto_files)
        total_bytes = sum(path.stat().st_size for path in auto_files)
        hidden_skipped = sum(
            1
            for path in root.rglob("*")
            if path.is_file() and (path.name in _SKIP_FILENAMES or _is_hidden_relative(path, root))
        )
        inspected_sources.append(
            {
                "source": ".",
                "kind": "auto-scan",
                "resolved": str(root),
                "file_count": total_files,
                "total_bytes": total_bytes,
                "hidden_skipped": hidden_skipped,
            }
        )
        _add_issue(
            issues,
            "info",
            "No data_sources set; publish/update will auto-include visible files from the current directory.",
            "Add data_sources to mdf.yaml if you want a narrower upload scope.",
        )

    service_target = api_url or os.environ.get("MDF_API_URL")
    if submit:
        if not auth_ready(service, token=token, dev_user=dev_user, api_url=api_url):
            _add_issue(
                issues,
                "blocking",
                f"Authentication is not ready for service '{service}'.",
                f"Run `mdf login --service {service}`, set MDF_CONNECT_TOKEN, or set MDF_CLIENT_ID + MDF_CLIENT_SECRET for CI/automation.",
            )
        if service_target:
            try:
                client = BackendClient(base_url=service_target)
                try:
                    health = client.health()
                finally:
                    client.close()
                if not health.get("success", health.get("status") == "ok"):
                    _add_issue(
                        issues,
                        "warning",
                        f"Backend health check returned an unexpected response for {service_target}.",
                    )
            except Exception as exc:
                _add_issue(
                    issues,
                    "blocking",
                    f"Cannot reach backend at {service_target}: {exc}",
                    "Fix the service selection or API URL before submitting.",
                )

    visibility = effective_visibility(manifest)
    if visibility["mode"] == "restricted":
        for bare_uuid in find_bare_uuid_acl_entries(manifest.acl):
            _add_issue(
                issues,
                "warning",
                f"ACL entry '{bare_uuid}' is a bare UUID, which matches a single Globus user identity (not a Globus Group).",
                f"Use 'urn:globus:groups:id:{bare_uuid}' for a Globus Group, or 'urn:globus:auth:identity:{bare_uuid}' for an individual user.",
            )
        if has_local_source:
            _add_issue(
                issues,
                "blocking",
                RESTRICTED_LOCAL_UPLOAD_ERROR,
                "Host restricted data at an external https:// URL and pass that URL as your data source, or set --acl public.",
            )

    blocking = [issue for issue in issues if issue["severity"] == "blocking"]
    return {
        "success": not blocking,
        "issues": issues,
        "visibility": visibility,
        "source_summary": {
            "count": len(inspected_sources),
            "files": total_files,
            "bytes": total_bytes,
        },
        "sources": inspected_sources,
        "service": service,
        "target_url": service_target,
    }
