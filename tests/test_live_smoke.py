from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from artx.cli import main
from artx.errors import ExitCode
from artx.models import OutputFormat, SizePreset
from artx.workflow import download_artwork


@pytest.mark.live
def test_live_download_bare_asset_id_level_0(tmp_path: Path) -> None:
    out_file = tmp_path / "pearl_earring.jpg"
    res = download_artwork(
        "3QFHLJgXCmQm2Q",
        output=out_file,
        level=0,
        fmt=OutputFormat.JPG,
        write_exif=True,
        write_sidecar=True,
    )
    assert res.status == "succeeded"
    assert res.stitch is not None
    assert res.stitch.output_path == out_file
    assert out_file.stat().st_size > 5_000
    with Image.open(out_file) as img:
        assert img.size == (res.manifest.image_width, res.manifest.image_height)
        assert img.width > 100 and img.height > 100


@pytest.mark.live
def test_live_cli_resolve_fetch_stitch_gco_short_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest_path = tmp_path / "manifest.json"
    cache_dir = tmp_path / "tiles_cache"
    out_png = tmp_path / "stitched.png"

    rc = main(
        ["resolve", "https://g.co/arts/Qfd8qwjbwKsC417o8", "--level", "1", "-o", str(manifest_path), "--json"]
    )
    assert rc == int(ExitCode.OK)
    resolved = json.loads(capsys.readouterr().out)
    assert resolved["ok"] is True
    assert resolved["data"]["tile_info"]["tile_width"] > 0

    assert main(["fetch", str(manifest_path), "--cache-dir", str(cache_dir), "--workers", "4", "--json"]) == int(
        ExitCode.OK
    )
    fetched = json.loads(capsys.readouterr().out)
    assert fetched["ok"] is True
    assert fetched["data"]["failed_tiles"] == 0

    assert main(["stitch", str(cache_dir), "-o", str(out_png), "--json"]) == int(ExitCode.OK)
    stitched = json.loads(capsys.readouterr().out)
    assert stitched["ok"] is True
    assert out_png.exists() and out_png.stat().st_size > 10_000
    assert SizePreset.PREVIEW.value == "preview"
