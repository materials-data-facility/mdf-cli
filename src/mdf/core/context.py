"""What is a dataset about? Read its record and the top of its folder, and say.

:func:`dataset_context` gathers the dataset's own words (record, README, the
form its authors filled in, file names) and turns them into materials science
and chemistry facts with :mod:`mdf.science`. ``new`` marks facts its public
record does not already state: those are what today's search cannot find.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Callable, Dict, List, Optional, Tuple

from mdf.core import explore
from mdf.core.exceptions import AuthRequired
from mdf.core.explore import DatasetRoot, ExploreError
from mdf.science import Source, extract, search_aliases

#: Files read per dataset, not counting the authors' form.
MAX_FILES_READ = 3
_READABLE = r"(?:\.(?:txt|md|markdown|rst|rtf|pdf|docx|text)~?)?"
_README = re.compile(r"(?:^|.*[\s_.-]|\d+|global|dataset|data)read[\s_-]*me(?:[\s_.-].*)?" + _READABLE + "$|^read[\\s_-]*me", re.I)
_ABOUT = re.compile(
    r"(?:data ?set|data|file|folder|general|project)?[\s_-]*"
    r"(?:description|abstract|about|overview|summary|notes?|metadata|contents|data[\s_-]*dictionary|info|information)"
    r"(?:[\s_-]*of[\s_-]*(?:the[\s_-]*)?(?:files?|data|dataset|contents))?"
    r"\.(?:txt|md|rst|rtf|pdf|docx|ya?ml)$",
    re.I,
)
#: Files that say nothing about the data.
_BOILERPLATE = {
    "license", "license.txt", "license.md", "license_rdf", "license_text", "license_url", ".ds_store", "ore.xml",
    "dublin_core.xml", "contents", "handle", "collections", ".gitignore", ".gitattributes", ".git", "thumbs.db",
    explore.AUTHOR_METADATA, "__macosx", "desktop.ini",
}
_ARCHIVES = (".zip", ".tar", ".gz", ".tgz", ".bz2", ".7z", ".rar", ".xz")

Entry = Dict[str, Any]


def key_files(entries: List[Entry]) -> List[str]:
    """The files worth opening first: READMEs in any spelling, then other descriptions."""
    ranked: List[Tuple[int, int, str]] = []
    for entry in entries:
        name = entry["name"]
        if entry["type"] == "dir" or name.lower().endswith((".swp", ".html", ".png", ".jpg", ".xlsx", ".pptx")):
            continue
        group = 0 if _README.match(name) else 1 if _ABOUT.match(name) else None
        if group is not None:
            # Plain text before PDF and Word; real files before "README.txt~" backups.
            ranked.append((group, 2 * name.endswith("~") + name.lower().endswith((".pdf", ".docx")), name))
    return [name for _, _, name in sorted(ranked)][:MAX_FILES_READ]


def structure(entries: List[Entry]) -> Dict[str, Any]:
    """How a folder is laid out: counts, file types, numbered series collapsed, and what splits it up."""
    useful = [entry for entry in entries if entry["name"].lower() not in _BOILERPLATE]
    files = [entry["name"] for entry in useful if entry["type"] != "dir"]
    folders = [entry["name"] for entry in useful if entry["type"] == "dir"]
    types = Counter(
        "." + name.lower().rsplit(".", 1)[1] for name in files if re.search(r"\.[A-Za-z][A-Za-z0-9]{0,7}$", name)
    )
    return {
        "folders": len(folders),
        "files": len(files),
        "file_types": dict(types.most_common(10)),
        "organized_by": _organized_by(folders, files),
        "names": _collapse(folders, "/") + _collapse(files, ""),
    }


def _collapse(names: List[str], suffix: str) -> List[str]:
    """``frame_0001.tif … frame_2000.tif`` becomes ``frame_#.tif (2000)``."""
    groups: Dict[str, List[str]] = {}
    for name in names:
        groups.setdefault(re.sub(r"\d+", "#", name), []).append(name)
    out: List[str] = []
    for pattern, members in groups.items():
        if len(members) >= 4:
            out.append(f"{pattern}{suffix} ({len(members)})")
        else:
            out.extend(member + suffix for member in members)
    return out


