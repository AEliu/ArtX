from __future__ import annotations

import json
from pathlib import Path

import pytest

from artx.cli import main
from artx.errors import ExitCode
from tests.test_stitch import _build_ground_truth_tile_dir


def test_cli_help_and_version(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("artx ")

    assert main([]) == int(ExitCode.USAGE)
    err = capsys.readouterr().err
    assert "usage: artx" in err


def test_cli_stitch_json_contract_and_stdout_stderr_separation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")
    out_file = tmp_path / "result.png"

    code = main(["stitch", str(src_dir), "-o", str(out_file), "--json", "--verbose"])
    assert code == int(ExitCode.OK)

    captured = capsys.readouterr()
    # stdout must be strictly a single valid JSON object with no ANSI escape codes
    assert "\x1b[" not in captured.out
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    assert payload["command"] == "stitch"
    assert payload["status"] == "succeeded"
    assert payload["data"]["output_path"] == str(out_file)
    assert payload["data"]["width"] == 110
    assert payload["data"]["height"] == 95
    # verbose diagnostics go to stderr only
    assert "[artx]" in captured.err

    # Second run with default --conflict skip returns status="skipped" and exit 0
    code2 = main(["stitch", str(src_dir), "-o", str(out_file), "--json"])
    assert code2 == int(ExitCode.OK)
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["ok"] is True
    assert payload2["status"] == "skipped"
    assert payload2["data"]["skipped"] is True


def test_cli_error_exit_codes_in_json_mode(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # Unsafe URL -> ExitCode.RESOLVE_ERROR (3)
    code = main(["resolve", "https://example.com/not-google", "--json"])
    assert code == int(ExitCode.RESOLVE_ERROR)
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "unsafe_url"
    assert payload["error"]["exit_code"] == int(ExitCode.RESOLVE_ERROR)

    # Missing manifest -> ExitCode.USAGE (2)
    code2 = main(["stitch", str(tmp_path / "does-not-exist"), "--json"])
    assert code2 == int(ExitCode.USAGE)
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["ok"] is False
    assert payload2["error"]["code"] == "invalid_input"

    # Missing optional backend -> ExitCode.STITCH_ERROR (5)
    _, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")
    code3 = main(["stitch", str(src_dir), "-o", str(tmp_path / "out.tif"), "--backend", "bigtiff", "--json"])
    assert code3 == int(ExitCode.STITCH_ERROR)
    payload3 = json.loads(capsys.readouterr().out)
    assert payload3["ok"] is False
    assert payload3["error"]["code"] == "backend_unavailable"
