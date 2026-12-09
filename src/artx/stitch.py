"""Phase 3 — Stitch: 100% offline tile validation, resource-safe stitching, and atomic image publication."""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, cast

from PIL import Image, UnidentifiedImageError

from .errors import (
    BackendUnavailableError,
    InvalidInputError,
    OutputConflictError,
    ResourceLimitError,
    StitchError,
)
from .models import (
    ArtworkMetadata,
    ConflictPolicy,
    Manifest,
    OutputFormat,
    StitchBackend,
    StitchResult,
    atomic_write_text,
)

# Conservative fallback when OS memory cannot be probed
UNKNOWN_MEMORY_PILLOW_PEAK_CAP_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
PILLOW_MEMORY_OVERHEAD_FACTOR = 1.6
PILLOW_MEMORY_BASE_OVERHEAD_BYTES = 64 * 1024 * 1024  # 64 MiB
MEMORY_SAFETY_RATIO = 0.60


def sanitize_filename(name: str) -> str:
    """Turn an artwork title into a safe cross-platform filename stem."""
    cleaned = re.sub(r"\s+", " ", name).strip()
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", cleaned)
    cleaned = cleaned.strip(". ")
    return cleaned[:160] or "google-art"


def format_bytes(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TiB"


def _read_cgroup_available_memory_bytes() -> int | None:
    """Read remaining memory under Linux cgroup v2 or v1 limits, if bounded."""
    # cgroup v2
    v2_max = Path("/sys/fs/cgroup/memory.max")
    v2_cur = Path("/sys/fs/cgroup/memory.current")
    if v2_max.exists() and v2_cur.exists():
        try:
            raw_max = v2_max.read_text(encoding="utf-8").strip()
            if raw_max != "max":
                limit = int(raw_max)
                current = int(v2_cur.read_text(encoding="utf-8").strip())
                if limit > 0:
                    return max(0, limit - current)
        except (OSError, ValueError):
            pass

    # cgroup v1
    v1_max = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    v1_cur = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if v1_max.exists() and v1_cur.exists():
        try:
            limit = int(v1_max.read_text(encoding="utf-8").strip())
            current = int(v1_cur.read_text(encoding="utf-8").strip())
            # Ignore kernel sentinel values (~2^63) indicating unlimited cgroup v1
            if 0 < limit < (1 << 60):
                return max(0, limit - current)
        except (OSError, ValueError):
            pass

    return None


def _read_host_available_memory_bytes() -> int | None:
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            pass

    if hasattr(os, "sysconf"):
        names = getattr(os, "sysconf_names", {})
        if "SC_AVPHYS_PAGES" in names and "SC_PAGE_SIZE" in names:
            try:
                pages = int(os.sysconf("SC_AVPHYS_PAGES"))
                page_size = int(os.sysconf("SC_PAGE_SIZE"))
                if pages > 0 and page_size > 0:
                    return pages * page_size
            except (OSError, ValueError):
                pass
    return None


def read_available_memory_bytes() -> int | None:
    """Return available memory in bytes, respecting both host and Linux container cgroup limits."""
    host = _read_host_available_memory_bytes()
    cgroup = _read_cgroup_available_memory_bytes()
    if host is not None and cgroup is not None:
        return min(host, cgroup)
    return cgroup if cgroup is not None else host


def estimate_pillow_peak_memory_bytes(width: int, height: int) -> int:
    """Estimate realistic peak RAM for in-memory Pillow stitching + encoding."""
    raw_rgb = width * height * 3
    return int(raw_rgb * PILLOW_MEMORY_OVERHEAD_FACTOR) + PILLOW_MEMORY_BASE_OVERHEAD_BYTES


def estimate_disk_required_bytes(width: int, height: int, fmt: OutputFormat, backend: StitchBackend) -> int:
    """Estimate peak temporary + output disk bytes needed for stitching."""
    raw_rgb = width * height * 3
    margin = 16 * 1024 * 1024  # 16 MiB headroom
    if backend is StitchBackend.BIGTIFF:
        return int(raw_rgb * 1.1) + margin
    if fmt in {OutputFormat.PNG, OutputFormat.TIF}:
        return int(raw_rgb * 0.8) + margin
    return int(raw_rgb * 0.25) + margin


def check_disk_space(output_path: Path, required_bytes: int) -> None:
    """Verify the target filesystem has enough free space before stitching."""
    probe = output_path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        free_bytes = shutil.disk_usage(probe).free
    except OSError:
        return
    if free_bytes < required_bytes:
        raise ResourceLimitError(
            f"Insufficient disk space at '{probe}': need about {format_bytes(required_bytes)}, "
            f"available {format_bytes(free_bytes)}.",
            details={"required_bytes": required_bytes, "available_bytes": free_bytes, "path": str(probe)},
            hint="Free up disk space, choose another output directory, or select a smaller resolution.",
        )


def _load_bigtiff_modules() -> tuple[ModuleType, ModuleType]:
    try:
        return import_module("numpy"), import_module("tifffile")
    except Exception as exc:
        raise BackendUnavailableError(
            "BigTIFF backend requires optional dependencies `numpy` and `tifffile`.",
            hint="Install with `uv sync --extra large-images` or `pip install 'artx[large-images]'`.",
        ) from exc


def _load_pyvips_module() -> ModuleType:
    try:
        return import_module("pyvips")
    except Exception as exc:
        raise BackendUnavailableError(
            "pyvips backend requires optional dependency `pyvips` and native `libvips`.",
            hint="Install libvips on your OS and `pip install 'artx[vips]'`.",
        ) from exc


def check_backend_available(backend: StitchBackend) -> None:
    """Pre-flight check verifying optional backend dependencies before starting work."""
    if backend is StitchBackend.BIGTIFF:
        _load_bigtiff_modules()
    elif backend is StitchBackend.PYVIPS:
        _load_pyvips_module()


def has_safe_pillow_memory(width: int, height: int) -> bool:
    peak = estimate_pillow_peak_memory_bytes(width, height)
    available = read_available_memory_bytes()
    if available is None:
        return peak <= UNKNOWN_MEMORY_PILLOW_PEAK_CAP_BYTES
    return peak <= int(available * MEMORY_SAFETY_RATIO)


def choose_backend(
    manifest: Manifest,
    requested: StitchBackend = StitchBackend.AUTO,
) -> StitchBackend:
    """Choose the stitch backend for `manifest`, validating memory budget and optional dependencies."""
    width, height = manifest.image_width, manifest.image_height
    if requested is StitchBackend.AUTO:
        if has_safe_pillow_memory(width, height):
            return StitchBackend.PILLOW
        # Large image: prefer BigTIFF if available, else report clear ResourceLimitError
        try:
            _load_bigtiff_modules()
            return StitchBackend.BIGTIFF
        except BackendUnavailableError as exc:
            peak = estimate_pillow_peak_memory_bytes(width, height)
            avail = read_available_memory_bytes()
            avail_text = format_bytes(avail) if avail is not None else "unknown"
            raise ResourceLimitError(
                f"Image ({width}x{height}) exceeds safe in-memory Pillow limit "
                f"(estimated peak {format_bytes(peak)}, available RAM {avail_text}) "
                "and optional BigTIFF dependencies are not installed.",
                details={"width": width, "height": height, "estimated_peak_bytes": peak},
                hint="Use a smaller `--size` / `--max-dimension`, or install `artx[large-images]` for BigTIFF.",
            ) from exc

    if requested is StitchBackend.PILLOW:
        if not has_safe_pillow_memory(width, height):
            peak = estimate_pillow_peak_memory_bytes(width, height)
            avail = read_available_memory_bytes()
            avail_text = format_bytes(avail) if avail is not None else "unknown"
            raise ResourceLimitError(
                f"Image ({width}x{height}) is too large for safe in-memory Pillow stitching "
                f"(estimated peak {format_bytes(peak)}, available RAM {avail_text}).",
                details={"width": width, "height": height, "estimated_peak_bytes": peak},
                hint="Use `--size large` / `--max-dimension`, or use `--backend bigtiff` with `artx[large-images]`.",
            )
        return StitchBackend.PILLOW

    check_backend_available(requested)
    return requested


def build_exif_bytes(metadata: ArtworkMetadata) -> bytes:
    """Build EXIF payload for JPEG/WebP/TIFF output via Pillow."""
    exif = Image.Exif()

    def _utf16le(value: str) -> bytes:
        return value.encode("utf-16le") + b"\x00\x00"

    def _set(tag: int, value: str | bytes) -> None:
        cast(Any, exif)[tag] = value

    comment_parts = []
    if metadata.source_url:
        comment_parts.append(f"Source URL: {metadata.source_url}")
    if metadata.date_created:
        comment_parts.append(f"Date Created: {metadata.date_created}")
    if metadata.external_link:
        comment_parts.append(f"External Link: {metadata.external_link}")
    if metadata.partner:
        comment_parts.append(f"Partner: {metadata.partner}")
    if metadata.rights:
        comment_parts.append(f"Rights: {metadata.rights}")
    comment = " | ".join(comment_parts)

    if metadata.description:
        _set(270, metadata.description[:2000])
    if metadata.creator:
        _set(315, metadata.creator[:512])
        _set(40093, _utf16le(metadata.creator[:512]))
    if metadata.rights:
        _set(33432, metadata.rights[:2000])
    if metadata.title:
        _set(40091, _utf16le(metadata.title[:512]))
    if comment:
        _set(40092, _utf16le(comment[:1500]))
        _set(37510, b"ASCII\x00\x00\x00" + comment[:1500].encode("ascii", errors="replace"))

    return exif.tobytes()


def write_metadata_sidecar(output_path: Path, metadata: ArtworkMetadata) -> Path:
    """Atomically write `<output_path>.json` metadata sidecar."""
    sidecar_path = output_path.with_suffix(output_path.suffix + ".json")
    payload = json.dumps(metadata.to_dict(), ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(sidecar_path, payload)
    return sidecar_path


def resolve_output_path(
    output: Path | None,
    manifest: Manifest,
    *,
    fmt: OutputFormat,
    backend: StitchBackend,
) -> tuple[Path, OutputFormat]:
    """Resolve concrete output file path and effective format."""
    effective_fmt = OutputFormat.TIF if backend is StitchBackend.BIGTIFF else fmt
    default_name = f"{sanitize_filename(manifest.metadata.title)}{effective_fmt.extension}"

    if output is None:
        return Path.cwd() / default_name, effective_fmt

    if output.exists() and output.is_dir():
        return output / default_name, effective_fmt

    # Treat paths without an image extension as target directories if they end with separator or have no suffix
    if not output.suffix:
        return output / default_name, effective_fmt

    if backend is StitchBackend.BIGTIFF and output.suffix.lower() not in {".tif", ".tiff"}:
        return output.with_suffix(".tif"), OutputFormat.TIF

    inferred_fmt = OutputFormat.from_str(output.suffix)
    return output, inferred_fmt


def resolve_conflict_path(target: Path, policy: ConflictPolicy) -> tuple[Path, bool]:
    """Apply conflict policy. Returns `(final_path, should_skip)`."""
    if target.exists() and target.is_dir():
        raise OutputConflictError(f"Output target '{target}' is a directory, not a file")

    if not target.exists():
        return target, False

    if policy is ConflictPolicy.SKIP:
        return target, True
    if policy is ConflictPolicy.OVERWRITE:
        return target, False

    # RENAME
    index = 2
    while True:
        candidate = target.with_name(f"{target.stem}.{index}{target.suffix}")
        if not candidate.exists():
            return candidate, False
        index += 1


@contextmanager
def staged_output_file(target: Path, *, overwrite: bool) -> Iterator[Path]:
    """Encode into a unique staging file and atomically publish only after encoding succeeds."""
    if target.exists() and target.is_dir():
        raise OutputConflictError(f"Output target '{target}' is a directory, not a file")

    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.stem}.", suffix=target.suffix, dir=target.parent)
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        yield tmp_path
        if overwrite:
            os.replace(tmp_path, target)
        elif os.name == "nt":
            try:
                os.rename(tmp_path, target)
            except FileExistsError as exc:
                raise OutputConflictError(f"Output file '{target}' already exists") from exc
        else:
            try:
                os.link(tmp_path, target)
            except FileExistsError as exc:
                raise OutputConflictError(f"Output file '{target}' already exists") from exc
            except OSError:
                # Filesystems without hardlink support (e.g. FAT/exFAT): check and replace
                if target.exists():
                    raise OutputConflictError(f"Output file '{target}' already exists") from None
                os.replace(tmp_path, target)
    finally:
        tmp_path.unlink(missing_ok=True)


def _locate_and_verify_tile_paths(manifest: Manifest, tiles_dir: Path) -> dict[tuple[int, int], Path]:
    """Verify every required tile file exists in `tiles_dir` before starting stitching."""
    if not tiles_dir.is_dir():
        raise StitchError(f"Tiles directory does not exist: {tiles_dir}")

    level = manifest.selected_level
    tile_paths: dict[tuple[int, int], Path] = {}
    missing: list[str] = []

    for y in range(level.num_tiles_y):
        for x in range(level.num_tiles_x):
            path = tiles_dir / f"{level.z}-{x}-{y}.tile"
            if not path.is_file() or path.stat().st_size == 0:
                missing.append(f"({x},{y})")
            else:
                tile_paths[(x, y)] = path

    if missing:
        sample = ", ".join(missing[:10])
        suffix = f" (+{len(missing) - 10} more)" if len(missing) > 10 else ""
        raise StitchError(
            f"Cannot stitch incomplete tile set: {len(missing)}/{level.tile_count} tile(s) missing: {sample}{suffix}",
            details={"missing_count": len(missing), "total_tiles": level.tile_count},
            hint="Re-run `artx fetch` on this directory to download missing tiles before stitching.",
        )

    return tile_paths


def _open_validated_tile(
    path: Path,
    *,
    x: int,
    y: int,
    tile_width: int,
    tile_height: int,
    expected_w: int,
    expected_h: int,
) -> Image.Image:
    """Open, fully decode, validate dimensions, and return an RGB tile without redundant copying."""
    raw: Image.Image | None = None
    try:
        raw = Image.open(path)
        raw.load()
        w, h = raw.size
        if w < expected_w or h < expected_h or w > tile_width or h > tile_height:
            raise StitchError(
                f"Tile ({x}, {y}) has invalid dimensions {w}x{h} "
                f"(expected at least {expected_w}x{expected_h}, max {tile_width}x{tile_height})",
                details={"x": x, "y": y, "width": w, "height": h},
            )
        if raw.mode != "RGB":
            rgb = raw.convert("RGB")
            raw.close()
            raw = rgb
        if w != expected_w or h != expected_h:
            cropped = raw.crop((0, 0, expected_w, expected_h))
            raw.close()
            return cropped
        return raw
    except StitchError:
        if raw is not None:
            raw.close()
        raise
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        if raw is not None:
            raw.close()
        raise StitchError(
            f"Tile ({x}, {y}) at '{path}' is corrupted or unreadable: {exc}",
            details={"x": x, "y": y, "path": str(path)},
            hint="Delete the corrupted tile or re-run `artx fetch` to automatically repair it.",
        ) from exc


def _stitch_pillow(
    manifest: Manifest,
    tile_paths: dict[tuple[int, int], Path],
    output_path: Path,
    *,
    fmt: OutputFormat,
    quality: int,
    write_exif: bool,
    overwrite: bool,
    optimize_jpeg: bool = False,
) -> None:
    level = manifest.selected_level
    tile_w = manifest.tile_info.tile_width
    tile_h = manifest.tile_info.tile_height
    img_w = manifest.image_width
    img_h = manifest.image_height

    tile_tasks: list[tuple[int, int, int, int, int, int, Path]] = []
    for y in range(level.num_tiles_y):
        top = y * tile_h
        expected_h = min(tile_h, img_h - top)
        for x in range(level.num_tiles_x):
            left = x * tile_w
            expected_w = min(tile_w, img_w - left)
            tile_tasks.append((x, y, left, top, expected_w, expected_h, tile_paths[(x, y)]))

    decode_workers = min(os.cpu_count() or 4, 8, len(tile_tasks))

    with closing(Image.new("RGB", (img_w, img_h))) as canvas:
        if decode_workers <= 1 or len(tile_tasks) <= 4:
            for x, y, left, top, expected_w, expected_h, path in tile_tasks:
                with closing(
                    _open_validated_tile(
                        path,
                        x=x,
                        y=y,
                        tile_width=tile_w,
                        tile_height=tile_h,
                        expected_w=expected_w,
                        expected_h=expected_h,
                    )
                ) as tile_img:
                    canvas.paste(tile_img, (left, top))
        else:
            # Bounded sliding window keeps at most 2 * decode_workers decoded tiles in RAM
            # while libjpeg/libpng release the GIL across CPU cores.
            max_in_flight = decode_workers * 2
            pending: list[tuple[int, int, Future[Image.Image]]] = []
            task_iter = iter(tile_tasks)

            with ThreadPoolExecutor(max_workers=decode_workers) as pool:
                def _submit_next() -> bool:
                    item = next(task_iter, None)
                    if item is None:
                        return False
                    x, y, left, top, expected_w, expected_h, path = item
                    fut = pool.submit(
                        _open_validated_tile,
                        path,
                        x=x,
                        y=y,
                        tile_width=tile_w,
                        tile_height=tile_h,
                        expected_w=expected_w,
                        expected_h=expected_h,
                    )
                    pending.append((left, top, fut))
                    return True

                try:
                    for _ in range(max_in_flight):
                        if not _submit_next():
                            break
                    idx = 0
                    while idx < len(pending):
                        left, top, fut = pending[idx]
                        idx += 1
                        with closing(fut.result()) as tile_img:
                            canvas.paste(tile_img, (left, top))
                        _submit_next()
                except Exception:
                    for _, _, fut in pending[idx:]:
                        fut.cancel()
                        if fut.done() and not fut.cancelled():
                            try:
                                fut.result().close()
                            except Exception:
                                pass
                    raise

        save_kwargs: dict[str, Any] = {}
        pil_format = {
            OutputFormat.JPG: "JPEG",
            OutputFormat.PNG: "PNG",
            OutputFormat.WEBP: "WEBP",
            OutputFormat.TIF: "TIFF",
        }[fmt]

        if fmt in {OutputFormat.JPG, OutputFormat.WEBP}:
            save_kwargs["quality"] = quality
        if fmt is OutputFormat.JPG and optimize_jpeg:
            save_kwargs["optimize"] = True
        if write_exif:
            if fmt is OutputFormat.PNG:
                raise InvalidInputError("EXIF embedding is not supported for PNG; use --write-sidecar instead.")
            save_kwargs["exif"] = build_exif_bytes(manifest.metadata)

        with staged_output_file(output_path, overwrite=overwrite) as staging:
            canvas.save(staging, format=pil_format, **save_kwargs)


def _stitch_bigtiff(
    manifest: Manifest,
    tile_paths: dict[tuple[int, int], Path],
    output_path: Path,
    *,
    write_exif: bool,
    overwrite: bool,
) -> None:
    if write_exif:
        raise InvalidInputError(
            "EXIF embedding is not supported with the bigtiff backend; use --write-sidecar instead."
        )
    numpy, tifffile = _load_bigtiff_modules()
    level = manifest.selected_level
    tile_w = manifest.tile_info.tile_width
    tile_h = manifest.tile_info.tile_height
    img_w = manifest.image_width
    img_h = manifest.image_height

    with staged_output_file(output_path, overwrite=overwrite) as staging:
        canvas = tifffile.memmap(
            str(staging),
            shape=(img_h, img_w, 3),
            dtype=numpy.uint8,
            bigtiff=True,
            photometric="rgb",
        )
        try:
            for y in range(level.num_tiles_y):
                top = y * tile_h
                expected_h = min(tile_h, img_h - top)
                for x in range(level.num_tiles_x):
                    left = x * tile_w
                    expected_w = min(tile_w, img_w - left)
                    with closing(
                        _open_validated_tile(
                            tile_paths[(x, y)],
                            x=x,
                            y=y,
                            tile_width=tile_w,
                            tile_height=tile_h,
                            expected_w=expected_w,
                            expected_h=expected_h,
                        )
                    ) as tile_img:
                        canvas[top : top + expected_h, left : left + expected_w, :] = numpy.asarray(
                            tile_img, dtype=numpy.uint8
                        )
                canvas.flush()
        finally:
            del canvas


def _stitch_pyvips(
    manifest: Manifest,
    tile_paths: dict[tuple[int, int], Path],
    output_path: Path,
    *,
    fmt: OutputFormat,
    quality: int,
    write_exif: bool,
    overwrite: bool,
) -> None:
    if write_exif:
        raise InvalidInputError(
            "EXIF embedding is not supported with the pyvips backend; use --write-sidecar instead."
        )
    pyvips = _load_pyvips_module()
    level = manifest.selected_level
    tile_w = manifest.tile_info.tile_width
    tile_h = manifest.tile_info.tile_height
    img_w = manifest.image_width
    img_h = manifest.image_height

    rows: list[Any] = []
    with ExitStack():
        for y in range(level.num_tiles_y):
            top = y * tile_h
            expected_h = min(tile_h, img_h - top)
            row_tiles: list[Any] = []
            for x in range(level.num_tiles_x):
                left = x * tile_w
                expected_w = min(tile_w, img_w - left)
                tile = pyvips.Image.new_from_file(str(tile_paths[(x, y)]), access="sequential")
                if tile.width < expected_w or tile.height < expected_h:
                    raise StitchError(
                        f"Tile ({x}, {y}) has invalid dimensions {tile.width}x{tile.height} "
                        f"(expected at least {expected_w}x{expected_h})"
                    )
                if tile.width != expected_w or tile.height != expected_h:
                    tile = tile.crop(0, 0, expected_w, expected_h)
                row_tiles.append(tile)
            rows.append(pyvips.Image.arrayjoin(row_tiles, across=len(row_tiles), shim=0))

        final_image = pyvips.Image.arrayjoin(rows, across=1, shim=0)
        save_opts: dict[str, Any] = {}
        if fmt is OutputFormat.JPG:
            save_opts.update(Q=quality, optimize_coding=True)
        elif fmt is OutputFormat.WEBP:
            save_opts["Q"] = quality

        with staged_output_file(output_path, overwrite=overwrite) as staging:
            final_image.write_to_file(str(staging), **save_opts)


def stitch_from_dir(
    source_dir: Path,
    *,
    output: Path | None = None,
    fmt: OutputFormat = OutputFormat.JPG,
    quality: int = 95,
    backend: StitchBackend = StitchBackend.AUTO,
    conflict: ConflictPolicy = ConflictPolicy.SKIP,
    write_exif: bool = False,
    write_sidecar: bool = False,
) -> StitchResult:
    """Offline entry point: load Manifest from `source_dir` and stitch `source_dir/tiles`."""
    manifest = Manifest.load(source_dir)
    base_dir = source_dir.parent if source_dir.is_file() else source_dir
    tiles_dir = base_dir / "tiles"
    return stitch_tiles(
        manifest,
        tiles_dir=tiles_dir,
        output=output,
        fmt=fmt,
        quality=quality,
        backend=backend,
        conflict=conflict,
        write_exif=write_exif,
        write_sidecar=write_sidecar,
    )


def stitch_tiles(
    manifest: Manifest,
    *,
    tiles_dir: Path,
    output: Path | None = None,
    fmt: OutputFormat = OutputFormat.JPG,
    quality: int = 95,
    backend: StitchBackend = StitchBackend.AUTO,
    conflict: ConflictPolicy = ConflictPolicy.SKIP,
    write_exif: bool = False,
    write_sidecar: bool = False,
) -> StitchResult:
    """Stitch validated local tiles into the final image with atomic publication."""
    if not 1 <= quality <= 100:
        raise InvalidInputError(f"Image quality must be between 1 and 100 (got {quality})")

    selected_backend = choose_backend(manifest, backend)
    raw_target, effective_fmt = resolve_output_path(output, manifest, fmt=fmt, backend=selected_backend)
    final_target, should_skip = resolve_conflict_path(raw_target, conflict)

    if should_skip:
        return StitchResult(
            output_path=final_target,
            width=manifest.image_width,
            height=manifest.image_height,
            format=effective_fmt.value,
            backend=selected_backend.value,
            tile_count=manifest.tile_count,
            bytes_written=final_target.stat().st_size if final_target.exists() else 0,
            skipped=True,
        )

    tile_paths = _locate_and_verify_tile_paths(manifest, tiles_dir)
    required_disk = estimate_disk_required_bytes(
        manifest.image_width,
        manifest.image_height,
        effective_fmt,
        selected_backend,
    )
    check_disk_space(final_target, required_disk)

    overwrite_flag = conflict is ConflictPolicy.OVERWRITE
    if selected_backend is StitchBackend.PILLOW:
        _stitch_pillow(
            manifest,
            tile_paths,
            final_target,
            fmt=effective_fmt,
            quality=quality,
            write_exif=write_exif,
            overwrite=overwrite_flag,
        )
    elif selected_backend is StitchBackend.BIGTIFF:
        _stitch_bigtiff(
            manifest,
            tile_paths,
            final_target,
            write_exif=write_exif,
            overwrite=overwrite_flag,
        )
    else:
        _stitch_pyvips(
            manifest,
            tile_paths,
            final_target,
            fmt=effective_fmt,
            quality=quality,
            write_exif=write_exif,
            overwrite=overwrite_flag,
        )

    sidecar_path = write_metadata_sidecar(final_target, manifest.metadata) if write_sidecar else None

    return StitchResult(
        output_path=final_target,
        width=manifest.image_width,
        height=manifest.image_height,
        format=effective_fmt.value,
        backend=selected_backend.value,
        tile_count=manifest.tile_count,
        bytes_written=final_target.stat().st_size,
        skipped=False,
        sidecar_path=sidecar_path,
    )
