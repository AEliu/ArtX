from __future__ import annotations

import json
import shutil
from collections import namedtuple
from pathlib import Path

import pytest
from PIL import Image

from artx.errors import (
    BackendUnavailableError,
    OutputConflictError,
    ResourceLimitError,
    StitchError,
)
from artx.models import (
    MANIFEST_SCHEMA_VERSION,
    ArtworkMetadata,
    ConflictPolicy,
    Manifest,
    OutputFormat,
    PyramidLevel,
    StitchBackend,
    TileInfo,
    compute_cache_key,
)
from artx.stitch import stitch_from_dir, stitch_tiles


def _build_ground_truth_tile_dir(
    root: Path,
    *,
    width: int = 110,
    height: int = 95,
    tile_w: int = 64,
    tile_h: int = 64,
) -> tuple[Image.Image, Manifest, Path]:
    """Create a synthetic multi-color image and slice it into padded tiles + manifest.json."""
    img = Image.new("RGB", (width, height))
    pixels = img.load()
    assert pixels is not None
    for y in range(height):
        for x in range(width):
            pixels[x, y] = ((x * 3) % 256, (y * 5) % 256, ((x + y) * 7) % 256)

    nx = (width + tile_w - 1) // tile_w
    ny = (height + tile_h - 1) // tile_h
    empty_x = nx * tile_w - width
    empty_y = ny * tile_h - height

    lvl = PyramidLevel(z=0, num_tiles_x=nx, num_tiles_y=ny, empty_pels_x=empty_x, empty_pels_y=empty_y)
    tile_info = TileInfo(tile_width=tile_w, tile_height=tile_h, levels=(lvl,))
    canonical = "https://artsandculture.google.com/asset/synthetic/Synthetic1234"
    manifest = Manifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        asset_id="Synthetic1234",
        asset_url=canonical,
        canonical_url=canonical,
        base_url="https://lh3.googleusercontent.com/ci/Synthetic",
        token="",
        tile_info=tile_info,
        selected_level_z=0,
        metadata=ArtworkMetadata(
            title="Synthetic Masterpiece",
            creator="Test Artist",
            description="Ground truth stitch image",
            source_url=canonical,
            date_created="2026",
            rights="CC0",
        ),
        resolved_at="2026-01-01T00:00:00+00:00",
        cache_key=compute_cache_key(canonical_url=canonical, level=lvl, tile_width=tile_w, tile_height=tile_h),
    )

    tiles_dir = root / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    manifest.save_atomic(root / "manifest.json")

    for ty in range(ny):
        for tx in range(nx):
            tile_canvas = Image.new("RGB", (tile_w, tile_h), (255, 0, 255))  # bright magenta padding on edges
            left = tx * tile_w
            top = ty * tile_h
            crop_w = min(tile_w, width - left)
            crop_h = min(tile_h, height - top)
            tile_canvas.paste(img.crop((left, top, left + crop_w, top + crop_h)), (0, 0))
            tile_canvas.save(tiles_dir / f"0-{tx}-{ty}.tile", format="PNG")

    return img, manifest, root


def test_stitch_lossless_png_exact_pixel_match_with_edge_crop(tmp_path: Path) -> None:
    truth, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset", width=110, height=95, tile_w=64, tile_h=64)
    out = tmp_path / "out.png"

    res = stitch_from_dir(src_dir, output=out, fmt=OutputFormat.PNG, write_sidecar=True)
    assert res.output_path == out
    assert res.width == 110
    assert res.height == 95
    assert res.format == "png"
    assert res.backend == "pillow"
    assert not res.skipped
    assert res.sidecar_path == tmp_path / "out.png.json"

    with Image.open(out) as stitched:
        assert stitched.size == truth.size
        assert list(stitched.getdata()) == list(truth.getdata())

    sidecar = json.loads((tmp_path / "out.png.json").read_text(encoding="utf-8"))
    assert sidecar["title"] == "Synthetic Masterpiece"
    assert sidecar["creator"] == "Test Artist"


def test_stitch_lossy_jpeg_quality_and_exif(tmp_path: Path) -> None:
    truth, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset", width=110, height=95, tile_w=64, tile_h=64)
    out = tmp_path / "out.jpg"

    res = stitch_from_dir(src_dir, output=out, fmt=OutputFormat.JPG, quality=98, write_exif=True)
    assert res.output_path == out
    with Image.open(out) as stitched:
        assert stitched.size == truth.size
        exif = stitched.getexif()
        assert exif.get(315) == "Test Artist"
        # Compute mean absolute pixel error across RGB channels
        t_px = list(truth.getdata())
        s_px = list(stitched.getdata())
        mae = sum(abs(a[c] - b[c]) for a, b in zip(t_px, s_px, strict=True) for c in range(3)) / (len(t_px) * 3)
        assert mae < 5.0


