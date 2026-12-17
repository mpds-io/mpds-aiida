"""Helpers for selecting structures from MPDS."""

import os
import time

import numpy as np
from aiida.plugins import DataFactory
from httplib2 import ServerNotFoundError
from mpds_client import APIError, MPDSDataRetrieval

from .chemical_formulae import parse_formula


def matches_composition(structure, formula):
    expected = parse_formula(formula)
    actual = parse_formula(structure.get_chemical_formula())
    if set(actual) != set(expected) or not expected:
        return False
    scale = sum(actual.values()) / sum(expected.values())
    return all(
        np.isclose(actual[element], scale * count, rtol=1e-10, atol=1e-10)
        for element, count in expected.items()
    )


def get_mpds_geometry(query, exit_codes, report):
    """Return the representative MPDS structure or the corresponding exit code."""
    max_retries = 5
    attempt = 0

    api_key = os.getenv("MPDS_KEY")
    if not api_key:
        return exit_codes.ERROR_NO_MPDS_API_KEY

    client = MPDSDataRetrieval(api_key=api_key)
    query_dict = dict(query)
    query_dict["props"] = "atomic structure"
    if "classes" in query_dict:
        query_dict["classes"] += ", non-disordered"
    else:
        query_dict["classes"] = "non-disordered"

    while attempt < max_retries:
        attempt += 1
        try:
            answer = client.get_data(
                query_dict,
                fields={"S": ["cell_abc", "sg_n", "basis_noneq", "els_noneq"]},
            )
            break
        except APIError as ex:
            if ex.code == 429 and attempt != max_retries:
                delay = 2 * (2 * attempt)
                time.sleep(delay)
                continue
            else:
                report(f"MPDS API error: {str(ex)} (after {attempt} attempts)")
                return exit_codes.ERROR_API_ERROR
        except ServerNotFoundError:
            return exit_codes.ERROR_SERVER_NOT_FOUND

    structs = [client.compile_crystal(line, flavor="ase") for line in answer]
    structs = list(filter(None, structs))
    if not structs:
        return exit_codes.ERROR_NO_HITS

    structs = [s for s in structs if matches_composition(s, query_dict["formulae"])]
    if not structs:
        return exit_codes.ERROR_COMPOSITION_MISMATCH

    minimal_struct = min(len(s) for s in structs)
    candidates = [s for s in structs if len(s) == minimal_struct]
    cells = np.array([s.get_cell().reshape(9) for s in candidates])
    median_cell = np.median(cells, axis=0)
    median_idx = int(np.argmin(np.linalg.norm(cells - median_cell, axis=1)))
    ase_struct = candidates[median_idx]

    return DataFactory("core.structure")(ase=ase_struct)
