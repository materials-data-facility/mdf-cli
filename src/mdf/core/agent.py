"""MDF Python API (used by the `mdf` CLI).

This module provides the main MDFAgent class, which is the primary interface
for interacting with MDF datasets programmatically.

Examples:
    Manifest mode (mdf.yaml in directory)::

        agent = MDFAgent.from_manifest("./my_dataset")
        result = agent.publish(dry_run=False)

    Direct mode::

        agent = MDFAgent()
        agent.set_title("My Dataset")
        agent.add_author("Jane Doe", affiliations=["MIT"])
        agent.add_data_source("globus://endpoint/path")
        result = agent.publish()
"""

from __future__ import annotations

import inspect
import logging
import os
import stat
import tempfile
import time
import zipfile
from pathlib import Path, PurePosixPath
import re
import threading
from contextlib import contextmanager
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import unquote, urljoin, urlparse

from mdf.core.manifest import load_manifest, save_manifest, init_manifest
from mdf.core.submission import _iter_uploadable_files, build_submission
from mdf.core.validation import (
    RESTRICTED_LOCAL_UPLOAD_ERROR,
    is_restricted_acl,
    validate_manifest,
)
from mdf.core.backend_client import BackendClient, _api_url_for_service
from mdf.extractors.registry import discover_metadata
from mdf.core.exceptions import AuthRequired, MDFError
from mdf.models.config import Author, ManifestConfig

#: Core never prints: warnings go through logging (Python's last-resort handler
#: still shows WARNING and above on stderr when the caller configured nothing).
logger = logging.getLogger(__name__)


_MDF_HTTPS_BASE = "https://data.materialsdatafacility.org"
_NCSA_MDF_COLLECTION_UUID = "82f1b5c6-6e9b-11e5-ba47-22000b92c6ec"


_UPLOAD_CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB

#: Schemes a submission may reference for data that MDF does not have to upload.
_SUPPORTED_REMOTE_SCHEMES = ("globus://", "https://", "stream://")

#: Any ``scheme://`` prefix — used to tell a remote URL from a local path.
_REMOTE_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

#: Raised (as ``RuntimeError``) when local files must be uploaded but no data
#: token is available. Distinct from the unsupported-scheme message so callers
#: and users can tell "log in" apart from "fix your manifest".
_NO_DATA_TOKEN_MESSAGE = (
    "Local files require a Globus data token; run `mdf login` or pass "
    "Globus/HTTPS URLs as data_sources"
)


def _split_data_sources(data_sources: List[str]) -> Tuple[List[str], List[str]]:
    """Split ``data_sources`` into (local paths, unsupported-scheme URLs).

    Supported remote schemes pass through silently. Anything with a scheme we
    do not support (notably ``http://``) is reported rather than treated as a
    local path — resolving it as a path mangles the URL and produces a
    misleading "no data token" error.
    """
    local: List[str] = []
    unsupported: List[str] = []
    for source in data_sources:
        if source.startswith(_SUPPORTED_REMOTE_SCHEMES):
            continue
        if _REMOTE_SCHEME_RE.match(source):
            unsupported.append(source)
        else:
            local.append(source)
    return local, unsupported


def _unsupported_source_errors(unsupported: List[str]) -> List[str]:
    """Per-source error strings for data sources we refuse to download."""
    return [
        f"{source}: unsupported scheme — only https:// data sources can be "
        "downloaded directly (use --transfer for Globus-only datasets)"
        for source in unsupported
    ]


def _no_downloadable_files_error(unsupported: Optional[List[str]] = None) -> str:
    message = (
        "No HTTPS-downloadable files found. Try --transfer for cross-endpoint downloads."
    )
    if unsupported:
        message = (
            "Unsupported data source scheme(s) — only https:// can be downloaded "
            "directly: " + ", ".join(unsupported) + ". " + message
        )
    return message


def _unsupported_scheme_message(sources: List[str]) -> str:
    return (
        "Unsupported data source scheme(s): "
        + ", ".join(sources)
        + ". Supported schemes are globus:// and https:// (plain http:// is not "
        "accepted — use https://), or local filesystem paths."
    )

# Matches bare DOIs (10.xxx/...), doi: prefixed, and https://doi.org/ URLs
_DOI_RE = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi:)?(10\.\d{4,}/\S+)", re.IGNORECASE)


def _extract_doi(s: str) -> Optional[str]:
    """Return the normalized DOI (10.xxx/...) if s looks like a DOI, else None."""
    m = _DOI_RE.match(s.strip())
    return m.group(1).rstrip("/") if m else None


def _call_get_card(
    client: Any,
    source_id: str,
    *,
    version: Optional[str] = None,
    track: Optional[bool] = None,
) -> Any:
    """Call ``client.get_card`` passing ``track`` when the client supports it."""
    kwargs: Dict[str, Any] = {}
    if version is not None:
        kwargs["version"] = version
    if track is not None:
        try:
            sig = inspect.signature(client.get_card)
            if "track" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            ):
                kwargs["track"] = track
        except (TypeError, ValueError):
            pass
    return client.get_card(source_id, **kwargs)


_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _validate_rel_parts(rel_path: str) -> List[str]:
    """Validate a relative path string and return safe path components.

    Rejects empty/whitespace paths, null bytes, absolute or UNC paths, Windows
    drive prefixes, and ``..`` traversal segments.
    """
    if not isinstance(rel_path, str) or not rel_path or not rel_path.strip():
        raise ValueError(f"Unsafe or empty relative path: {rel_path!r}")
    if "\x00" in rel_path:
        raise ValueError(f"Unsafe null byte in path: {rel_path!r}")
    if rel_path.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(rel_path):
        raise ValueError(f"Refusing absolute or drive-qualified path: {rel_path!r}")
    raw_parts = rel_path.replace("\\", "/").split("/")
    parts: List[str] = []
    for part in raw_parts:
        if part == "..":
            raise ValueError(f"Refusing path traversal segment '..' in '{rel_path}'")
        if part in ("", "."):
            continue
        if _WINDOWS_DRIVE_RE.match(part):
            raise ValueError(f"Refusing drive-qualified segment in '{rel_path}'")
        parts.append(part)
    if not parts:
        raise ValueError(f"Unsafe or empty relative path: {rel_path!r}")
    return parts


def _safe_join(base_dir: Path, rel_path: str) -> Path:
    """Join ``rel_path`` under ``base_dir``, blocking traversal and escaping symlinks.

    Checks every intermediate parent component and the final path so neither
    ``..`` segments nor existing symlinks inside ``base_dir`` can escape
    ``base_dir.resolve()``.
    """
    parts = _validate_rel_parts(rel_path)
    base_resolved = base_dir.resolve()
    cur = base_dir
    for part in parts:
        cur = cur / part
        if cur.is_symlink():
            try:
                target = cur.resolve()
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"Refusing unresolvable symlink '{cur}'") from exc
            if not target.is_relative_to(base_resolved):
                raise ValueError(
                    f"Refusing to follow symlink '{cur}' pointing outside '{base_dir}'"
                )
    try:
        dest_resolved = cur.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Refusing unresolvable path '{rel_path}'") from exc
    if not dest_resolved.is_relative_to(base_resolved) or dest_resolved == base_resolved:
        raise ValueError(
            f"Refusing to write unsafe path '{rel_path}' outside '{base_dir}'"
        )
    return cur


def _resolve_doi(client: Any, doi: str) -> Optional[str]:
    """Resolve a DOI to a source_id by searching the backend.

    Tries three strategies in order:
      1. Search the backend for the DOI string and match result.doi exactly.
      2. Try the DOI suffix as a bare source_id (MDF DOIs are often 10.18126/{source_id}).
      3. Return None — caller falls back to treating the original input as a source_id.
    """
    # Strategy 1: search and match on doi field
    try:
        resp = client.search(doi, search_type="datasets", limit=10)
        doi_lower = doi.lower().rstrip("/")
        for result in resp.get("results", []):
            result_doi = (result.get("doi") or "").lower().rstrip("/")
            if result_doi == doi_lower:
                return result.get("source_id")
    except Exception:
        pass

    # Strategy 2: DOI suffix often IS the source_id for MDF datasets
    suffix = doi.split("/", 1)[-1] if "/" in doi else None
    if suffix:
        try:
            card = _call_get_card(client, suffix, track=False)
            if card.get("card", {}).get("source_id") or card.get("source_id"):
                return suffix
        except Exception:
            pass

    return None
_ZIP_MAX_TOTAL_BYTES = 12 * 1024 * 1024 * 1024  # 12 GB
_ZIP_MAX_FILES = 100_000
_ZIP_EXTRACT_CHUNK_SIZE = 1024 * 1024  # 1 MB
_INSECURE_SSL_WARNING_EMITTED = False


class UploadResult(NamedTuple):
    data_sources: List[str]
    archive_url: Optional[str]
    archive_size: Optional[int]


class CloneListingError(MDFError, RuntimeError):
    """Listing a dataset's files on the MDF Globus collection failed or timed out.

    A clone that cannot list every directory is an error, not a warning: a
    silently partial file list turns into a silently partial download.
    """


#: Per-request cap on one Globus Transfer ``operation_ls`` call, in seconds.
_LISTING_HTTP_TIMEOUT = 30
#: Default wall-clock cap on listing a whole dataset, in seconds.
DEFAULT_LISTING_TIMEOUT = 300


class ResolvedFiles(list):
    """The ``(https_url, relative_path)`` pairs, plus the sources that were not listed.

    A ``list`` of the pairs, so it iterates exactly like the plain list
    ``_resolve_globus_files`` returned in 0.2.0 (foundry depends on that).
    """

    def __init__(
        self,
        files: List[tuple],
        https_sources: List[str],
        unsupported: Optional[List[str]] = None,
    ) -> None:
        super().__init__(files)
        self.https_sources = https_sources
        #: Sources whose scheme cannot be downloaded directly (e.g. ``http://``).
        self.unsupported = unsupported if unsupported is not None else []

    @property
    def files(self) -> List[tuple]:
        return list(self)


