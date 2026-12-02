from importlib import import_module
from pathlib import PurePosixPath
from types import SimpleNamespace as NS

import pytest
from ase import Atoms
from ase.build import bulk
from ase.cell import Cell

from mpds_aiida import structure_utils

pytest.importorskip("aiida_abacus")
base = import_module("mpds_aiida.workflows.abacus_base")


@pytest.mark.parametrize(
    "formula,expected",
    [("Ca4O12Ti4", True), ("Ca4O11Ti4", False), ("Ca8O24Ti8", True), ("CaTiO3", True)],
)
def test_actual_composition(formula, expected):
    assert structure_utils.matches_composition(Atoms(formula), "CaTiO3") is expected


@pytest.mark.parametrize("phonons,expected", [(False, True), (True, False)])
def test_scf_decision_preserves_phonons_without_relaxation(phonons, expected):
    process = NS(ctx=NS(calculation="scf", need_phonons=phonons, optimize=False))
    assert base.MPDSAbacusWorkChain.need_scf(process) is expected


@pytest.mark.parametrize(
    "finished,log,error",
    [
        (False, "#SCF IS CONVERGED#", "ERROR_SCF_FAILED"),
        (True, "not converged", "ERROR_SCF_NOT_CONVERGED"),
        (True, "#SCF IS CONVERGED#", None),
    ],
)
def test_scf_inspection(monkeypatch, finished, log, error):
    monkeypatch.setattr(base, "read_scf_log", lambda calc: log)
    misc = NS(creator=object())
    outputs = []
    process = NS(
        ctx=NS(scf=NS(is_finished_ok=finished, outputs=NS(misc=misc))),
        exit_codes=base.MPDSAbacusWorkChain.exit_codes,
        out=lambda key, value: outputs.append((key, value)),
        report=lambda msg: None,
    )
    result = base.MPDSAbacusWorkChain.inspect_scf(process)
    if error:
        assert result == getattr(process.exit_codes, error)
        assert outputs == []
    else:
        assert result is None
        assert outputs == [("output_scf", misc)]


@pytest.mark.parametrize(
    ("directory", "log", "converged"),
    [
        (".", "Relaxation is converged!", True),
        ("OUT.aiida", "Relaxation converged in 8 step(s).", True),
        (".", "Relaxation is not converged after reaching relax_nmax!", False),
        (".", "New cell symmetry cannot preserve the existing k-star.", False),
        (".", "Relaxation is converged!\nABACUS v3.11.0\n", False),
        (".", None, False),
    ],
)
def test_optimization_requires_convergence_in_final_log(directory, log, converged):
    folder = PurePosixPath(directory)
    filename = "running_cell-relax.log"

    def read_log(path):
        assert path == str(folder / filename)
        return log

    repository = NS(
        walk=lambda: [(folder, [], [filename] if log is not None else [])],
        get_object_content=read_log,
    )
    structure = NS(creator=NS(outputs=NS(retrieved=NS(base=NS(repository=repository)))))
    outputs = {}
    process = NS(
        ctx=NS(
            optimize=True,
            calculation="cell-relax",
            optimization=NS(is_finished_ok=True, outputs=NS(structure=structure)),
        ),
        exit_codes=base.MPDSAbacusWorkChain.exit_codes,
        out=outputs.__setitem__,
        report=lambda message: None,
    )

    result = base.MPDSAbacusWorkChain.inspect_optimization(process)

    if converged:
        assert result is None
        assert process.ctx.optimized_structure is structure
        assert outputs == {"optimized_structure": structure}
    else:
        assert result == process.exit_codes.ERROR_OPTIMIZATION_FAILED
        assert not hasattr(process.ctx, "optimized_structure")
        assert not outputs


