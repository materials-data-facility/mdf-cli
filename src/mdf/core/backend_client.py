from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Union
from urllib.parse import quote, urlparse

import httpx

from mdf.core import config as core_config


def _as_param_list(value: Any) -> List[str]:
    """Normalize a filter option into a list of non-empty query-param values.

    Accepts ``None``, a scalar (``"2024"``, ``2024``, ``2024.0``, ``True``), or
    any iterable of those, so callers can pass a Typer repeatable option, a
    single string, or a bare number from the Python SDK interchangeably —
    ``client.search("perovskite", year=2024)`` must not raise.
    """
    if value is None:
        return []
    if isinstance(value, (str, bytes, int, float, bool)):
        values = [value]
    else:
        try:
            values = list(value)
        except TypeError:
            # Anything else that is not iterable is still one value.
            values = [value]
    return [str(item) for item in values if item is not None and str(item) != ""]

_V2_API_URLS = {
    "prod": "https://api.materialsdatafacility.org",
    "dev": "https://api-dev.materialsdatafacility.org",
    "staging": "https://3xicgt0g7l.execute-api.us-east-1.amazonaws.com/staging",
    "local": "http://127.0.0.1:8080",
}

#: The web site that serves each service's datasets (``<site>/detail/<id>``).
#: dev and local have no public site.
_SITE_URLS = {
    "prod": "https://materialsdatafacility.org",
    "staging": "https://staging.materialsdatafacility.org",
}


class ApiResult(dict):
    """A response body that also remembers the HTTP status it arrived with.

    ``BackendClient._request`` historically returned the decoded JSON body and
    threw the status code away, which forced callers to guess at failure by
    substring-matching error text. ``ApiResult`` is a plain ``dict`` subclass, so
    every existing call site (``result["files"]``, ``result.get("success")``,
    ``json.dumps(result)``) keeps working unchanged and the status never leaks
    into ``--json`` output — but ``result.status_code`` is available to code that
    wants to classify outcomes properly.

    ``status_code`` is ``None`` for results synthesized client-side (connection
    failures, retry exhaustion), i.e. when no HTTP response was ever received.
    """

    __slots__ = ("status_code",)

    def __init__(self, data: Optional[Dict[str, Any]] = None, status_code: Optional[int] = None):
        super().__init__(data or {})
        self.status_code = status_code


def _api_url_for_service(service_instance: Optional[str] = None) -> str:
    override_url = os.environ.get("MDF_API_URL")
    if override_url:
        return override_url
    normalized = core_config.resolve_service(service_instance).strip().lower()
    if normalized == "production":
        normalized = "prod"
    elif normalized == "development":
        normalized = "dev"
    url = _V2_API_URLS.get(normalized, "")
    if not url:
        raise ValueError(
            f"No API URL configured for service '{normalized}'. "
            f"Use --api-url or set MDF_API_URL environment variable."
        )
    return url


def site_url_for(service_instance: Optional[str] = None, api_url: Optional[str] = None) -> Optional[str]:
    """The web site for the API a command talks to, or None when there is none.

    The effective API URL (``api_url`` > ``MDF_API_URL`` > the service's URL)
    is matched back to a known service, so a custom ``--api-url`` gets no site
    while an explicit URL equal to a known service's still does.
    """
    try:
        effective = api_url or _api_url_for_service(service_instance)
    except ValueError:
        return None
    effective = effective.strip().rstrip("/")
    for name, known in _V2_API_URLS.items():
        if known == effective:
            return _SITE_URLS.get(name)
    return None


#: Hosts that are always loopback: a local dev backend may receive a cached login.
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
#: Env var that lets a cached Globus login or ambient env credentials be sent to
#: an --api-url / MDF_API_URL host outside the known service map.
TRUST_API_URL_ENV = "MDF_TRUST_API_URL"
#: Env var that opts into plaintext http:// for non-loopback API hosts (dev only).
ALLOW_INSECURE_HTTP_ENV = "MDF_ALLOW_INSECURE_HTTP"
_TRUTHY = {"1", "true", "yes", "on", "y"}