def _make_anonymous_client(
    api_url: Optional[str] = None,
    service_instance: Optional[str] = None,
) -> BackendClient:
    url = api_url or _api_url_for_service(service_instance)
    return BackendClient(base_url=url)


def _resolve_upload_tls_verify() -> bool | str:
    raw_value = os.environ.get("MDF_SSL_VERIFY")
    if raw_value is None or not raw_value.strip():
        return True

    normalized = raw_value.strip().lower()
    if normalized in ("true", "1", "yes"):
        return True
    if normalized in ("false", "0", "no"):
        global _INSECURE_SSL_WARNING_EMITTED
        if not _INSECURE_SSL_WARNING_EMITTED:
            logger.warning(
                "Warning: MDF_SSL_VERIFY=false disables TLS certificate verification for MDF uploads."
            )
            _INSECURE_SSL_WARNING_EMITTED = True
        return False
    return raw_value


def _mkdir_on_collection(
    path: str,
    transfer_token: str,
) -> None:
    """Create a directory on the MDF Globus collection via the Transfer API."""
    import httpx

    url = f"https://transfer.api.globus.org/v0.10/operation/endpoint/{_NCSA_MDF_COLLECTION_UUID}/mkdir"
    with httpx.Client(timeout=30.0) as client:
        resp = client.post(
            url,
            json={"DATA_TYPE": "mkdir", "path": path},
            headers={"Authorization": f"Bearer {transfer_token}"},
        )
        # 502 "already exists" is fine
        if resp.status_code in (200, 201, 202) or "already exists" in resp.text.lower():
            return
        resp.raise_for_status()