def _organized_by(folders: List[str], files: List[str]) -> str:
    names = folders if len(folders) >= 2 else folders + files
    if not names:
        return "empty"
    if len(names) == 1:
        if folders:
            return "single folder"
        return "single archive" if names[0].lower().endswith(_ARCHIVES) else "single file"

    def share(pattern: str) -> float:
        return sum(bool(re.search(pattern, name, re.I)) for name in names) / len(names)

    if sum(bool(re.search(r"(?:^|[\s_-])(?:train|test|val|validation)(?:ing)?(?:[\s_.-]|$)", n, re.I)) for n in names) >= 2:
        return "train/test split"
    if share(r"(?:^|[\s_-])(?:suppl\w*[\s_-]*)?(?:fig(?:ure)?s?|table|tbl)[\s_.-]*s?\d") >= 0.5:
        return "figure"
    if share(r"\d+(?:\.\d+)?[\s_-]?(?:K|C|degC|GPa|MPa|kPa|bar|wt|at|min|hr?|nm|um)(?:[\s_.-]|$)") >= 0.5:
        return "condition"
    if share(r"(?:sample|specimen|coupon)[\s_-]*\w*\d") >= 0.5:
        return "sample"
    facts = [extract([Source("names", name, "names")]) for name in names]
    if sum(any(f.field == "materials" for f in found) for found in facts) / len(names) >= 0.5:
        return "composition"
    if folders and sum(any(f.field == "methods" for f in found) for found in facts) / len(names) >= 0.5:
        return "method"
    return "mixed"


def card_sources(card: Dict[str, Any]) -> List[Source]:
    """What the public record itself says."""
    keywords = [str(word) for word in card.get("keywords") or [] if word]
    return [
        Source("title", str(card.get("title") or "")),
        Source("description", str(card.get("description") or "")),
        Source("keywords", " ; ".join(keywords)),
    ]


#: Facts of one kind shown by :func:`brief`.
MAX_FACTS_SHOWN = 25


def look(client: Any, source_id: str, version: Optional[str], transfer: Callable[[], Any]) -> Dict[str, Any]:
    """:func:`dataset_context` for a dataset by id. ``client`` must be anonymous.

    ``transfer`` makes the Globus client; without an identity to make one, only
    the public record is read.
    """
    card = explore.public_card(client, source_id, version)
    try:
        root: Optional[DatasetRoot] = explore.root_of(card)
        globus = transfer()
    except ExploreError as exc:
        root, globus, problem = None, None, f"folder: {exc}"
    except AuthRequired:
        globus, problem = None, None
    else:
        problem = None
    result = dataset_context(card, root, globus, explore.service_data_token() if globus else None)
    if problem:
        result["not_seen"].append(problem)
    return result


def brief(context: Dict[str, Any]) -> Dict[str, Any]:
    """The same context, short enough for an agent: facts grouped by field, long lists cut."""
    facts: Dict[str, Any] = {}
    more: Dict[str, int] = {}
    for fact in context["facts"]:
        group = facts.setdefault(fact["field"], [])
        if len(group) < MAX_FACTS_SHOWN:
            group.append({key: fact[key] for key in ("value", "basis", "new", "evidence", "source")})
        else:
            more[fact["field"]] = more.get(fact["field"], 0) + 1
    layout = context["structure"]
    if layout:
        layout = {**layout, "names": layout["names"][:40]}
    return {
        **context, "structure": layout, "facts": facts, "facts_not_shown": more,
        "search_aliases": context["search_aliases"][:100],
    }