def _validate_base_url(base_url: str) -> str:
    """Enforce HTTPS for all non-loopback BackendClient hosts unless explicitly overridden."""
    raw = str(base_url or "").strip()
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host:
        raise ValueError(
            f"Invalid API URL '{base_url}': expected an https:// URL (or http:// on loopback)."
        )
    if scheme == "https":
        return raw
    if scheme == "http":
        if host in _LOOPBACK_HOSTS:
            return raw
        if (os.environ.get(ALLOW_INSECURE_HTTP_ENV) or "").strip().lower() in _TRUTHY:
            return raw
        raise ValueError(
            f"Refusing to connect over plaintext HTTP to non-loopback host '{base_url}'. "
            f"Use https:// (or set {ALLOW_INSECURE_HTTP_ENV}=1 for local development)."
        )
    raise ValueError(
        f"Unsupported API URL scheme '{scheme}' in '{base_url}': expected https://."
    )


def _encode_source_id(source_id: str) -> str:
    """Validate and percent-encode a dataset ``source_id`` for safe URL path interpolation."""
    if not isinstance(source_id, str) or not source_id.strip():
        raise ValueError("source_id must be a non-empty string")
    if "\x00" in source_id:
        raise ValueError("source_id must not contain null bytes")
    if source_id.strip() in (".", "..") or "/" in source_id or "\\" in source_id:
        raise ValueError(f"Invalid source_id: {source_id!r}")
    return quote(source_id, safe="")


def _encode_file_subpath(path: str) -> str:
    """Validate and percent-encode a relative file path for ``/preview/{id}/files/{path}``."""
    if not isinstance(path, str) or not path or "\x00" in path:
        raise ValueError(f"Invalid file path: {path!r}")
    normalized = path.replace("\\", "/")
    if normalized.startswith("/") or ".." in normalized.split("/"):
        raise ValueError(f"Invalid file path: {path!r}")
    return quote(normalized, safe="/")


def is_trusted_api_url(url: str) -> bool:
    """True when ``url`` may receive the user's cached Globus login tokens.

    That is one of the known MDF services (same scheme, host and port as the
    service map) or a loopback host (local development), or any URL when
    ``MDF_TRUST_API_URL`` is set. A cached login carries the data, transfer and
    groups tokens, so it must never follow an arbitrary ``--api-url``.
    """
    if (os.environ.get(TRUST_API_URL_ENV) or "").strip().lower() in _TRUTHY:
        return True
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    if host in _LOOPBACK_HOSTS:
        return True
    origin = (parsed.scheme.lower(), host, parsed.port)
    for known in _V2_API_URLS.values():
        k = urlparse(known)
        if (k.scheme, (k.hostname or "").lower(), k.port) == origin:
            return True
    return False


#: credential_source() value -> how `mdf whoami` describes it.
CREDENTIAL_LABELS = {
    "token": "explicit token (--token)",
    "env_token": "environment token (MDF_CONNECT_TOKEN)",
    "client_credentials": "confidential client (MDF_CLIENT_ID)",
    "dev_user": "dev user (X-User-Id)",
    "local": "local dev backend (no auth)",
    "cached_login": "cached Globus login",
    "saved_token": "saved token (mdf login --token --save)",
}


def credential_source(
    url: str,
    *,
    token: Optional[str] = None,
    service_instance: Optional[str] = None,
    dev_user_id: Optional[str] = None,
) -> Optional[str]:
    """Which credential ``BackendClient.authenticated`` would use for ``url`` (no network).

    The single definition of the resolution order, so what `mdf whoami`
    reports is what requests actually carry. ``None`` means no credential: an
    interactive login would be needed (or is refused, for an untrusted URL).
    """
    resolved_service = core_config.resolve_service(service_instance).strip().lower()
    if token:
        return "token"
    if os.environ.get("MDF_CONNECT_TOKEN") and is_trusted_api_url(url):
        return "env_token"
    if (
        os.environ.get("MDF_CLIENT_ID")
        and os.environ.get("MDF_CLIENT_SECRET")
        and is_trusted_api_url(url)
    ):
        return "client_credentials"
    if dev_user_id or os.environ.get("MDF_DEV_USER_ID") or (
        resolved_service == "local" and os.environ.get("LOCAL_USER_ID")
    ):
        return "dev_user"
    if resolved_service == "local":
        return "local"
    from mdf.auth.globus import is_logged_in

    if is_trusted_api_url(url) and is_logged_in(service_instance=resolved_service):
        return "cached_login"
    if core_config.load_saved_token(url):
        return "saved_token"
    return None


