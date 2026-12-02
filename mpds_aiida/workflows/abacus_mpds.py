from aiida.engine import ExitCode
from aiida.orm import Dict
from aiida_crystal_dft.utils import recursive_update

from ..common import get_template
from ..structure_utils import get_mpds_geometry
from .abacus_base import MPDSAbacusWorkChain


class MPDSAbacusStructureWorkChain(MPDSAbacusWorkChain):
    @classmethod
    def define(cls, spec):
        super().define(spec)
        spec.input("mpds_query", valid_type=Dict, required=True)
        spec.inputs.pop("structure")
        spec.inputs.pop("phase_label")

        spec.exit_code(501, "ERROR_NO_MPDS_API_KEY", message="MPDS API key not set")
        spec.exit_code(502, "ERROR_API_ERROR", message="MPDS API Error")
        spec.exit_code(503, "ERROR_NO_HITS", message="Request returned nothing")
        spec.exit_code(
            505,
            "ERROR_COMPOSITION_MISMATCH",
            message="No MPDS structure matches the requested composition",
        )
        spec.exit_code(504, "ERROR_SERVER_NOT_FOUND", message="MPDS server not found")

    def init_inputs(self):
        struct_result = self.get_geometry()
        if isinstance(struct_result, ExitCode):
            return struct_result
        self.ctx.structure = struct_result
        self.ctx.phase_label = self._build_phase_label()

        # Load config file and options
        # (moved here from the base class, which requires structure and phase_label)
        config_path = self.inputs.config_file.value
        try:
            options = get_template(config_path)
        except Exception:
            raise FileNotFoundError(f"Config file '{config_path}' not found")

        user_opts = self.inputs.workchain_options.get_dict()
        if user_opts:
            recursive_update(options, user_opts)
        self.ctx.config = options

        # Load codes
        self.ctx.codes = {}
        for name, label in options["codes"].items():
            self.ctx.codes[name] = label

        # Flags
        engine_options = options["options"]
        self.ctx.need_phonons = engine_options.get("need_phonons", False)
        self.ctx.optimize = engine_options.get("optimize_structure", True)
        self.ctx.calculation = engine_options.get("calculation", "cell-relax")
        self.ctx.options_run = engine_options.get("run", {})

    def _build_phase_label(self):
        query = self.inputs.mpds_query.get_dict()
        if "formulae" not in query or "sgs" not in query:
            raise ValueError("Query must contain both 'formulae' and 'sgs'")
        formula = query["formulae"]
        sgs = query["sgs"]
        return f"{formula}/{sgs}"

    def get_geometry(self):
        return get_mpds_geometry(
            self.inputs.mpds_query.get_dict(), self.exit_codes, self.report
        )