def dataset_context(
    card: Dict[str, Any], root: Optional[DatasetRoot], transfer: Any = None, token: Optional[str] = None,
    http: Any = None,
) -> Dict[str, Any]:
    """Gather a dataset's own words and extract facts from them.

    Never fails because a folder is private or a file is unreadable: what could
    not be looked at is listed under ``not_seen``.
    """
    sources = card_sources(card)
    looked_at, not_seen, problems = ["record"], [], []
    layout: Optional[Dict[str, Any]] = None

    if root is not None and transfer is not None:
        try:
            entries, prefix = _top_level(transfer, root)
            layout = structure(entries)
            looked_at.append("folder")
            names = [e["name"] for e in entries if e["name"].lower() not in _BOILERPLATE]
            if prefix:
                names.append(prefix.strip("/"))
            foreign = _foreign_names(names, sources)
            if foreign:
                problems.append(
                    f"The folder may hold other datasets' files: '{foreign[0][:100]}' shares no words with this "
                    "record. Its files were not used."
                )
            else:
                sources.extend(_read_key_files(root, entries, prefix, token, http, looked_at, not_seen))
                sources.append(Source("file names", "\n".join(names), "names"))
        except (ExploreError, AuthRequired) as exc:
            not_seen.append(f"folder: {exc}")
    elif root is not None:
        not_seen.append("folder: no Globus identity to list it with")

    facts = extract(sources)
    known = {(fact.field, fact.value) for fact in extract(card_sources(card))}
    return {
        "source_id": card.get("source_id"),
        "title": card.get("title"),
        "looked_at": looked_at,
        "not_seen": not_seen,
        "problems": problems,
        "structure": layout,
        "facts": [{**fact.as_dict(), "new": (fact.field, fact.value) not in known} for fact in facts],
        "search_aliases": search_aliases(facts),
    }


def _words(text: str) -> set:
    return {word[:6] for word in re.findall(r"[a-z]{4,}", text.lower())}


def _foreign_names(names: List[str], sources: List[Source]) -> List[str]:
    """Folders named like a different dataset's title: a full phrase sharing no word with this record."""
    own = _words(" ".join(source.text for source in sources))
    phrases = [name for name in names if not re.search(r"(?:^|[\s_])\d|\.[A-Za-z]\w{0,5}$", name)]
    return [name for name in phrases if len(_words(name)) >= 5 and not _words(name) & own]


def _top_level(transfer: Any, root: DatasetRoot) -> Tuple[List[Entry], str]:
    """The top folder; when it holds only one subfolder, that one's contents instead."""
    entries = explore.list_folder(transfer, root)["entries"]
    useful = [entry for entry in entries if entry["name"].lower() not in _BOILERPLATE]
    if len(useful) == 1 and useful[0]["type"] == "dir":
        inner = explore.list_folder(transfer, root, useful[0]["name"])["entries"]
        # Keep the outer boilerplate: the authors' form sits beside the wrapper folder.
        return inner + [entry for entry in entries if entry["type"] != "dir"], useful[0]["name"] + "/"
    return entries, ""


def _read_key_files(
    root: DatasetRoot, entries: List[Entry], prefix: str, token: Optional[str], http: Any,
    looked_at: List[str], not_seen: List[str],
) -> List[Source]:
    sources = []
    if any(entry["name"] == explore.AUTHOR_METADATA for entry in entries):
        for folder in dict.fromkeys(["", prefix]):
            try:
                form = explore.author_metadata(root._replace(path=f"{root.path}/{folder}".rstrip("/")), token, http=http)
            except ExploreError as exc:
                problem = f"{explore.AUTHOR_METADATA}: {exc}"
                continue
            looked_at.append(explore.AUTHOR_METADATA)
            sources.extend(Source("author form", " ; ".join(values), "notes") for field, values in form.items() if field != "associated_doi")
            break
        else:
            not_seen.append(problem)
    for name in key_files(entries):
        for path in dict.fromkeys([prefix + name, name]):
            try:
                text = explore.read_file(root, path, http=http)["text"]
            except ExploreError as exc:
                problem = f"{name}: {exc}"
                continue
            looked_at.append(path)
            sources.append(Source(path, explore.EMAIL.sub("", text), "notes"))
            break
        else:
            not_seen.append(problem)
    return sources
