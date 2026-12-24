"""Turn a dataset's text into facts, each with the words it rests on.

Two rules keep this honest. A fact needs evidence that is really in the text,
and nothing is filled in from background knowledge: "perovskite" never implies
titanium and oxygen. The few steps beyond the literal words are marked
``inferred``: a fact read from file names, or a compound class that follows
from a formula by definition (GaN is a nitride).
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Pattern, Tuple

from mdf.science import formulas


class Source(NamedTuple):
    """One piece of text to read.

    ``kind`` is ``text`` (the public record), ``notes`` (READMEs and forms, which
    also describe tools, formats and examples) or ``names`` (file and folder names).
    """

    where: str
    text: str
    kind: str = "text"


class Fact(NamedTuple):
    field: str
    value: str
    #: ``stated``: the authors' words say it. ``inferred``: names or definition imply it.
    basis: str
    evidence: str
    source: str
    #: The words matched: ``HAADF`` for scanning transmission electron microscopy.
    found: str = ""

    def as_dict(self) -> Dict[str, str]:
        return dict(self._asdict())


class _Term(NamedTuple):
    field: str
    value: str
    pattern: Pattern[str]
    #: Alias -> what else the record must mention for that alias to count.
    needs: Dict[str, Pattern[str]]
    #: Alias -> a longer phrase in which it means something else: "glass" in "glass test tube".
    not_in: Dict[str, Pattern[str]]


@lru_cache(maxsize=1)
def vocabulary() -> Dict[str, Any]:
    text = resources.files("mdf.science").joinpath("vocabulary.json").read_text("utf-8")
    return json.loads(text)


def _alternative(alias: str) -> str:
    """One alias as a pattern: hyphen or space alike, optional plural, capitals mean case-sensitive."""
    body = r"[\s-]+".join(re.escape(part) for part in re.split(r"[\s-]+", alias) if part)
    if re.search(r"[a-zA-Z]$", alias) and not alias.endswith("s"):
        body = body[:-1] + r"(?:y|ies)" if re.search(r"[a-z]{3}[^aeiou]y$", alias) else body + "s?"
    return body if re.search(r"[A-Z]", alias) else f"(?i:{body})"


def _compile(aliases: Iterable[str]) -> Pattern[str]:
    ordered = sorted(set(aliases), key=len, reverse=True)
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(map(_alternative, ordered)) + r")(?![A-Za-z0-9])")


@lru_cache(maxsize=1)
def _terms() -> Tuple[_Term, ...]:
    words = vocabulary()
    needs = {alias: re.compile(rule, re.I) for alias, rule in words["only_with"].items()}
    not_in = {alias: re.compile(rule.replace(" ", r"\s+"), re.I) for alias, rule in words["not_in"].items()}
    terms = []

    def term(field: str, value: str, names: List[str]) -> _Term:
        rules = ({alias: table[alias] for alias in names if alias in table} for table in (needs, not_in))
        return _Term(field, value, _compile(names), *rules)

    for field, entries in words["fields"].items():
        for value, entry in entries.items():
            names = [value, *entry["synonyms"], *entry.get("narrower", ())]
            if " " in value or "-" in value:
                names.append(value.lower())
            terms.append(term(field, value, names))
    for value, entry in words["alloys"].items():
        terms.append(term("materials", value, [value, *entry["aliases"]]))
    return tuple(terms)


@lru_cache(maxsize=1)
def _compounds() -> Tuple[Tuple[str, Pattern[str]], ...]:
    return tuple((f, _compile(names)) for f, names in sorted(
        vocabulary()["compounds"].items(), key=lambda item: -max(map(len, item[1]))
    ))


#: Longest evidence kept, either side of the match.
_AROUND = 40


def _evidence(text: str, start: int, end: int) -> str:
    left, right = max(0, start - _AROUND), min(len(text), end + _AROUND)
    piece = " ".join(text[left:right].split())
    return ("…" if left else "") + piece + ("…" if right < len(text) else "")


def _spaced(name: str) -> str:
    """A file name as words: ``XRD_data-02`` and ``SEMImages`` become ``XRD data 02``, ``SEM Images``."""
    stem = re.sub(r"\.[A-Za-z0-9]{1,6}$", "", name)
    stem = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z]{2})", " ", re.sub(r"[_.]+", " ", stem))
    return " ".join(stem.split())


def extract(sources: Iterable[Source]) -> List[Fact]:
    """Every fact in ``sources``, best evidence first, one per field and value.

    Put the most trustworthy source first: when two sources say the same thing
    the first is quoted, except that ``stated`` always beats ``inferred``.
    """
    sources = [
        s if s.kind == "names" else Source(s.where, formulas.plain(s.text or ""), s.kind) for s in sources
    ]
    context = "\n".join(s.text for s in sources)
    found: Dict[Tuple[str, str], Fact] = {}

    def add(field: str, value: str, basis: str, evidence: str, where: str, matched: str = "") -> None:
        key = (field, value)
        old = found.get(key)
        if old is None or (old.basis == "inferred" and basis == "stated"):
            found[key] = Fact(field, value, basis, evidence, where, matched)

    for source in sources:
        if source.kind == "names":
            _read_names(source, context, add)
        else:
            _read_text(source, context, add)
    return sorted(found.values(), key=lambda fact: (_ORDER.get(fact.field, 99), fact.basis != "stated"))


_ORDER = {
    name: index
    for index, name in enumerate(
        ["elements", "materials", "chemical_systems", "material_classes", "methods", "properties", "processing", "applications",
         "structure_types", "software", "facilities", "data_types"]
    )
}


#: "Funded by Argonne" does not mean the work used Argonne.
_FUNDING = re.compile(r"fund(?:ed|ing)|support(?:ed)? (?:by|from)|contract|LDRD|multimission|multi-mission|managed and operated|sponsor", re.I)


#: "'.dm3' files can also be opened by ImageJ" does not mean the work used ImageJ.
_COULD_USE = re.compile(
    r"(?:can|could|may) (?:\w+ )?be (?:\w+ )?(?:opened|read|viewed|loaded|imported|performed|reconstructed|processed|analy[sz]ed|visuali[sz]ed)"
    r"|such as|which is used by", re.I
)
_NEGATED = re.compile(r"\b(?:without|w/o|wo|non)[\s_-]+$", re.I)
#: In READMEs and forms: examples in brackets, numbered references, and the lab's consumables.
_ASIDES = re.compile(
    r"\((?:e\.g\.|for example|for instance)[^()]*\)|\be\.g\.,?[^.;)\n]*|^[ \t]*\[\d{1,3}\] [^\n]*"
    r"|\b(?:silver|gold|carbon|copper|nickel|platinum|alumini?um|Ag|Au|Cu|Pt|Al|Ni)[\s-]"
    r"(?:coated|epoxy|paste|paint|wires?|tapes?|(?:TEM )?grids?|stubs?|pans?|crucibles?|holders?)\b",
    re.I | re.M,
)


def _means_something_else(term: _Term, match: "re.Match[str]", text: str, context: str) -> bool:
    word = match.group(0)
    names = (word, word.rstrip("s"), word.lower(), word.lower().rstrip("s"))
    start, end = match.span()
    if _NEGATED.search(text[max(0, start - 12):start]):
        return True
    if term.field == "facilities" and _FUNDING.search(text[max(0, start - 160):end + 80]):
        return True
    needed = next((term.needs[name] for name in names if name in term.needs), None)
    if needed and not needed.search(context.replace(word, " ")):
        return True
    phrase = next((term.not_in[name] for name in names if name in term.not_in), None)
    left = max(0, start - 80)
    return bool(phrase) and any(
        left + other.start() <= start and end <= left + other.end() for other in phrase.finditer(text[left:end + 80])
    )


def _only_could_use(match: "re.Match[str]", text: str) -> bool:
    sentence = re.split(r"[.;]\s", text[max(0, match.start() - 120):match.start()])[-1]
    return bool(_COULD_USE.search(sentence))


def _match_terms(text: str, context: str, notes: bool = False):
    for term in _terms():
        for match in term.pattern.finditer(text):
            if _means_something_else(term, match, text, context):
                continue
            if notes and term.field == "software" and _only_could_use(match, text):
                continue
            if notes and term.field == "data_types":
                continue  # a README names the pseudopotentials it used; only the files show they are here
            yield term, match
            break


def _alloy_elements(value: str) -> List[str]:
    return vocabulary()["alloys"].get(value, {}).get("elements", [])


def _read_text(source: Source, context: str, add: Any) -> None:
    text, where = source.text, source.where
    readable, notes = formulas.masked(text), source.kind == "notes"
    if notes:
        readable = _ASIDES.sub(formulas.blank, readable)
    for term, match in _match_terms(readable, context, notes):
        quote = _evidence(text, match.start(), match.end())
        add(term.field, term.value, "stated", quote, where, match.group(0))
        for symbol in _alloy_elements(term.value) if term.field == "materials" else ():
            add("elements", symbol, "inferred", f"{match.group(0)} contains {symbol}", where)
    # "indium tin oxide" is one compound, not tin oxide: read it, then hide it from the rest.
    remaining = readable
    for formula, pattern in _compounds():
        match = pattern.search(remaining)
        if match:
            remaining = pattern.sub(lambda m: "#" * len(m.group(0)), remaining)
            _add_compound(formula, "stated", _evidence(text, match.start(), match.end()), where, add)
    for mention in formulas.mentions(readable):
        at = re.search(r"(?<![A-Za-z0-9])" + re.escape(mention.text) + r"(?![A-Za-z0-9])", readable)
        quote = _evidence(text, *at.span()) if at else mention.text
        for symbol in mention.elements:
            add("elements", symbol, "stated", quote, where)
        if mention.formula:
            _add_compound(mention.formula, "stated", quote, where, add, mention.exact)


def _add_compound(formula: str, basis: str, evidence: str, where: str, add: Any, exact: bool = True) -> None:
    formula = formulas.canonical(formula)
    if exact:
        add("materials", formula, basis, evidence, where)
    for symbol in formulas.formula_elements(formula) or ():
        add("elements", symbol, basis, evidence, where)
    system = formulas.chemical_system(formula)
    if system:
        add("chemical_systems", system, basis, evidence, where)
    kind = formulas.compound_class(formula)
    if kind:
        add("material_classes", kind, "inferred", f"{formula} is {'an' if kind[0] in 'aeiou' else 'a'} {kind}", where)


def _read_names(source: Source, context: str, add: Any) -> None:
    files = vocabulary()["files"]
    # "geom_train.pt" is the training data, not a trained model.
    data_split = re.compile(r"(?:^|[\W_])(?:train|test|val|valid|validation|data|dataset)\.pth?$")
    names = source.text.splitlines()
    # "HfO_X" beside "HfO energies": the second is the same variable composition, not the compound HfO.
    variable = {m.formula for name in names for m in formulas.name_mentions(name) if not m.exact}
    for name in names:
        lower = name.lower().rstrip("/")
        extension = re.search(r"\.[a-z0-9]+$", lower)
        hint = files["names"].get(lower) or (extension and files["extensions"].get(extension.group(0)))
        if hint and not data_split.search(lower):
            add(hint[0], hint[1], "inferred", name, source.where)
        for term, match in _match_terms(_spaced(formulas.masked(formulas.plain(name))), context):
            add(term.field, term.value, "inferred", name, source.where, match.group(0))
            for symbol in _alloy_elements(term.value) if term.field == "materials" else ():
                add("elements", symbol, "inferred", name, source.where)
        for mention in formulas.name_mentions(name):
            if mention.formula:
                _add_compound(mention.formula, "inferred", name, source.where, add, mention.formula not in variable)
            for symbol in mention.elements:
                add("elements", symbol, "inferred", name, source.where)


def search_aliases(facts: Iterable[Fact]) -> List[str]:
    """Other names a scientist may type for these facts: ``XRD``, ``bandgap``, ``gallium nitride``, ``aluminum``.

    Only true synonyms, plus the narrower word when the record itself used it.
    """
    words, names = vocabulary(), []
    for fact in facts:
        if fact.field == "elements":
            names.append(formulas.NAME_BY_SYMBOL[fact.value].lower())
            continue
        names.append(fact.value)
        names.extend(words["fields"].get(fact.field, {}).get(fact.value, {}).get("synonyms", ()))
        if fact.found and fact.found.lower() != fact.value.lower():
            names.append(fact.found)
        if fact.field == "materials":
            names.extend(words["compounds"].get(fact.value, []))
            names.extend(words["alloys"].get(fact.value, {}).get("aliases", []))
    return list(dict.fromkeys(names))
