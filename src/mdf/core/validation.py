"""Manifest validation for MDF CLI.

This module provides validation functions to check manifest configurations
before submission. Validation catches common errors early, before the
submission is sent to MDF Connect.

Validation returns two lists:
- errors: Issues that will prevent submission
- warnings: Issues that may cause problems but won't prevent submission
"""

from __future__ import annotations

import re
from typing import List, Optional, Tuple

from mdf.models.config import ManifestConfig


_UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_BARE_UUID_RE = re.compile(rf"^{_UUID_PATTERN}$", re.IGNORECASE)
_GROUP_URN_RE = re.compile(rf"^urn:globus:groups:id:{_UUID_PATTERN}$", re.IGNORECASE)
_IDENTITY_URN_RE = re.compile(rf"^urn:globus:auth:identity:{_UUID_PATTERN}$", re.IGNORECASE)

RESTRICTED_LOCAL_UPLOAD_ERROR = (
    "Local file uploads are not supported for restricted datasets: local uploads are "
    "staged to public NCSA storage. Use an external https:// data source for restricted "
    "datasets until private storage is available."
)


def is_valid_acl_principal(entry: str) -> bool:
    """True when ``entry`` is ``public``, a Globus group/identity URN, or a bare UUID."""
    text = entry.strip()
    if not text:
        return False
    if text.lower() == "public":
        return True
    return bool(
        _GROUP_URN_RE.fullmatch(text)
        or _IDENTITY_URN_RE.fullmatch(text)
        or _BARE_UUID_RE.fullmatch(text)
    )


def find_bare_uuid_acl_entries(acl: Optional[List[str]]) -> List[str]:
    """Return ACL entries that are bare UUIDs (matched as individual user identities)."""
    if not isinstance(acl, list):
        return []
    found: List[str] = []
    for entry in acl:
        if isinstance(entry, str) and _BARE_UUID_RE.fullmatch(entry.strip()):
            found.append(entry.strip())
    return found


def is_restricted_acl(acl: Optional[List[str]]) -> bool:
    """True when ``acl`` is explicitly set to anything other than ``["public"]``."""
    if acl is None:
        return False
    if not isinstance(acl, list):
        return True
    cleaned = [entry.strip().lower() for entry in acl if isinstance(entry, str) and entry.strip()]
    return cleaned != ["public"]


def validate_acl(
    acl: Optional[List[str]],
    dataset_acl: Optional[List[str]] = None,
) -> List[str]:
    """Validate dataset ACL fields and fail closed on ambiguous/legacy values.

    Returns a list of blocking error messages (empty when valid).
    """
    errors: List[str] = []

    if dataset_acl is not None:
        errors.append(
            "Legacy field 'dataset_acl' is not supported by MDF v2 (it would be ignored "
            "and default to public). Use 'acl' instead: acl: [\"public\"], "
            "acl: [\"urn:globus:groups:id:<uuid>\"] for a Globus Group, or "
            "acl: [\"urn:globus:auth:identity:<uuid>\"] (or bare UUID) for an individual user identity."
        )

    if acl is not None:
        if not isinstance(acl, list) or len(acl) == 0:
            errors.append(
                "Invalid 'acl': cannot be empty (an empty list would fail open to public). "
                "Set acl: [\"public\"] for a public dataset, "
                "acl: [\"urn:globus:groups:id:<uuid>\"] for a Globus Group, or "
                "acl: [\"urn:globus:auth:identity:<uuid>\"] (or bare UUID) for an individual user identity."
            )
        else:
            cleaned: List[str] = []
            has_blank = False
            for entry in acl:
                if not isinstance(entry, str) or not entry.strip():
                    has_blank = True
                else:
                    cleaned.append(entry.strip())
            if has_blank:
                errors.append(
                    "Invalid 'acl': entries cannot be empty or whitespace-only."
                )
            else:
                lowered = [item.lower() for item in cleaned]
                if "public" in lowered and any(item != "public" for item in lowered):
                    errors.append(
                        "Invalid 'acl': cannot mix 'public' with restricted principals "
                        "(Globus group URNs or user identities)."
                    )
                for item in cleaned:
                    if not is_valid_acl_principal(item):
                        errors.append(
                            f"Invalid 'acl' entry {item!r}: expected 'public', "
                            "'urn:globus:groups:id:<uuid>' (Globus Group), or "
                            "'urn:globus:auth:identity:<uuid>' (or bare UUID for an individual user identity)."
                        )

    return errors


def validate_manifest(
    manifest: ManifestConfig,
    has_data_files: bool = False,
) -> Tuple[List[str], List[str]]:
    """Validate a manifest configuration.

    Checks for required fields and common issues. Returns errors (blocking)
    and warnings (non-blocking).

    Args:
        manifest: The ManifestConfig to validate.
        has_data_files: If True, data_sources will be auto-populated
            from directory scanning at build time, so skip that check.

    Returns:
        Tuple of (errors, warnings) where each is a list of message strings.

    Examples:
        >>> manifest = ManifestConfig(title="Test")
        >>> errors, warnings = validate_manifest(manifest)
        >>> if errors:
        ...     print("Cannot submit:", errors)
    """
    errors: List[str] = []
    warnings: List[str] = []

    if not manifest.title:
        errors.append("Missing required field: title")
    if not manifest.authors:
        errors.append("Missing required field: authors")

    if not manifest.update_metadata_only and not manifest.data_sources and not has_data_files:
        errors.append("Missing data_sources (or set update_metadata_only)")

    errors.extend(validate_acl(manifest.acl, manifest.dataset_acl))

    if manifest.publication_year is not None:
        try:
            int(manifest.publication_year)
        except (TypeError, ValueError):
            warnings.append("publication_year should be an integer year")

    if manifest.dataset_doi and not str(manifest.dataset_doi).startswith("10."):
        warnings.append("dataset_doi does not look like a DOI")

    if manifest.ml and not manifest.ml.get("data_format"):
        warnings.append("ml block is missing required field: data_format")

    for author in manifest.authors or []:
        orcid = getattr(author, "orcid", None)
        if orcid and str(orcid).lower().startswith("http"):
            warnings.append(
                f"orcid for '{getattr(author, 'name', orcid)}' should be a bare ID "
                "(0000-0000-0000-0000), not a URL"
            )

    return errors, warnings