def test_scf_submission_uses_base_builder(monkeypatch, tmp_path):
    from aiida import orm
    from aiida.manage import get_manager
    from aiida.storage.sqlite_temp import SqliteTempBackend

    backend = SqliteTempBackend(SqliteTempBackend.create_profile())
    monkeypatch.setattr(get_manager(), "get_profile_storage", lambda: backend)
    try:
        structure = orm.StructureData(cell=[[5, 0, 0], [0, 5, 0], [0, 0, 5]])
        structure.append_atom(position=[0, 0, 0], symbols="Si")
        computer = orm.Computer(
            label="test",
            hostname="localhost",
            transport_type="core.local",
            scheduler_type="core.direct",
            workdir="/tmp/test",
        ).store()
        code = orm.InstalledCode(computer=computer, filepath_executable="/bin/true")
        monkeypatch.setattr(base, "load_code", lambda label: code)
        from aiida_pseudo.groups.family import PseudoPotentialFamily

        PseudoPotentialFamily(label="test-family").store()
        submitted = []
        process = NS(
            ctx=NS(
                structure=structure,
                phase_label="Si",
                codes={"abacus": "abacus@yascheduler"},
                options_run={
                    "resources": {"num_machines": 1, "num_mpiprocs_per_machine": 1}
                },
                config={
                    "options": {"pseudo_family": "test-family", "kpoints": [2, 2, 2]},
                    "default": {"scf": {"input": {"ecutwfc": 100}}},
                },
            ),
            submit=lambda builder: submitted.append(builder) or NS(pk=1),
        )
        base.MPDSAbacusWorkChain.run_scf(process)
        assert len(submitted) == 1
        builder = submitted[0]
        assert builder.abacus.structure is structure
        assert builder.abacus.parameters.get_dict()["input"]["calculation"] == "scf"
        assert builder.kpoints.get_kpoints_mesh()[0] == [2, 2, 2]
        assert builder.abacus.settings.get_dict()["flat_output"] is True
        assert builder.pseudo_family.value == "test-family"
        assert base.AbacusBaseWorkChain.spec().inputs.validate(dict(builder)) is None
    finally:
        backend.close()


@pytest.mark.parametrize("valid", [False, True])
def test_geometry_filters_before_selecting(monkeypatch, valid):
    from mpds_aiida.workflows import abacus_mpds as module

    wrong = Atoms("Ca4O11Ti4", cell=[5, 5, 5])
    right = Atoms("Ca8O24Ti8", cell=[10, 10, 10])
    structures = [wrong, right] if valid else [wrong]
    client = NS(
        get_data=lambda *args, **kwargs: structures,
        compile_crystal=lambda line, **kwargs: line,
    )
    monkeypatch.setenv("MPDS_KEY", "test")
    monkeypatch.setattr(structure_utils, "MPDSDataRetrieval", lambda **kwargs: client)
    monkeypatch.setattr(structure_utils, "DataFactory", lambda name: lambda ase: ase)
    process = NS(
        inputs=NS(mpds_query=NS(get_dict=lambda: {"formulae": "CaTiO3", "sgs": 62})),
        exit_codes=module.MPDSAbacusStructureWorkChain.exit_codes,
        report=lambda message: None,
    )
    result = module.MPDSAbacusStructureWorkChain.get_geometry(process)
    if valid:
        assert result is right
    else:
        assert result == process.exit_codes.ERROR_COMPOSITION_MISMATCH


@pytest.mark.parametrize(
    "crystal,override,expected",
    [
        ("fcc", False, "general"),
        ("hcp", False, "hexagonal"),
        ("trigonal", False, "hexagonal"),
        ("hcp", True, "custom"),
    ],
)
def test_phonon_supercell_selection(monkeypatch, crystal, override, expected):
    matrices = {
        "general": [[1, 1, 0], [-1, 1, 0], [0, 0, 2]],
        "hexagonal": [[2, 0, 0], [0, 2, 0], [0, 0, 2]],
        "custom": [[3, 0, 0], [0, 3, 0], [0, 0, 1]],
    }
    parameters = {
        "supercell_matrix": matrices["custom" if override else "general"],
        "hexagonal_supercell_matrix": matrices["hexagonal"],
    }
    overrides = (
        {
            "calculations": {
                "phonons": {"parameters": {"supercell_matrix": matrices["custom"]}}
            }
        }
        if override
        else {}
    )
    atoms = (
        Atoms("Ti", cell=Cell.fromcellpar([3, 3, 3, 75, 75, 75]), pbc=True)
        if crystal == "trigonal"
        else bulk("Ti", crystal, a=3)
    )
    process = NS(
        inputs=NS(workchain_options=NS(get_dict=lambda: overrides)),
        ctx=NS(
            optimized_structure=NS(get_ase=lambda: atoms),
            config={
                "calculations": {"phonons": {"parameters": parameters}},
                "options": {},
            },
            codes={"abacus": "abacus@yascheduler", "phonopy": "phonopy@local_machine"},
            phase_label="Ti",
            options_run={},
        ),
    )
    monkeypatch.setattr(base, "Dict", lambda *, dict: dict)
    monkeypatch.setattr(base, "List", lambda *, list: list)
    monkeypatch.setattr(base, "Str", str)
    monkeypatch.setattr(base, "load_code", str)
    submitted = {}
    process.submit = lambda workflow, **inputs: submitted.update(inputs)

    base.MPDSAbacusWorkChain.run_phonons(process)

    assert submitted["supercell_matrix"] == matrices[expected]
