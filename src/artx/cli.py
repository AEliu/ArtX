"""Lightweight stdlib argparse CLI for ArtX with lazy imports and structured JSON output."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import __version__
from .errors import ArtXError, ExitCode, InvalidInputError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="artx",
        description="Resolve, fetch, and stitch high-resolution Google Arts & Culture artwork images.",
        epilog=(
            "Exit codes: 0=ok/skipped, 2=usage/invalid input, 3=resolve/protocol error, "
            "4=fetch/network error, 5=stitch/resource error, 6=io/conflict/lock error, 130=interrupted."
        ),
    )
    parser.add_argument("--version", action="version", version=f"artx {__version__}")

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")

    # Common JSON / verbosity flags helper
    def _add_common(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--json",
            action="store_true",
            help="Emit machine-readable JSON on stdout and keep diagnostics on stderr.",
        )
        sub.add_argument(
            "--verbose",
            action="store_true",
            help="Write progress and diagnostic messages to stderr.",
        )

    def _add_network(sub: argparse.ArgumentParser) -> None:
        sub.add_argument("--timeout", type=float, default=30.0, help="HTTP timeout in seconds (default: 30).")
        sub.add_argument("--proxy", default=None, help="HTTP/HTTPS proxy URL (never saved into manifests).")

    def _add_size(sub: argparse.ArgumentParser) -> None:
        size_group = sub.add_mutually_exclusive_group()
        size_group.add_argument(
            "--size",
            choices=("preview", "medium", "large", "max"),
            default="max",
            help="Target resolution preset (default: max).",
        )
        size_group.add_argument(
            "--max-dimension",
            type=int,
            default=None,
            help="Select the highest pyramid level whose longest edge <= N pixels.",
        )
        size_group.add_argument(
            "--level",
            type=int,
            default=None,
            help="Select an explicit pyramid zoom level z (0-indexed).",
        )

    def _add_stitch_opts(sub: argparse.ArgumentParser) -> None:
        sub.add_argument(
            "--format",
            dest="fmt",
            choices=("jpg", "png", "webp", "tif"),
            default="jpg",
            help="Output image format when output path has no image extension (default: jpg).",
        )
        sub.add_argument("--quality", type=int, default=95, help="JPEG/WebP quality 1-100 (default: 95).")
        sub.add_argument(
            "--backend",
            choices=("auto", "pillow", "bigtiff", "pyvips"),
            default="auto",
            help="Stitching backend (default: auto).",
        )
        sub.add_argument(
            "--conflict",
            choices=("skip", "overwrite", "rename"),
            default="skip",
            help="Behavior when output file already exists (default: skip).",
        )
        sub.add_argument("--write-exif", action="store_true", help="Embed artwork metadata into EXIF (JPEG/WebP/TIFF).")
        sub.add_argument("--write-sidecar", action="store_true", help="Write <output>.json metadata sidecar.")

    # 1. resolve
    p_resolve = subparsers.add_parser(
        "resolve",
        help="Resolve an artwork URL or Asset ID into a versioned manifest.",
    )
    p_resolve.add_argument("target", help="Google Arts & Culture URL, g.co/arts short link, or Asset ID.")
    p_resolve.add_argument("-o", "--output", type=Path, default=None, help="Write manifest JSON to this path.")
    _add_size(p_resolve)
    _add_network(p_resolve)
    _add_common(p_resolve)

    # 2. fetch
    p_fetch = subparsers.add_parser(
        "fetch",
        help="Fetch tiles described by a manifest into a local tile cache.",
    )
    p_fetch.add_argument("manifest", type=Path, help="Path to manifest.json or directory containing it.")
    p_fetch.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Target directory for manifest.json and tiles/ (defaults to manifest directory or ./.artx-cache/<key>).",
    )
    p_fetch.add_argument("--workers", type=int, default=16, help="Bounded concurrent tile workers (default: 16).")
    p_fetch.add_argument("--retries", type=int, default=4, help="Max attempts per tile (default: 4).")
    p_fetch.add_argument(
        "--fail-fast",
        action="store_true",
        help="Stop launching new tiles on first unrecoverable error.",
    )
    _add_network(p_fetch)
    _add_common(p_fetch)

    # 3. stitch
    p_stitch = subparsers.add_parser(
        "stitch",
        help="Offline stitch a local manifest.json + tiles/ directory into a final image.",
    )
    p_stitch.add_argument("source", type=Path, help="Path to tile cache directory or manifest.json.")
    p_stitch.add_argument("-o", "--output", type=Path, default=None, help="Output image file or directory.")
    _add_stitch_opts(p_stitch)
    _add_common(p_stitch)

    # 4. download
    p_download = subparsers.add_parser(
        "download",
        help="Full workflow: resolve, fetch, and stitch an artwork in one command.",
    )
    p_download.add_argument("target", help="Google Arts & Culture URL, g.co/arts short link, or Asset ID.")
    p_download.add_argument("-o", "--output", type=Path, default=None, help="Output image file or directory.")
    p_download.add_argument("--workers", type=int, default=16, help="Bounded concurrent tile workers (default: 16).")
    p_download.add_argument("--retries", type=int, default=4, help="Max attempts per tile (default: 4).")
    p_download.add_argument("--cache-dir", type=Path, default=None, help="Cache root directory.")
    p_download.add_argument("--keep-cache", action="store_true", help="Keep tile cache after stitching succeeds.")
    p_download.add_argument("--tiles-only", action="store_true", help="Fetch tiles into cache and skip stitching.")
    p_download.add_argument("--fail-fast", action="store_true", help="Stop launching new tiles on first error.")
    _add_size(p_download)
    _add_stitch_opts(p_download)
    _add_network(p_download)
    _add_common(p_download)

    return parser


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _log_stderr(message: str, *, verbose: bool) -> None:
    if verbose:
        sys.stderr.write(f"[artx] {message}\n")
        sys.stderr.flush()


def _make_progress_cb(*, json_mode: bool, verbose: bool) -> Any:
    if json_mode and not verbose:
        return None
    if not verbose and not sys.stderr.isatty():
        return None
    last_reported = -1

    def _cb(done: int, total: int) -> None:
        nonlocal last_reported
        if total <= 0:
            return
        step = max(1, total // 20)
        if done == total or done - last_reported >= step:
            last_reported = done
            sys.stderr.write(f"[artx] tiles: {done}/{total}\n")
            sys.stderr.flush()

    return _cb


def _handle_resolve(args: argparse.Namespace) -> int:
    from .models import SizePreset
    from .resolve import resolve_artwork

    _log_stderr(f"Resolving {args.target}", verbose=args.verbose)
    manifest = resolve_artwork(
        args.target,
        size=SizePreset(args.size),
        max_dimension=args.max_dimension,
        level=args.level,
        timeout=args.timeout,
        proxy_url=args.proxy,
    )
    saved_path: Path | None = None
    if args.output is not None:
        saved_path = manifest.save_atomic(args.output)

    data = manifest.to_dict()
    if saved_path is not None:
        data["manifest_path"] = str(saved_path)

    if args.json:
        _emit_json({"ok": True, "command": "resolve", "status": "succeeded", "data": data})
    else:
        print(f"Title: {manifest.metadata.title}")
        print(f"URL: {manifest.canonical_url}")
        print(
            f"Selected level: z={manifest.selected_level_z} "
            f"({manifest.image_width}x{manifest.image_height}, {manifest.tile_count} tiles)"
        )
        print(f"Cache key: {manifest.cache_key}")
        if saved_path is not None:
            print(f"Saved manifest: {saved_path}")
    return int(ExitCode.OK)


def _handle_fetch(args: argparse.Namespace) -> int:
    from .fetch import RetryPolicy, fetch_tiles, resolve_cache_dir
    from .models import Manifest

    manifest = Manifest.load(args.manifest)
    if args.cache_dir is not None:
        cache_dir = args.cache_dir
    elif args.manifest.is_dir():
        cache_dir = args.manifest
    else:
        cache_dir = resolve_cache_dir(args.manifest.parent / ".artx-cache", manifest)

    _log_stderr(f"Fetching {manifest.tile_count} tiles into {cache_dir}", verbose=args.verbose)
    result = fetch_tiles(
        manifest,
        cache_dir=cache_dir,
        workers=args.workers,
        timeout=args.timeout,
        retry_policy=RetryPolicy(max_attempts=args.retries),
        proxy_url=args.proxy,
        fail_fast=args.fail_fast,
        on_progress=_make_progress_cb(json_mode=args.json, verbose=args.verbose),
    )

    ok = result.is_complete
    if args.json:
        _emit_json(
            {
                "ok": ok,
                "command": "fetch",
                "status": "succeeded" if ok else result.status,
                "data": result.to_dict(),
            }
        )
    else:
        print(
            f"Fetch {result.status}: {result.cached_tiles} cached, "
            f"{result.downloaded_tiles} downloaded, {result.repaired_tiles} repaired, "
            f"{result.failed_tiles} failed -> {result.cache_dir}"
        )
        for err in result.errors[:5]:
            sys.stderr.write(f"error: {err}\n")

    return int(ExitCode.OK if ok else ExitCode.FETCH_ERROR)


def _handle_stitch(args: argparse.Namespace) -> int:
    from .models import ConflictPolicy, OutputFormat, StitchBackend
    from .stitch import stitch_from_dir

    _log_stderr(f"Stitching tiles from {args.source}", verbose=args.verbose)
    result = stitch_from_dir(
        args.source,
        output=args.output,
        fmt=OutputFormat.from_str(args.fmt),
        quality=args.quality,
        backend=StitchBackend(args.backend),
        conflict=ConflictPolicy(args.conflict),
        write_exif=args.write_exif,
        write_sidecar=args.write_sidecar,
    )
    status = "skipped" if result.skipped else "succeeded"
    if args.json:
        _emit_json({"ok": True, "command": "stitch", "status": status, "data": result.to_dict()})
    else:
        verb = "Skipped (already exists)" if result.skipped else "Stitched"
        print(
            f"{verb}: {result.output_path} "
            f"({result.width}x{result.height}, {result.format}, backend={result.backend})"
        )
    return int(ExitCode.OK)


def _handle_download(args: argparse.Namespace) -> int:
    from .fetch import RetryPolicy
    from .models import ConflictPolicy, OutputFormat, SizePreset, StitchBackend
    from .workflow import download_artwork

    _log_stderr(f"Downloading {args.target}", verbose=args.verbose)
    result = download_artwork(
        args.target,
        output=args.output,
        size=SizePreset(args.size),
        max_dimension=args.max_dimension,
        level=args.level,
        fmt=OutputFormat.from_str(args.fmt),
        quality=args.quality,
        workers=args.workers,
        timeout=args.timeout,
        retry_policy=RetryPolicy(max_attempts=args.retries),
        proxy_url=args.proxy,
        backend=StitchBackend(args.backend),
        conflict=ConflictPolicy(args.conflict),
        cache_root=args.cache_dir,
        keep_cache=args.keep_cache,
        tiles_only=args.tiles_only,
        write_exif=args.write_exif,
        write_sidecar=args.write_sidecar,
        fail_fast=args.fail_fast,
        on_progress=_make_progress_cb(json_mode=args.json, verbose=args.verbose),
    )

    if args.json:
        _emit_json({"ok": True, "command": "download", "status": result.status, "data": result.to_dict()})
    else:
        if result.stitch is not None:
            verb = "Skipped (already exists)" if result.stitch.skipped else "Saved"
            print(
                f"{verb}: {result.stitch.output_path} "
                f"({result.stitch.width}x{result.stitch.height}, {result.stitch.format}, "
                f"backend={result.stitch.backend})"
            )
        elif result.tiles_dir is not None:
            print(f"Fetched tiles: {result.tiles_dir} ({result.manifest.tile_count} tiles)")
    return int(ExitCode.OK)


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.USAGE)

    if not args.command:
        parser.print_help(sys.stderr)
        return int(ExitCode.USAGE)

    json_mode = bool(getattr(args, "json", False))
    handlers = {
        "resolve": _handle_resolve,
        "fetch": _handle_fetch,
        "stitch": _handle_stitch,
        "download": _handle_download,
    }

    try:
        if getattr(args, "timeout", 1.0) <= 0:
            raise InvalidInputError("--timeout must be positive")
        return handlers[args.command](args)
    except KeyboardInterrupt:
        if json_mode:
            _emit_json(
                {
                    "ok": False,
                    "command": args.command,
                    "status": "interrupted",
                    "error": {
                        "code": "interrupted",
                        "message": "Operation interrupted by user.",
                        "exit_code": int(ExitCode.INTERRUPTED),
                    },
                }
            )
        else:
            sys.stderr.write("Interrupted.\n")
        return int(ExitCode.INTERRUPTED)
    except ArtXError as exc:
        if json_mode:
            _emit_json(
                {
                    "ok": False,
                    "command": args.command,
                    "status": "partial" if exc.code == "partial_fetch" else "failed",
                    "error": exc.to_dict(),
                }
            )
        else:
            sys.stderr.write(f"error [{exc.code}]: {exc.message}\n")
            if exc.hint:
                sys.stderr.write(f"hint: {exc.hint}\n")
        return int(exc.exit_code)
    except Exception as exc:
        if json_mode:
            _emit_json(
                {
                    "ok": False,
                    "command": args.command,
                    "status": "failed",
                    "error": {
                        "code": "unexpected_error",
                        "message": str(exc) or exc.__class__.__name__,
                        "exit_code": int(ExitCode.IO_ERROR),
                    },
                }
            )
        else:
            sys.stderr.write(f"unexpected error: {exc}\n")
        return int(ExitCode.IO_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
