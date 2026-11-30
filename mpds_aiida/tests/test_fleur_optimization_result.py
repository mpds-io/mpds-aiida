"""Regression tests for extracting the selected FLEUR calculation's structure.

Run with ``pytest --confcutdir=mpds_aiida/tests -p aiida.tools.pytest_fixtures
mpds_aiida/tests/test_fleur_optimization_result.py`` to use current AiiDA fixtures
without the legacy fixtures in the repository's root conftest.py.
"""

import pytest
from aiida.common.links import LinkType
from aiida.orm import Int, StructureData, WorkChainNode
from plumpy import ProcessState

from mpds_aiida.workflows.fleur_base import MPDSFleurWorkChain


@pytest.fixture
def candidate(aiida_profile):
    """A GaAs lattice candidate before internal-coordinate relaxation."""
    structure = StructureData(
        cell=[[0, 2.825, 2.825], [2.825, 0, 2.825], [2.825, 2.825, 0]]
    )
    structure.append_atom(position=(0, 0, 0), symbols="Ga")
    structure.append_atom(position=(1.4, 1.4, 1.4), symbols="As")
    return structure.store()


@pytest.fixture
def wrapper(candidate):
    process = MPDSFleurWorkChain(
        inputs={"structure": candidate, "metadata": {"store_provenance": False}}
    )
    process.ctx.optimize = True
    yield process
    process.close()


def finished_process(*, inputs=None, outputs=None, exit_status=0):
    """Create a finished process with real AiiDA provenance links."""
    process = WorkChainNode()
    for label, node in (inputs or {}).items():
        process.base.links.add_incoming(
            node, link_type=LinkType.INPUT_WORK, link_label=label
        )
    process.store()
    for label, node in (outputs or {}).items():
        node.base.links.add_incoming(
            process, link_type=LinkType.RETURN, link_label=label
        )
    process.set_process_state(ProcessState.FINISHED)
    process.set_exit_status(exit_status)
    return process


def select_result(wrapper, calculator):
    wrapper.ctx.optimization = finished_process(
        outputs={"result_node_pk": Int(calculator.pk).store()}
    )


@pytest.mark.parametrize("calculator_type", ["relax", "scf"])
def test_selected_structure(wrapper, candidate, calculator_type):
    wrapper.ctx.calculator_type = calculator_type
    if calculator_type == "relax":
        relaxed = candidate.clone()
        relaxed.reset_sites_positions([[0, 0, 0], [1.4125, 1.4125, 1.4125]])
        relaxed.store()
        calculator = finished_process(
            inputs={"scf__structure": candidate},
            outputs={"optimized_structure": relaxed},
        )
        expected = relaxed
        assert calculator.inputs.scf.structure.pk == candidate.pk
        assert relaxed.sites[1].position != candidate.sites[1].position
    else:
        calculator = finished_process(inputs={"structure": candidate})
        expected = candidate
    select_result(wrapper, calculator)

    assert wrapper.inspect_optimization() is None
    assert wrapper.ctx.optimized_structure.pk == expected.pk
    assert wrapper.outputs["optimized_structure"].pk == expected.pk


def test_missing_relaxed_structure_does_not_return_input_candidate(wrapper, candidate):
    wrapper.ctx.calculator_type = "relax"
    calculator = finished_process(inputs={"scf__structure": candidate})
    select_result(wrapper, calculator)

    result = wrapper.inspect_optimization()

    assert result.status == 412
    assert "optimized_structure" not in wrapper.outputs
    assert "optimized_structure" not in wrapper.ctx


def test_failed_optimizer_remains_a_failure(wrapper):
    wrapper.ctx.calculator_type = "relax"
    wrapper.ctx.optimization = finished_process(exit_status=497)

    result = wrapper.inspect_optimization()

    assert result.status == 412
    assert "optimized_structure" not in wrapper.outputs


def test_skipped_optimization_returns_original_structure(wrapper, candidate):
    wrapper.ctx.optimize = False
    wrapper.ctx.optimized_structure = candidate

    assert wrapper.inspect_optimization() is None
    assert wrapper.outputs["optimized_structure"].pk == candidate.pk
