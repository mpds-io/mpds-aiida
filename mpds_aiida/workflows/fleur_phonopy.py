import numpy as np
from lxml import etree
from aiida.engine import ExitCode, ToContext, WorkChain
from aiida.orm import (
    ArrayData,
    Bool,
    Dict,
    Int,
    KpointsData,
    List,
    RemoteData,
    Str,
    StructureData,
    load_code,
)
from aiida_fleur.data.fleurinpmodifier import FleurinpModifier
from aiida_fleur.tools.common_fleur_wf import get_inputs_fleur
from aiida_fleur.workflows.base_fleur import FleurBaseWorkChain
from aiida_fleur.workflows.scf import FleurScfWorkChain
from aiida_phonopy.workflows.phonopy import PhonopyWorkChain
from aiida_reoptimize.structure.fleur_utils import (
    Fleur_setup,
    convert_xml_to_FleurInpData,
)
from aiida_reoptimize.structure.magmoms_utils import (
    reverse_structure_data,
)
from ase.units import Bohr, Hartree

# Production-safety gates for retry_scf_with_denser_kmesh (see the
# method docstring for the 2026-10-13 incident class):
# supercell-scale cells must not get their unreduced k-mesh densified
# (zone folding makes it physically pointless; FLEUR's per-rank k-pool
# memory scales with unreduced k-count x cell basis and froze a 36 GB
# node / OOM-crashed a 128 GB node), and no retry may build an
# unbounded k-point pool.
MAX_DENSER_RETRY_ATOMS = 20
MAX_DENSER_RETRY_KPOINTS = 64

HARTREE_PER_BOHR_TO_EV_PER_ANGSTROM = Hartree / Bohr  # 27.211386245988 / 0.529177210903


def _localname(tag) -> str:
    return tag.split("}")[-1] if isinstance(tag, str) else ""


def _get_kpoint_mesh_dims(xml_content: str) -> tuple[int, int, int]:
    """Read the effective nx/ny/nz grid of the *active* kPointList in an
    inp.xml string (the one named by <kPointListSelection listName="...">,
    falling back to the first type="mesh" list if there is no selection or
    no match). These are metadata only -- see retry_scf_with_denser_kmesh
    for why they can't just be edited in place to change the actual mesh.

    A list written by FleurinpModifier.set_kpointsdata (as both this
    workchain's initial mesh setup and its own denser-kmesh retry do) has
    no nx/ny/nz attributes at all -- it's an explicit <kPoint> list, not a
    FLEUR-native generated grid. In that case nx/ny/nz are recovered from
    the number of distinct coordinate values along each reciprocal axis,
    which is exact for the regular (unreduced) Monkhorst-Pack-style grids
    this workchain generates.

    Raises ValueError if no mesh-type kPointList is found at all, or if
    dimensions can't be determined: a silent fallback to (1, 1, 1) would
    produce a Gamma-only mesh without any warning, which has no physical
    justification.
    """
    root = etree.fromstring(xml_content.encode("utf-8"))

    selected_name = None
    for e in root.iter():
        if _localname(e.tag) == "kPointListSelection":
            selected_name = e.get("listName")
            break

    mesh_lists = [
        e
        for e in root.iter()
        if _localname(e.tag) == "kPointList" and e.get("type") == "mesh"
    ]
    if not mesh_lists:
        raise ValueError("kPointList type='mesh' not found in inp.xml")

    active = None
    if selected_name is not None:
        for e in mesh_lists:
            if e.get("name") == selected_name:
                active = e
                break
    if active is None:
        active = mesh_lists[0]

    nx, ny, nz = active.get("nx"), active.get("ny"), active.get("nz")
    if nx is not None and ny is not None and nz is not None:
        return int(float(nx)), int(float(ny)), int(float(nz))

    # Explicit <kPoint> list (no nx/ny/nz): recover the grid from the
    # number of distinct fractional coordinates along each axis.
    coords = []
    for kp in active:
        if _localname(kp.tag) != "kPoint":
            continue
        parts = kp.text.split()
        if len(parts) != 3:
            raise ValueError(
                f"kPoint entry has {len(parts)} coordinates, expected 3"
            )
        coords.append(tuple(round(float(p), 6) for p in parts))
    if not coords:
        raise ValueError(
            "Active kPointList has no nx/ny/nz attributes and no <kPoint> "
            "children to recover the grid dimensions from"
        )
    nx = len({c[0] for c in coords})
    ny = len({c[1] for c in coords})
    nz = len({c[2] for c in coords})
    if nx * ny * nz != len(coords):
        raise ValueError(
            f"Could not recover a regular grid from {len(coords)} explicit "
            f"k-points (distinct-axis-values product {nx}x{ny}x{nz}="
            f"{nx * ny * nz} does not match)"
        )
    return nx, ny, nz