class BackendClient:
    def __init__(
        self,
        base_url: str,
        token: Optional[str] = None,
        user_id: Optional[str] = None,
        globus_data_token: Optional[str] = None,
        globus_transfer_token: Optional[str] = None,
        mdf_connect_token: Optional[str] = None,
        groups_token: Optional[str] = None,
    ):
        self.base_url = _validate_base_url(base_url).rstrip("/")
        self._client = httpx.Client(timeout=30.0)
        self._token = token
        self._user_id = user_id
        self._globus_data_token = globus_data_token
        self._mdf_connect_token = mdf_connect_token
        self._globus_transfer_token = globus_transfer_token
        self._groups_token = groups_token

    @classmethod
    def from_env(cls) -> "BackendClient":
        base_url = os.environ.get("MDF_API_URL") or _api_url_for_service()
        token = os.environ.get("MDF_CONNECT_TOKEN")
        if token and not is_trusted_api_url(base_url):
            from mdf.core.exceptions import AuthRequired

            raise AuthRequired(
                f"Not sending MDF_CONNECT_TOKEN to {base_url}: it is not a known MDF service",
                hint=(
                    f"set {TRUST_API_URL_ENV}=1 if you trust this host, "
                    "or pass an explicit token to BackendClient(base_url=..., token=...)"
                ),
            )
        user_id = os.environ.get("MDF_DEV_USER_ID")
        return cls(base_url=base_url, token=token, user_id=user_id)

    @classmethod
    def authenticated(
        cls,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        service_instance: Optional[str] = None,
        dev_user_id: Optional[str] = None,
        interactive: Optional[bool] = None,
    ) -> "BackendClient":
        """Create an authenticated backend client.

        Resolution order:
        1. Explicit token argument
        2. MDF_CONNECT_TOKEN env var
        3. MDF_CLIENT_ID + MDF_CLIENT_SECRET env vars (confidential client flow)
        4. dev_user_id / MDF_DEV_USER_ID env var (X-User-Id)
        5. A usable cached Globus login — only for a trusted API URL
           (:func:`is_trusted_api_url`)
        6. A token saved by ``mdf login --token T --save`` for this same API URL
        7. An interactive Globus OAuth2 login — also only for a trusted URL

        Steps 1-6 follow :func:`credential_source`. For an untrusted
        ``--api-url``/``MDF_API_URL`` host with no explicit credential this
        raises :class:`mdf.core.exceptions.AuthRequired` rather than send the
        user's Globus tokens there.

        ``interactive`` controls step 7 when no cached login exists: ``True``
        prompts (on stderr), ``False`` raises
        :class:`mdf.core.exceptions.AuthRequired`, and ``None`` (default)
        follows :func:`mdf.auth.globus.interactive_login`, which prompts unless
        a caller such as the CLI narrowed it.
        """
        resolved_service = core_config.resolve_service(service_instance)
        url = base_url or _api_url_for_service(resolved_service)
        normalized_service = resolved_service.strip().lower()

        # Explicit --token is always the caller's deliberate choice for this URL.
        if token:
            return cls(base_url=url, token=token)

        env_token = os.environ.get("MDF_CONNECT_TOKEN")
        if env_token:
            if not is_trusted_api_url(url):
                from mdf.core.exceptions import AuthRequired

                raise AuthRequired(
                    f"Not sending MDF_CONNECT_TOKEN to {url}: it is not a known MDF service",
                    hint=(
                        f"pass --token explicitly for this API, "
                        f"or set {TRUST_API_URL_ENV}=1 if you trust this host"
                    ),
                )
            return cls(base_url=url, token=env_token)

        confidential_client_id = os.environ.get("MDF_CLIENT_ID")
        confidential_client_secret = os.environ.get("MDF_CLIENT_SECRET")
        if confidential_client_id and confidential_client_secret:
            if not is_trusted_api_url(url):
                from mdf.core.exceptions import AuthRequired

                raise AuthRequired(
                    f"Not sending confidential client credentials (MDF_CLIENT_ID) to {url}: "
                    "it is not a known MDF service",
                    hint=f"set {TRUST_API_URL_ENV}=1 if you trust this host",
                )
            # Lazy import so token/dev-user workflows do not require globus_sdk.
            import globus_sdk

            from mdf.auth.globus import (
                DATA_MDF_SCOPE,
                NCSA_MDF_COLLECTION_UUID,
                TRANSFER_SCOPE,
                get_scopes_for_service,
            )

            scope, resource_server = get_scopes_for_service(resolved_service)
            confidential_client = globus_sdk.ConfidentialAppAuthClient(
                confidential_client_id,
                confidential_client_secret,
            )
            token_response = confidential_client.oauth2_client_credentials_tokens(
                requested_scopes=f"{scope} {DATA_MDF_SCOPE} {TRANSFER_SCOPE}",
            )
            by_resource_server = getattr(token_response, "by_resource_server", {}) or {}

            def _extract_access_token(token_entry: Any) -> str:
                if not token_entry:
                    return ""
                if isinstance(token_entry, dict):
                    return token_entry.get("access_token", "")
                return getattr(token_entry, "access_token", "")

            service_token = _extract_access_token(by_resource_server.get(resource_server))
            data_token = _extract_access_token(by_resource_server.get(NCSA_MDF_COLLECTION_UUID))
            transfer_token = _extract_access_token(by_resource_server.get("transfer.api.globus.org"))
            if service_token:
                return cls(base_url=url, token=service_token, globus_data_token=data_token or None, globus_transfer_token=transfer_token or None)

        resolved_user_id = dev_user_id or os.environ.get("MDF_DEV_USER_ID")
        if not resolved_user_id and normalized_service == "local":
            resolved_user_id = os.environ.get("LOCAL_USER_ID")
        if resolved_user_id:
            return cls(base_url=url, user_id=resolved_user_id)

        if normalized_service == "local":
            # Local dev backends commonly run in AUTH_MODE=dev and can derive a default user.
            return cls(base_url=url)

        # A saved token is only for the exact API URL it was validated against;
        # a usable cached Globus login (which also carries the data, transfer
        # and groups tokens) takes precedence over it on trusted URLs.
        source = credential_source(url, service_instance=resolved_service)
        if source == "saved_token":
            return cls(base_url=url, token=core_config.load_saved_token(url))
        if not is_trusted_api_url(url):
            from mdf.core.exceptions import AuthRequired

            raise AuthRequired(
                f"Not sending your Globus login to {url}: it is not a known MDF service",
                hint=(
                    f"pass --token for this API, save one with `mdf login --token T --save --api-url {url}`, "
                    f"or set {TRUST_API_URL_ENV}=1 if you trust this host"
                ),
            )

        # Lazy import so token/dev-user workflows do not require globus_sdk.
        from mdf.auth.globus import get_authorizer_for_scopes, get_scopes_for_service, DATA_MDF_SCOPE, TRANSFER_SCOPE, GROUPS_SCOPE, NCSA_MDF_COLLECTION_UUID

        scope, _resource_server = get_scopes_for_service(resolved_service)
        authorizers = get_authorizer_for_scopes(
            [scope, DATA_MDF_SCOPE, TRANSFER_SCOPE, GROUPS_SCOPE],
            interactive=interactive,
        )

        bearer_prefix = "Bearer "

        def _extract(authorizer):
            if not authorizer:
                return ""
            h = authorizer.get_authorization_header()
            return h[len(bearer_prefix):] if h.startswith(bearer_prefix) else h

        # openid token for userinfo() identity check
        openid_token = _extract(authorizers.get("auth.globus.org"))
        # MDF Connect token for dependent token exchange (groups, transfer)
        mdf_connect_token = _extract(authorizers.get(_resource_server))

        # Data token for Globus HTTPS file operations (X-Globus-Token header)
        # The resource server key is the collection UUID, not the hostname.
        data_token = _extract(authorizers.get(NCSA_MDF_COLLECTION_UUID))

        # Transfer token for mkdir operations before HTTPS uploads
        transfer_token = _extract(authorizers.get("transfer.api.globus.org"))

        # Groups token for direct group membership checks
        groups_token = _extract(authorizers.get("groups.api.globus.org"))

        return cls(base_url=url, token=openid_token, globus_data_token=data_token or None, globus_transfer_token=transfer_token or None, mdf_connect_token=mdf_connect_token or None, groups_token=groups_token or None)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> "BackendClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def health(self) -> Dict[str, Any]:
        return self._request("GET", "/health")

    def auth_check(self) -> Dict[str, Any]:
        return self._request("GET", "/auth/check")

    def submit(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/submit", json_data=payload)

    # --- Dataset cover photos (non-versioned) ---

    def get_cover_upload_url(
        self,
        *,
        content_type: str,
        size_bytes: Optional[int] = None,
        filename: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"content_type": content_type}
        if size_bytes is not None:
            body["size_bytes"] = int(size_bytes)
        if filename:
            body["filename"] = filename
        return self._request("POST", "/covers/upload-url", json_data=body)

    def upload_cover_file(self, path: Union[str, Path]) -> Dict[str, Any]:
        """Validate and upload a local cover image to S3 staging, returning ``upload_id``."""
        import mimetypes

        file_path = Path(path).expanduser()
        if not file_path.is_file():
            return ApiResult({"success": False, "error": f"Cover photo file not found: {file_path}"})

        ext = file_path.suffix.lower()
        ext_to_mime = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".webp": "image/webp",
        }
        content_type = ext_to_mime.get(ext) or (mimetypes.guess_type(str(file_path))[0] or "")
        if content_type not in ("image/jpeg", "image/png", "image/webp"):
            return ApiResult({
                "success": False,
                "error": f"Unsupported cover image format '{ext or content_type}'. Use JPEG, PNG, or WebP.",
            })

        raw_bytes = file_path.read_bytes()
        if not raw_bytes:
            return ApiResult({"success": False, "error": f"Cover photo file is empty: {file_path}"})
        if len(raw_bytes) > 10 * 1024 * 1024:
            return ApiResult({"success": False, "error": "Cover photo exceeds 10 MB limit."})

        presign = self.get_cover_upload_url(
            content_type=content_type,
            size_bytes=len(raw_bytes),
            filename=file_path.name,
        )
        if not presign.get("success") or not presign.get("url") or not presign.get("upload_id"):
            return presign

        target_url = str(presign["url"])
        is_relative = target_url.startswith("/")
        put_headers: Dict[str, str] = dict(presign.get("headers") or {})
        put_headers.setdefault("Content-Type", content_type)
        if is_relative:
            target_url = f"{self.base_url}{target_url}"
            if self._token:
                put_headers["Authorization"] = f"Bearer {self._token}"
            elif self._user_id:
                put_headers["X-User-Id"] = self._user_id
            if self._groups_token:
                put_headers["X-Groups-Token"] = self._groups_token

        try:
            resp = self._client.request(
                presign.get("method", "PUT"),
                target_url,
                content=raw_bytes,
                headers=put_headers,
            )
        except httpx.HTTPError as exc:
            return ApiResult({"success": False, "error": f"Cover photo upload failed: {exc}"})

        if resp.status_code >= 400:
            return ApiResult(
                {"success": False, "error": f"Cover photo upload failed ({resp.status_code}): {resp.text}"},
                status_code=resp.status_code,
            )
        return ApiResult({"success": True, "upload_id": presign["upload_id"]})

    def set_cover_photo(
        self,
        source_id: str,
        *,
        upload_id: Optional[str] = None,
        dataset_path: Optional[str] = None,
        source_path: Optional[str] = None,
        alt: Optional[str] = None,
        caption: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        body: Dict[str, Any] = {}
        if upload_id is not None:
            body["upload_id"] = upload_id
        if dataset_path is not None:
            body["dataset_path"] = dataset_path
        if source_path is not None:
            body["source_path"] = source_path
        if alt is not None:
            body["alt"] = alt
        if caption is not None:
            body["caption"] = caption
        return self._request("POST", f"/datasets/{sid}/cover", json_data=body)

    def delete_cover_photo(self, source_id: str) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        return self._request("DELETE", f"/datasets/{sid}/cover")

    def get_cover_candidates(self, source_id: str) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        return self._request("GET", f"/datasets/{sid}/cover/candidates")

    def status(self, source_id: str, version: Optional[str] = None) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        params = {"version": version} if version else None
        return self._request("GET", f"/status/{sid}", params=params)

    def submissions(
        self,
        organization: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: Optional[int] = None,
        start_key: Optional[str] = None,
        include_counts: bool = False,
    ) -> Dict[str, Any]:
        """List the caller's submissions.

        Filtering and paging happen server-side (``GET /submissions`` — see
        connect_server ``aws/v2/FRONTEND_API.md``): ``status`` is a
        comma-separated filter, ``limit`` is the page size, and ``start_key``
        is the cursor echoed back as ``next_key`` on the previous page.
        ``include_counts`` adds per-status ``counts`` plus an overall ``total``.
        """
        params: Dict[str, Any] = {}
        if organization:
            params["organization"] = organization
        if status:
            params["status"] = status
        if limit is not None:
            params["limit"] = int(limit)
        if start_key:
            params["start_key"] = start_key
        if include_counts:
            params["include_counts"] = "true"
        return self._request("GET", "/submissions", params=params or None)

    def curation_pending(
        self,
        limit: int = 50,
        offset: int = 0,
        organization: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "limit": limit,
            "offset": offset,
        }
        if organization:
            params["organization"] = organization
        return self._request("GET", "/curation/pending", params=params)

    def curation_detail(self, source_id: str, version: Optional[str] = None) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        params = {"version": version} if version else None
        return self._request("GET", f"/curation/{sid}", params=params)

    def curation_approve(
        self,
        source_id: str,
        mint_doi: bool = True,
        notes: Optional[str] = None,
        metadata_updates: Optional[Dict[str, Any]] = None,
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {"mint_doi": mint_doi}
        if notes is not None:
            payload["notes"] = notes
        if metadata_updates is not None:
            payload["metadata_updates"] = metadata_updates
        if version:
            payload["version"] = version
        return self._request("POST", f"/curation/{sid}/approve", json_data=payload)

    def curation_reject(
        self,
        source_id: str,
        reason: str,
        suggestions: Optional[str] = None,
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {"reason": reason}
        if suggestions is not None:
            payload["suggestions"] = suggestions
        if version:
            payload["version"] = version
        return self._request("POST", f"/curation/{sid}/reject", json_data=payload)

    def update_status(self, source_id: str, version: str, status: str) -> Dict[str, Any]:
        payload = {"source_id": source_id, "version": version, "status": status}
        return self._request("POST", "/status/update", json_data=payload)

    def versions(self, source_id: str, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        """Get version history for a dataset."""
        sid = _encode_source_id(source_id)
        params: Dict[str, Any] = {}
        if limit != 50:
            params["limit"] = limit
        if offset:
            params["offset"] = offset
        return self._request("GET", f"/versions/{sid}", params=params or None)

    def edit_metadata(
        self,
        source_id: str,
        version: Optional[str] = None,
        **fields,
    ) -> Dict[str, Any]:
        """Edit metadata on a submission."""
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {k: v for k, v in fields.items() if v is not None}
        if version:
            payload["version"] = version
        return self._request("POST", f"/submissions/{sid}/metadata", json_data=payload)

    def withdraw(
        self,
        source_id: str,
        reason: str = "",
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Withdraw a pending_curation submission."""
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {"reason": reason}
        if version:
            payload["version"] = version
        return self._request("POST", f"/submissions/{sid}/withdraw", json_data=payload)

    def resubmit(
        self,
        source_id: str,
        notes: str = "",
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Resubmit a rejected submission."""
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {"notes": notes}
        if version:
            payload["version"] = version
        return self._request("POST", f"/submissions/{sid}/resubmit", json_data=payload)

    def version_diff(
        self,
        source_id: str,
        from_version: str,
        to_version: str,
    ) -> Dict[str, Any]:
        """Get a structured diff between two versions."""
        sid = _encode_source_id(source_id)
        params = {"from": from_version, "to": to_version}
        return self._request("GET", f"/versions/{sid}/diff", params=params)

    def delete_submission(
        self,
        source_id: str,
        reason: str,
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Soft-delete a submission (curator-only)."""
        sid = _encode_source_id(source_id)
        payload: Dict[str, Any] = {"reason": reason}
        if version:
            payload["version"] = version
        return self._request("POST", f"/submissions/{sid}/delete", json_data=payload)

    def admin_stats(self) -> Dict[str, Any]:
        """Get admin statistics (curator-only)."""
        return self._request("GET", "/admin/stats")

    def dataset_stats(self, source_id: str) -> Dict[str, Any]:
        """Get access/download stats for a published dataset."""
        sid = _encode_source_id(source_id)
        return self._request("GET", f"/stats/{sid}")

    def get_card(
        self,
        source_id: str,
        version: Optional[str] = None,
        *,
        format: Optional[str] = None,
        track: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Get a dataset preview card."""
        sid = _encode_source_id(source_id)
        params: Dict[str, Any] = {}
        if version:
            params["version"] = version
        if format:
            params["format"] = format
        if track is not None:
            params["track"] = "true" if track else "false"
        return self._request("GET", f"/card/{sid}", params=params or None)

    def get_citation(
        self,
        source_id: str,
        format: str = "all",
        version: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Get citation for a dataset.

        Args:
            source_id: Dataset identifier
            format: Citation format (bibtex, ris, apa, datacite, all)
            version: Optional version
        """
        sid = _encode_source_id(source_id)
        params = {"format": format}
        if version:
            params["version"] = version
        return self._request("GET", f"/citation/{sid}", params=params)

    #: Facet filters accepted by ``GET /search``. Values must be whole facet
    #: values as returned in the response's ``facets`` (the backend indexes
    #: them as exact keywords, so a fragment matches nothing). Repeat a param
    #: to OR several values together.
    SEARCH_FILTERS = ("year", "organization", "author", "keyword", "domain")

    #: Accepted ``sort`` values. Without a query, the backend always sorts by
    #: ``newest`` — relevance has nothing to rank.
    SEARCH_SORTS = ("relevance", "newest", "most_viewed")

    def search(
        self,
        query: Optional[str] = None,
        search_type: str = "all",
        limit: int = 20,
        *,
        offset: int = 0,
        sort: Optional[str] = None,
        year: Optional[Sequence[str]] = None,
        organization: Optional[Sequence[str]] = None,
        author: Optional[Sequence[str]] = None,
        keyword: Optional[Sequence[str]] = None,
        domain: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """Search datasets and streams, with facet filters and paging.

        Args:
            query: Search query string. ``None``/empty is a *browse* request —
                the newest published datasets, same response shape.
            search_type: "all", "datasets", or "streams"
            limit: Page size
            offset: Pagination offset
            sort: One of :data:`SEARCH_SORTS`
            year, organization, author, keyword, domain: Facet filters; each
                takes a string or a sequence of strings (sent as repeated
                query params, which the backend ORs together).
        """
        params: Dict[str, Any] = {"type": search_type, "limit": str(limit)}
        if query:
            params["q"] = query
        if offset:
            params["offset"] = str(offset)
        if sort:
            params["sort"] = sort
        for name, value in (
            ("year", year),
            ("organization", organization),
            ("author", author),
            ("keyword", keyword),
            ("domain", domain),
        ):
            values = _as_param_list(value)
            if values:
                # httpx encodes a list as repeated params: ?author=A&author=B
                params[name] = values if len(values) > 1 else values[0]
        return self._request("GET", "/search", params=params)

    def search_semantic(self, query: str, limit: int = 20) -> Dict[str, Any]:
        """Top-k semantic search over the embedding snapshot."""
        params = {"q": query, "limit": str(limit)}
        return self._request("GET", "/search/semantic", params=params)

    def related_by_author(self, source_id: str, limit: int = 20) -> Dict[str, Any]:
        """Datasets that share one or more authors with `source_id`."""
        sid = _encode_source_id(source_id)
        params = {"by": "author", "limit": str(limit)}
        return self._request("GET", f"/datasets/{sid}/related", params=params)

    def similar_by_embedding(self, source_id: str, limit: int = 10) -> Dict[str, Any]:
        """Datasets nearest to `source_id` by embedding cosine similarity."""
        sid = _encode_source_id(source_id)
        params = {"by": "similar", "limit": str(limit)}
        return self._request("GET", f"/datasets/{sid}/related", params=params)

    def embedding_status(self) -> Dict[str, Any]:
        """Curator-only: coverage + snapshot info for dataset embeddings."""
        return self._request("GET", "/admin/embeddings/status")

    def rebuild_embeddings(
        self,
        force: bool = False,
        build_snapshot: bool = True,
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Curator-only: generate missing embeddings and rebuild the S3 snapshot."""
        payload: Dict[str, Any] = {"force": force, "build_snapshot": build_snapshot}
        if limit is not None:
            payload["limit"] = limit
        return self._request("POST", "/admin/embeddings/rebuild", json_data=payload)

    def rebuild_embedding_snapshot(self) -> Dict[str, Any]:
        """Curator-only: rebuild just the S3 snapshot from existing embeddings."""
        return self._request("POST", "/admin/embeddings/snapshot", json_data={})

    def dataset_preview(self, source_id: str, *, track: Optional[bool] = None) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        params = {"track": "true" if track else "false"} if track is not None else None
        return self._request("GET", f"/preview/{sid}", params=params)

    def dataset_files(self, source_id: str, *, track: Optional[bool] = None) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        params = {"track": "true" if track else "false"} if track is not None else None
        return self._request("GET", f"/preview/{sid}/files", params=params)

    def dataset_file_detail(self, source_id: str, path: str) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        encoded_path = _encode_file_subpath(path)
        return self._request("GET", f"/preview/{sid}/files/{encoded_path}")

    def dataset_sample(self, source_id: str, *, track: Optional[bool] = None) -> Dict[str, Any]:
        sid = _encode_source_id(source_id)
        params = {"track": "true" if track else "false"} if track is not None else None
        return self._request("GET", f"/preview/{sid}/sample", params=params)

    _RETRY_STATUSES = {429, 502, 503, 504}
    _IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
    _MAX_RETRIES = 3
    _MAX_RETRY_AFTER_SECONDS = 60.0

    def _request(
        self,
        method: str,
        path: str,
        json_data: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        import time

        url = f"{self.base_url}{path}"
        headers: Dict[str, str] = {}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        elif self._user_id:
            headers["X-User-Id"] = self._user_id
        if self._globus_data_token:
            headers["X-Globus-Token"] = self._globus_data_token
        if self._mdf_connect_token:
            headers["X-MDF-Token"] = self._mdf_connect_token
        if self._groups_token:
            headers["X-Groups-Token"] = self._groups_token

        # Never retry non-idempotent methods (e.g. POST /submit, /approve,
        # /delete) to avoid duplicate submissions or repeated state transitions.
        can_retry = method.upper() in self._IDEMPOTENT_METHODS
        max_attempts = (self._MAX_RETRIES + 1) if can_retry else 1

        for attempt in range(max_attempts):
            try:
                response = self._client.request(method, url, json=json_data, params=params, headers=headers)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                if self.base_url == _V2_API_URLS["prod"]:
                    return ApiResult({
                        "success": False,
                        "error": (
                            f"Cannot connect to the production MDF API at {self.base_url}. "
                            "The production service is not available yet; set "
                            "MDF_SERVICE=staging and retry."
                        ),
                    })
                if can_retry and attempt < max_attempts - 1:
                    time.sleep(2 ** attempt)
                    continue
                attempts_label = "1 attempt" if attempt == 0 else f"{attempt + 1} attempts"
                return ApiResult({"success": False, "error": f"Connection failed after {attempts_label}: {exc}"})
            except (httpx.ReadTimeout, httpx.RemoteProtocolError) as exc:
                if can_retry and attempt < max_attempts - 1:
                    time.sleep(2 ** attempt)
                    continue
                attempts_label = "1 attempt" if attempt == 0 else f"{attempt + 1} attempts"
                return ApiResult({"success": False, "error": f"Request timed out or dropped after {attempts_label}: {exc}"})
            except httpx.HTTPError as exc:
                return ApiResult({"success": False, "error": f"HTTP transport error: {exc}"})

            if response.status_code in self._RETRY_STATUSES and can_retry and attempt < max_attempts - 1:
                retry_after = response.headers.get("Retry-After")
                if retry_after:
                    try:
                        delay = min(max(0.0, float(retry_after)), self._MAX_RETRY_AFTER_SECONDS)
                    except ValueError:
                        delay = float(2 ** attempt)
                else:
                    delay = float(2 ** attempt)
                time.sleep(delay)
                continue

            status_code = getattr(response, "status_code", None)
            try:
                payload = response.json()
            except Exception:
                return ApiResult(
                    {"success": False, "error": f"Invalid response: {response.text}"},
                    status_code=status_code,
                )

            if isinstance(payload, dict) and "body" in payload and isinstance(payload["body"], str):
                # API-Gateway-style proxy envelope: the real status lives inside.
                inner_status = payload.get("statusCode") or payload.get("status_code")
                if isinstance(inner_status, (int, str)):
                    try:
                        status_code = int(inner_status)
                    except (TypeError, ValueError):
                        pass
                try:
                    inner = json.loads(payload["body"])
                except Exception:
                    return ApiResult(payload, status_code=status_code)
                return ApiResult(inner, status_code=status_code) if isinstance(inner, dict) else inner
            if isinstance(payload, dict):
                return ApiResult(payload, status_code=status_code)
            return payload

        return ApiResult({"success": False, "error": f"Request failed after {max_attempts} attempt(s)"})
