"""Look inside a dataset without downloading it: one folder, or the start of one file.

Shared by ``mdf ls`` / ``mdf read`` and the MCP tools ``list_folder`` /
``read_file``. The limits live here, so every caller gets them:

- The folder always comes from the dataset's **public** card, fetched without
  credentials. Callers give a path *inside* the dataset; absolute paths and
  ``..`` are refused.
- Listing needs a Globus identity (:func:`transfer_client`). It is one folder
  per call, never recursive.
- Reading sends **no credentials** and follows **no redirects**, so it only
  returns files anyone could open.
- What comes back is untrusted text written by a dataset's authors. Control
  characters are removed so it cannot drive a terminal.
"""

from __future__ import annotations

import csv
import io
import json
import os
import posixpath
import re
import threading
import time
import unicodedata
import zipfile
from typing import Any, Dict, List, NamedTuple, Optional
from urllib.parse import quote

from mdf.core.agent import _MDF_HTTPS_BASE, _NCSA_MDF_COLLECTION_UUID
from mdf.core.errors import classify_api_error, is_success
from mdf.core.exceptions import AuthRequired, MDFError

#: Most entries one listing returns.
MAX_ENTRIES = 1000
#: Most text one read returns.
MAX_TEXT_BYTES = 64 * 1024
#: PDF, Word and Excel files have to be fetched whole to be parsed.
MAX_DOCUMENT_BYTES = 10 * 1024 * 1024
#: Most a Word or Excel file may unpack to (guards against zip bombs).
MAX_UNPACKED_BYTES = 100 * 1024 * 1024
PDF_PAGES = 2
TABLE_ROWS = 5
MAX_SHEETS = 20
MAX_COLUMNS = 100
MAX_CELL_CHARS = 200

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

#: Wall-clock cap on one listing or one read, in seconds.
TIMEOUT = 30

_EXTRACTORS_HINT = 'install the document readers: pip install "mdf-cli[extractors]"'


class ExploreError(MDFError):
    """A listing or read that could not be done. ``kind`` is the CLI's error vocabulary."""

    def __init__(self, kind: str, message: str, hint: Optional[str] = None):
        super().__init__(message)
        self.kind = kind
        self.hint = hint


class DatasetRoot(NamedTuple):
    source_id: str
    version: Optional[str]
    title: Optional[str]
    #: Absolute folder on the MDF collection: starts with ``/``, no trailing slash.
    path: str


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def clean_path(path: Optional[str]) -> str:
    """Normalize a path inside a dataset (``""`` is the top); refuse anything that could leave it."""
    raw = path or ""
    if any(unicodedata.category(ch) == "Cc" for ch in raw) or "\\" in raw:
        raise ExploreError("validation", f"Invalid path: {raw!r}")
    if raw.startswith(("/", "~")):
        raise ExploreError(
            "validation",
            f"Path must be inside the dataset: {raw!r}",
            "give a path relative to the dataset's top folder, e.g. data/README.txt",
        )
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if ".." in parts:
        raise ExploreError("validation", f"Path must stay inside the dataset: {raw!r}")
    return "/".join(parts)


def public_card(client: Any, source_id: str, version: Optional[str] = None) -> Dict[str, Any]:
    """A dataset's public record. ``client`` must be anonymous."""
    result = client.get_card(source_id, version=version, track=False)
    if not is_success(result):
        info = classify_api_error(result)
        raise ExploreError(str(info["kind"]), str(info["message"]), info["hint"])
    card = result.get("card") if isinstance(result.get("card"), dict) else dict(result)
    return {**card, "source_id": source_id}


def dataset_root(client: Any, source_id: str, version: Optional[str] = None) -> DatasetRoot:
    """Find a dataset's folder from its card. ``client`` must be anonymous."""
    return root_of(public_card(client, source_id, version))


def root_of(card: Dict[str, Any]) -> DatasetRoot:
    """The folder a public record points to."""
    source_id = card["source_id"]
    path = _folder_of(card.get("data_sources") or [])
    if path is None:
        raise ExploreError(
            "validation",
            f"The files of '{source_id}' are not in a folder on the MDF collection",
            f"see where they are with `mdf show {source_id}`",
        )
    return DatasetRoot(source_id, card.get("version"), card.get("title"), path)


