"""Submission building and publishing for MDF Connect.

This module handles:
1. Building submission payloads from manifest configuration
2. Resolving data sources (local paths, globs, remote URLs)
3. Submitting payloads to MDF Connect API

The submission payload uses the flat v2 metadata format.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional
from urllib.parse import urlparse, parse_qs, unquote

from mdf.auth.globus import NCSA_MDF_COLLECTION_UUID
from mdf.core.validation import validate_acl
from mdf.models.config import DataSource, ManifestConfig
from mdf.models.submission import Submission


#: Remote schemes a submission may reference. Everything else with a scheme is
#: an unsupported remote source (see ``unsupported_data_sources``); everything
#: without one is a local filesystem path.
SUPPORTED_DATA_SOURCE_SCHEMES = ("globus://", "https://", "stream://")

#: Any ``scheme://`` prefix — tells a URL apart from a local path.
REMOTE_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")

#: Control/metadata files skipped when enumerating local directories for upload.
_UPLOAD_SKIP_FILENAMES = frozenset({"mdf.yaml", ".gitignore"})


def _is_hidden_relative(path: Path, root: Path) -> bool:
    """True if any path component relative to ``root`` starts with a dot."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return False
    return any(part.startswith(".") for part in relative.parts)


def _iter_uploadable_files(dir_path: Path) -> Iterator[Path]:
    """Yield uploadable regular files under ``dir_path`` in deterministic order.

    Single source of truth used by preflight, submission building, direct local
    upload, and zip archiving. Consistently skips:

    - dotfiles and anything inside hidden dot-directories (``.env``, ``.git/``,
      ``.mdfsecrets``, ``.DS_Store``, etc.)
    - ``mdf.yaml`` and ``.gitignore``
    - symlinks (file or ancestor) resolving outside ``dir_path.resolve()`` or
      pointing to a hidden/skipped file, checked with ``Path.is_relative_to()``
      (never string prefix matching).
    """
    if not dir_path.exists() or not dir_path.is_dir():
        return
    base_resolved = dir_path.resolve()
    for file_path in sorted(dir_path.rglob("*")):
        if file_path.name in _UPLOAD_SKIP_FILENAMES or _is_hidden_relative(file_path, dir_path):
            continue
        try:
            resolved = file_path.resolve(strict=True)
        except OSError:
            continue
        if not resolved.is_file():
            continue
        if not resolved.is_relative_to(base_resolved):
            continue
        if resolved.name in _UPLOAD_SKIP_FILENAMES or _is_hidden_relative(resolved, base_resolved):
            continue
        yield file_path


def _match_data_source_files(base_path: Path, source: DataSource) -> List[Path]:
    """Evaluate a ``DataSource``'s ``include``/``exclude`` globs against uploadable files."""
    if not base_path.exists():
        return []
    if base_path.is_file():
        return [base_path]

    if source.include:
        # Every candidate comes from the single upload filter applied at the
        # data-source root, so hidden paths (relative to the ROOT, not to a
        # matched sub-directory), mdf.yaml and escaping or directory symlinks
        # are skipped exactly as for a plain directory source. The include
        # globs only select among those files: a matched file selects itself,
        # a matched real directory selects everything uploadable beneath it.
        # (Globbing ``*``/``**`` also matches dot-names such as ``.git``, and
        # walking a matched directory on its own judged hidden-ness relative
        # to that directory — which uploaded ``.git/config``.)
        uploadable = list(_iter_uploadable_files(base_path))
        selected_files: set[Path] = set()
        selected_dirs: List[Path] = []
        for pattern in source.include:
            for match in base_path.glob(pattern):
                if match.is_dir() and not match.is_symlink():
                    selected_dirs.append(match)
                else:
                    selected_files.add(match)
        candidates = [
            candidate
            for candidate in uploadable
            if candidate in selected_files
            or any(candidate.is_relative_to(directory) for directory in selected_dirs)
        ]
    else:
        candidates = list(_iter_uploadable_files(base_path))

    if source.exclude:
        excluded_files: set[Path] = set()
        excluded_dirs: List[Path] = []
        for pattern in source.exclude:
            for match in base_path.glob(pattern):
                try:
                    resolved = match.resolve()
                except OSError:
                    continue
                if match.is_dir():
                    excluded_dirs.append(resolved)
                else:
                    excluded_files.add(resolved)
        filtered: List[Path] = []
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved in excluded_files:
                continue
            if any(resolved.is_relative_to(ex_dir) for ex_dir in excluded_dirs):
                continue
            filtered.append(candidate)
        candidates = filtered

    return candidates


def _expand_data_source(
    source: DataSource,
    root: Path,
) -> List[str]:
    base = (root / source.path).resolve()
    if not source.include and not source.exclude:
        return [str(base)]

    return [str(match.resolve()) for match in _match_data_source_files(base, source)]


def normalize_data_source(url: str) -> str:
    """Normalize a data source URL to canonical format.

    Converts Globus File Manager URLs and MDF data URLs to ``globus://`` URIs.
    Other URLs (``globus://``, ``stream://``, external ``https://``) pass through.

    Args:
        url: Raw data source URL string.

    Returns:
        Normalized URL string.
    """
    parsed = urlparse(url)

    # Globus File Manager URL → globus://collection_uuid/path
    if parsed.hostname == "app.globus.org" and "/file-manager" in parsed.path:
        qs = parse_qs(parsed.query)
        origin_id = qs.get("origin_id", [None])[0]
        origin_path = qs.get("origin_path", ["/"])[0]
        if origin_id:
            return f"globus://{origin_id}{unquote(origin_path)}"

    # MDF data domain → globus://NCSA_MDF_COLLECTION_UUID/path
    if parsed.hostname == "data.materialsdatafacility.org":
        return f"globus://{NCSA_MDF_COLLECTION_UUID}{parsed.path}"

    return url