def test_stitch_rejects_missing_and_corrupted_tiles(tmp_path: Path) -> None:
    _, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")
    (src_dir / "tiles" / "0-1-1.tile").unlink()

    with pytest.raises(StitchError, match="missing"):
        stitch_from_dir(src_dir, output=tmp_path / "out.png")

    # Plant corrupted tile
    (src_dir / "tiles" / "0-1-1.tile").write_bytes(b"not an image")
    with pytest.raises(StitchError, match="corrupted"):
        stitch_from_dir(src_dir, output=tmp_path / "out.png")

    # Plant undersized tile (too small to cover edge region)
    Image.new("RGB", (5, 5), (0, 0, 0)).save(src_dir / "tiles" / "0-1-1.tile", format="PNG")
    with pytest.raises(StitchError, match="invalid dimensions"):
        stitch_from_dir(src_dir, output=tmp_path / "out.png")


def test_stitch_conflict_policies_and_atomic_preservation(tmp_path: Path) -> None:
    _, _, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")
    out = tmp_path / "artwork.png"
    out.write_bytes(b"original-valid-file")

    # skip preserves original
    r_skip = stitch_from_dir(src_dir, output=out, conflict=ConflictPolicy.SKIP)
    assert r_skip.skipped
    assert out.read_bytes() == b"original-valid-file"

    # rename creates artwork.2.png
    r_ren = stitch_from_dir(src_dir, output=out, conflict=ConflictPolicy.RENAME)
    assert not r_ren.skipped
    assert r_ren.output_path == tmp_path / "artwork.2.png"
    assert out.read_bytes() == b"original-valid-file"

    # overwrite failure preserves original file untouched
    (src_dir / "tiles" / "0-0-0.tile").write_bytes(b"broken")
    with pytest.raises(StitchError):
        stitch_from_dir(src_dir, output=out, conflict=ConflictPolicy.OVERWRITE)
    assert out.read_bytes() == b"original-valid-file"


def test_stitch_rejects_directory_target(tmp_path: Path) -> None:
    _, manifest, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")
    dir_target = tmp_path / "dir.jpg"
    dir_target.mkdir()
    # Passing a directory whose name has an extension triggers directory check in conflict resolution
    with pytest.raises(OutputConflictError):
        from artx.stitch import resolve_conflict_path

        resolve_conflict_path(dir_target, ConflictPolicy.OVERWRITE)
    assert manifest.tile_count == 4
    assert (src_dir / "manifest.json").exists()


def test_stitch_resource_guards_memory_disk_and_missing_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, manifest, src_dir = _build_ground_truth_tile_dir(tmp_path / "tileset")

    # Simulate low container memory (< peak estimate) and no bigtiff installed
    monkeypatch.setattr("artx.stitch.read_available_memory_bytes", lambda: 10 * 1024 * 1024)
    with pytest.raises(ResourceLimitError, match="exceeds safe in-memory Pillow limit"):
        stitch_tiles(manifest, tiles_dir=src_dir / "tiles", output=tmp_path / "out.jpg", backend=StitchBackend.AUTO)

    # Restore memory, simulate low disk space
    monkeypatch.setattr("artx.stitch.read_available_memory_bytes", lambda: 8 * 1024 * 1024 * 1024)
    Usage = namedtuple("Usage", ["total", "used", "free"])
    monkeypatch.setattr(shutil, "disk_usage", lambda _p: Usage(100, 99, 1))
    with pytest.raises(ResourceLimitError, match="Insufficient disk space"):
        stitch_tiles(manifest, tiles_dir=src_dir / "tiles", output=tmp_path / "out.jpg", backend=StitchBackend.PILLOW)

    # Explicit unavailable optional backend raises BackendUnavailableError
    with pytest.raises(BackendUnavailableError):
        stitch_tiles(manifest, tiles_dir=src_dir / "tiles", output=tmp_path / "out.tif", backend=StitchBackend.BIGTIFF)
    with pytest.raises(BackendUnavailableError):
        stitch_tiles(manifest, tiles_dir=src_dir / "tiles", output=tmp_path / "out.jpg", backend=StitchBackend.PYVIPS)