def _folder_of(sources: List[Any]) -> Optional[str]:
    """The one MDF folder holding all ``globus://`` sources, or None."""
    paths = set()
    for source in sources:
        if not isinstance(source, str) or not source.startswith("globus://"):
            return None
        collection, _, path = source[len("globus://"):].partition("/")
        parts = [part for part in path.split("/") if part not in ("", ".")]
        if collection.lower() != _NCSA_MDF_COLLECTION_UUID or not parts or ".." in parts:
            return None
        paths.add("/" + "/".join(parts))
    if not paths:
        return None
    if len(paths) == 1:
        return paths.pop()
    # A dataset published file by file: use the folder they share. One level
    # (/mdf_open) is where every dataset lives, so it is never this one's folder.
    common = posixpath.commonpath(sorted(paths))
    return common if common.count("/") >= 2 else None


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def transfer_client(*, allow_user_login: bool = True) -> Any:
    """A Globus Transfer client that can list folders, asking for no other access.

    Uses ``MDF_CLIENT_ID`` + ``MDF_CLIENT_SECRET`` when both are set, otherwise
    the user's own Globus login. ``allow_user_login=False`` refuses the second.
    """
    import globus_sdk

    from mdf.auth.globus import TRANSFER_SCOPE, get_authorizer_for_scopes

    client_id, secret = os.environ.get("MDF_CLIENT_ID"), os.environ.get("MDF_CLIENT_SECRET")
    if client_id and secret:
        try:
            authorizer: Any = globus_sdk.ClientCredentialsAuthorizer(
                globus_sdk.ConfidentialAppAuthClient(client_id, secret), TRANSFER_SCOPE
            )
        except globus_sdk.AuthAPIError as exc:
            raise AuthRequired(
                "Globus rejected MDF_CLIENT_ID / MDF_CLIENT_SECRET",
                hint="check both values, or create a new client secret",
            ) from exc
        except globus_sdk.GlobusError as exc:
            raise ExploreError("network", f"Could not reach Globus: {type(exc).__name__}") from exc
    elif allow_user_login:
        authorizer = get_authorizer_for_scopes([TRANSFER_SCOPE]).get("transfer.api.globus.org")
        if authorizer is None:
            raise AuthRequired("Listing a folder needs a Globus login")
    else:
        raise AuthRequired(
            "Listing a folder needs a Globus service client",
            hint="set MDF_CLIENT_ID and MDF_CLIENT_SECRET for this server, "
            "or list it yourself with `mdf ls`",
        )
    return globus_sdk.TransferClient(
        authorizer=authorizer, transport_params={"http_timeout": TIMEOUT, "max_retries": 0}
    )


def list_folder(transfer: Any, root: DatasetRoot, path: Optional[str] = None) -> Dict[str, Any]:
    """List one folder of a dataset: folders first, then files, by name."""
    rel = clean_path(path)
    absolute = f"{root.path}/{rel}" if rel else root.path
    try:
        # One extra entry tells "exactly full" from "cut short".
        listing = list(
            transfer.operation_ls(
                _NCSA_MDF_COLLECTION_UUID, path=absolute + "/", limit=MAX_ENTRIES + 1
            )
        )
    except Exception as exc:
        raise _listing_error(exc, root, rel) from exc

    entries = []
    for item in listing[:MAX_ENTRIES]:
        name = item.get("name")
        if not isinstance(name, str) or not name or name in (".", "..") or "/" in name:
            continue
        is_dir = item.get("type") == "dir"
        entries.append(
            {
                "name": name,
                "type": "dir" if is_dir else "file",
                "size": None if is_dir else item.get("size"),
                "modified": item.get("last_modified"),
            }
        )
    entries.sort(key=lambda entry: (entry["type"] != "dir", entry["name"].lower()))
    return {
        "source_id": root.source_id,
        "version": root.version,
        "path": rel,
        "count": len(entries),
        "truncated": len(listing) > MAX_ENTRIES,
        "entries": entries,
    }


def _listing_error(exc: Exception, root: DatasetRoot, rel: str) -> Exception:
    """Turn a Globus error into one that says what the reader can do about it."""
    status = getattr(exc, "http_status", None)
    code = str(getattr(exc, "code", "") or "")
    where = f"'{rel}' in {root.source_id}" if rel else f"the folder of {root.source_id}"
    if "PermissionDenied" in code:
        return ExploreError(
            "forbidden",
            f"This Globus identity may not list {where}",
            "the dataset's record is public but its files are private: ask its authors for access",
        )
    if status in (401, 403):
        return AuthRequired(f"Globus did not accept the login used to list {where}")
    if status == 404 or "NotFound" in code:
        return ExploreError("not_found", f"No folder at {where}", "list the level above it first")
    if status is None:
        return ExploreError("network", f"Could not reach Globus to list {where}", "try again")
    if status == 502 and "ListingFailed" in code:
        return ExploreError("not_found", f"Globus could not list {where}: not a readable folder")
    return ExploreError("server", f"Globus could not list {where} (HTTP {status})", "try again later")


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_DOCUMENTS = {".pdf": "pdf", ".docx": "word", ".xlsx": "excel", ".xlsm": "excel"}
_TABLES = {".csv": ",", ".tsv": "\t"}


