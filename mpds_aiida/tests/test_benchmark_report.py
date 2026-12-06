"""Unit tests for BenchmarkReport serialization."""

import json
from mpds_aiida.benchmark.report import BenchmarkReport


def test_report_creation():
    r = BenchmarkReport(formula="MgO", sg=225, engine="pcrystal")
    assert r.formula == "MgO"
    assert r.sg == 225
    assert r.engine == "pcrystal"
    assert r.status == "pending"
    assert r.scf_cycles == []
    assert r.phonon_modes_gamma == []


def test_report_with_data():
    r = BenchmarkReport(
        formula="SrTiO3",
        sg=221,
        engine="pcrystal",
        engine_version="23 1.0.1",
        wall_time_s=2530.0,
        scf_cycles=[11, 8, 5],
        total_energy_ev=-30086.09,
        phonon_modes_gamma=[0.0, 143.6, 252.8],
        elastic_constants={"bulk_modulus": 204.14, "shear_modulus": 133.44},
        status="finished",
        workchain_pk=217,
    )
    assert r.total_energy_ev == -30086.09
    assert len(r.phonon_modes_gamma) == 3
    assert r.elastic_constants["bulk_modulus"] == 204.14


def test_report_to_json():
    r = BenchmarkReport(formula="MgO", sg=225, engine="fleur", status="finished")
    s = r.to_json()
    d = json.loads(s)
    assert d["formula"] == "MgO"
    assert d["sg"] == 225
    assert d["engine"] == "fleur"
    assert d["status"] == "finished"


def test_report_from_json():
    original = BenchmarkReport(
        formula="MgO", sg=225, engine="pcrystal", wall_time_s=27.0,
        scf_cycles=[15], total_energy_ev=-7492.02, status="finished"
    )
    s = original.to_json()
    restored = BenchmarkReport.from_json(s)
    assert restored.formula == "MgO"
    assert restored.sg == 225
    assert restored.engine == "pcrystal"
    assert restored.wall_time_s == 27.0
    assert restored.scf_cycles == [15]
    assert restored.total_energy_ev == -7492.02
    assert restored.status == "finished"


def test_report_from_dict_partial():
    d = {"formula": "MgO", "sg": 225, "engine": "pcrystal", "unknown_field": "x"}
    r = BenchmarkReport.from_dict(d)
    assert r.formula == "MgO"
    assert r.sg == 225
    assert not hasattr(r, "unknown_field")