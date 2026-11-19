"""Manifest validation for MDF CLI.

This module provides validation functions to check manifest configurations
before submission. Validation catches common errors early, before the
submission is sent to MDF Connect.

Validation returns two lists:
- errors: Issues that will prevent submission
- warnings: Issues that may cause problems but won't prevent submission
"""

from __future__ import annotations

from typing import List, Optional, Tuple

from mdf.models.config import ManifestConfig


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
            "and default to public). Use 'acl' instead (e.g. acl: [\"public\"] or "
            "acl: [\"<globus-group-uuid>\"])."
        )

    if acl is not None:
        if not isinstance(acl, list) or len(acl) == 0:
            errors.append(
                "Invalid 'acl': cannot be empty (an empty list would fail open to public). "
                "Set acl: [\"public\"] for a public dataset or acl: [\"<globus-group-uuid>\"] "
                "for restricted access."
            )
        else:
            cleaned: List[str] = []
            has_blank = False
            for entry in acl:
                if not isinstance(entry, str) or not entry.strip():
                    has_blank = True
                else:
                    cleaned.append(entry.strip().lower())
            if has_blank:
                errors.append(
                    "Invalid 'acl': entries cannot be empty or whitespace-only."
                )
            elif "public" in cleaned and any(item != "public" for item in cleaned):
                errors.append(
                    "Invalid 'acl': cannot mix 'public' with restricted group IDs/UUIDs."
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
