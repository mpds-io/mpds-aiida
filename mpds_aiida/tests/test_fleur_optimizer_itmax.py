"""Regression coverage for the FLEUR lattice optimizer iteration limit."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mpds_aiida.workflows.fleur_base import MPDSFleurWorkChain


@pytest.mark.parametrize(
    ("options", "override", "expected"),
    [({"itmax": 300}, {}, 300), ({}, {}, 100), ({"itmax": 300}, {"itmax": 50}, 50)],
)
def test_optimizer_receives_iteration_limit(aiida_profile, options, override, expected):
    workchain = Mock(spec=MPDSFleurWorkChain)
    workchain.ctx = SimpleNamespace(
        optimize=True,
        calculator_type="scf",
        optimizer_name="CG",
        config={"options": options, "default": {"scf": {}}, **override},
        codes={"fleur": "fleur@test", "inpgen": "inpgen@test"},
        structure=Mock(),
        initial_parameters=[4.27],
        phase_label="Cu2O/224",
    )

    MPDSFleurWorkChain.run_optimization(workchain)

    assert workchain.submit.call_args.kwargs["itmax"].value == expected