class FleurForcesWorkChain(WorkChain):
    """
    Runs FleurSCFWorkChain, then restarts Fleur with slightly changed input,
    copying all previous files except the input, which is modified ('l_f': True, 'f_level': 3).
    Parses the FORCES file from the final calculation as output.
    """

    @classmethod
    def define(cls, spec):
        super().define(spec)

        spec.exit_code(
            400,
            "ERROR_CANNOT_START_FORCE_CALCULATION",
            message="Could not start the force calculation. Please check input parameters and previous workflow steps.",
        )
        spec.exit_code(
            401,
            "ERROR_FORCES_FILE_PROCESSING_FAILED",
            message="Failed to process the FORCES file. The file may be corrupted or not retrieved properly.",
        )
        spec.exit_code(
            402,
            "ERROR_PARENT_SCF_FAILED",
            message="The parent SCF calculation did not finish successfully; no charge "
            "density available to continue from into the forces step.",
        )

        spec.input("fleur", valid_type=Str, required=True)
        spec.input("inpgen", valid_type=Str, required=False)
        spec.input("structure", valid_type=StructureData, required=False)
        spec.input("calc_parameters", valid_type=Dict, required=False)
        spec.input("wf_parameters", valid_type=Dict, required=False)
        spec.input("options", valid_type=Dict, required=False)
        spec.input(
            "settings",
            valid_type=Dict,
            required=False,
            default=lambda: Dict(dict={"additional_retrieve_list": ["FORCES"]}),
        )
        spec.input("fleurinp", required=False)
        spec.input("remote_data", valid_type=RemoteData, required=False)
        spec.input("structure_label", valid_type=Str, required=False)
        spec.input("f_level", valid_type=Int, required=False, default=lambda: Int(0))
        spec.outline(
            cls.load_codes,
            cls.run_scf,
            cls.retry_scf_with_denser_kmesh,
            cls.prepare_forces_input,
            cls.run_forces_calc,
            cls.parse_forces_file,
            cls.finalize,
        )
        spec.output("forces", valid_type=Dict, required=True)
        spec.expose_outputs(FleurScfWorkChain, namespace="scf")

    def load_codes(self):
        """
        Load the Fleur and inpgen codes from the inputs.

        Stores loaded Code objects in self.ctx so they survive daemon
        restarts (self.inputs is restored from the original stored inputs,
        losing any in-memory modifications made by this method).
        """
        if isinstance(self.inputs.fleur, Str):
            self.ctx.fleur = load_code(self.inputs.fleur.value)
        elif isinstance(self.inputs.fleur, str):
            self.ctx.fleur = load_code(self.inputs.fleur)
        else:
            self.ctx.fleur = self.inputs.fleur
        if "inpgen" in self.inputs and isinstance(self.inputs.inpgen, Str):
            self.ctx.inpgen = load_code(self.inputs.inpgen.value)
        elif "inpgen" in self.inputs and isinstance(self.inputs.inpgen, str):
            self.ctx.inpgen = load_code(self.inputs.inpgen)
        elif "inpgen" in self.inputs:
            self.ctx.inpgen = self.inputs.inpgen

    def run_scf(self):
        """
        Run FleurSCFWorkChain.
        """
        # Build inputs dict, only including present keys
        inputs = {"fleur": self.ctx.fleur}
        for key in (
            "calc_parameters",
            "wf_parameters",
            "options",
            "settings",
            "fleurinp",
            "remote_data",
        ):
            if key in self.inputs:
                inputs[key] = self.inputs[key]
        if "inpgen" in self.ctx:
            inputs["inpgen"] = self.ctx.inpgen
        if "structure" in self.inputs and "fleurinp" not in self.inputs:
            inputs["structure"] = self.inputs.structure

        # Pristine supercell k-mesh sanity (same reasoning as the
        # displaced-cell scaling in run_forces): the pristine supercell
        # SCF runs on the supercell structure, where inpgen's heuristics
        # pick a primitive-class mesh. The symmetry reduction keeps
        # more points than the displaced case but the k-count can still
        # be prime and 5-10x oversampled (production: a 40-atom
        # pristine supercell got a 29-point prime mesh -> the k-adaptive
        # spawn collapsed to np=1 -> tens of GiB on one rank -> OOM).
        if "structure" in inputs and "fleurinp" not in inputs:
            try:
                from aiida_fleur.data.fleurinp import FleurinpData  # noqa
            except ImportError:
                FleurinpData = None
            try:
                sm = self.inputs.supercell_matrix.get_list()
                fx = abs(sm[0][0]) or 1
                fy = abs(sm[1][1]) or 1
                fz = abs(sm[2][2]) or 1
                if (fx, fy, fz) != (1, 1, 1):
                    # generate inpgen's input for the supercell to read its
                    # mesh choice, then scale it down the same way
                    structure = inputs["structure"]
                    atoms = structure.get_ase()
                    fleur_setup = Fleur_setup(atoms)
                    err = fleur_setup.validate()
                    if not err:
                        xml_input = fleur_setup.get_input_setup(label="pristine")
                        fleur_inp_data = convert_xml_to_FleurInpData(xml_input)
                        bx, by, bz = _get_kpoint_mesh_dims(
                            fleur_inp_data.get_content("inp.xml")
                        )
                        nx = max(1, -(-bx // fx))
                        ny = max(1, -(-by // fy))
                        nz = max(1, -(-bz // fz))
                        if (nx, ny, nz) != (bx, by, bz):
                            self.report(
                                f"Pristine supercell k-mesh scaled by "
                                f"({fx},{fy},{fz}): inpgen {bx}x{by}x{bz} -> "
                                f"{nx}x{ny}x{nz} ({nx * ny * nz} unreduced "
                                f"points)"
                            )
                            raw_points = [
                                [i / nx, j / ny, k / nz]
                                for i in range(nx)
                                for j in range(ny)
                                for k in range(nz)
                            ]
                            weights = [1.0 / len(raw_points)] * len(raw_points)
                            kpoints = KpointsData()
                            kpoints.set_cell_from_structure(structure)
                            kpoints.set_kpoints(
                                raw_points, cartesian=False, weights=weights
                            )
                            kpoints.store()
                            mod = FleurinpModifier(fleur_inp_data)
                            mod.set_kpointsdata(
                                kpoints,
                                name="pristine_scaled_mesh",
                                switch=True,
                                kpoint_type="mesh",
                            )
                            inputs["fleurinp"] = mod.freeze()
                            # keep structure out: fleurinp takes precedence
                            inputs.pop("structure", None)
            except Exception as err:
                self.report(f"pristine k-mesh scaling skipped ({err})")

        future = self.submit(FleurScfWorkChain, **inputs)
        return ToContext(scf_wc=future)

    def retry_scf_with_denser_kmesh(self):
        """
        If the SCF did not converge, retry it once with a denser k-point
        mesh (nx/ny/nz multiplied by 1.5, rounded up), continuing from the
        existing charge density. Only one retry is attempted. If it still
        doesn't converge, self.ctx.scf_wc is left as the retry's result and
        prepare_forces_input's is_finished_ok check reports the failure.

        Increasing the k-point sampling is the standard approach for
        improving SCF convergence (as done in CRYSTAL). The factor 1.5 is
        a compromise between accuracy and cost: e.g. 2x6x4 -> 3x9x6.

        An earlier version of this method only edited the nx/ny/nz
        *attributes* on the kPointList element. That is a no-op: inp.xml's
        type="mesh" kPointList stores the actual, already symmetry-reduced
        k-points as explicit <kPoint> children, and nothing regenerates
        that list from nx/ny/nz -- neither FLEUR nor aiida-fleur reads the
        attributes back to rebuild the list. This version instead builds a
        real KpointsData for the denser mesh (unreduced Monkhorst-Pack
        grid; no symmetry reduction, but a strictly denser set of points)
        and writes it in via FleurinpModifier.set_kpointsdata, which
        regenerates the actual <kPoint> list and switches inp.xml to use it.
        """
        import math

        if self.ctx.scf_wc.is_finished_ok:
            return
        if self.ctx.get("scf_kmesh_retried"):
            return
        self.ctx.scf_kmesh_retried = True

        failed_wc = self.ctx.scf_wc

        # A denser k-mesh retry only makes sense if FLEUR actually ran at
        # least once (so there is a fleurinp/charge density to densify and
        # continue from). If the SCF failed before that -- e.g. exit 390
        # ERROR_NOT_OPTIMAL_RESOURCES from FleurBaseWorkChain.check_kpts,
        # or exit 300/402 from a job that never produced any output --
        # 'fleurinp' and 'last_calc' were never set as outputs, and trying
        # to read them crashes this step (NotExistentAttributeError)
        # instead of cleanly failing. Skip the retry in that case; the
        # fix for those failures is at the resources/infra level, not the
        # k-mesh.
        if "fleurinp" not in failed_wc.outputs or "last_calc" not in failed_wc.outputs:
            self.report(
                f"SCF workchain <{failed_wc.pk}> failed before FLEUR produced "
                f"any output (exit_status={failed_wc.exit_status}); no charge "
                f"density to retry from, skipping the denser-k-mesh retry."
            )
            return

        self.report(
            f"SCF workchain <{failed_wc.pk}> did not converge "
            f"(exit_status={failed_wc.exit_status}); retrying once with a "
            f"denser k-point mesh (x1.5), continuing from the existing "
            f"charge density."
        )

        old_fleurinp = failed_wc.outputs.fleurinp
        remote_folder = failed_wc.outputs.last_calc.remote_folder

        # Gate 1: cell size. Densifying k-points makes sense for
        # primitive/small cells where BZ sampling limits convergence.
        # For supercells (phonopy displaced cells: 40-80 atoms) the
        # Brillouin zone is already folded -- the physically-sound
        # sampling does not grow with cell size, and the unreduced mesh
        # this retry builds scales FLEUR's per-rank k-pool memory with
        # (unreduced k-count) x (cell basis), superlinearly.
        # Production incident (2026-10-13): an 80-atom supercell's retry
        # built a 252-point unreduced mesh; FLEUR's per-rank VmPeak ran
        # to tens of GiB and froze a 36 GB node outright (the same retry
        # class also OOM-crashed runs on a 128 GB node).
        try:
            n_sites = len(old_fleurinp.get_structuredata().sites)
        except Exception:
            n_sites = None
        if n_sites is not None and n_sites > MAX_DENSER_RETRY_ATOMS:
            self.report(
                f"SCF cell has {n_sites} atoms (> {MAX_DENSER_RETRY_ATOMS}): "
                f"supercell-scale cell; densifying the k-mesh is physically "
                f"inappropriate (zone folding) and its unreduced k-point "
                f"pool is a memory hazard. Skipping the denser-k-mesh retry."
            )
            return

        cur_nx, cur_ny, cur_nz = _get_kpoint_mesh_dims(
            old_fleurinp.get_content("inp.xml")
        )
        nx, ny, nz = (math.ceil(d * 1.5) for d in (cur_nx, cur_ny, cur_nz))
        self.report(
            f"k-point mesh {[cur_nx, cur_ny, cur_nz]} -> {[nx, ny, nz]} "
            f"({nx * ny * nz} unreduced points)"
        )

        # Gate 2: absolute cap on the unreduced k-point count, so a large
        # base mesh cannot explode into an unbounded pool even for
        # small-cell retries.
        if nx * ny * nz > MAX_DENSER_RETRY_KPOINTS:
            self.report(
                f"Denser mesh would hold {nx * ny * nz} unreduced k-points "
                f"(> {MAX_DENSER_RETRY_KPOINTS}); memory-prohibitively "
                f"large. Skipping the denser-k-mesh retry."
            )
            return

        raw_points = [
            [i / nx, j / ny, k / nz]
            for i in range(nx)
            for j in range(ny)
            for k in range(nz)
        ]
        weights = [1.0 / len(raw_points)] * len(raw_points)

        kpoints = KpointsData()
        kpoints.set_cell_from_structure(old_fleurinp.get_structuredata())
        kpoints.set_kpoints(raw_points, cartesian=False, weights=weights)
        kpoints.store()

        mod = FleurinpModifier(old_fleurinp)
        mod.set_kpointsdata(
            kpoints, name="denser_retry", switch=True, kpoint_type="mesh"
        )
        new_fleurinp = mod.freeze()

        # Give the retry one long continuous run: itmax_per_run tripled,
        # fleur_runmax forced to 1. FleurScfWorkChain's internal
        # restart-across-runs does not reliably carry the evolving charge
        # density forward, so more restarts are ineffective. Only
        # iterations within a single continuous FLEUR run reliably
        # progress the charge distance.
        inputs = {
            "fleur": self.ctx.fleur,
            "fleurinp": new_fleurinp,
            "remote_data": remote_folder,
        }
        for key in ("options", "settings"):
            if key in self.inputs:
                inputs[key] = self.inputs[key]
        retry_wf_parameters = (
            dict(self.inputs.wf_parameters.get_dict())
            if "wf_parameters" in self.inputs
            else {}
        )
        retry_wf_parameters["itmax_per_run"] = int(
            retry_wf_parameters.get("itmax_per_run", 300) * 1.5
        )
        retry_wf_parameters["fleur_runmax"] = 1
        inputs["wf_parameters"] = Dict(dict=retry_wf_parameters)

        future = self.submit(FleurScfWorkChain, **inputs)
        return ToContext(scf_wc=future)

    def prepare_forces_input(self):
        """
        Modify the input from SCF calculation: set l_f=True, f_level from inputs.
        """
        # Get FleurinpData from SCF workchain output
        scf_wc = self.ctx.scf_wc
        if not scf_wc.is_finished_ok:
            self.report(
                f"Parent SCF workchain <{scf_wc.pk}> did not finish successfully "
                f"(exit_status={scf_wc.exit_status}); cannot continue to forces step."
            )
            return self.exit_codes.ERROR_PARENT_SCF_FAILED
        fleurinp = scf_wc.outputs.fleurinp if "fleurinp" in scf_wc.outputs else None
        if fleurinp is None:
            fleurinp = scf_wc.outputs.last_calc.fleurinp  # fallback

        fleurmode = FleurinpModifier(fleurinp)
        # Get f_level from inputs, default to 0 if not provided
        f_level = self.inputs.get("f_level", Int(0))
        fleurmode.set_inpchanges({"l_f": True, "f_level": f_level.value})
        self.ctx.forces_fleurinp = fleurmode.freeze()
        # Also get the remote folder
        self.ctx.remote_folder = scf_wc.outputs.last_calc.remote_folder

    def run_forces_calc(self):
        """
        Run a Fleur calculation with modified input and previous remote files.
        """
        try:
            code = self.ctx.fleur
            remote = self.ctx.remote_folder
            fleurinp = self.ctx.forces_fleurinp
            options = (
                self.inputs.options.get_dict()
                if "options" in self.inputs
                else {
                    "custom_scheduler_commands": "",
                    "environment_variables": {},
                    "import_sys_environment": False,
                    "max_wallclock_seconds": 4 * 10**5,
                    "optimize_resources": True,
                    "queue_name": "",
                    "resources": {
                        "num_machines": 1,
                        "num_mpiprocs_per_machine": 1,
                    },
                    "withmpi": True,
                }
            )
            # The displacement number stays bracket-free on purpose: the MPDS
            # monitor's archive naming strips a trailing "[n]" from labels, so
            # every displacement would collide on one directory name.
            number = (
                self.inputs.structure_label.value
                if "structure_label" in self.inputs
                else None
            )
            label = "Fleur forces calculation"
            if number is not None:
                label = f"{label} {number}"
            description = "Fleur run for forces after SCF"
            settings = (
                self.inputs.settings.get_dict() if "settings" in self.inputs else None
            )

            inputs_builder = get_inputs_fleur(
                code, remote, fleurinp, options, label, description, settings
            )
            future = self.submit(FleurBaseWorkChain, **inputs_builder)
            return ToContext(forces_calc=future)
        except Exception as e:
            self.report(f"Cannot start force calculation: {e}")
            return ExitCode(400, f"Cannot start force calculation: {e}")

    def parse_forces_file(self):
        """
        Read and parse forces from the retrieved folder of the forces calculation.

        Tries the standalone FORCES file first (written by some FLEUR versions).
        If FORCES is not present, falls back to parsing forces from out.xml
        (totalForcesOnRepresentativeAtoms/forceTotal tags), expanding
        representative-atom forces to all atoms using inp.xml atomGroup counts.

        Returns forces as a list of [Fx, Fy, Fz] in Hartree/Bohr
        (inspect_forces converts to eV/Angstrom downstream).
        If processing fails, exits with code 401.
        """
        forces_calc = self.ctx.forces_calc
        structure_number = (
            self.inputs.structure_label if "structure_label" in self.inputs else "1"
        )
        try:
            retrieved = forces_calc.outputs.retrieved
            retrieved_files = retrieved.list_object_names()

            forces = []

            if "FORCES" in retrieved_files:
                # --- Path 1: standalone FORCES file (original behaviour) ---
                with retrieved.open("FORCES", "r") as handle:
                    lines = handle.readlines()
                for line in lines:
                    parts = line.split()
                    if len(parts) == 4 and parts[-1] == "force":
                        try:
                            forces.append(
                                [float(parts[0]), float(parts[1]), float(parts[2])]
                            )
                        except ValueError:
                            self.report(f"Could not parse force line: {line}")
                            raise
            elif "out.xml" in retrieved_files:
                # --- Path 2: extract forces from out.xml (FLEUR 6.2) ---
                from lxml import etree as _etree

                xml_content = retrieved.get_object_content("out.xml")
                if not xml_content:
                    return ExitCode(401, "out.xml is empty or unreadable")

                parser = _etree.XMLParser(recover=True, huge_tree=True)
                root = _etree.fromstring(
                    xml_content.encode("utf-8")
                    if isinstance(xml_content, str)
                    else xml_content,
                    parser,
                )
                if root is None:
                    return ExitCode(401, "Could not parse out.xml")

                raw_forces = []
                # Find all iterations and take forceTotal only from the LAST one
                iterations = [
                    e
                    for e in root.iter()
                    if isinstance(e.tag, str) and e.tag.split("}")[-1] == "iteration"
                ]
                if iterations:
                    # Use only the last iteration's forceTotal
                    last_iter = iterations[-1]
                    for e in last_iter.iter():
                        if not isinstance(e.tag, str):
                            continue
                        if e.tag.split("}")[-1] == "forceTotal":
                            fx, fy, fz = e.get("F_x"), e.get("F_y"), e.get("F_z")
                            if fx is not None and fy is not None and fz is not None:
                                raw_forces.append([float(fx), float(fy), float(fz)])
                else:
                    # Fallback: no iteration tags, take all forceTotal
                    for e in root.iter():
                        if not isinstance(e.tag, str):
                            continue
                        if e.tag.split("}")[-1] == "forceTotal":
                            fx, fy, fz = e.get("F_x"), e.get("F_y"), e.get("F_z")
                            if fx is not None and fy is not None and fz is not None:
                                raw_forces.append([float(fx), float(fy), float(fz)])

                if not raw_forces:
                    return ExitCode(
                        401,
                        "No forceTotal entries found in out.xml",
                    )

                # Expand representative-atom forces to all atoms using inp.xml
                if "inp.xml" in retrieved_files:
                    inp_content = retrieved.get_object_content("inp.xml")
                    inp_root = _etree.fromstring(
                        inp_content.encode("utf-8")
                        if isinstance(inp_content, str)
                        else inp_content,
                        _etree.XMLParser(recover=True, huge_tree=True),
                    )
                    group_counts = []
                    if inp_root is not None:
                        for ag in inp_root.iter():
                            if not isinstance(ag.tag, str):
                                continue
                            if ag.tag.split("}")[-1] == "atomGroup":
                                n = sum(
                                    1
                                    for child in ag
                                    if isinstance(child.tag, str)
                                    and child.tag.split("}")[-1] in ("relPos", "absPos")
                                )
                                group_counts.append(max(1, n))

                    if group_counts:
                        forces = []
                        for i, f in enumerate(raw_forces):
                            n = group_counts[i] if i < len(group_counts) else 1
                            for _ in range(n):
                                forces.append(list(f))
                        self.report(
                            f"Expanded {len(raw_forces)} representative "
                            f"forces to {len(forces)} atom forces "
                            f"(group_counts={group_counts})"
                        )
                    else:
                        forces = raw_forces
                        self.report(
                            "No atomGroup info in inp.xml, "
                            "using forces as-is (no expansion)"
                        )
                else:
                    forces = raw_forces
                    self.report(
                        "inp.xml not in retrieved, using forces as-is (no expansion)"
                    )
            else:
                return ExitCode(
                    401,
                    "Neither FORCES nor out.xml found in retrieved files: "
                    f"{retrieved_files}",
                )

            if not forces:
                return ExitCode(401, "No forces parsed from FORCES or out.xml")

            forces_dict = {
                f"forces_{structure_number if isinstance(structure_number, (int, str)) else structure_number.value}": forces
            }
            self.ctx.forces_content = forces_dict

        except Exception as e:
            self.report(f"Error parsing forces: {e}")
            return ExitCode(401, f"Forces processing failed: {e}")

    def finalize(self):
        """
        Output the parsed forces as Dict.
        """
        self.out(
            "forces",
            Dict(dict=self.ctx.forces_content).store(),
        )
        # Expose SCF outputs for convenience
        self.out_many(
            self.exposed_outputs(self.ctx.scf_wc, FleurScfWorkChain, namespace="scf")
        )


class PhonopyFleurWorkChain(PhonopyWorkChain):
    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.input(
            "fleur_parameters",
            valid_type=Dict,
            required=True,
            help="Fleur parameters for the Fleur calculation.",
        )

        spec.input(
            "magmoms_mapper",
            valid_type=Dict,
            required=False,
            help="magmoms mapper dict for setting initial magnetic moments in the supercells.",
        )

        spec.input(
            "test_magmoms_run",
            valid_type=Bool,
            required=False,
            default=lambda: Bool(False),
            help="If True, prints info from fleur inp.xml and stops without running calculations.",
        )

        spec.input(
            "kpoints_mesh",
            valid_type=List,
            required=False,
            help="Override inpgen k-point mesh, e.g. [2,2,3]. "
            "When set, replaces the inpgen-generated k-points in inp.xml "
            "with an explicit Monkhorst-Pack grid of the given dimensions.",
        )

        spec.exit_code(
            402,
            "FORCES_DATA_NOT_FOUND",
            message="Failed to find forces data in the Fleur calculation outputs.",
        )

        spec.exit_code(
            403,
            "ERROR_XML_VALIDATION_FAILED",
            message="Failed to validate the generated inp.xml file.",
        )

        spec.exit_code(
            404,
            "TEST_MAGMOMS_RUN",
            message="TEST_MAGMOMS_RUN is set to True, so the workflow stopped after printing inp.xml info.",
        )

    def run_forces(self):
        """
        Run FleurForcesWorkChain for pristine and each displaced supercell.
        """
        # Get pristine supercell and all displaced supercells
        supercells_dict = (
            self.ctx.preprocess_data.calcfunctions.get_supercells_with_displacements()
        )
        futures = {}
        magmoms_mapper = (
            self.inputs["magmoms_mapper"].get_dict()
            if self.inputs.get("magmoms_mapper", None)
            else None
        )

        inputs = self.inputs.fleur_parameters.get_dict()
        xml_input = None

        # Run displaced supercells
        for label, structure in supercells_dict.items():
            number = label.split("_")[-1]
            self.report(f"submitting supercell: {number}")
            # It creates ASE.atoms and generates inp.xml
            if "magmoms_mapper" in self.inputs:
                atoms = reverse_structure_data(structure, magmoms_mapper)
            else:
                atoms = structure.get_ase()

            fleur_setup = Fleur_setup(atoms)
            error = fleur_setup.validate()
            if error:
                self.report(f"Validation error: {error}")
                return ExitCode(403, f"Validation error: {error}")
            else:
                xml_input = fleur_setup.get_input_setup(label="Fe_fcc")
                fleur_inp_data = convert_xml_to_FleurInpData(xml_input)

                # Supercell k-mesh sanity (phonopy convention).
                # inpgen sees the supercell as an ordinary (large) cell and
                # picks a mesh as if it were primitive: a 2x2x2 supercell
                # then inherits ~4x4x4, oversampling the already-folded
                # Brillouin zone by the supercell volume. Displaced
                # structures additionally lose symmetry, so the explicit
                # <kPoint> list barely reduces: production incident
                # (2026-10-21): a 40-atom displaced supercell ran with 250
                # explicit k-points; FLEUR's per-rank k-pool memory scaled
                # with (k-count x cell basis) and the node OOM-killed the
                # run at launch (empty outputs, exit 399) -- on both 36 GB
                # and 128 GB nodes. The right-sized class on the same
                # workflow is ~6 points and converges in under an hour.
                # Scale inpgen's mesh down by the supercell factors unless
                # the caller pins kpoints_mesh explicitly.
                if "kpoints_mesh" in self.inputs and self.inputs.kpoints_mesh:
                    mesh = self.inputs.kpoints_mesh.get_list()
                    nx, ny, nz = int(mesh[0]), int(mesh[1]), int(mesh[2])
                    self.report(
                        f"Overriding k-point mesh to {nx}x{ny}x{nz} "
                        f"({nx * ny * nz} unreduced points)"
                    )
                    raw_points = [
                        [i / nx, j / ny, k / nz]
                        for i in range(nx)
                        for j in range(ny)
                        for k in range(nz)
                    ]
                    weights = [1.0 / len(raw_points)] * len(raw_points)

                    kpoints = KpointsData()
                    kpoints.set_cell_from_structure(fleur_inp_data.get_structuredata())
                    kpoints.set_kpoints(raw_points, cartesian=False, weights=weights)
                    kpoints.store()

                    mod = FleurinpModifier(fleur_inp_data)
                    mod.set_kpointsdata(
                        kpoints,
                        name="custom_mesh",
                        switch=True,
                        kpoint_type="mesh",
                    )
                    fleur_inp_data = mod.freeze()

                else:
                    # No explicit mesh: scale inpgen's choice down by the
                    # supercell diagonal (min 1), keeping the BZ sampling
                    # equivalent to the primitive cell's.
                    try:
                        sm = self.inputs.supercell_matrix.get_list()
                        fx = abs(sm[0][0]) or 1
                        fy = abs(sm[1][1]) or 1
                        fz = abs(sm[2][2]) or 1
                        bx, by, bz = _get_kpoint_mesh_dims(
                            fleur_inp_data.get_content("inp.xml")
                        )
                        nx = max(1, -(-bx // fx))
                        ny = max(1, -(-by // fy))
                        nz = max(1, -(-bz // fz))
                        if (nx, ny, nz) != (bx, by, bz):
                            self.report(
                                f"Supercell k-mesh scaled by ({fx},{fy},{fz}): "
                                f"inpgen {bx}x{by}x{bz} -> {nx}x{ny}x{nz} "
                                f"({nx * ny * nz} unreduced points); pass "
                                f"kpoints_mesh to override"
                            )
                            raw_points = [
                                [i / nx, j / ny, k / nz]
                                for i in range(nx)
                                for j in range(ny)
                                for k in range(nz)
                            ]
                            weights = [1.0 / len(raw_points)] * len(raw_points)
                            kpoints = KpointsData()
                            kpoints.set_cell_from_structure(
                                fleur_inp_data.get_structuredata()
                            )
                            kpoints.set_kpoints(
                                raw_points, cartesian=False, weights=weights
                            )
                            kpoints.store()
                            mod = FleurinpModifier(fleur_inp_data)
                            mod.set_kpointsdata(
                                kpoints,
                                name="supercell_scaled_mesh",
                                switch=True,
                                kpoint_type="mesh",
                            )
                            fleur_inp_data = mod.freeze()
                    except Exception as err:
                        self.report(
                            f"k-mesh scaling skipped ({err}); inpgen default kept"
                        )

                inputs["fleurinp"] = fleur_inp_data

            if self.inputs.get("test_magmoms_run", Bool(False)).value:
                if xml_input:
                    last_lines = xml_input.split("\n")[-50:]
                    self.report("Last 50 lines of inp.xml:")
                    self.report("\n".join(last_lines))
                return ExitCode(404)

            inputs["structure_label"] = Str(number)
            # Without a label the MPDS monitor skips the node entirely, so a
            # standalone phonon run would report nothing at all.
            inputs["metadata"] = {
                "label": f"{self.node.label or 'Fleur phonons'} [{number}]"
            }
            futures[number] = self.submit(FleurForcesWorkChain, **inputs)

        self.report(
            f"Sending FleurForcesWorkChain for supercells: {list(futures.keys())}"
        )
        # Store all futures in context for later inspection
        return ToContext(
            **{f"calc_forces_{number}": future for number, future in futures.items()}
        )

    def inspect_forces(self):
        """
        Collect forces from each FleurForcesWorkChain and expose them as ArrayData in the output namespace.
        """

        supercells_dict = (
            self.ctx.preprocess_data.calcfunctions.get_supercells_with_displacements()
        )
        # all_labels = ["pristine"] + list(supercells_dict.keys())
        all_labels = list(i.split("_")[-1] for i in supercells_dict.keys())
        self.report(f"all_labels: {all_labels}")

        forces_dict = {}
        for label in all_labels:
            forces_wc = getattr(self.ctx, f"calc_forces_{label}", None)
            self.report(f"for {label} get forces_wc: {forces_wc}")
            if forces_wc is not None and "forces" in forces_wc.outputs:
                forces_out_dict = forces_wc.outputs["forces"].get_dict()
                self.report(f"forces_out_dict keys: {list(forces_out_dict.keys())}")
                key = f"forces_{label}"
                if key in forces_out_dict:
                    forces = forces_out_dict[key]
                    forces_array = np.array(forces, dtype=float)
                    # Convert Hrt/Bohr to eV/Angstrom
                    forces_array *= HARTREE_PER_BOHR_TO_EV_PER_ANGSTROM
                    array = ArrayData()
                    array.set_array("forces", forces_array)
                    array.store()
                    forces_dict[key] = array
                else:
                    self.report(f"Key {key} not found in forces_out_dict for {label}")
                    return ExitCode(402, f"FORCES data not found for {label}")
            else:
                self.report(f"No forces data for {label}")
                return ExitCode(402, f"FORCES data not found for {label}")

        self.report(f"forces_dict: {forces_dict}")
        self.out("supercells_forces", forces_dict)
