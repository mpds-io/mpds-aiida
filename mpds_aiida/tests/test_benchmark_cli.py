"""Unit tests for benchmark CLI arg parsing and env validation."""

import os
import pytest
from unittest.mock import patch, MagicMock
from mpds_aiida.benchmark.cli import build_parser, main


def test_parser_single_phase():
    parser = build_parser()
    args = parser.parse_args(["SrTiO3/221"])
    assert args.phases == ["SrTiO3/221"]
    assert args.engine == "pcrystal"


def test_parser_multiple_phases():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "SrTiO3/221"])
    assert len(args.phases) == 2


def test_parser_engine_both():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "--engine", "both"])
    assert args.engine == "both"


def test_parser_engine_fleur():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "--engine", "fleur"])
    assert args.engine == "fleur"


def test_parser_output_file():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "-o", "report.json"])
    assert args.output == "report.json"


def test_parser_timeout():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "--timeout", "3600"])
    assert args.timeout == 3600


def test_parser_absolidix_url():
    parser = build_parser()
    args = parser.parse_args(["MgO/225", "--absolidix-url", "http://localhost:7050"])
    assert args.absolidix_url == "http://localhost:7050"


def test_parser_invalid_engine():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["MgO/225", "--engine", "invalid"])


def test_env_validation_missing_mpds_key(monkeypatch):
    monkeypatch.delenv("MPDS_KEY", raising=False)
    monkeypatch.setenv("YASCHEDULER_CONF_PATH", "/some/path")
    with pytest.raises(SystemExit) as exc_info:
        main(["MgO/225"])
    assert exc_info.value.code == 3


def test_env_validation_missing_yascheduler_conf(monkeypatch):
    monkeypatch.setenv("MPDS_KEY", "test_key")
    monkeypatch.delenv("YASCHEDULER_CONF_PATH", raising=False)
    with pytest.raises(SystemExit) as exc_info:
        main(["MgO/225"])
    assert exc_info.value.code == 3


def test_env_validation_both_envs_set(monkeypatch):
    monkeypatch.setenv("MPDS_KEY", "test_key")
    monkeypatch.setenv("YASCHEDULER_CONF_PATH", "/some/path")
    with patch("mpds_aiida.benchmark.cli.run_benchmark") as mock_run:
        mock_report = MagicMock()
        mock_report.status = "finished"
        mock_report.to_dict.return_value = {"status": "finished"}
        mock_run.return_value = mock_report
        with patch("builtins.print"):
            result = main(["MgO/225"])
        assert result == 0