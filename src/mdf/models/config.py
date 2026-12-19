from __future__ import annotations

import warnings
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Author(BaseModel):
    name: str
    given_name: Optional[str] = None
    family_name: Optional[str] = None
    affiliations: List[str] = Field(default_factory=list)
    orcid: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class DataSource(BaseModel):
    path: str
    include: List[str] = Field(default_factory=list)
    exclude: List[str] = Field(default_factory=list)

    model_config = ConfigDict(extra="allow")


class DerivedFrom(BaseModel):
    source_id: str
    relationship: Optional[str] = None
    description: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class CoverPhotoConfig(BaseModel):
    """Dataset-level cover photo (local file to upload, or relative path inside dataset)."""

    path: Optional[str] = None
    dataset_path: Optional[str] = None
    alt: Optional[str] = None
    caption: Optional[str] = None

    model_config = ConfigDict(extra="allow")


class ManifestConfig(BaseModel):
    # Dataset identity. Unset until the first publish, which writes the
    # server-assigned id back to mdf.yaml; `mdf publish --update` then uses it
    # to add a version to the same dataset. Sent as the top-level `source_id`
    # submission field on updates only.
    source_id: Optional[str] = None

    title: Optional[Union[str, List[str]]] = None
    authors: Optional[List[Union[str, Author]]] = None
    description: Optional[str] = None
    publisher: Optional[str] = None
    publication_year: Optional[Union[int, str]] = None
    resource_type: Optional[str] = None

    dataset_doi: Optional[str] = None
    related_dois: Optional[List[str]] = None
    related_works: Optional[List[Dict[str, Any]]] = None
    subjects: Optional[List[str]] = None

    # Attribution & scientific context (v2 flat metadata fields)
    license: Optional[Union[str, Dict[str, Any]]] = None
    funding: Optional[List[Dict[str, Any]]] = None
    methods: Optional[List[str]] = None
    facility: Optional[str] = None
    fields_of_science: Optional[List[str]] = None
    ml: Optional[Dict[str, Any]] = None
    geo_locations: Optional[List[Dict[str, Any]]] = None
    data_type: Optional[str] = None
    formats: Optional[List[str]] = None

    data_sources: List[Union[str, DataSource]] = Field(default_factory=list)

    organization: Optional[str] = None
    acl: Optional[List[str]] = None
    tags: Optional[List[str]] = None
    domains: Optional[List[str]] = None
    cover_photo: Optional[Union[str, CoverPhotoConfig]] = None

    external_doi: Optional[str] = None
    external_url: Optional[str] = None
    external_source: Optional[str] = None

    services: Optional[Dict[str, Any]] = None
    projects: Optional[Dict[str, Any]] = None
    links: Optional[List[Dict[str, Any]]] = None
    index: Optional[Dict[str, Any]] = None

    mdf: Optional[Dict[str, Any]] = None
    mrr: Optional[Dict[str, Any]] = None
    custom: Optional[Dict[str, Any]] = None

    dataset_acl: Optional[List[str]] = None
    data_destinations: Optional[List[str]] = None
    external_uri: Optional[str] = None
    no_extract: Optional[bool] = None
    extraction_config: Optional[Dict[str, Any]] = None
    update_metadata_only: Optional[bool] = None

    auto_discover: Optional[bool] = None
    derived_from: Optional[List[DerivedFrom]] = None

    dc: Optional[Dict[str, Any]] = None
    auto_metadata: Optional[Dict[str, Any]] = None

    model_config = ConfigDict(extra="allow")

    @model_validator(mode="before")
    @classmethod
    def _alias_keywords_to_subjects(cls, data: Any) -> Any:
        """Accept ``keywords`` as an alias for ``subjects`` so it is never silently dropped."""
        if isinstance(data, dict) and "keywords" in data:
            data = dict(data)
            raw_kw = data.pop("keywords")
            if raw_kw is not None:
                kw_list = [raw_kw] if isinstance(raw_kw, str) else list(raw_kw)
                existing = data.get("subjects")
                if existing is None:
                    data["subjects"] = kw_list
                else:
                    merged = [existing] if isinstance(existing, str) else list(existing)
                    for item in kw_list:
                        if item not in merged:
                            merged.append(item)
                    data["subjects"] = merged
        return data

    def to_metadata_payload(self) -> Dict[str, Any]:
        """Convert ManifestConfig to the flat v2 metadata API format.

        Maps researcher-friendly manifest fields to the DatasetMetadata schema.
        """
        payload: Dict[str, Any] = {}

        # Title
        if self.title:
            payload["title"] = self.title[0] if isinstance(self.title, list) else self.title

        # Authors
        if self.authors:
            authors = []
            for a in self.authors:
                if isinstance(a, Author):
                    entry: Dict[str, Any] = {"name": a.name}
                    if a.given_name:
                        entry["given_name"] = a.given_name
                    if a.family_name:
                        entry["family_name"] = a.family_name
                    if a.affiliations:
                        entry["affiliations"] = a.affiliations
                    if a.orcid:
                        entry["orcid"] = a.orcid
                    # Unknown author keys (e.g. identifiers inherited from a
                    # published record) pass through untouched.
                    for key, value in (a.model_extra or {}).items():
                        entry.setdefault(key, value)
                    authors.append(entry)
                else:
                    authors.append({"name": a})
            payload["authors"] = authors

        if self.description:
            payload["description"] = self.description
        if self.publisher:
            payload["publisher"] = self.publisher
        if self.publication_year:
            try:
                payload["publication_year"] = int(self.publication_year)
            except (ValueError, TypeError):
                pass
        if self.resource_type:
            payload["resource_type"] = self.resource_type

        # Keywords (from subjects)
        if self.subjects:
            payload["keywords"] = self.subjects

        # Organization
        if self.organization:
            payload["organization"] = self.organization
        if self.acl is not None:
            payload["acl"] = self.acl
        if self.tags:
            payload["tags"] = self.tags
        if self.domains:
            payload["domains"] = self.domains

        # External import provenance. The v2 backend (cs/aws/v2/metadata.py) reads
        # these as flat top-level keys and folds them into `ExternalSource`
        # (source defaulting to "Unknown"), so emit them flat.
        #
        # `dataset_doi` is NOT external provenance: it is this dataset's own DOI
        # (see DataCite.from_manifest, which uses it as the record identifier).
        # `DatasetMetadata` has no `dataset_doi` field, so mapping it to
        # `external_doi` would fabricate a "mirror of another repository" claim.
        # It is therefore only forwarded when the manifest actually declares an
        # external source, and dropped with a warning otherwise.
        declares_external = bool(self.external_source or self.external_url)
        external_doi = self.external_doi
        if not external_doi and self.dataset_doi:
            if declares_external:
                external_doi = self.dataset_doi
            else:
                warnings.warn(
                    "manifest 'dataset_doi' was dropped: the MDF v2 metadata schema has "
                    "no dataset_doi field, and emitting it as external_doi would claim "
                    "this dataset mirrors another repository. Set 'external_source' "
                    "(and optionally 'external_url') to declare mirrored provenance, or "
                    "list the DOI under 'related_dois'/'related_works'.",
                    UserWarning,
                    stacklevel=2,
                )
        if external_doi:
            payload["external_doi"] = external_doi
        if self.external_url:
            payload["external_url"] = self.external_url
        if self.external_source:
            payload["external_source"] = self.external_source

        # Attribution & provenance
        if self.license:
            # A bare string is treated as an SPDX identifier ("CC-BY-4.0").
            if isinstance(self.license, str):
                payload["license"] = {"name": self.license, "identifier": self.license}
            else:
                payload["license"] = self.license
        if self.funding:
            payload["funding"] = self.funding

        # Scientific context
        if self.methods:
            payload["methods"] = self.methods
        if self.facility:
            payload["facility"] = self.facility
        if self.fields_of_science:
            payload["fields_of_science"] = self.fields_of_science

        # ML-ready structure (server validates the MLMetadata shape)
        if self.ml:
            payload["ml"] = self.ml

        # Geospatial and data description
        if self.geo_locations:
            payload["geo_locations"] = self.geo_locations
        if self.data_type:
            payload["data_type"] = self.data_type
        if self.formats:
            payload["formats"] = self.formats

        # Related works: expand the related_dois shorthand first, then merge the
        # full-form related_works entries over it (deduped by identifier, richer
        # full-form entries win).
        related: List[Dict[str, Any]] = []
        if self.related_dois:
            related = [
                {"identifier": doi, "identifier_type": "DOI", "relation_type": "References"}
                for doi in self.related_dois
            ]
        for work in self.related_works or []:
            if not isinstance(work, dict):
                continue
            identifier = work.get("identifier")
            existing = next(
                (i for i, r in enumerate(related) if r.get("identifier") == identifier),
                None,
            )
            if identifier and existing is not None:
                related[existing] = work
            else:
                related.append(work)
        if related:
            payload["related_works"] = related

        # Extensions (from custom, projects minus foundry)
        extensions: Dict[str, Any] = {}
        if self.custom:
            extensions.update(self.custom)
        if self.projects:
            for k, v in self.projects.items():
                if k != "foundry":
                    extensions[k] = v
        if extensions:
            payload["extensions"] = extensions

        if self.dc:
            payload["dc"] = self.dc

        return payload