def resolve_data_sources(
    data_sources: Iterable[str | DataSource],
    root: Path,
) -> List[str]:
    """Resolve data sources to absolute paths or URLs.

    Handles:
    - String URLs (globus://, https://) - passed through unchanged
    - String paths - resolved relative to root
    - DataSource objects - expanded with include/exclude patterns

    Args:
        data_sources: List of data source strings or DataSource objects.
        root: Root directory for resolving relative paths.

    Returns:
        List of resolved absolute paths or URLs.
    """
    resolved: List[str] = []
    for source in data_sources:
        if isinstance(source, DataSource):
            resolved.extend(_expand_data_source(source, root))
            continue
        if source.startswith(SUPPORTED_DATA_SOURCE_SCHEMES):
            resolved.append(normalize_data_source(source))
        elif REMOTE_SCHEME_RE.match(source):
            # Unsupported remote scheme (notably http://). Pass it through
            # VERBATIM: resolving it as a filesystem path mangles the URL into
            # something like /cwd/http:/host/x.csv, which then gets misreported
            # as "local files but no data token". `MDFAgent.publish` rejects
            # these with an explicit unsupported-scheme RuntimeError.
            resolved.append(source)
        else:
            resolved.append(str((root / source).resolve()))
    return resolved


def unsupported_data_sources(data_sources: Iterable[str]) -> List[str]:
    """Return the data sources whose scheme MDF cannot accept (e.g. ``http://``)."""
    return [
        source
        for source in data_sources
        if isinstance(source, str)
        and not source.startswith(SUPPORTED_DATA_SOURCE_SCHEMES)
        and REMOTE_SCHEME_RE.match(source)
    ]


def build_submission(
    manifest: ManifestConfig,
    root: Path,
    test: bool = False,
    update: bool = False,
) -> Dict[str, Any]:
    """Build a submission payload from manifest configuration.

    Constructs the complete flat v2 JSON payload for the MDF Connect API.

    Args:
        manifest: The ManifestConfig containing dataset metadata.
        root: Root directory for resolving data source paths.
        test: If True, submit to test/sandbox environment.
        update: If True, this is an update to an existing dataset.

    Returns:
        Dict containing the complete submission payload.

    Raises:
        ValueError: If manifest is missing required fields (title, authors).
        json.JSONDecodeError: If payload contains invalid JSON (NaN, Infinity).
    """
    if not manifest.title or not manifest.authors:
        raise ValueError("Manifest requires 'title' and 'authors'")

    acl_errors = validate_acl(manifest.acl, manifest.dataset_acl)
    if acl_errors:
        raise ValueError("; ".join(acl_errors))

    # Build the flat metadata payload from the manifest
    metadata = manifest.to_metadata_payload()

    data_sources = resolve_data_sources(manifest.data_sources, root)

    # Auto-populate data_sources from directory scan if empty. Not for an
    # update: there, no data sources means a metadata-only update and the
    # server keeps the previous version's files.
    if not data_sources and not update and root and root.is_dir():
        scanned = [str(f.resolve()) for f in _iter_uploadable_files(root)]
        if scanned:
            data_sources = scanned

    submission = Submission(
        # Identity only matters to (and is only sent for) an update.
        source_id=manifest.source_id if update else None,
        title=metadata.get("title"),
        authors=metadata.get("authors"),
        description=metadata.get("description"),
        keywords=metadata.get("keywords", []),
        publisher=metadata.get("publisher", "Materials Data Facility"),
        publication_year=metadata.get("publication_year"),
        resource_type=metadata.get("resource_type", "Dataset"),
        data_sources=data_sources,
        test=test,
        update=update,
        organization=metadata.get("organization"),
        tags=metadata.get("tags"),
        domains=metadata.get("domains"),
        acl=metadata.get("acl"),
        related_works=metadata.get("related_works"),
        license=metadata.get("license"),
        funding=metadata.get("funding"),
        methods=metadata.get("methods"),
        facility=metadata.get("facility"),
        fields_of_science=metadata.get("fields_of_science"),
        geo_locations=metadata.get("geo_locations"),
        data_type=metadata.get("data_type"),
        formats=metadata.get("formats"),
        # `manifest.dataset_doi` is deliberately NOT a fallback here: it is the
        # dataset's own DOI, not mirror-of-another-repo provenance. See
        # ManifestConfig.to_metadata_payload, which gates it on an explicitly
        # declared external source.
        external_doi=metadata.get("external_doi") or (metadata.get("external", {}) or {}).get("doi"),
        external_url=metadata.get("external_url") or (metadata.get("external", {}) or {}).get("url"),
        external_source=metadata.get("external_source") or (metadata.get("external", {}) or {}).get("source"),
        extensions=metadata.get("extensions"),
        ml=metadata.get("ml"),
        # Legacy fields that still need to be passed through
        dc=manifest.dc or metadata.get("dc"),
        mrr=manifest.mrr,
        data_destinations=manifest.data_destinations,
        external_uri=manifest.external_uri,
        index=manifest.index,
        extraction_config=manifest.extraction_config,
        services=manifest.services,
        links=manifest.links,
        no_extract=manifest.no_extract,
        dataset_acl=manifest.dataset_acl,
        update_metadata_only=bool(manifest.update_metadata_only),
    )

    payload = submission.to_payload()
    json.dumps(payload, allow_nan=False)
    return payload