def _create_zip_archive(
    local_dirs: List[tuple[Path, str]],
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
) -> Optional[Path]:
    """Create a zip archive from one or more local directories.

    Args:
        local_dirs: List of (resolved_dir_path, prefix_in_zip) pairs.
        progress_callback: Optional progress callback.

    Returns:
        Path to temp zip file, or None if skipped (too large / empty).
    """
    # Collect all files and compute total size
    file_entries: List[tuple[Path, str]] = []  # (absolute_path, arcname)
    total_size = 0

    for dir_path, prefix in local_dirs:
        for file_path in _iter_uploadable_files(dir_path):
            relative = file_path.relative_to(dir_path)
            arcname = f"{prefix}/{relative}" if prefix else str(relative)
            total_size += file_path.stat().st_size
            file_entries.append((file_path, arcname))

    if not file_entries:
        return None

    if total_size > _ZIP_MAX_TOTAL_BYTES:
        logger.warning(
            "Warning: Skipping zip archive — total size (%.1f GB) exceeds %.0f GB limit.",
            total_size / (1024**3),
            _ZIP_MAX_TOTAL_BYTES / (1024**3),
        )
        return None

    tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
    tmp.close()
    tmp_path = Path(tmp.name)

    bytes_written = 0
    with zipfile.ZipFile(tmp_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for file_path, arcname in file_entries:
            zf.write(file_path, arcname)
            bytes_written += file_path.stat().st_size
            if progress_callback:
                progress_callback("Creating archive", bytes_written, total_size)

    return tmp_path


def _upload_local_files(
    data_sources: List[str],
    data_token: str,
    source_id: Optional[str] = None,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
    transfer_token: Optional[str] = None,
    workers: int = 5,
    on_files_resolved: Optional[Callable[[int], None]] = None,
    on_file_done: Optional[Callable[[str, int], None]] = None,
) -> UploadResult:
    """Upload local file paths to MDF HTTPS storage, returning updated source list.

    Local paths are uploaded via HTTPS PUT to the MDF Globus collection and
    replaced with ``globus://`` URIs. Non-local sources pass through unchanged.
    When directories are uploaded, a zip archive is also created and uploaded
    to ``{upload_prefix}/.mdf/data.zip``.

    Args:
        data_sources: List of data source paths/URIs.
        data_token: Globus HTTPS bearer token.
        source_id: If available, upload to ``/mdf_open/{source_id}/`` for
            deterministic paths. Falls back to ``/tmp/_uploads/{uuid}/``.
        progress_callback: Optional ``(filename, bytes_sent, total_bytes)`` callback.
        transfer_token: Globus Transfer API token, used to mkdir before upload.
        workers: Number of parallel upload threads.
        on_files_resolved: Callback with total file count once known.
        on_file_done: Callback ``(rel_path, size_bytes)`` after each file finishes.
    """
    import uuid
    from concurrent.futures import ThreadPoolExecutor, as_completed

    updated: List[str] = []
    local_dirs: List[tuple[Path, str]] = []

    if source_id:
        upload_prefix = f"/mdf_open/{source_id}"
    else:
        upload_id = uuid.uuid4().hex
        upload_prefix = f"/tmp/_uploads/{upload_id}"

    # Count directories to determine prefix logic
    dir_count = sum(1 for s in data_sources if not s.startswith(("globus://", "https://", "http://", "stream://")) and Path(s).is_dir())

    # First pass: collect all files to upload and the directories they need
    upload_plan: List[tuple[Path, str]] = []  # (local_file, dest_path)
    needed_dirs: set[str] = set()
    loose_files: List[Path] = []

    def _add_needed_dirs(dest_path: str) -> None:
        parent = str(PurePosixPath(dest_path).parent)
        while parent and parent != upload_prefix and parent != "/":
            needed_dirs.add(parent)
            parent = str(PurePosixPath(parent).parent)

    for source in data_sources:
        if source.startswith(("globus://", "https://", "http://", "stream://")):
            updated.append(source)
            continue

        local_path = Path(source)
        if not local_path.exists():
            updated.append(source)
            continue

        if local_path.is_dir():
            prefix = local_path.resolve().name if dir_count > 1 else ""
            local_dirs.append((local_path.resolve(), prefix))
            for file_path in _iter_uploadable_files(local_path):
                relative = file_path.relative_to(local_path)
                rel_posix = (
                    PurePosixPath(prefix, *relative.parts)
                    if prefix
                    else PurePosixPath(*relative.parts)
                )
                dest_path = f"{upload_prefix}/{rel_posix}"
                upload_plan.append((file_path, dest_path))
                _add_needed_dirs(dest_path)
        else:
            loose_files.append(local_path)

    # Individual files (plain file sources, or a DataSource's include/exclude
    # matches) keep their layout relative to their deepest common directory.
    # Flattening them to bare names made data/x/run.csv and data/y/run.csv
    # both upload to {prefix}/run.csv, so one silently overwrote the other.
    if len(loose_files) == 1:
        loose_base = loose_files[0].parent
    elif loose_files:
        loose_base = Path(os.path.commonpath([str(p.parent) for p in loose_files]))
    for local_path in loose_files:
        relative = local_path.relative_to(loose_base)
        dest_path = f"{upload_prefix}/{PurePosixPath(*relative.parts)}"
        upload_plan.append((local_path, dest_path))
        _add_needed_dirs(dest_path)

    # Never let two local files land on the same remote path: the second PUT
    # would silently replace the first. Fail before anything is uploaded.
    dest_owners: Dict[str, Path] = {}
    collisions: List[str] = []
    for file_path, dest_path in upload_plan:
        prior = dest_owners.setdefault(dest_path, file_path)
        if prior != file_path:
            collisions.append(f"{prior} and {file_path} -> {dest_path[len(upload_prefix) + 1:]}")
    if collisions:
        raise RuntimeError(
            "Refusing to upload: these local files would overwrite each other on MDF:\n"
            + "\n".join(collisions)
            + "\nRename one of them or restructure the data sources."
        )

    # Create all needed directories on the collection (shallowest first)
    if transfer_token and (upload_plan or local_dirs):
        _mkdir_on_collection(upload_prefix + "/", transfer_token)
        for d in sorted(needed_dirs, key=lambda p: p.count("/")):
            _mkdir_on_collection(d + "/", transfer_token)

    # Signal total file count (individual files + zip archive if applicable)
    total_upload_count = len(upload_plan) + (1 if local_dirs else 0)
    if on_files_resolved and total_upload_count > 0:
        on_files_resolved(total_upload_count)

    # Upload files in parallel
    errors: List[str] = []
    lock = threading.Lock()

    def _upload_one(item: tuple[Path, str]) -> Optional[str]:
        file_path, dest_path = item
        rel_path = dest_path[len(upload_prefix) + 1:]  # strip prefix for display

        def _cb(fname: str, sent: int, total: int) -> None:
            if progress_callback:
                progress_callback(rel_path, sent, total)

        uri = _https_put_file(file_path, dest_path, data_token, progress_callback=_cb)
        size = file_path.stat().st_size
        if on_file_done:
            on_file_done(rel_path, size)
        return uri

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {executor.submit(_upload_one, item): item for item in upload_plan}
        for future in as_completed(futures):
            try:
                uri = future.result()
                if uri:
                    with lock:
                        updated.append(uri)
            except Exception as exc:
                item = futures[future]
                with lock:
                    errors.append(f"{item[0].name}: {exc}")

    if errors:
        raise RuntimeError(
            f"Failed to upload {len(errors)} file(s):\n" + "\n".join(errors)
        )

    # Create and upload zip archive for local directories
    archive_url: Optional[str] = None
    archive_size: Optional[int] = None
    if local_dirs:
        zip_path = _create_zip_archive(local_dirs, progress_callback=progress_callback)
        if zip_path is not None:
            try:
                archive_size = zip_path.stat().st_size
                mdf_dir = f"{upload_prefix}/.mdf"
                if transfer_token:
                    _mkdir_on_collection(mdf_dir + "/", transfer_token)
                dest = f"{mdf_dir}/data.zip"

                def _zip_cb(fname: str, sent: int, total: int) -> None:
                    if progress_callback:
                        progress_callback(".mdf/data.zip", sent, total)

                uri = _https_put_file(zip_path, dest, data_token, progress_callback=_zip_cb)
                if uri:
                    archive_url = uri
                if on_file_done:
                    on_file_done(".mdf/data.zip", archive_size)
            finally:
                zip_path.unlink(missing_ok=True)

    sources = updated if updated else data_sources
    return UploadResult(data_sources=sources, archive_url=archive_url, archive_size=archive_size)


_UPLOAD_MAX_RETRIES = 3
_UPLOAD_RETRY_STATUSES = {502, 503, 504}


def _https_put_file(
    local_path: Path,
    dest_path: str,
    data_token: str,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
) -> Optional[str]:
    """Upload a single file via streaming HTTPS PUT and return its globus:// URI.

    Reads the file in 8 MB chunks to avoid loading entire files into memory.
    Retries on 502/503/504 and connection errors up to 3 times.
    """
    import time
    import httpx

    url = f"{_MDF_HTTPS_BASE}{dest_path}"
    file_size = local_path.stat().st_size
    ssl_verify = _resolve_upload_tls_verify()

    def file_stream():
        bytes_sent = 0
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(_UPLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                bytes_sent += len(chunk)
                if progress_callback:
                    progress_callback(local_path.name, bytes_sent, file_size)
                yield chunk

    timeout = httpx.Timeout(connect=30, read=300, write=300, pool=30)

    for attempt in range(_UPLOAD_MAX_RETRIES + 1):
        try:
            with httpx.Client(timeout=timeout, verify=ssl_verify) as client:
                resp = client.put(
                    url,
                    content=file_stream(),
                    headers={
                        "Authorization": f"Bearer {data_token}",
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(file_size),
                    },
                )
                if resp.status_code in (200, 201, 204):
                    return f"globus://{_NCSA_MDF_COLLECTION_UUID}{dest_path}"
                if resp.status_code in _UPLOAD_RETRY_STATUSES and attempt < _UPLOAD_MAX_RETRIES:
                    time.sleep(2 ** attempt)
                    continue
                raise RuntimeError(
                    f"Failed to upload {local_path.name}: HTTP {resp.status_code} {resp.text}"
                )
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if attempt < _UPLOAD_MAX_RETRIES:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(
                f"Failed to upload {local_path.name} after {_UPLOAD_MAX_RETRIES + 1} attempts: {exc}"
            ) from exc
    return None


def _globus_uri_to_https(uri: str) -> Optional[str]:
    """Convert a globus:// URI on the NCSA MDF collection to an HTTPS URL.

    Returns None for non-NCSA endpoint URIs (can't HTTPS-download from
    arbitrary Globus endpoints).
    """
    if not uri.startswith("globus://"):
        return None
    rest = uri[len("globus://"):]
    slash_idx = rest.find("/")
    if slash_idx < 0:
        return None
    endpoint_id = rest[:slash_idx]
    path = rest[slash_idx:]
    if endpoint_id.lower() != _NCSA_MDF_COLLECTION_UUID:
        return None
    return f"{_MDF_HTTPS_BASE}{path}"


def _is_mdf_https_url(url: str) -> bool:
    """True iff ``url`` is an ``https://`` URL served by the MDF HTTPS collection.

    Security boundary: the caller's Globus *data* token may only ever be sent to
    the MDF HTTPS base (``_MDF_HTTPS_BASE``). A dataset's ``data_sources`` are
    publisher-controlled, so attaching the token to an arbitrary host would let
    any publisher harvest cloners' tokens. Anything else — a different host, a
    plain ``http://`` URL, a non-default port, a malformed URL — gets no credentials.
    """
    if not url:
        return False
    try:
        parsed = urlparse(url)
    except Exception:
        return False
    if parsed.scheme != "https":
        return False
    try:
        port = parsed.port
    except ValueError:
        return False
    if port not in (None, 443):  # same host on another port is another service
        return False
    base_host = (urlparse(_MDF_HTTPS_BASE).hostname or "").lower()
    return (parsed.hostname or "").lower() == base_host


def _https_dest_for_url(url: str, out: Path) -> Path:
    """Derive a collision-free destination path for a bare HTTPS data source.

    Flattening to the URL basename silently overwrites files when two sources
    share a filename, so mirror the URL structure instead: ``<host>/<path...>``
    with every segment sanitized and ``.``/``..`` dropped. The result is always
    inside ``out``.
    """
    parsed = urlparse(url)
    host = re.sub(r"[^A-Za-z0-9._-]", "_", (parsed.hostname or "download").lower()) or "download"
    segments: List[str] = []
    for raw_segment in unquote(parsed.path or "").split("/"):
        segment = raw_segment.strip()
        if not segment or segment in (".", ".."):
            continue
        segment = re.sub(r"[^A-Za-z0-9._-]", "_", segment)
        segment = segment.lstrip(".") or "_"
        segments.append(segment)
    if not segments:
        segments = ["download"]

    dest = out.joinpath(host, *segments)
    # Belt and braces: never escape the output directory.
    out_resolved = out.resolve()
    dest_resolved = dest.resolve()
    if out_resolved not in dest_resolved.parents and dest_resolved != out_resolved:
        raise RuntimeError(f"Refusing to write '{url}' outside the output directory")
    return dest


def _resolve_globus_files(
    data_sources: List[str],
    transfer_token: str,
    *,
    on_progress: Optional[Callable[[int], None]] = None,
    timeout: Optional[float] = DEFAULT_LISTING_TIMEOUT,
) -> ResolvedFiles:
    """Resolve globus:// URIs to (https_url, relative_path) pairs for HTTPS download.

    For per-file NCSA URIs: convert directly.
    For directory NCSA URIs (ending with /): use operation_ls to list contents recursively.
    Non-NCSA globus:// URIs are skipped with a warning.
    ``https://`` sources are returned as a separate list (``https_sources``).
    ``http://`` (and any other non-``https`` remote scheme) is REJECTED and
    returned in ``unsupported`` — cleartext transport would leak the download
    and cannot carry credentials safely.
    Non-globus sources (stream://) are skipped.

    Listing a directory needs a Globus Transfer token: without one this raises
    :class:`~mdf.core.exceptions.AuthRequired`. A listing that fails or runs
    past ``timeout`` seconds (overall) raises :class:`CloneListingError`.
    ``on_progress(n)`` is called with the running file count while listing.
    """
    import globus_sdk

    deadline = time.monotonic() + timeout if timeout else None

    results: List[tuple] = []
    https_sources: List[str] = []
    unsupported: List[str] = []

    for source in data_sources:
        if source.startswith("https://"):
            https_sources.append(source)
            continue

        if source.startswith("http://"):
            unsupported.append(source)
            continue

        if not source.startswith("globus://"):
            if source.startswith("stream://"):
                continue
            if _REMOTE_SCHEME_RE.match(source):
                unsupported.append(source)
            continue

        rest = source[len("globus://"):]
        slash_idx = rest.find("/")
        if slash_idx < 0:
            continue
        endpoint_id = rest[:slash_idx]
        path = rest[slash_idx:]

        if endpoint_id.lower() != _NCSA_MDF_COLLECTION_UUID:
            logger.warning(
                "Warning: Skipping non-NCSA source %s — use --transfer for cross-endpoint downloads.",
                source,
            )
            continue

        if path.endswith("/"):
            # Directory URI — use operation_ls to list files recursively
            if not transfer_token:
                raise AuthRequired(
                    "Listing this dataset's files needs a Globus login (Globus Transfer)"
                )
            authorizer = globus_sdk.AccessTokenAuthorizer(transfer_token)
            tc = globus_sdk.TransferClient(
                authorizer=authorizer,
                transport_params={"http_timeout": _LISTING_HTTP_TIMEOUT, "max_retries": 2},
            )
            _ls_recursive(
                tc, endpoint_id, path, path, results, on_progress=on_progress, deadline=deadline
            )
        else:
            # Per-file URI
            if "\x00" in path or ".." in path.replace("\\", "/").split("/"):
                raise ValueError(f"Unsafe path traversal in Globus URI: '{source}'")
            https_url = f"{_MDF_HTTPS_BASE}{path}"
            # Extract relative path: strip common upload prefixes
            # e.g. /mdf_open/source_id/subdir/file.csv → subdir/file.csv
            parts = path.lstrip("/").split("/")
            if len(parts) > 2 and parts[0] == "mdf_open":
                rel = "/".join(parts[2:])
            else:
                rel = parts[-1] if parts else path.lstrip("/")
            rel = "/".join(_validate_rel_parts(rel))
            results.append((https_url, rel))

    return ResolvedFiles(files=results, https_sources=https_sources, unsupported=unsupported)


def _ls_recursive(
    tc: Any,
    endpoint_id: str,
    dir_path: str,
    base_path: str,
    results: List[tuple],
    *,
    on_progress: Optional[Callable[[int], None]] = None,
    deadline: Optional[float] = None,
) -> None:
    """Recursively list a Globus directory, appending (https_url, rel_path) to results.

    Raises :class:`CloneListingError` on any failed listing or when ``deadline``
    (a ``time.monotonic()`` value) passes; a 401/403 raises ``AuthRequired``.
    """
    if deadline is not None and time.monotonic() > deadline:
        raise CloneListingError(
            f"Listing {base_path} timed out after {len(results)} file(s)"
        )
    try:
        listing = tc.operation_ls(endpoint_id, path=dir_path)
    except Exception as exc:
        if getattr(exc, "http_status", None) in (401, 403):
            raise AuthRequired(
                "Globus Transfer rejected the login while listing files; run `mdf login` again"
            ) from exc
        raise CloneListingError(f"Could not list {dir_path}: {exc}") from exc

    for entry in listing:
        entry_type = entry.get("type", entry.get("DATA_TYPE", ""))
        name = entry.get("name", "")
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or "/" in name
            or "\\" in name
            or "\x00" in name
        ):
            raise ValueError(f"Unsafe remote directory entry name: {name!r}")
        full_path = f"{dir_path}{name}" if dir_path.endswith("/") else f"{dir_path}/{name}"

        if entry_type == "dir":
            _ls_recursive(
                tc, endpoint_id, full_path + "/", base_path, results,
                on_progress=on_progress, deadline=deadline,
            )
        else:
            https_url = f"{_MDF_HTTPS_BASE}{full_path}"
            # Relative path from the base directory
            rel = full_path[len(base_path):].lstrip("/")
            rel = "/".join(_validate_rel_parts(rel))
            results.append((https_url, rel))
            if on_progress:
                on_progress(len(results))


_MAX_HTTPS_REDIRECTS = 5
_HTTPS_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


def _parse_content_length(headers: Any, default: int = 0) -> int:
    """Safely parse a Content-Length header; returns ``default`` if absent or non-integer."""
    try:
        fallback = int(default) if default is not None else 0
    except (TypeError, ValueError):
        fallback = 0
    raw = headers.get("content-length") if headers else None
    if raw is None:
        return fallback
    try:
        parsed = int(str(raw).strip())
        return parsed if parsed >= 0 else fallback
    except (TypeError, ValueError):
        return fallback


def _require_https_url(
    url: Any,
    *,
    error_cls: type[Exception] = ValueError,
    action: str = "download",
) -> str:
    """Validate that ``url`` is a non-empty ``https://`` URL with a host."""
    if not isinstance(url, str) or not url.strip():
        raise error_cls(
            f"Refusing to {action} empty URL: only https:// URLs are supported"
        )
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise error_cls(
            f"Refusing to {action} non-HTTPS URL '{url}': only https:// URLs are supported"
        )
    return cleaned


@contextmanager
def _stream_https_get(
    client: Any,
    url: str,
    *,
    token: Optional[str] = None,
    max_redirects: int = _MAX_HTTPS_REDIRECTS,
    error_cls: type[Exception] = ValueError,
):
    """Stream an HTTPS GET while manually following up to ``max_redirects`` HTTPS-only hops.

    Every ``Location`` hop is resolved and validated to be ``https://`` *before*
    the next request is issued, blocking ``https://`` -> ``http://``, ``file://``,
    or ``ftp://`` downgrades. ``Authorization`` is attached ONLY on hops where
    ``_is_mdf_https_url(current_url)`` is True.
    """
    current_url = _require_https_url(url, error_cls=error_cls)
    hops = 0
    while True:
        headers = (
            {"Authorization": f"Bearer {token}"}
            if token and _is_mdf_https_url(current_url)
            else {}
        )
        stream_kwargs: Dict[str, Any] = {"headers": headers} if headers else {}
        with client.stream("GET", current_url, **stream_kwargs) as resp:
            status = getattr(resp, "status_code", None)
            if status in _HTTPS_REDIRECT_STATUSES:
                resp_headers = getattr(resp, "headers", None) or {}
                location = resp_headers.get("location") or resp_headers.get("Location")
                if not location or not str(location).strip():
                    raise error_cls(
                        f"Redirect ({status}) from '{current_url}' is missing a Location header"
                    )
                if hops >= max_redirects:
                    raise error_cls(
                        f"Too many redirects (more than {max_redirects}) while downloading '{url}'"
                    )
                next_url = urljoin(current_url, str(location).strip())
                parsed_next = urlparse(next_url)
                if parsed_next.scheme.lower() != "https" or not parsed_next.netloc:
                    raise error_cls(
                        f"Refusing non-HTTPS redirect to '{next_url}': only https:// URLs are supported"
                    )
                current_url = next_url
                hops += 1
                continue
            resp_url = getattr(resp, "url", None)
            if resp_url is not None and str(resp_url).strip():
                parsed_resp = urlparse(str(resp_url).strip())
                if parsed_resp.scheme.lower() != "https" or not parsed_resp.netloc:
                    raise error_cls(
                        f"Refusing non-HTTPS redirect to '{resp_url}': only https:// URLs are supported"
                    )
            yield resp
            return


def _download_https_file(
    url: str,
    dest_path: Path,
    token: str,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
) -> Path:
    """Download a file via streaming HTTPS GET.

    Creates parent directories as needed. Retries on 502/503/504. Manually
    follows up to ``_MAX_HTTPS_REDIRECTS`` HTTPS-only redirects (Zenodo &
    friends answer 302 with an S3 URL), validating ``https://`` on every hop
    before issuing the next request.

    The bearer ``token`` is attached ONLY on hops where ``_is_mdf_https_url``
    is True — dataset ``data_sources`` are publisher-controlled, so sending
    the caller's Globus data token to an arbitrary host or cross-origin
    redirect target would hand it to the publisher.
    """
    import time
    import httpx

    validated_url = _require_https_url(url, error_cls=RuntimeError)

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    ssl_verify = _resolve_upload_tls_verify()
    timeout = httpx.Timeout(connect=30, read=300, write=300, pool=30)

    for attempt in range(_UPLOAD_MAX_RETRIES + 1):
        try:
            with httpx.Client(
                timeout=timeout, verify=ssl_verify, follow_redirects=False
            ) as client:
                with _stream_https_get(
                    client,
                    validated_url,
                    token=token,
                    error_cls=RuntimeError,
                ) as resp:
                    if resp.status_code in _UPLOAD_RETRY_STATUSES and attempt < _UPLOAD_MAX_RETRIES:
                        time.sleep(2 ** attempt)
                        continue
                    resp.raise_for_status()

                    total = _parse_content_length(resp.headers, 0)
                    bytes_received = 0
                    with open(dest_path, "wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=_UPLOAD_CHUNK_SIZE):
                            f.write(chunk)
                            bytes_received += len(chunk)
                            if progress_callback:
                                progress_callback(dest_path.name, bytes_received, total)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            if attempt < _UPLOAD_MAX_RETRIES:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(
                f"Failed to download {validated_url} after {_UPLOAD_MAX_RETRIES + 1} attempts: {exc}"
            ) from exc
        else:
            return dest_path

    return dest_path


def _detect_gcp_endpoint() -> Optional[str]:
    """Detect a local Globus Connect Personal endpoint ID.

    Tries the SDK first, then falls back to global config.
    """
    try:
        import globus_sdk
        gcp = globus_sdk.LocalGlobusConnectPersonal()
        ep_id = gcp.endpoint_id
        if ep_id:
            return ep_id
    except Exception:
        pass

    from mdf.core.config import GlobalConfig
    cfg = GlobalConfig()
    return cfg.get("globus.local_endpoint_id")


class MDFAgent:
    """Primary Python API for MDF.

    This class provides a high-level interface for creating, managing, and
    publishing datasets to the Materials Data Facility (MDF).

    Attributes:
        root: Path to the dataset directory or None (direct mode).
        manifest: The ManifestConfig containing dataset metadata.
    """

    def __init__(self, root: Optional[Path] = None, manifest: Optional[ManifestConfig] = None):
        self.root = root
        if root is not None:
            manifest_path = root / "mdf.yaml"
            if manifest_path.exists():
                self.manifest = load_manifest(manifest_path)
            else:
                self.manifest = manifest or ManifestConfig()
        else:
            self.manifest = manifest or ManifestConfig()

    @classmethod
    def init_manifest(
        cls,
        path: str,
        title: str,
        authors: List[str],
        description: Optional[str] = None,
        publisher: Optional[str] = None,
        publication_year: Optional[int] = None,
    ) -> "MDFAgent":
        """Create an mdf.yaml manifest in the given directory."""
        root = Path(path).resolve()
        root.mkdir(parents=True, exist_ok=True)
        manifest_path = root / "mdf.yaml"
        if not manifest_path.exists():
            init_manifest(
                manifest_path,
                title=title,
                authors=authors,
                description=description,
                publisher=publisher,
                publication_year=publication_year,
            )
        agent = cls(root=root)
        return agent

    @classmethod
    def from_manifest(cls, path: str) -> "MDFAgent":
        """Load an agent from a directory containing mdf.yaml."""
        root = Path(path).resolve()
        from mdf.core.exceptions import NoManifestError
        if not (root / "mdf.yaml").exists():
            raise NoManifestError(str(root))
        return cls(root=root)

    def save_manifest(self) -> None:
        if self.root is None:
            raise ValueError("No directory attached — cannot save manifest")
        save_manifest(self.manifest, self.root / "mdf.yaml")

    def discover(self, *paths: str) -> Dict[str, Any]:
        """Run metadata extraction on files and merge into manifest.

        Args:
            paths: File paths or glob patterns to extract metadata from.

        Returns:
            Dict of extracted metadata.
        """
        if self.root is None:
            raise ValueError("Need a directory for discover")
        resolved_files: List[str] = []
        for pattern in paths:
            matches = list(self.root.glob(pattern))
            if not matches:
                candidate = self.root / pattern
                if candidate.exists():
                    matches = [candidate]
            for match in matches:
                if match.is_file():
                    resolved_files.append(str(match.resolve()))
        extracted = discover_metadata(resolved_files)
        if extracted:
            current = self.manifest.auto_metadata or {}
            current.update(extracted)
            self.manifest.auto_metadata = current
            self.save_manifest()
        return extracted

    def validate(self) -> Dict[str, List[str]]:
        has_data = bool(self.manifest.data_sources) or (
            self.root is not None and any(
                f.is_file() for f in self.root.iterdir()
                if f.name != "mdf.yaml" and not f.name.startswith(".")
            )
        )
        errors, warnings = validate_manifest(self.manifest, has_data_files=has_data)
        return {"errors": errors, "warnings": warnings}

    def build_submission(self, test: bool = False, update: bool = False) -> Dict[str, Any]:
        root = self.root or Path.cwd()
        payload = build_submission(self.manifest, root, test=test, update=update)
        cover_block = self._resolve_cover_photo_block(root)
        if cover_block is not None:
            payload["cover_photo"] = cover_block
        return payload

    def _resolve_cover_photo_block(self, root: Path) -> Optional[Dict[str, Any]]:
        """Resolve ``manifest.cover_photo`` into a local upload or dataset-relative spec."""
        from mdf.models.config import CoverPhotoConfig

        raw = getattr(self.manifest, "cover_photo", None)
        if raw is None:
            return None
        if isinstance(raw, str):
            cfg = CoverPhotoConfig(path=raw)
        elif isinstance(raw, CoverPhotoConfig):
            cfg = raw
        elif isinstance(raw, dict):
            cfg = CoverPhotoConfig.model_validate(raw)
        else:
            return None

        alt = (cfg.alt or "").strip() or None
        caption = (cfg.caption or "").strip() or None

        if cfg.dataset_path and cfg.dataset_path.strip():
            block: Dict[str, Any] = {"dataset_path": cfg.dataset_path.strip()}
            if alt:
                block["alt"] = alt
            if caption:
                block["caption"] = caption
            return block

        raw_path = (cfg.path or "").strip()
        if not raw_path:
            return None

        # Resolve local file: direct path, relative to manifest root, or relative
        # to a local data_source directory (preserving dataset-relative provenance).
        local_candidate: Optional[Path] = None
        provenance_rel: Optional[str] = None

        direct = Path(raw_path).expanduser()
        if direct.is_file():
            local_candidate = direct.resolve()
        elif (root / raw_path).is_file():
            local_candidate = (root / raw_path).resolve()

        local_source_dirs: List[Path] = []
        for ds in self.manifest.data_sources or []:
            ds_path = ds.path if hasattr(ds, "path") else str(ds)
            if "://" in ds_path:
                continue
            p = Path(ds_path).expanduser()
            if not p.is_absolute():
                p = (root / p).resolve()
            else:
                p = p.resolve()
            if p.is_dir():
                local_source_dirs.append(p)
                if local_candidate is None and (p / raw_path).is_file():
                    local_candidate = (p / raw_path).resolve()

        if local_candidate is not None:
            for ds_dir in local_source_dirs:
                try:
                    rel = local_candidate.relative_to(ds_dir)
                    provenance_rel = rel.as_posix()
                    break
                except ValueError:
                    continue
            block = {"local_path": str(local_candidate)}
            if provenance_rel:
                block["source_path"] = provenance_rel
            if alt:
                block["alt"] = alt
            if caption:
                block["caption"] = caption
            return block

        # Not found locally — treat as a relative path inside a remote dataset.
        block = {"dataset_path": raw_path}
        if alt:
            block["alt"] = alt
        if caption:
            block["caption"] = caption
        return block

    def publish(
        self,
        test: bool = False,
        update: bool = False,
        dry_run: bool = True,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        api_url: Optional[str] = None,
        dev_user_id: Optional[str] = None,
        authorizer: Optional[Any] = None,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        workers: int = 5,
        on_files_resolved: Optional[Callable[[int], None]] = None,
        on_file_done: Optional[Callable[[str, int], None]] = None,
    ) -> Dict[str, Any]:
        payload = self.build_submission(test=test, update=update)
        if dry_run:
            return {"success": True, "payload": payload}

        # S4 guard: never upload local files to public NCSA storage for
        # restricted (non-public) datasets. Fail closed before auth/upload.
        initial_local_sources, initial_unsupported = _split_data_sources(
            payload.get("data_sources", [])
        )
        if initial_unsupported:
            raise RuntimeError(_unsupported_scheme_message(initial_unsupported))
        if initial_local_sources and is_restricted_acl(payload.get("acl")):
            raise RuntimeError(RESTRICTED_LOCAL_UPLOAD_ERROR)

        # Backward compatibility: extract a bearer token if a legacy authorizer is passed.
        if authorizer is not None and token is None:
            header = authorizer.get_authorization_header()
            if isinstance(header, str):
                bearer_prefix = "Bearer "
                token = header[len(bearer_prefix):] if header.startswith(bearer_prefix) else header

        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )

        # Pre-flight check: verify auth and group membership before uploading
        try:
            auth_info = client.auth_check()
            if not auth_info.get("is_submitter"):
                return {"success": False, "error": "You are not authorized to submit datasets. "
                        "Ensure you are a member of the MDF submitters group."}
        except Exception:
            pass  # If the endpoint doesn't exist (old backend), skip the check

        try:
            # Upload local files to MDF storage via HTTPS and replace
            # paths with globus:// URIs before submitting.
            data_sources = payload.get("data_sources", [])
            local_sources, unsupported_sources = _split_data_sources(data_sources)
            if unsupported_sources:
                raise RuntimeError(_unsupported_scheme_message(unsupported_sources))
            if local_sources and is_restricted_acl(payload.get("acl")):
                raise RuntimeError(RESTRICTED_LOCAL_UPLOAD_ERROR)
            if local_sources and not client._globus_data_token:
                raise RuntimeError(_NO_DATA_TOKEN_MESSAGE)

            if local_sources and client._globus_data_token:
                # Always a fresh staging location (/tmp/_uploads/<uuid>/). An
                # update must never write into an existing dataset directory
                # such as /mdf_open/{source_id}/ — that is where earlier
                # versions' files live. The per-version home
                # (/mdf_open/{source_id}/{version}/) is only known server-side,
                # after the submission assigns the version.
                upload_result = _upload_local_files(
                    data_sources,
                    client._globus_data_token,
                    source_id=None,
                    progress_callback=progress_callback,
                    transfer_token=client._globus_transfer_token,
                    workers=workers,
                    on_files_resolved=on_files_resolved,
                    on_file_done=on_file_done,
                )
                payload["data_sources"] = upload_result.data_sources
                if upload_result.archive_url:
                    payload["download_url"] = upload_result.archive_url
                if upload_result.archive_size:
                    payload["archive_size"] = upload_result.archive_size

            remaining_local, remaining_unsupported = _split_data_sources(
                payload.get("data_sources", [])
            )
            if remaining_unsupported:
                raise RuntimeError(_unsupported_scheme_message(remaining_unsupported))
            if remaining_local and not client._globus_data_token:
                raise RuntimeError(_NO_DATA_TOKEN_MESSAGE)
            if remaining_local:
                raise RuntimeError(
                    "Upload did not replace all local paths with Globus URIs: "
                    + ", ".join(remaining_local)
                    + ". Re-run `mdf publish --submit`; never submit local filesystem paths."
                )

            # Upload local cover photo (if any) to S3 staging and swap local_path -> upload_id
            cover_block = payload.get("cover_photo")
            if isinstance(cover_block, dict) and cover_block.get("local_path"):
                up = client.upload_cover_file(cover_block["local_path"])
                if not up.get("success") or not up.get("upload_id"):
                    raise RuntimeError(
                        str(up.get("error") or up.get("detail") or "Cover photo upload failed")
                    )
                resolved_cover: Dict[str, Any] = {"upload_id": up["upload_id"]}
                if cover_block.get("source_path"):
                    resolved_cover["source_path"] = cover_block["source_path"]
                if cover_block.get("alt"):
                    resolved_cover["alt"] = cover_block["alt"]
                if cover_block.get("caption"):
                    resolved_cover["caption"] = cover_block["caption"]
                payload["cover_photo"] = resolved_cover

            return client.submit(payload)
        finally:
            client.close()

    def set_title(self, title: str) -> None:
        self.manifest.title = title

    def add_author(self, name: str, affiliations: Optional[List[str]] = None, orcid: Optional[str] = None) -> None:
        if self.manifest.authors is None:
            self.manifest.authors = []
        author = Author(name=name, affiliations=affiliations or [], orcid=orcid)
        self.manifest.authors.append(author)

    def add_data_source(self, source: str) -> None:
        if self.manifest.data_sources is None:
            self.manifest.data_sources = []
        self.manifest.data_sources.append(source)

    def set_cover_photo(
        self,
        source_id: str,
        *,
        local_path: Optional[Union[str, Path]] = None,
        dataset_path: Optional[str] = None,
        alt: Optional[str] = None,
        caption: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        api_url: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Set or replace a dataset's cover photo without creating a new version."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        try:
            upload_id = None
            if local_path is not None:
                up = client.upload_cover_file(local_path)
                if not up.get("success") or not up.get("upload_id"):
                    return up
                upload_id = up["upload_id"]
            return client.set_cover_photo(
                source_id,
                upload_id=upload_id,
                dataset_path=dataset_path,
                alt=alt,
                caption=caption,
            )
        finally:
            client.close()

    def remove_cover_photo(
        self,
        source_id: str,
        *,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        api_url: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Remove a dataset's cover photo without creating a new version."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        try:
            return client.delete_cover_photo(source_id)
        finally:
            client.close()

    # Search, curation, and discovery helpers

    def search(
        self,
        query: str,
        search_type: str = "all",
        limit: int = 20,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Search datasets and streams."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.search(query, search_type=search_type, limit=limit)
        client.close()
        return result

    def pending(
        self,
        limit: int = 50,
        organization: Optional[str] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """List datasets pending curation."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.curation_pending(limit=limit, organization=organization)
        client.close()
        return result

    def approve(
        self,
        source_id: str,
        mint_doi: bool = True,
        notes: Optional[str] = None,
        version: Optional[str] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Approve a dataset for publication."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.curation_approve(source_id=source_id, mint_doi=mint_doi, notes=notes, version=version)
        client.close()
        return result

    def reject(
        self,
        source_id: str,
        reason: str,
        suggestions: Optional[str] = None,
        version: Optional[str] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Reject a dataset and return to submitter."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.curation_reject(source_id=source_id, reason=reason, suggestions=suggestions, version=version)
        client.close()
        return result

    def versions(
        self,
        source_id: str,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get version history for a dataset."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.versions(source_id)
        client.close()
        return result

    def show(
        self,
        source_id: str,
        version: Optional[str] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get dataset preview card."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.get_card(source_id, version=version)
        client.close()
        return result

    def cite(
        self,
        source_id: str,
        format: str = "all",
        version: Optional[str] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get citation for a dataset."""
        client = BackendClient.authenticated(
            base_url=api_url,
            token=token,
            service_instance=service_instance,
            dev_user_id=dev_user_id,
        )
        result = client.get_citation(source_id, format=format, version=version)
        client.close()
        return result

    @staticmethod
    def _make_anonymous_client(
        api_url: Optional[str] = None,
        service_instance: Optional[str] = None,
    ) -> BackendClient:
        return _make_anonymous_client(api_url=api_url, service_instance=service_instance)

    def clone(
        self,
        source_id: str,
        output_dir: str = ".",
        version: Optional[str] = None,
        method: str = "auto",
        workers: int = 5,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        on_files_resolved: Optional[Callable[[int], None]] = None,
        on_file_done: Optional[Callable[[str, int], None]] = None,
        stage_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Clone (download) a dataset's files.

        Args:
            source_id: Dataset source ID.
            output_dir: Local directory to download into.
            version: Specific version (default: latest).
            method: "auto" (zip if available, else HTTPS), "https", or "transfer".
            progress_callback: Optional (filename, bytes, total) callback.
            api_url: Override API base URL.
            token: Explicit bearer token.
            service_instance: "prod", "staging", "dev", or "local".
            dev_user_id: Dev-mode user ID.

        Returns:
            Dict with success, method used, file count, output path, etc.
        """
        client: Optional[BackendClient] = None
        plan: Optional[Dict[str, Any]] = None

        client, plan, used_anonymous = self._client_for_clone(
            source_id, output_dir, version, method,
            api_url=api_url, token=token, service_instance=service_instance, dev_user_id=dev_user_id,
        )
        if plan is None:
            plan = self._prepare_clone(client, source_id, output_dir, version, method)

        try:
            if not plan.get("success"):
                return plan

            if stage_callback:
                stage_callback("resolving_dataset", plan)

            selected_method = plan["selected_method"]
            if selected_method == "transfer":
                if stage_callback:
                    stage_callback("queueing_transfer", plan)
                result = self._clone_via_transfer(
                    plan["data_sources"],
                    plan["transfer_token"],
                    plan["out"],
                    plan["card"],
                    stage_callback=stage_callback,
                )
                result["resolved_source_id"] = plan["resolved_source_id"]
                return result

            if selected_method == "zip":
                download_url = plan.get("download_url", "") or ""
                if not download_url.lower().startswith("https://"):
                    # The archive URL is not HTTPS-fetchable (e.g. a globus:// URI
                    # or a cleartext http:// URL, which we refuse).
                    # Don't hand it to httpx (which raises UnsupportedProtocol) —
                    # fall back to the file-by-file HTTPS path below.
                    logger.info(
                        "Dataset archive is not HTTPS-downloadable — "
                        "falling back to file-by-file HTTPS download."
                    )
                    if stage_callback:
                        stage_callback("falling_back_to_https", plan)
                else:
                    if stage_callback:
                        stage_callback("downloading_archive", plan)
                    try:
                        result = self._clone_via_zip(
                            download_url,
                            plan["data_token"],
                            plan["out"],
                            plan["card"],
                            progress_callback=progress_callback,
                            stage_callback=stage_callback,
                        )
                        result["resolved_source_id"] = plan["resolved_source_id"]
                        return result
                    except zipfile.BadZipFile:
                        logger.info(
                            "download_url did not return a zip archive — "
                            "falling back to file-by-file HTTPS download."
                        )
                        if stage_callback:
                            stage_callback("falling_back_to_https", plan)

            files = plan.get("files")
            https_sources = plan.get("https_sources")
            unsupported = plan.get("unsupported") or []
            if files is None and https_sources is None:
                resolved = _resolve_globus_files(plan.get("data_sources", []), plan.get("transfer_token", ""))
                files = resolved.files
                https_sources = resolved.https_sources
                unsupported = list(resolved.unsupported)

            if not files and not https_sources:
                return {
                    "success": False,
                    "error": _no_downloadable_files_error(unsupported),
                }

            total_files = len(files or []) + len(https_sources or [])
            if stage_callback:
                plan["file_count"] = total_files
                stage_callback("downloading_files", plan)
            if on_files_resolved:
                on_files_resolved(total_files)

            result = None
            if files:
                result = self._clone_via_https(
                    files,
                    plan["data_token"],
                    plan["out"],
                    plan["card"],
                    workers=workers,
                    progress_callback=progress_callback,
                    on_files_resolved=None,
                    on_file_done=on_file_done,
                    stage_callback=None,
                )

            if https_sources or unsupported:
                https_downloaded, https_errors = self._download_https_sources(
                    https_sources or [],
                    plan["out"],
                    plan.get("data_token") or "",
                    progress_callback=progress_callback,
                    on_file_done=on_file_done,
                )
                https_errors.extend(_unsupported_source_errors(unsupported))
                result = self._merge_https_result(result, https_downloaded, https_errors, plan)

            # If an anonymous download failed with a 401 or 403, escalate to authenticated
            if used_anonymous and result and not result.get("success"):
                errors = result.get("errors") or [result.get("error", "")]
                if any("401" in str(e) or "403" in str(e) for e in errors):
                    client.close()
                    client = BackendClient.authenticated(
                        base_url=api_url,
                        token=token,
                        service_instance=service_instance,
                        dev_user_id=dev_user_id,
                    )
                    auth_plan = self._prepare_clone(client, source_id, output_dir, version, method)
                    if auth_plan.get("success"):
                        auth_files = auth_plan.get("files") or []
                        auth_https = auth_plan.get("https_sources") or []
                        auth_unsupported = auth_plan.get("unsupported") or []
                        auth_result = None
                        if auth_files:
                            auth_result = self._clone_via_https(
                                auth_files,
                                auth_plan["data_token"],
                                auth_plan["out"],
                                auth_plan["card"],
                                workers=workers,
                                progress_callback=progress_callback,
                                on_files_resolved=None,
                                on_file_done=on_file_done,
                                stage_callback=None,
                            )
                        if auth_https or auth_unsupported:
                            auth_downloaded, auth_errors = self._download_https_sources(
                                auth_https,
                                auth_plan["out"],
                                auth_plan.get("data_token") or "",
                                progress_callback=progress_callback,
                                on_file_done=on_file_done,
                            )
                            auth_errors.extend(_unsupported_source_errors(auth_unsupported))
                            auth_result = self._merge_https_result(
                                auth_result, auth_downloaded, auth_errors, auth_plan
                            )
                        # The authenticated retry supersedes the failed anonymous
                        # attempt unconditionally — keeping the anonymous `result`
                        # here (the old `if result is None` guard) reported the 403
                        # even when the retry succeeded.
                        if auth_result is not None:
                            result = auth_result

            result["resolved_source_id"] = plan["resolved_source_id"]
            return result
        finally:
            client.close()

    def _download_https_sources(
        self,
        https_sources: List[str],
        out: Path,
        data_token: str,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        on_file_done: Optional[Callable[[str, int], None]] = None,
    ) -> Tuple[int, List[str]]:
        """Download bare ``https://`` data sources into ``out``.

        Destinations mirror the URL (``<host>/<path...>``) instead of being
        flattened to the basename, so two sources that share a filename no
        longer overwrite each other; an existing destination is never
        overwritten. Returns ``(downloaded_count, errors)``.
        """
        downloaded = 0
        errors: List[str] = []

        for url in https_sources:
            label = PurePosixPath(unquote(urlparse(url).path)).name or "download"
            try:
                dest = _https_dest_for_url(url, out)
                if dest.exists():
                    raise RuntimeError(
                        f"destination already exists: {dest} — refusing to overwrite"
                    )
                dest.parent.mkdir(parents=True, exist_ok=True)

                def _cb(name: str, sent: int, total: int, _label: str = label) -> None:
                    if progress_callback:
                        progress_callback(_label, sent, total)

                _download_https_file(url, dest, data_token, progress_callback=_cb)
                size = dest.stat().st_size if dest.exists() else 0
                if on_file_done:
                    on_file_done(label, size)
                downloaded += 1
            except Exception as exc:
                errors.append(f"{label}: {exc}")

        return downloaded, errors

    def _merge_https_result(
        self,
        result: Optional[Dict[str, Any]],
        downloaded: int,
        errors: List[str],
        plan: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Fold bare-HTTPS download counts/errors into a clone result."""
        if result is None:
            return {
                "success": not errors,
                "method": "https",
                "partial": bool(errors) and downloaded > 0,
                "files_count": downloaded,
                "failed_count": len(errors),
                "errors": errors or None,
                "path": str(plan["out"]),
                "source_id": plan["card"].get("source_id"),
                "title": plan["card"].get("title"),
            }

        result["files_count"] = (result.get("files_count") or 0) + downloaded
        result["failed_count"] = (result.get("failed_count") or 0) + len(errors)
        if errors:
            result["errors"] = (result.get("errors") or []) + errors
            result["success"] = False
            result["partial"] = (result.get("files_count") or 0) > 0
        return result

    def _client_for_clone(
        self,
        source_id: str,
        output_dir: Optional[str],
        version: Optional[str],
        method: str,
        *,
        api_url: Optional[str],
        token: Optional[str],
        service_instance: Optional[str],
        dev_user_id: Optional[str],
        create_dirs: bool = True,
        resolve_files: bool = True,
        on_listing: Optional[Callable[[int], None]] = None,
        listing_timeout: Optional[float] = DEFAULT_LISTING_TIMEOUT,
    ):
        """Pick the client for a clone: anonymous first for public datasets.

        Public datasets need no login, so when the caller supplied no explicit
        credentials and did not ask for a Globus transfer, try an anonymous
        client and keep it if the plan succeeds. Escalate to an authenticated
        client on 401/403, when the plan selects ``transfer``, or on any error.

        Returns ``(client, plan_or_None, used_anonymous)``. ``plan`` is the
        anonymous plan when it was accepted, so callers do not re-plan.

        Only a *successful* anonymous plan is kept. A restricted dataset answers
        anonymously with 401/403/404 (or "not found"); accepting that failed
        plan short-circuited the authenticated retry and the caller saw a
        spurious "not found" instead of their own private dataset.
        """
        anonymous_failure: Optional[BaseException] = None
        if token is None and dev_user_id is None and method != "transfer":
            anon_client = self._make_anonymous_client(api_url=api_url, service_instance=service_instance)
            try:
                candidate = self._prepare_clone(
                    anon_client, source_id, output_dir, version, method,
                    create_dirs=create_dirs, resolve_files=resolve_files,
                    on_listing=on_listing, listing_timeout=listing_timeout,
                )
                if candidate.get("success") and candidate.get("selected_method") != "transfer":
                    return anon_client, candidate, True
            except ValueError:
                anon_client.close()
                raise
            except Exception as exc:
                anonymous_failure = exc
            anon_client.close()

        try:
            client = BackendClient.authenticated(
                base_url=api_url,
                token=token,
                service_instance=service_instance,
                dev_user_id=dev_user_id,
            )
        except AuthRequired as exc:
            # Say *why* a login is needed, not just that one is missing.
            if isinstance(anonymous_failure, AuthRequired):
                raise anonymous_failure from exc
            if method == "transfer":
                raise AuthRequired("Globus Transfer downloads need a Globus login") from exc
            raise AuthRequired(
                f"'{source_id}' is not publicly readable (it may be private, pending "
                "curation, or not exist); log in to reach your own datasets"
            ) from exc
        return client, None, False

    def plan_clone(
        self,
        source_id: str,
        output_dir: str = ".",
        version: Optional[str] = None,
        method: str = "auto",
        api_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
        list_files: bool = False,
        on_listing: Optional[Callable[[int], None]] = None,
        listing_timeout: Optional[float] = DEFAULT_LISTING_TIMEOUT,
    ) -> Dict[str, Any]:
        """Inspect how clone will behave without downloading data.

        Reads the dataset card only (fast, anonymous for public data). With
        ``list_files=True`` it also lists every file, which for datasets
        without an archive needs a Globus login and may take a while; the
        listing is bounded by ``listing_timeout`` seconds and reports its
        running file count to ``on_listing``.
        """
        client, plan, used_anonymous = self._client_for_clone(
            source_id, output_dir, version, method,
            api_url=api_url, token=token, service_instance=service_instance, dev_user_id=dev_user_id,
            create_dirs=False, resolve_files=list_files,
            on_listing=on_listing, listing_timeout=listing_timeout,
        )
        try:
            if plan is None:
                plan = self._prepare_clone(
                    client, source_id, output_dir, version, method,
                    create_dirs=False, resolve_files=list_files,
                    on_listing=on_listing, listing_timeout=listing_timeout,
                )
        finally:
            client.close()

        if not plan.get("success"):
            return plan

        card = plan.get("card") or {}
        stats = card.get("stats") or {}
        summary: Dict[str, Any] = {
            "success": True,
            "requested_identifier": plan["requested_identifier"],
            "resolved_source_id": plan["resolved_source_id"],
            "version": plan.get("version"),
            "title": plan.get("title"),
            "output_path": plan["path"],
            "requested_method": plan["requested_method"],
            "selected_method": plan["selected_method"],
            "archive_available": plan["archive_available"],
            "archive_size": plan.get("archive_size"),
            # From the listing when one ran, else what the card knows (may be unknown).
            "file_count": plan.get("file_count") if list_files else (stats.get("file_count") or None),
            "total_bytes": stats.get("total_bytes") or None,
            # Downloading without an archive means listing the collection
            # through Globus Transfer, which needs a login.
            "auth_needed": plan["selected_method"] == "transfer"
            or (
                plan["selected_method"] == "https"
                and any(str(src).rstrip().endswith("/") and str(src).startswith("globus://")
                        for src in plan.get("data_sources") or [])
            ),
        }
        if list_files:
            summary["files"] = [rel for _url, rel in plan.get("files") or []] + list(
                plan.get("https_sources") or []
            )
        return summary

    def _prepare_clone(
        self,
        client: BackendClient,
        source_id: str,
        output_dir: str,
        version: Optional[str],
        method: str,
        create_dirs: bool = True,
        resolve_files: bool = True,
        on_listing: Optional[Callable[[int], None]] = None,
        listing_timeout: Optional[float] = DEFAULT_LISTING_TIMEOUT,
    ) -> Dict[str, Any]:
        requested_identifier = source_id

        doi = _extract_doi(source_id)
        if doi:
            resolved_id = _resolve_doi(client, doi)
            if not resolved_id:
                return {
                    "success": False,
                    "status_code": 404,
                    "error": f"No MDF dataset found for DOI {doi}",
                }
            source_id = resolved_id

        try:
            card_resp = _call_get_card(client, source_id, version=version, track=False)
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (401, 403):
                return {"success": False, "status_code": status, "error": str(exc)}
            raise

        status_code = getattr(card_resp, "status_code", None)
        if status_code is None and isinstance(card_resp, dict):
            status_code = card_resp.get("status_code")
        if status_code in (401, 403):
            return {
                "success": False,
                "status_code": status_code,
                "error": card_resp.get("detail") or card_resp.get("error") or f"HTTP {status_code}",
            }

        card = card_resp.get("card", card_resp)
        if not card.get("source_id"):
            return {"success": False, "error": f"Dataset '{source_id}' not found"}

        download_url = card.get("download_url")
        # The backend hands back the archive as a globus:// URI; httpx can only
        # fetch http(s). Convert NCSA-collection URIs to their HTTPS form so the
        # zip path works (non-NCSA URIs stay as-is and fall back to file-by-file).
        if download_url and download_url.startswith("globus://"):
            https_archive = _globus_uri_to_https(download_url)
            if https_archive:
                download_url = https_archive
        data_sources = card.get("data_sources", [])
        data_token = client._globus_data_token or ""
        transfer_token = client._globus_transfer_token or ""

        out = Path(output_dir).resolve()
        if create_dirs:
            out.mkdir(parents=True, exist_ok=True)

        is_directory_url = bool(download_url and download_url.rstrip("?").endswith("/"))
        archive_available = bool(download_url and not is_directory_url)

        if method == "transfer":
            selected_method = "transfer"
        elif method == "https":
            selected_method = "https"
        elif archive_available:
            selected_method = "zip"
        else:
            selected_method = "https"

        files = None
        https_sources = None
        unsupported: List[str] = []
        file_count = None
        if selected_method == "https" and resolve_files:
            if not data_sources:
                return {"success": False, "error": "No data sources found for this dataset"}
            resolved = _resolve_globus_files(
                data_sources, transfer_token, on_progress=on_listing, timeout=listing_timeout
            )
            files = resolved.files
            https_sources = resolved.https_sources
            unsupported = list(resolved.unsupported)
            if not files and not https_sources:
                return {
                    "success": False,
                    "error": _no_downloadable_files_error(unsupported),
                }
            file_count = len(files) + len(https_sources)

        return {
            "success": True,
            "requested_identifier": requested_identifier,
            "resolved_source_id": card.get("source_id"),
            "version": card.get("version") or version,
            "title": card.get("title"),
            "path": str(out),
            "out": out,
            "requested_method": method,
            "selected_method": selected_method,
            "archive_available": archive_available,
            "archive_size": card.get("archive_size"),
            "download_url": download_url,
            "data_sources": data_sources,
            "data_token": data_token,
            "transfer_token": transfer_token,
            "card": card,
            "files": files,
            "https_sources": https_sources,
            "unsupported": unsupported,
            "file_count": file_count,
        }

    def _clone_via_zip(
        self,
        download_url: str,
        data_token: str,
        out: Path,
        card: Dict[str, Any],
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        stage_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download and extract a zip archive."""
        tmp = tempfile.NamedTemporaryFile(suffix=".zip", delete=False)
        tmp.close()
        tmp_path = Path(tmp.name)

        try:
            _download_https_file(
                download_url, tmp_path, data_token,
                progress_callback=progress_callback,
            )
            with zipfile.ZipFile(tmp_path) as zf:
                infos = zf.infolist()
                if len(infos) > _ZIP_MAX_FILES:
                    raise RuntimeError(
                        f"Refusing to extract zip archive: {len(infos)} entries exceeds "
                        f"limit of {_ZIP_MAX_FILES}"
                    )
                if stage_callback:
                    stage_callback("extracting_archive", {"files_count": len(infos), "path": str(out)})

                # Pre-validate every member before writing anything: Zip-Slip,
                # embedded symlinks, and declared uncompressed size caps.
                declared_total = 0
                extract_plan: List[Tuple[zipfile.ZipInfo, Optional[Path]]] = []
                for info in infos:
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        raise RuntimeError(
                            f"Refusing to extract symlink entry '{info.filename}' from zip archive"
                        )
                    declared_total += max(0, info.file_size)
                    if declared_total > _ZIP_MAX_TOTAL_BYTES:
                        raise RuntimeError(
                            f"Refusing to extract zip archive: declared uncompressed size "
                            f"exceeds limit of {_ZIP_MAX_TOTAL_BYTES} bytes"
                        )
                    member = info.filename
                    if info.is_dir():
                        stripped = member.rstrip("/\\")
                        if not stripped or stripped == ".":
                            extract_plan.append((info, None))
                            continue
                        try:
                            target = _safe_join(out, stripped)
                        except ValueError as exc:
                            raise RuntimeError(
                                f"Refusing to extract unsafe path '{member}' outside the output directory"
                            ) from exc
                        extract_plan.append((info, target))
                    else:
                        try:
                            target = _safe_join(out, member)
                        except ValueError as exc:
                            raise RuntimeError(
                                f"Refusing to extract unsafe path '{member}' outside the output directory"
                            ) from exc
                        extract_plan.append((info, target))

                # Extract member-by-member, enforcing the byte cap on actual
                # decompressed bytes to defeat spoofed zip headers (zip bombs).
                actual_written = 0
                for info, target in extract_plan:
                    if target is None:
                        continue
                    if info.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    # Re-check parent/target containment right before writing
                    target = _safe_join(out, info.filename)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        with zf.open(info, "r") as src, open(target, "wb") as dst:
                            while True:
                                chunk = src.read(_ZIP_EXTRACT_CHUNK_SIZE)
                                if not chunk:
                                    break
                                actual_written += len(chunk)
                                if actual_written > _ZIP_MAX_TOTAL_BYTES:
                                    raise RuntimeError(
                                        f"Refusing to extract zip archive: actual uncompressed "
                                        f"size exceeds limit of {_ZIP_MAX_TOTAL_BYTES} bytes"
                                    )
                                dst.write(chunk)
                    except Exception:
                        target.unlink(missing_ok=True)
                        raise
                file_count = len(infos)
        finally:
            tmp_path.unlink(missing_ok=True)

        return {
            "success": True,
            "method": "zip",
            "partial": False,
            "files_count": file_count,
            "path": str(out),
            "source_id": card.get("source_id"),
            "title": card.get("title"),
        }

    def _clone_via_https(
        self,
        files: List[Tuple[str, str]],
        data_token: str,
        out: Path,
        card: Dict[str, Any],
        workers: int = 5,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        on_files_resolved: Optional[Callable[[int], None]] = None,
        on_file_done: Optional[Callable[[str, int], None]] = None,
        stage_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Download files in parallel via HTTPS GET."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        if stage_callback:
            stage_callback("downloading_files", {"files_count": len(files), "path": str(out)})
        if on_files_resolved:
            on_files_resolved(len(files))

        errors: List[str] = []
        downloaded = 0
        lock = threading.Lock()

        def _download_one(item: Tuple[str, str]) -> None:
            https_url, rel_path = item
            dest = _safe_join(out, rel_path)

            def _cb(fname: str, sent: int, total: int) -> None:
                if progress_callback:
                    progress_callback(rel_path, sent, total)

            _download_https_file(https_url, dest, data_token, progress_callback=_cb)

            size = dest.stat().st_size if dest.exists() else 0
            if on_file_done:
                on_file_done(rel_path, size)
            with lock:
                nonlocal downloaded
                downloaded += 1

        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {executor.submit(_download_one, f): f for f in files}
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception as exc:
                    _, rel_path = futures[future]
                    with lock:
                        errors.append(f"{rel_path}: {exc}")

        return {
            "success": len(errors) == 0,
            "method": "https",
            "partial": bool(errors) and downloaded > 0,
            "files_count": downloaded,
            "failed_count": len(errors),
            "errors": errors or None,
            "path": str(out),
            "source_id": card.get("source_id"),
            "title": card.get("title"),
        }

    def _clone_via_transfer(
        self,
        data_sources: List[str],
        transfer_token: str,
        out: Path,
        card: Dict[str, Any],
        stage_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
    ) -> Dict[str, Any]:
        """Submit a Globus Transfer task."""
        import globus_sdk

        local_ep = _detect_gcp_endpoint()
        if not local_ep:
            raise RuntimeError(
                "Globus Transfer requires a local endpoint. "
                "Install Globus Connect Personal or run: "
                "mdf config set globus.local_endpoint_id <UUID>"
            )

        authorizer = globus_sdk.AccessTokenAuthorizer(transfer_token)
        tc = globus_sdk.TransferClient(authorizer=authorizer)

        task_ids: List[str] = []
        errors: List[str] = []
        globus_count = 0

        # Group sources by endpoint
        for source in data_sources:
            if not source.startswith("globus://"):
                continue
            globus_count += 1

            rest = source[len("globus://"):]
            slash_idx = rest.find("/")
            if slash_idx < 0:
                errors.append(f"{source}: Invalid globus URI format")
                continue
            src_endpoint = rest[:slash_idx]
            src_path = rest[slash_idx:]

            try:
                td = globus_sdk.TransferData(
                    tc,
                    source_endpoint=src_endpoint,
                    destination_endpoint=local_ep,
                    label=f"MDF clone: {card.get('source_id', '')}",
                )
                is_dir = src_path.endswith("/")
                td.add_item(src_path, str(out) + "/", recursive=is_dir)

                result = tc.submit_transfer(td)
                task_id = result.get("task_id", "")
                if task_id:
                    task_ids.append(task_id)
                if stage_callback:
                    stage_callback("transfer_queued", {"task_id": task_id, "path": str(out)})
            except Exception as exc:
                errors.append(f"{source}: {exc}")

        if globus_count == 0:
            return {"success": False, "error": "No globus:// sources found for transfer"}

        if not task_ids:
            return {
                "success": False,
                "error": f"Transfer failed for all sources: {'; '.join(errors)}" if errors else "Transfer failed",
            }

        first_task_id = task_ids[0]
        # A partial transfer is NOT a success: some sources never got queued, so
        # the caller must see the failures (and a non-zero exit) rather than a
        # bare "Transfer queued!".
        return {
            "success": not errors,
            "method": "transfer",
            "partial": bool(errors),
            "task_id": first_task_id,
            "task_ids": task_ids,
            "monitor_url": f"https://app.globus.org/activity/{first_task_id}",
            "path": str(out),
            "source_id": card.get("source_id"),
            "title": card.get("title"),
            "errors": errors if errors else None,
        }

    def import_external(
        self,
        identifier: str,
        output_dir: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        on_files_resolved: Optional[Callable[[int], None]] = None,
        on_file_done: Optional[Callable[[str, int], None]] = None,
    ) -> Dict[str, Any]:
        """Fetch metadata and data files from an external repository.

        Args:
            identifier: External identifier (e.g. "zenodo:12345").
            output_dir: Directory for downloaded files.
            metadata: Pre-fetched metadata dict (avoids redundant API call).
            progress_callback: Per-file byte progress callback.
            on_files_resolved: Called with total file count.
            on_file_done: Called after each file completes.

        Returns a dict with:
            success: bool
            metadata: dict (from adapter)
            manifest: ManifestConfig (ready for publish)
            output_dir: str (path where files were downloaded)
        """
        from mdf.importers.registry import resolve_adapter

        adapter = resolve_adapter(identifier)
        if not adapter:
            return {"success": False, "error": f"No adapter found for: {identifier}"}

        if metadata is None:
            try:
                metadata = adapter.fetch_metadata(identifier)
            except Exception as exc:
                return {"success": False, "error": f"Failed to fetch metadata: {exc}"}

        # Determine output directory
        if not output_dir:
            raw_title = str(metadata.get("title") or "import")[:60]
            safe_name = re.sub(r"[^\w\-.]", "_", raw_title).lstrip(".")
            if not safe_name or safe_name in (".", ".."):
                safe_name = "import"
            output_dir = safe_name

        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)

        # Download files
        file_urls = metadata.get("file_urls", [])
        if on_files_resolved and file_urls:
            on_files_resolved(len(file_urls))

        import httpx

        downloaded = []
        timeout = httpx.Timeout(connect=30, read=300, write=300, pool=30)
        with httpx.Client(timeout=timeout, follow_redirects=False) as client:
            for finfo in file_urls:
                raw_url = finfo.get("url", "")
                validated_url = _require_https_url(raw_url, error_cls=ValueError)
                filename = finfo.get("filename", validated_url.rsplit("/", 1)[-1])
                dest = _safe_join(out, filename)
                dest.parent.mkdir(parents=True, exist_ok=True)

                total = _parse_content_length(None, finfo.get("size", 0))
                with _stream_https_get(client, validated_url, token=None, error_cls=ValueError) as resp:
                    resp.raise_for_status()
                    total = _parse_content_length(resp.headers, total)
                    received = 0
                    with open(dest, "wb") as f:
                        for chunk in resp.iter_bytes(chunk_size=_UPLOAD_CHUNK_SIZE):
                            f.write(chunk)
                            received += len(chunk)
                            if progress_callback:
                                progress_callback(filename, received, total)
                if on_file_done:
                    on_file_done(filename, dest.stat().st_size)
                downloaded.append(str(dest))

        # Build ManifestConfig
        authors_raw = metadata.get("authors", [{"name": "Unknown"}])
        from mdf.models.config import Author as ConfigAuthor
        authors = []
        for a in authors_raw:
            if isinstance(a, dict):
                authors.append(ConfigAuthor(
                    name=a.get("name", "Unknown"),
                    orcid=a.get("orcid"),
                    affiliations=a.get("affiliations") or [],
                ))
            else:
                authors.append(ConfigAuthor(name=str(a)))

        manifest = ManifestConfig(
            title=metadata.get("title", "Imported Dataset"),
            authors=authors,
            description=metadata.get("description"),
            data_sources=["."],
            external_doi=metadata.get("doi"),
            external_url=metadata.get("url"),
            external_source=metadata.get("external_source", adapter.name()),
        )
        if metadata.get("keywords"):
            manifest.subjects = metadata["keywords"]

        return {
            "success": True,
            "metadata": metadata,
            "manifest": manifest,
            "output_dir": str(out),
            "files_downloaded": len(downloaded),
        }
