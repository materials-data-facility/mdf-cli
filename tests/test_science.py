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
        "Contributors - Ye Li, \n\n   MIT Libraries",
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


@pytest.mark.parametrize(
    "text",
    [
        "Activation: thermal (soldering iron)",
        "incubated in an oven in an N2 environment",
        "dried with nitrogen gas and stored under argon.",
        "cut with a CO2 laser; Cu K-alpha source",
        "http://neon.materials.cmu.edu/rollett",
        "325 Broadway, Boulder CO 80305",
        "Oxford AZtec software Version 4.2 SP1",
        "VN01: vinyl-nitrile foam",
        "CaAl2Si2-type structure",
        "PVPLi: Poly(vinylphosphonic acid salt)",
        "Hartree Fock (HF) orbitals",
        "EDM_CHDEN_tot EDM_Ta_tot",
        "our SC21 submission",
        "Zhi Li 4 0000-0002-1825-0097",
    ],
)
def test_tools_places_and_labels_are_not_the_material(text):
    assert elements(text) == ""


@pytest.mark.parametrize(
    "text",
    ["secured with silver epoxy", "held with a copper\nwire", "resin storage (e.g., air, N2)", "[2] Growth of GaN, 2019"],
)
def test_asides_count_in_the_record_but_not_in_notes(text):
    assert values(text, "elements") and not values(text, "elements", "notes")


@pytest.mark.parametrize(
    "name, materials, elements_",
    [
        ("In2Cu07Ag03Se4_w3.xye", set(), {"In", "Cu", "Ag", "Se"}),
        ("KNb03.eps", set(), {"K", "Nb"}),
        ("RuPtCoPt.dat", set(), {"Ru", "Pt", "Co"}),
        ("HfO_X/\nHfO energies.png", set(), {"Hf", "O"}),
        ("Ti6OP-31c", {"Ti6O"}, {"Ti", "O"}),
        ("Ti3O_18", {"Ti3O"}, {"Ti", "O"}),
        ("MoS_2", {"MoS2"}, {"Mo", "S"}),
    ],
)
def test_labels_do_not_become_compounds(name, materials, elements_):
    assert values(name, "materials", "names") == materials
    assert values(name, "elements", "names") == elements_


def test_stacking_labels_are_left_off():
    assert values("O3-NaCrO2 calculations", "materials") == {"NaCrO2"}


@pytest.mark.parametrize(
    "text, field, value",
    [
        ("'.dm3' files can also be opened by ImageJ and Fiji", "software", "ImageJ"),
        ("read with free codes such as MTEX", "software", "MTEX"),
        ("parsing for statistics or machine learning workflows", "methods", "machine learning"),
        ("a 10 mm diameter glass test tube", "material_classes", "glass"),
        ("views of the polymer mounting material", "material_classes", "polymer"),
        ("the spin-coating speeds", "applications", "coating"),
        ("first column is binding energy", "properties", "binding energy"),
        ("Lattice parameters are given in Angstrom", "properties", "crystal structure"),
        ("Dielectric cutoff 25 Ry", "properties", "dielectric constant"),
        ("Yield_Stress_SEM, the standard error in the mean of surface stress", "methods", "scanning electron microscopy"),
        ("LIG on polyimide without encapsulation of the drug", "applications", "drug delivery"),
        ("Toolboxes: statistics and machine learning", "methods", "machine learning"),
        ("one composite DataFrame", "material_classes", "composite"),
        ("figures with magnetic textures", "properties", "texture"),
        ("the pseudopotentials are the PBE.54 set", "data_types", "pseudopotentials"),
        ("carbon at a tetrahedral transition state", "properties", "reaction kinetics"),
        ("a freestanding nanoparticle membrane for gas exchange", "applications", "membrane"),
    ],
)
def test_naming_a_thing_is_not_using_it(text, field, value):
    assert value not in values(text, field, "notes")


def test_software_that_was_used_still_counts():
    text = "The .dm4 files can be read with py4DSTEM. Disks were found using py4DSTEM."
    assert values(text, "software", "notes") == {"py4DSTEM"}


def test_a_word_supports_only_what_it_says():
    assert values("a single oxygen vacancy", "properties") == {"point defects"}
    assert values("tensile strength of rods", "properties") == {"tensile strength"}
    assert "pseudopotentials" in values("pseudopotentials/", "data_types", "names")
    assert "properties" not in {field for field, _ in facts("pseudopotentials/", "names")}


def test_quotes_show_the_symbol_itself():
    assert facts("Title: alloys made in 2020, a long line of text before Ti")["elements", "Ti"].evidence.endswith("Ti")


def test_file_types_and_names():
    assert not facts("QP_20Ton_wo fracture\ngeom_multifrag_train.pt\nFigure3d.ibw\nWang-JAlloyCompd-586.pdf", "names")
    assert "trained models" in values("best.pt", "data_types", "names")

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
