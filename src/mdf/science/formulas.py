"""Chemical elements and formulas in prose and in file names.

Ported from the MDF website (``lib/elements.ts``), so both read a record the
same way. Only what is written counts: ``LiFePO4``, ``Ti-6Al-4V`` and
``titanium`` name elements; "perovskite" and "steel" do not.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, Iterable, List, NamedTuple, Optional

_TABLE = (
    "H Hydrogen,He Helium,Li Lithium,Be Beryllium,B Boron,C Carbon,N Nitrogen,O Oxygen,F Fluorine,Ne Neon,"
    "Na Sodium,Mg Magnesium,Al Aluminum,Si Silicon,P Phosphorus,S Sulfur,Cl Chlorine,Ar Argon,K Potassium,"
    "Ca Calcium,Sc Scandium,Ti Titanium,V Vanadium,Cr Chromium,Mn Manganese,Fe Iron,Co Cobalt,Ni Nickel,"
    "Cu Copper,Zn Zinc,Ga Gallium,Ge Germanium,As Arsenic,Se Selenium,Br Bromine,Kr Krypton,Rb Rubidium,"
    "Sr Strontium,Y Yttrium,Zr Zirconium,Nb Niobium,Mo Molybdenum,Tc Technetium,Ru Ruthenium,Rh Rhodium,"
    "Pd Palladium,Ag Silver,Cd Cadmium,In Indium,Sn Tin,Sb Antimony,Te Tellurium,I Iodine,Xe Xenon,"
    "Cs Cesium,Ba Barium,La Lanthanum,Ce Cerium,Pr Praseodymium,Nd Neodymium,Pm Promethium,Sm Samarium,"
    "Eu Europium,Gd Gadolinium,Tb Terbium,Dy Dysprosium,Ho Holmium,Er Erbium,Tm Thulium,Yb Ytterbium,"
    "Lu Lutetium,Hf Hafnium,Ta Tantalum,W Tungsten,Re Rhenium,Os Osmium,Ir Iridium,Pt Platinum,Au Gold,"
    "Hg Mercury,Tl Thallium,Pb Lead,Bi Bismuth,Po Polonium,At Astatine,Rn Radon,Fr Francium,Ra Radium,"
    "Ac Actinium,Th Thorium,Pa Protactinium,U Uranium,Np Neptunium,Pu Plutonium,Am Americium,Cm Curium,"
    "Bk Berkelium,Cf Californium,Es Einsteinium,Fm Fermium,Md Mendelevium,No Nobelium,Lr Lawrencium"
)
NAME_BY_SYMBOL: Dict[str, str] = dict(entry.split(" ") for entry in _TABLE.split(","))
ATOMIC_ORDER = {symbol: index for index, symbol in enumerate(NAME_BY_SYMBOL)}


class Mention(NamedTuple):
    """Elements named by one stretch of text. ``formula`` when it is a compound or alloy system."""

    text: str
    elements: List[str]
    formula: Optional[str] = None
    #: False for ``HfO_X``: the elements are right, but it is not the compound HfO.
    exact: bool = True


_AMBIGUOUS = {"Lead", "Tin", "Gold", "Silver", "Mercury", "Iron"}
_WORDS = [
    (r"\blead (?:halide|iodide|bromide|chloride|telluride|selenide|sulfide|titanate|zirconate|tin)", ["Pb"]),
    (r"\btin (?:oxide|dioxide|sulfide|selenide|telluride|halide|iodide|alloys?|whiskers?)\b", ["Sn"]),
    (r"\bgold\b(?! standard| open)", ["Au"]),
    (r"\bsilver\b", ["Ag"]),
    (r"\biron\b", ["Fe"]),
    (r"\baluminium\b", ["Al"]),
    (r"\b(?:graphene|graphite|graphitic|diamond|fullerenes?|carbon nanotubes?|CNTs?|MWCNTs?|SWCNTs?)\b", ["C"]),
    (r"\bboron nitride\b", ["B", "N"]),
    (r"\bsilica\b", ["O", "Si"]),
    (r"\balumina\b", ["O", "Al"]),
    (r"\bzirconia\b", ["O", "Zr"]),
    (r"\bceria\b", ["O", "Ce"]),
    (r"\btitania\b", ["O", "Ti"]),
    (r"\bsilicon carbide\b", ["C", "Si"]),
    (r"\b(?:inconel|nitinol)\b", ["Ni"]),
]
_WORDS_RE = [(re.compile(pattern, re.I), symbols) for pattern, symbols in _WORDS]
_NAMES_RE = re.compile(
    r"\b(" + "|".join(name for name in NAME_BY_SYMBOL.values() if name not in _AMBIGUOUS) + r")\b", re.I
)
_SYMBOL_BY_NAME = {name.lower(): symbol for symbol, name in NAME_BY_SYMBOL.items()}
_CAPITALS = {"BN", "WC", "VN", "UN", "UC", "KOH", "CO", "HF"}
_NOT = set(
    "In As At No He Be Am Os Co Ho Hs Pa Np Es Cs Pm Po La Ne Ar Ra Th Er Md Fm Cm Lr Ac Re Pr "
    "FCs SCs PCs ROIs CoV His CsV IPy NaN HeLa PoS CoP NoSe SiP InC BaSe CaSe PaSs CoOp".split()
)
_ROMAN = re.compile(r"[IVX]+")
_ALONE = set(
    "Li Na Mg Al Si Ca Sc Ti Cr Mn Fe Ni Cu Zn Ga Ge Se Sr Zr Nb Mo Ru Rh Pd Ag Cd Sn Sb Te Ba Ce Nd Sm Eu Gd "
    "Tb Dy Yb Lu Hf Ta Ir Pt Au Pb Bi".split()
)
_PART = re.compile(r"([A-Z][a-z]?)([xyzδ]|\d*\.?\d*(?:[-+−][xyzδ])*)")
_SUBSCRIPTS = str.maketrans("₀₁₂₃₄₅₆₇₈₉₊₋‐‑–—", "0123456789+-----")


#: Licences, grant numbers, virus strains, people, figure labels and journal names that read like chemistry.
_NOT_ABOUT_THE_DATA = re.compile(
    r"\bCC[- ]BY(?:-[A-Z]{2})*\b|\bBY-(?:NC|SA|ND)(?:-[A-Z]{2})*\b|\bDE-[A-Z]{2}[\w-]*\d{2,}\w*|\bH\d{1,2}N\d{1,2}\b"
    r"|\b[A-Z]\. ?[A-Z][a-z](?=,|;|\.| and\b)"  # "Felix P. Lu, M. D. Ediger"
    r"|(?<=[a-z] )(?<![a-z]{6} )(?:Li|Lu|Ni|Ta|Mo|Ba)(?=,\s+[A-Z][A-Za-z]+ [A-Z])"  # "Ye Li, MIT Libraries"
    r"|\b(?:Fig(?:ure)?s?|Tables?|Tbl)\.? ?S\d+(?:-S\d+)?"
    r"|\b(?:KL|[Ss]imulated)[- ]anneal\w*"
    r"|\b(?:Journal|J\.) of(?: (?:the |and |of )?[A-Z][a-z]+)+"
    r"|(?:https?://|www\.)[^\s<>)\]]+"
    r"|\b[A-Z]{2} \d{5}(?:-\d{4})?\b|(?<=\d )SP\d\b|\bSC\d{2}\b"  # "Boulder CO 80305", "Version 4.2 SP1", "our SC21 submission"
    r"|(?<=[a-z] )(?:Li|Lu|Ni|Ta|Mo|Ba)(?=[\s\d,*]*\d{4}-\d{4}-\d{4})"  # "Zhi Li 4 0000-0002-…", an ORCID
    r"|\b[A-Z][A-Za-z0-9]*[a-z0-9]-type\b"  # "CaAl2Si2-type structure" is another compound's structure
    r"|(?<=[a-z0-9O])[PRIFC]-(?:[1346]\d?)[mncabd1]{1,3}(?![A-Za-z0-9])"  # "Ti6OP-31c": a space group
)

_GAS = r"(?:N2|Ar|He|nitrogen|argon|helium)"
#: What the work was done with or in, not what it is about.
_TOOLS = re.compile(  # A space here matches any white space: READMEs wrap their lines.
    (r"\bsoldering irons?\b|\b(?i:liquid) " + _GAS + r"\b"
    r"|\b" + _GAS + r"[ -](?:gas|purged?|filled|flow|atmosphere|environment|glove ?box|ambient|blanket|stream|sputter\w*)\b"
    r"|\b(?:under|in) (?:(?:an?|the|flowing|dry|pure|inert) )*" + _GAS + r"(?=\s*(?:[.,;)]|$|(?:at|for|during)\b))"
    r"|\b(?:CO2|He-?Ne|Nd:?-?YAG|Ti:? ?-?sapphire|ArF|KrF|argon(?:[ -]ion)?) lasers?\b"
    r"|\b(?:Cu|Mo|Al|Ag|Co|Cr|Mg)[ -]?K[ -]?(?:α|alpha)\w*"
    r"|\bcalibrat\w+(?: \w+){0,3} (?:from|using|with|against) [A-Z]\w+|\b(?:CeO2|LaB6) (?:calibra\w+|standard)").replace(" ", r"\s"),
    re.I,
)


def plain(text: str) -> str:
    """Subscripts to digits, every dash to ``-``, simple markup and accents-as-ligatures removed."""
    text = re.sub(r"</?(?:sub|sup|i|b|em)>|\$_\{?([\d.xy-]+)\}?\$", lambda m: m.group(1) or "", text)
    text = re.sub(r"_\{([^{}]{1,6})\}", r"\1", text)
    text = re.sub(r"(?<=[A-Za-z])_(?=\d{1,2}(?:\.\d+)?(?:[A-Z\s)]|$))", "", text)
    return unicodedata.normalize("NFKC", text.translate(_SUBSCRIPTS))


def masked(text: str) -> str:
    """``text`` with the lookalikes blanked, every other character where it was, so quotes can use the original."""
    text = _TOOLS.sub(blank, _NOT_ABOUT_THE_DATA.sub(blank, text))
    return re.sub(r"\bHF\b", blank, text) if "hartree" in text.lower() else text


def blank(match: "re.Match[str]") -> str:
    return " " * len(match.group(0))


def formula_elements(word: str) -> Optional[List[str]]:
    """The elements of one formula written without spaces, or None when it is not one."""
    text = re.sub(r"_(?=[\d{xyz])", "", word)
    text = re.sub(r"[()\[\]{}]", "", text)
    text = re.sub(r"\d*[+−-]$", "", text)
    if not text or text[0].isdigit() or _ROMAN.fullmatch(text):
        return None
    found: List[str] = []
    at = 0
    while at < len(text):
        if text[at] in ",·":
            at += 1
            continue
        match = _PART.match(text, at)
        if not match:
            return None
        symbol = match.group(1)
        if symbol in ATOMIC_ORDER:
            found.append(symbol)
            at = match.end()
        elif len(symbol) == 2 and symbol[0] in ATOMIC_ORDER and symbol[1] in "xyz":
            found.append(symbol[0])
            at += 2
        else:
            return None
    return list(dict.fromkeys(found)) or None


def _reads_as_formula(word: str, elements: List[str]) -> bool:
    if word in _NOT:
        return False
    has_digit = any(ch.isdigit() for ch in word)
    has_lower = bool(re.search(r"[a-wδ]", word))
    if re.fullmatch(r"[A-Z]{3,}[A-Z][a-z]", word):
        return False  # "PVPLi": a polymer's initials and its salt
    if len(elements) == 1:
        if word in _ALONE or re.fullmatch(r"[HNO]2|O3|Cl2|C60|C70|S8", word):
            return True
        return has_digit and has_lower and re.sub(r"[\d.]+$", "", word) in _ALONE
    if not has_lower:
        if word in _CAPITALS:
            return True
        return has_digit and bool(re.fullmatch(r"[A-Z]\d{0,2}[A-Z]\d{0,2}|C\d{0,3}H\d{1,3}[NOFS]?\d{0,2}", word))
    return True


#: "Cu07" lost its decimal point, "VN01" is a sample label, "Fe0" is no iron: the numbers are not a composition.
_ZERO = re.compile(r"(?<=[A-Za-z])0(?!\.)")


def _compound(text: str, elements: List[str], exact: bool = True) -> List[Mention]:
    """A formula of several elements as a mention, trusting only as much of it as its numbers allow."""
    symbols = re.findall(r"[A-Z][a-z]?", text)
    if not re.search(r"\d|-", text) and len(symbols) > len(set(symbols)) and not {"C", "H", "O"} & set(symbols):
        return [Mention(text, elements)]  # "RuPtCoPt": a stack of layers
    if not _ZERO.search(text):
        return [Mention(text, elements, text if len(elements) > 1 else None, exact)]
    if not re.search(r"[a-z]", text):
        return []
    at_end = re.search(r"[A-Za-z]0\d*$", text)  # "KNb03" is KNbO3 mistyped: the system would lack oxygen
    return [Mention(text, elements, None if at_end or len(elements) < 2 else text, False)]


def mentions(text: str) -> List[Mention]:
    """Every place ``text`` names elements, in order of kind: names, then formulas."""
    if not text:
        return []
    text = masked(plain(text))
    found = [Mention(m.group(0), [_SYMBOL_BY_NAME[m.group(1).lower()]]) for m in _NAMES_RE.finditer(text)]
    for pattern, symbols in _WORDS_RE:
        match = pattern.search(text)
        if match:
            found.append(Mention(match.group(0), symbols))
    prose = re.sub(r"https?://\S+|\S+\.[a-z]{2,4}\b", " ", text, flags=re.I)
    prose = re.sub(r"\([IVX]+\)", " ", prose)
    for raw in re.split(r"[\s/;:\"“”‘’'|=]+", prose):
        found.extend(_word(re.sub(r"^[^A-Za-z0-9(\[]+|[^A-Za-z0-9)\]+δ]+$", "", raw)))
    return found


def _word(word: str) -> List[Mention]:
    if not re.search(r"[A-Z]", word) or len(word) > 60:
        return []
    whole = re.sub(r"^\((.*)\)$", r"\1", word)
    if whole.count("(") != whole.count(")"):
        whole = whole.strip("()")
    direct = formula_elements(whole)
    if direct and _reads_as_formula(whole, direct):
        return _compound(whole, direct)
    pieces = [p for p in re.split(r"[-,_]" if re.search(r"_[^_]*_", whole) else r"[-,]", whole) if p]
    if len(pieces) < 2:
        return []
    if len(pieces) == 2 and re.fullmatch(r"[OPT][1-3]", pieces[0]) and len(formula_elements(pieces[1]) or ()) > 1:
        return _word(pieces[1])  # "O3-NaxCrO2": a stacking label
    bare = [re.sub(r"^\d+(?:\.\d+)?", "", piece) for piece in pieces]
    parsed = []
    for piece in bare:
        letter = piece in ("V", "I") and any(not _ROMAN.fullmatch(other) for other in bare)
        parsed.append([piece] if letter else formula_elements(piece))
    # "P3-NaxCrO2" is a phase label and "BP-MoS2" black phosphorus: not systems.
    label = any(len(p) > 1 and not re.search(r"[a-z]", p) and not _reads_as_formula(p, e or []) for p, e in zip(bare, parsed))
    system = all(parsed) and not label and any(len(p) > 1 and p not in _NOT for p in bare)
    if system:
        elements = list(dict.fromkeys(symbol for part in parsed for symbol in part))
        return _compound(whole, elements)
    variable = "_" in whole and len(pieces) > 2  # "EDM_Ta_tot": a lone symbol in a variable name is not an element
    return [
        mention
        for piece, part in zip(bare, parsed)
        if part and _reads_as_formula(piece, part) and not (variable and len(part) == 1)
        for mention in _compound(piece, part)
    ]


def name_mentions(name: str) -> List[Mention]:
    """Formulas in a file or folder name. Stricter than prose: names are full of labels.

    A piece counts only as a formula of two or more elements with at least one
    two-letter symbol (``AlCoCrNi``, ``CuBr``), or as an element's full name.
    """
    found = []
    # "Ti3O_18" is Ti3O, number 18; "MoS_2" is MoS2.
    name = re.sub(r"(?<![A-Za-z0-9])((?:[A-Z][a-z]?\d*)*[A-Z][a-z]?\d+(?:[A-Z][a-z]?)*)_(?=\d)", r"\1 ", name)
    stem = re.sub(r"\.[A-Za-z][A-Za-z0-9]{0,6}$", "", masked(plain(name.rstrip("/"))))
    pieces = re.split(r"[\s_()\[\],+-]+|\.(?!\d)", stem)
    for piece, following in zip(pieces, pieces[1:] + [""]):
        elements = formula_elements(piece)
        if elements and len(elements) > 1 and _reads_as_formula(piece, elements):
            symbols = re.findall(r"[A-Z][a-z]?", piece)
            if any(len(symbol) == 2 for symbol in symbols):
                found.extend(_compound(piece, elements, exact=following not in ("X", "x")))
        elif piece.lower() in _SYMBOL_BY_NAME and piece.capitalize() not in _AMBIGUOUS:
            found.append(Mention(piece, [_SYMBOL_BY_NAME[piece.lower()]]))
    return found


def canonical(formula: str) -> str:
    """One spelling per compound: ``La(3)Ni(2)O(7)`` and ``[WCl5]2`` lose brackets that only decorate."""
    formula = re.sub(r"^\[([^\[\]]*)\]\d*[+-]?$", r"\1", formula)
    formula = re.sub(r"\((\d+(?:\.\d+)?)\)", r"\1", formula)
    return re.sub(r"(?<=[A-Za-z0-9])_(?=[A-Z])", "-", formula).replace("_", "")


def chemical_system(formula: str) -> Optional[str]:
    """The elements alone, in alphabetical order: ``PbSn`` and ``Sn-37Pb`` are both ``Pb-Sn``."""
    found = []
    for piece in re.split(r"[-,]", formula):
        found.extend(formula_elements(re.sub(r"^\d+(?:\.\d+)?", "", piece)) or ([piece] if piece in ("V", "I") else []))
    symbols = sorted(set(found))
    return "-".join(symbols) if 2 <= len(symbols) <= 8 else None


def in_order(symbols: Iterable[str]) -> List[str]:
    return sorted(set(symbols), key=ATOMIC_ORDER.__getitem__)


#: Compound classes that follow from a formula by definition, tested in this order.
_ANIONS = [
    ("oxide", {"O"}), ("nitride", {"N"}), ("carbide", {"C"}), ("boride", {"B"}), ("sulfide", {"S"}),
    ("selenide", {"Se"}), ("telluride", {"Te"}), ("halide", {"F", "Cl", "Br", "I"}),
]
_NONMETALS = {"H", "He", "B", "C", "N", "O", "F", "Ne", "Si", "P", "S", "Cl", "Ar", "Se", "Br", "Kr", "I", "Xe", "At", "Rn", "As", "Te", "Ge"}


def compound_class(formula: str) -> Optional[str]:
    """``TiO2`` is an oxide, ``GaN`` a nitride. Only for simple binary-anion compounds, else None."""
    elements = formula_elements(formula)
    if not elements or "-" in formula or len(elements) > 5:
        return None
    metals = [e for e in elements if e not in _NONMETALS]
    others = {e for e in elements if e in _NONMETALS}
    if formula in ("SiC", "B4C"):
        return "carbide"
    if formula in ("Si3N4", "BN"):
        return "nitride"
    if formula in ("SiO2", "GeO2"):
        return "oxide"
    # The anion is written last; a leading one ("CoCrN2") still has to end the formula.
    last = [m for m in re.findall(r"[A-Z][a-z]?", re.sub(r"[()\[\]]", "", formula))][-1]
    for name, anions in _ANIONS:
        if others == {last} and last in anions and metals:
            return name
    return None