def read_file(root: DatasetRoot, path: str, *, http: Any = None) -> Dict[str, Any]:
    """Return the start of one file as text.

    Text files give their first 64 KB; PDFs their first two pages; Word files
    their first 64 KB of text; spreadsheets and CSV files their first rows.
    ``http`` is an ``httpx.Client`` for tests.
    """
    rel = clean_path(path)
    if not rel:
        raise ExploreError("validation", "Name a file inside the dataset")
    extension = posixpath.splitext(rel.lower())[1]
    fmt = _DOCUMENTS.get(extension)

    data, size, complete = _fetch(root, rel, MAX_DOCUMENT_BYTES if fmt else MAX_TEXT_BYTES, http)
    if fmt:
        if not complete:
            raise ExploreError(
                "validation",
                f"'{rel}' is over {MAX_DOCUMENT_BYTES // 1024 ** 2} MB, too large to preview",
                f"download the dataset with `mdf clone {root.source_id}`",
            )
        reader = {"pdf": _pdf_text, "word": _word_text, "excel": _excel_text}[fmt]
        try:
            text, truncated = reader(data)
        except ExploreError:
            raise
        except ImportError as exc:
            raise ExploreError("validation", f"Reading '{rel}' needs an extra package", _EXTRACTORS_HINT) from exc
        except Exception as exc:  # parsers raise anything on damaged or hostile files
            raise ExploreError("validation", f"'{rel}' could not be read as {fmt}") from exc
        if not text.strip():
            raise ExploreError("validation", f"No text at the start of '{rel}' (it may hold only images)")
    else:
        decoded = _decode(data, complete)
        if decoded is None:
            raise ExploreError(
                "validation",
                f"'{rel}' is not a text file",
                "only text, CSV, PDF, Word (.docx) and Excel (.xlsx) files can be read",
            )
        text, truncated, fmt = decoded, not complete, "text"
        if decoded.startswith("{\\rtf"):
            text = _rtf_text(decoded)
        if extension in _TABLES:
            text, cut = _first_rows(decoded, _TABLES[extension])
            truncated, fmt = truncated or cut, "table"

    text = _printable(text)
    if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
        text, truncated = text.encode("utf-8")[:MAX_TEXT_BYTES].decode("utf-8", "ignore"), True
    return {
        "source_id": root.source_id,
        "version": root.version,
        "path": rel,
        "format": fmt,
        "size": size,
        "truncated": truncated,
        "text": text,
    }


