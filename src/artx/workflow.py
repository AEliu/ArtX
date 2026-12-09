"""End-to-end orchestration combining Resolve -> Fetch -> Stitch."""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path

import httpx

from .errors import PartialFetchError
from .fetch import (
    DEFAULT_WORKERS,
    ProgressCallback,
    RetryPolicy,
    fetch_tiles_async,
    resolve_cache_dir,
)
from .models import (
    ConflictPolicy,
    DownloadResult,
    OutputFormat,
    SizePreset,
    StitchBackend,
)
from .resolve import DEFAULT_TIMEOUT_SECONDS, USER_AGENT, resolve_artwork_async
from .stitch import (
    choose_backend,
    resolve_conflict_path,
    resolve_output_path,
    stitch_tiles,
)


def default_cache_root(output: Path | None) -> Path:
    base = output.parent if (output is not None and output.suffix) else (output or Path.cwd())
    return base / ".artx-cache"


async def download_artwork_async(
    raw_input: str,
    *,
    output: Path | None = None,
    size: SizePreset = SizePreset.MAX,
    max_dimension: int | None = None,
    level: int | None = None,
    fmt: OutputFormat = OutputFormat.JPG,
    quality: int = 95,
    workers: int = DEFAULT_WORKERS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    retry_policy: RetryPolicy | None = None,
    proxy_url: str | None = None,
    backend: StitchBackend = StitchBackend.AUTO,
    conflict: ConflictPolicy = ConflictPolicy.SKIP,
    cache_root: Path | None = None,
    keep_cache: bool = False,
    tiles_only: bool = False,
    write_exif: bool = False,
    write_sidecar: bool = False,
    fail_fast: bool = False,
    on_progress: ProgressCallback | None = None,
    client: httpx.AsyncClient | None = None,
) -> DownloadResult:
    """Run Resolve -> pre-flight checks -> Fetch -> Stitch with a shared HTTP connection pool."""
    owns_client = client is None
    limits = httpx.Limits(max_connections=max(workers, 4), max_keepalive_connections=max(workers, 4))
    http_client = client or httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        timeout=timeout,
        limits=limits,
        proxy=proxy_url,
        trust_env=proxy_url is None,
    )

    try:
        manifest = await resolve_artwork_async(
            raw_input,
            size=size,
            max_dimension=max_dimension,
            level=level,
            timeout=timeout,
            proxy_url=proxy_url,
            client=http_client,
        )

        # Pre-flight check BEFORE downloading tiles: backend capability and output conflict policy.
        if not tiles_only:
            selected_backend = choose_backend(manifest, backend)
            raw_target, effective_fmt = resolve_output_path(output, manifest, fmt=fmt, backend=selected_backend)
            final_target, should_skip = resolve_conflict_path(raw_target, conflict)
            if should_skip:
                from .models import StitchResult

                skipped_stitch = StitchResult(
                    output_path=final_target,
                    width=manifest.image_width,
                    height=manifest.image_height,
                    format=effective_fmt.value,
                    backend=selected_backend.value,
                    tile_count=manifest.tile_count,
                    bytes_written=final_target.stat().st_size if final_target.exists() else 0,
                    skipped=True,
                )
                return DownloadResult(status="skipped", manifest=manifest, stitch=skipped_stitch)

        resolved_cache_root = cache_root if cache_root is not None else default_cache_root(output)
        cache_dir = resolve_cache_dir(resolved_cache_root, manifest)

        fetch_res = await fetch_tiles_async(
            manifest,
            cache_dir=cache_dir,
            workers=workers,
            timeout=timeout,
            retry_policy=retry_policy,
            proxy_url=proxy_url,
            fail_fast=fail_fast,
            on_progress=on_progress,
            client=http_client,
        )

        if not fetch_res.is_complete:
            raise PartialFetchError(
                f"Download incomplete: {fetch_res.failed_tiles}/{fetch_res.total_tiles} tile(s) failed. "
                f"Completed tiles are preserved in '{cache_dir}'.",
                details=fetch_res.to_dict(),
                hint="Re-run the same command to resume from cached tiles, or lower --workers / increase --retries.",
            )

        if tiles_only:
            return DownloadResult(
                status="succeeded",
                manifest=manifest,
                fetch=fetch_res,
                tiles_dir=fetch_res.cache_dir,
            )

        stitch_res = stitch_tiles(
            manifest,
            tiles_dir=fetch_res.tiles_dir,
            output=output,
            fmt=fmt,
            quality=quality,
            backend=backend,
            conflict=conflict,
            write_exif=write_exif,
            write_sidecar=write_sidecar,
        )

        if not keep_cache and cache_dir.exists():
            shutil.rmtree(cache_dir, ignore_errors=True)
            # Clean up empty parent `.artx-cache` if we created it
            if cache_root is None and resolved_cache_root.exists():
                try:
                    resolved_cache_root.rmdir()
                except OSError:
                    pass

        return DownloadResult(
            status="skipped" if stitch_res.skipped else "succeeded",
            manifest=manifest,
            fetch=fetch_res,
            stitch=stitch_res,
        )
    finally:
        if owns_client:
            await http_client.aclose()


def download_artwork(
    raw_input: str,
    *,
    output: Path | None = None,
    size: SizePreset = SizePreset.MAX,
    max_dimension: int | None = None,
    level: int | None = None,
    fmt: OutputFormat = OutputFormat.JPG,
    quality: int = 95,
    workers: int = DEFAULT_WORKERS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    retry_policy: RetryPolicy | None = None,
    proxy_url: str | None = None,
    backend: StitchBackend = StitchBackend.AUTO,
    conflict: ConflictPolicy = ConflictPolicy.SKIP,
    cache_root: Path | None = None,
    keep_cache: bool = False,
    tiles_only: bool = False,
    write_exif: bool = False,
    write_sidecar: bool = False,
    fail_fast: bool = False,
    on_progress: ProgressCallback | None = None,
    client: httpx.AsyncClient | None = None,
) -> DownloadResult:
    """Synchronous convenience wrapper around `download_artwork_async`."""
    return asyncio.run(
        download_artwork_async(
            raw_input,
            output=output,
            size=size,
            max_dimension=max_dimension,
            level=level,
            fmt=fmt,
            quality=quality,
            workers=workers,
            timeout=timeout,
            retry_policy=retry_policy,
            proxy_url=proxy_url,
            backend=backend,
            conflict=conflict,
            cache_root=cache_root,
            keep_cache=keep_cache,
            tiles_only=tiles_only,
            write_exif=write_exif,
            write_sidecar=write_sidecar,
            fail_fast=fail_fast,
            on_progress=on_progress,
            client=client,
        )
    )
