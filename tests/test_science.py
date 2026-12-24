"""Reading materials and chemistry out of text: what counts, and above all what does not."""

from __future__ import annotations

import pytest

from mdf.science import Source, extract, search_aliases
from mdf.science.extract import vocabulary
from mdf.science.formulas import chemical_system, compound_class, formula_elements, in_order, mentions, name_mentions


def elements(text):
    return " ".join(in_order(symbol for mention in mentions(text) for symbol in mention.elements))


def facts(text, kind="text"):
    return {(f.field, f.value): f for f in extract([Source("title", text, kind)])}


def values(text, field, kind="text"):
    return {value for name, value in facts(text, kind) if name == field}


@pytest.mark.parametrize(
    "text, expected",
    [
        ("High-throughput DFT calculations for Li3PS4", "Li P S"),
        ("MoS2-based transistors on Al2O3-SiO2", "O Al Si S Mo"),
        ("CdTe_0.5Se_0.5 and La1-xSrxMnO3", "O Mn Se Sr Cd Te La"),
        ("Fatigue of Ti-6Al-4V", "Al Ti V"),
        ("Al_Cr_Ni ternary", "Al Cr Ni"),
        ("Co-Nb-V Ternary System", "V Co Nb"),
        ("TiO₂ and Ga$_{2}$O$_{3}$", "O Ti Ga"),
        ("Self-diffusion in titanium", "Ti"),
    ],
)
def test_elements_in_prose(text, expected):
    assert elements(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "II–VI and III-V semiconductors",
        "SARS-CoV-2 spike protein",
        "SFC3 and OPV3 labels; samples V2, F1, C1",
        "AuNTs in BP",
        "The gold standard for lead-free solder, led by He and Ho",
        "https://doi.org/10.1/CuO.NiO data.CaF",
        "NASA and NIST DFT MD data at PBE level",
        "perovskite steel",
        "V_O vacancies and M_Cd sites",
        "Contract No. DE-AC02-05CH11231, CC BY-NC 4.0",
        "H1N1 in the Journal of Carbon Research",
        "Felix P. Lu, M. D. Ediger",
        "Contributors - Ye Li, MIT Libraries",
        "Fig S8: raft size",
    ],
)
def test_no_elements_in_lookalikes(text):
    assert elements(text) == ""


@pytest.mark.parametrize(
    "name, expected",
    [
        ("AlCoCrNi-2016Gheno.TDB", "Al Cr Co Ni"),
        ("CuBr_2.csv", "Cu Br"),
        ("CsPbBr2.625Cl0.375", "Cl Br Cs Pb"),
        ("Fig_2.csv", ""),
        ("CNO_run", ""),
        ("Phonon_lifetime_FCs", ""),
    ],
)
def test_elements_in_file_names(name, expected):
    assert " ".join(in_order(s for m in name_mentions(name) for s in m.elements)) == expected


def test_formula_facts():
    assert formula_elements("II") is None and formula_elements("Hello") is None
    assert compound_class("GaN") == "nitride" and compound_class("TiO2") == "oxide" and compound_class("SiC") == "carbide"
    assert compound_class("Ti-6Al-4V") is None and compound_class("CaCO3") is None
    assert chemical_system("PbSn") == chemical_system("Sn-37Pb") == "Pb-Sn"


def test_facts_carry_their_evidence_and_basis():
    found = facts("Band gaps of GaN by DFT")
    assert found["properties", "band gap"].basis == "stated"
    assert found["methods", "density functional theory"].evidence == "Band gaps of GaN by DFT"
    assert found["material_classes", "nitride"].basis == "inferred"


def test_quotes_keep_what_the_reader_skips():
    assert facts("Fig. S12 XRD/", "names")["methods", "X-ray diffraction"].evidence == "Fig. S12 XRD/"
    quote = facts("Contract No. DE-AC02-05CH11231. SiC fibers")["materials", "SiC"].evidence
    assert quote == "Contract No. DE-AC02-05CH11231. SiC fibers"


def test_stated_beats_inferred_and_the_first_source_is_quoted():
    sources = [Source("names", "XRD_data", "names"), Source("a", "XRD here"), Source("b", "X-ray diffraction")]
    fact = next(f for f in extract(sources) if f.value == "X-ray diffraction")
    assert (fact.basis, fact.source) == ("stated", "a")


@pytest.mark.parametrize(
    "text, field, value, expected",
    [
        ("AFM order in a magnet", "methods", "atomic force microscopy", False),
        ("AFM topography of the film", "methods", "atomic force microscopy", True),
        ("STEM education", "methods", "scanning transmission electron microscopy", False),
        ("HAADF STEM images", "methods", "scanning transmission electron microscopy", True),
        ("Grubbs Catalyst resin", "applications", "catalysis", False),
        ("catalysts for the hydrogen evolution reaction", "applications", "catalysis", True),
        ("Funded by Argonne National Laboratory", "facilities", "Argonne National Laboratory", False),
        ("Measured at Argonne National Laboratory", "facilities", "Argonne National Laboratory", True),
        ("indium tin oxide", "materials", "SnO2", False),
        ("tin oxide", "materials", "SnO2", True),
        ("KL-annealing schedule", "processing", "heat treatment", False),
    ],
)
def test_words_with_two_meanings(text, field, value, expected):
    assert (value in values(text, field)) is expected


def test_file_types_and_names():
    assert "CALPHAD" in values("cost507.tdb", "methods", "names")
    assert "VASP" in values("runs/\nPOSCAR", "software", "names")
    assert "scanning electron microscopy" in values("SEMImages", "methods", "names")
    assert all(f.basis == "inferred" for f in facts("XRD_data.csv\nTiO2/", "names").values())


def test_aliases_are_synonyms_not_narrower_words():
    aliases = search_aliases(extract([Source("t", "Bandgaps of GaN, and XRD of AK steel")]))
    assert {"band gap", "GaN", "gallium nitride", "X-ray diffraction", "gallium"} <= set(aliases)
    assert "stainless steel" not in aliases
    assert "stainless steel" in search_aliases(extract([Source("t", "a stainless steel")]))


def test_vocabulary_names_each_thing_once():
    for field, entries in vocabulary()["fields"].items():
        seen = [name for value, e in entries.items() for name in {value, *e["synonyms"], *e.get("narrower", ())}]
        assert len(seen) == len(set(seen)), (field, sorted({n for n in seen if seen.count(n) > 1}))