def _fetch(root: DatasetRoot, rel: str, limit: int, http: Any, token: Optional[str] = None) -> tuple:
    """GET up to ``limit`` bytes: ``(data, file size or None, got it all)``.

    Anonymous unless :func:`author_metadata` passes ``token``. Redirects are
    never followed, so a token can only reach the MDF data host.
    """
    import httpx

    url = _MDF_HTTPS_BASE + quote(f"{root.path}/{rel}")
    deadline = time.monotonic() + TIMEOUT
    client = http or httpx.Client(timeout=TIMEOUT, follow_redirects=False)
    data = bytearray()
    # "identity" + iter_raw: the limit counts real bytes, never unpacked ones.
    headers = {"Accept-Encoding": "identity"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with client.stream("GET", url, headers=headers, follow_redirects=False) as response:
            status = response.status_code
            # The data host answers a file you must sign in for with a redirect.
            if status in (401, 403) or 300 <= status < 400:
                raise ExploreError(
                    "forbidden",
                    f"'{rel}' is not open to the public",
                    f"if you have access, download it with `mdf clone {root.source_id}`",
                )
            if status == 404:
                raise ExploreError(
                    "not_found",
                    f"No file '{rel}' in {root.source_id}",
                    f"see what is there with `mdf ls {root.source_id}`",
                )
            if status != 200:
                raise ExploreError("server", f"The data server answered HTTP {status}", "try again later")
            for chunk in response.iter_raw():
                data += chunk
                if len(data) > limit:
                    break
                if time.monotonic() > deadline:
                    raise ExploreError("network", f"Reading '{rel}' took over {TIMEOUT} seconds")
            length = response.headers.get("content-length", "")
    except httpx.HTTPError as exc:
        raise ExploreError("network", f"Could not read '{rel}': {type(exc).__name__}", "try again") from exc
    finally:
        if http is None:
            client.close()
    complete = len(data) <= limit
    size = int(length) if length.isdigit() else (len(data) if complete else None)
    return bytes(data[:limit]), size, complete


def _decode(data: bytes, complete: bool) -> Optional[str]:
    """Decode text, or None for binary data."""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", "replace")
    if b"\x00" in data:
        return None
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        # The size limit can cut the last character in half.
        if not complete and exc.start >= len(data) - 4:
            return data[: exc.start].decode("utf-8-sig")
    # Older Windows files. Binary formats without NULs are full of control bytes.
    control = sum(byte < 32 and byte not in (9, 10, 12, 13) for byte in data)
    return None if control > len(data) * 0.01 else data.decode("cp1252", "replace")


def _printable(text: str) -> str:
    """Drop control and invisible formatting characters (escape codes, text-direction tricks)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return "".join(
        ch for ch in text if ch in "\n\t" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    )


def display_name(name: str) -> str:
    """A file name that is safe to print on one line."""
    return "".join(ch if unicodedata.category(ch) not in ("Cc", "Cf", "Cs") else "�" for ch in name)


def _row(cells: Any) -> str:
    values = ["" if cell is None else str(cell)[:MAX_CELL_CHARS] for cell in list(cells)[:MAX_COLUMNS]]
    while values and not values[-1]:
        values.pop()
    out = io.StringIO()
    csv.writer(out, lineterminator="").writerow(values)
    return out.getvalue()


def _first_rows(text: str, delimiter: str) -> tuple:
    rows, reader = [], csv.reader(io.StringIO(text), delimiter=delimiter)
    try:
        for row in reader:
            if len(rows) == TABLE_ROWS:
                return "\n".join(rows), True
            rows.append(_row(row))
    except csv.Error:  # not really a table: fall back to its first lines
        lines = text.splitlines()
        return "\n".join(lines[:TABLE_ROWS]), len(lines) > TABLE_ROWS
    return "\n".join(rows), False


def _pdf_text(data: bytes) -> tuple:
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    pages = len(reader.pages)
    text = "\n\n".join(
        reader.pages[index].extract_text() or "" for index in range(min(PDF_PAGES, pages))
    )
    return text, pages > PDF_PAGES


_RTF_TOKEN = re.compile(r"\\([a-z]+)(-?\d+)? ?|\\'([0-9a-f]{2})|\\(.)|([{}])|([^\\{}\r\n]+)", re.I | re.S)
_RTF_HIDDEN = {"fonttbl", "colortbl", "stylesheet", "info", "pict", "header", "footer"}


def _rtf_text(raw: str) -> str:
    """The visible text of a rich-text file, without its formatting codes."""
    out: List[str] = []
    hidden: List[bool] = [False]
    for word, number, code, symbol, brace, text in _RTF_TOKEN.findall(raw):
        if brace == "{":
            hidden.append(hidden[-1])
        elif brace == "}":
            if len(hidden) > 1:
                hidden.pop()
        elif symbol == "*" or word in _RTF_HIDDEN:
            hidden[-1] = True
        elif hidden[-1]:
            continue
        elif word in ("par", "line") or symbol in ("\n", "\r"):
            out.append("\n")
        elif word == "tab":
            out.append("\t")
        elif word == "u" and number:
            out.append(chr(int(number) % 65536))
        elif code:
            out.append(bytes.fromhex(code).decode("cp1252", "replace"))
        else:
            out.append(text or (symbol if symbol in "\\{}" else ""))
    return "".join(out).strip()


def _open_office(data: bytes) -> zipfile.ZipFile:
    archive = zipfile.ZipFile(io.BytesIO(data))
    # zipfile never unpacks more than the declared size, so this check holds.
    if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED_BYTES:
        raise ExploreError("validation", "This file unpacks to too much data to preview")
    return archive


def _word_text(data: bytes) -> tuple:
    import html

    with _open_office(data) as archive:
        xml = archive.read("word/document.xml").decode("utf-8", "replace")
    # Pulling out the text runs avoids parsing untrusted XML at all.
    pieces = re.findall(r"<w:t(?: [^>]*)?>([^<]*)</w:t>|(<w:tab/>)|(</w:p>)", xml)
    text = "".join("\t" if tab else "\n" if end else html.unescape(run) for run, tab, end in pieces)
    return text.strip(), False


def _excel_text(data: bytes) -> tuple:
    from openpyxl import load_workbook

    _open_office(data).close()
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        blocks, more = [], len(book.worksheets) > MAX_SHEETS
        for sheet in book.worksheets[:MAX_SHEETS]:
            rows = []
            for row in sheet.iter_rows(max_row=TABLE_ROWS + 1, max_col=MAX_COLUMNS, values_only=True):
                if len(rows) == TABLE_ROWS:
                    more = True
                    break
                rows.append(_row(row))
            blocks.append("\n".join([f"[Sheet: {sheet.title}]", *rows]))
        return "\n\n".join(blocks), more
    finally:
        book.close()


# ---------------------------------------------------------------------------
# What the authors typed into the old Globus publication form
# ---------------------------------------------------------------------------

AUTHOR_METADATA = "globus_metadata.json"
#: The only fields read, whatever the form's prefix. The file also holds email
#: addresses (submitter, provenance), so everything else is dropped unseen.
_AUTHOR_FIELDS = {
    "description", "subject", "material_composition", "material_type", "material_class",
    "structure", "data_acquisition_method", "data_acquisition_location", "associated_doi",
}


def service_data_token() -> Optional[str]:
    """A token to read the MDF collection as the service client; None without one."""
    import globus_sdk

    from mdf.auth.globus import DATA_MDF_SCOPE

    client_id, secret = os.environ.get("MDF_CLIENT_ID"), os.environ.get("MDF_CLIENT_SECRET")
    if not (client_id and secret):
        return None
    try:
        tokens = globus_sdk.ConfidentialAppAuthClient(client_id, secret).oauth2_client_credentials_tokens(
            requested_scopes=DATA_MDF_SCOPE
        )
    except globus_sdk.GlobusError:
        return None
    return tokens.by_resource_server.get(_NCSA_MDF_COLLECTION_UUID, {}).get("access_token")


def author_metadata(root: DatasetRoot, token: Optional[str], *, http: Any = None) -> Dict[str, List[str]]:
    """The descriptive fields of ``globus_metadata.json``: ``{field: [values]}``.

    Most of these files need a sign-in. ``token`` is the service client's, never
    a person's; the file name is fixed, so it cannot be used to read anything else.
    """
    data, _, complete = _fetch(root, AUTHOR_METADATA, 1024 * 1024, http, token)
    try:
        document = json.loads(data) if complete else None
    except ValueError:
        document = None
    found: Dict[str, List[str]] = {}

    def walk(value: Any, key: str = "") -> None:
        if isinstance(value, dict):
            if "key" in value and "value" in value:
                walk(value["value"], str(value["key"]))
                return
            for name, child in value.items():
                walk(child, name)
        elif isinstance(value, list):
            for child in value:
                walk(child, key)
        else:
            # "mdf-base:structure", "datacite:subject". Never "dc:description/provenance".
            prefix, _, field = key.partition(":")
            if field in _AUTHOR_FIELDS and (prefix.startswith("mdf-") or prefix == "datacite"):
                text = EMAIL.sub("", _printable(str(value or ""))).strip()
                if text and text not in found.setdefault(field, []):
                    found[field].append(text)

    walk(document)
    return {field: values for field, values in found.items() if values}


# ---------------------------------------------------------------------------
# Budget for an agent locked to one dataset
# ---------------------------------------------------------------------------


class Budget:
    """What one agent may do to one dataset (``mdf mcp serve --dataset``)."""

    LISTINGS = 5
    READS = 4
    #: Folder levels below the top that may be listed.
    DEPTH = 2

    def __init__(self, source_id: str):
        self.source_id = source_id
        self.listings = 0
        self.reads = 0
        self.contexts = 0
        self._lock = threading.Lock()

    def check_dataset(self, source_id: str) -> None:
        if source_id != self.source_id:
            raise ExploreError("forbidden", f"This server may only look at '{self.source_id}'")

    def spend_listing(self, path: Optional[str]) -> None:
        rel = clean_path(path)
        if rel and rel.count("/") + 1 > self.DEPTH:
            raise ExploreError("forbidden", f"Only {self.DEPTH} levels below the top may be listed")
        with self._lock:
            if self.listings >= self.LISTINGS:
                raise ExploreError(
                    "forbidden", f"All {self.LISTINGS} listings are used; answer with what you have"
                )
            self.listings += 1

    def spend_context(self) -> None:
        """``get_context`` does its own, bounded listing and reading: once is enough."""
        with self._lock:
            if self.contexts:
                raise ExploreError("forbidden", "get_context was already called; use its first answer")
            self.contexts = 1

    def spend_read(self) -> None:
        with self._lock:
            if self.reads >= self.READS:
                raise ExploreError(
                    "forbidden", f"All {self.READS} reads are used; answer with what you have"
                )
            self.reads += 1
