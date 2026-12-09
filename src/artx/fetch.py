"""Phase 2 — Fetch: bounded async tile downloader, decryption, integrity validation, and atomic cache."""

from __future__ import annotations

import asyncio
import email.utils
import io
import json
import os
import random
import time
import urllib.parse
import zlib
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import httpx
from Crypto.Cipher import AES
from PIL import Image, UnidentifiedImageError

from .errors import (
    CacheLockError,
    FetchError,
    InvalidInputError,
    TileCorruptionError,
)
from .models import (
    FetchResult,
    Manifest,
    TileSpec,
    atomic_write_bytes,
    atomic_write_text,
)
from .resolve import (
    DEFAULT_TIMEOUT_SECONDS,
    MAX_REDIRECTS,
    USER_AGENT,
    iter_tile_specs,
    validate_tile_base_url,
)

# Public Google Arts & Culture tile AES-128-CBC decryption parameters
AES_KEY = bytes([91, 99, 219, 17, 59, 122, 243, 224, 177, 67, 85, 86, 200, 249, 83, 12])
AES_IV = bytes([113, 231, 4, 5, 53, 58, 119, 139, 250, 111, 188, 48, 50, 27, 149, 146])
ENCRYPTION_MARKER = b"\x0a\x0a\x0a\x0a"

DEFAULT_WORKERS = 16
MAX_TILE_BYTES = 32 * 1024 * 1024  # 32 MiB cap per tile
STREAM_CHUNK_SIZE = 65_536
RETRYABLE_HTTP_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
TILE_INDEX_FILENAME = "tiles.index.json"

ProgressCallback = Callable[[int, int], None]


@dataclass(frozen=True)
class RetryPolicy:
    """Bounded exponential backoff with jitter and Retry-After support."""

    max_attempts: int = 4
    base_delay: float = 0.5
    multiplier: float = 2.0
    max_delay: float = 30.0
    jitter: bool = True

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise InvalidInputError("retries/max_attempts must be at least 1")
        if self.base_delay < 0 or self.max_delay < 0 or self.multiplier < 1.0:
            raise InvalidInputError("Invalid retry backoff parameters")

    def compute_delay(self, attempt: int, retry_after_header: str | None = None) -> float:
        """Compute delay before retrying after failed `attempt` (1-indexed)."""
        if retry_after_header:
            parsed = parse_retry_after(retry_after_header)
            if parsed is not None:
                return min(max(0.0, parsed), self.max_delay)

        raw = min(self.base_delay * (self.multiplier ** (attempt - 1)), self.max_delay)
        if not self.jitter or raw <= 0:
            return raw
        return random.uniform(raw * 0.5, raw)


def parse_retry_after(header_value: str) -> float | None:
    """Parse an HTTP Retry-After header (delta-seconds or IMF-fixdate)."""
    stripped = header_value.strip()
    if not stripped:
        return None
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(stripped)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        delta = (dt - datetime.now(UTC)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError):
        return None


def decrypt_tile_if_needed(data: bytes) -> bytes:
    """Decrypt a Google Arts encrypted tile with strict bounds validation."""
    if not data.startswith(ENCRYPTION_MARKER):
        return data

    if len(data) < 12:
        raise TileCorruptionError("Encrypted tile payload is truncated (< 12 bytes)")

    header_size = int.from_bytes(data[-4:], "little")
    footer_end = len(data) - 4
    encrypted_size_offset = 4 + header_size

    if encrypted_size_offset + 4 > footer_end:
        raise TileCorruptionError(
            f"Encrypted tile header_size={header_size} exceeds payload length ({len(data)} bytes)"
        )

    encrypted_size = int.from_bytes(data[encrypted_size_offset : encrypted_size_offset + 4], "little")
    encrypted_start = encrypted_size_offset + 4
    encrypted_end = encrypted_start + encrypted_size

    if encrypted_size <= 0 or encrypted_end > footer_end:
        raise TileCorruptionError(
            f"Encrypted tile section bounds invalid (start={encrypted_start}, size={encrypted_size}, end={footer_end})"
        )
    if encrypted_size % AES.block_size != 0:
        raise TileCorruptionError(
            f"Encrypted tile size {encrypted_size} is not aligned to AES block size ({AES.block_size})"
        )

    header = data[4:encrypted_size_offset]
    encrypted = data[encrypted_start:encrypted_end]
    footer = data[encrypted_end:footer_end]

    cipher = AES.new(AES_KEY, AES.MODE_CBC, iv=AES_IV)
    decrypted = cipher.decrypt(encrypted)
    return header + decrypted + footer


def validate_tile_bytes(data: bytes, *, max_width: int, max_height: int) -> tuple[int, int]:
    """Verify tile bytes decode cleanly as a complete image within expected tile bounds."""
    if not data:
        raise TileCorruptionError("Tile payload is empty")
    try:
        with closing(Image.open(io.BytesIO(data))) as img:
            img.load()
            width, height = img.size
    except (OSError, UnidentifiedImageError, ValueError) as exc:
        raise TileCorruptionError(f"Tile image data is corrupted or unreadable: {exc}") from exc

    if width <= 0 or height <= 0 or width > max_width or height > max_height:
        raise TileCorruptionError(
            f"Tile dimensions {width}x{height} out of expected bounds (max {max_width}x{max_height})"
        )
    return width, height


def is_valid_cached_tile(path: Path, *, max_width: int, max_height: int) -> bool:
    """Verify an existing cached tile file is non-empty, decodable, and has valid dimensions."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        with closing(Image.open(path)) as img:
            img.load()
            width, height = img.size
        return 0 < width <= max_width and 0 < height <= max_height
    except (OSError, UnidentifiedImageError, ValueError):
        return False


def _load_tile_index(cache_dir: Path) -> dict[str, tuple[int, int]]:
    """Load `tiles.index.json` mapping `filename -> (size_bytes, crc32)`."""
    index_path = cache_dir / TILE_INDEX_FILENAME
    if not index_path.is_file():
        return {}
    try:
        raw = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(raw, dict):
        return {}
    entries: dict[str, tuple[int, int]] = {}
    for key, val in raw.items():
        if (
            isinstance(key, str)
            and isinstance(val, list)
            and len(val) == 2
            and isinstance(val[0], int)
            and isinstance(val[1], int)
        ):
            entries[key] = (val[0], val[1])
    return entries


def _save_tile_index(cache_dir: Path, entries: dict[str, tuple[int, int]]) -> None:
    """Atomically persist `tiles.index.json` for fast bit-verified resume."""
    payload = json.dumps({k: [v[0], v[1]] for k, v in entries.items()}, separators=(",", ":"))
    atomic_write_text(cache_dir / TILE_INDEX_FILENAME, payload)


def _verify_cached_tile_entry(
    tile_path: Path,
    indexed: tuple[int, int] | None,
    *,
    max_width: int,
    max_height: int,
) -> tuple[bool, tuple[int, int] | None]:
    """Verify a cached tile using fast CRC32 when indexed, falling back to full Pillow decode."""
    try:
        stat = tile_path.stat()
    except OSError:
        return False, None
    if not tile_path.is_file() or stat.st_size == 0:
        return False, None

    if indexed is not None:
        expected_size, expected_crc = indexed
        if stat.st_size == expected_size:
            try:
                data = tile_path.read_bytes()
                if (zlib.crc32(data) & 0xFFFFFFFF) == expected_crc:
                    return True, indexed
            except OSError:
                return False, None
        return False, None

    # Not in index (e.g. external tiles or crash before index flush): full Pillow decode + index
    try:
        data = tile_path.read_bytes()
        validate_tile_bytes(data, max_width=max_width, max_height=max_height)
        return True, (len(data), zlib.crc32(data) & 0xFFFFFFFF)
    except (OSError, TileCorruptionError):
        return False, None


def _decrypt_validate_and_store_tile(
    payload: bytes,
    tile_path: Path,
    *,
    max_width: int,
    max_height: int,
) -> tuple[int, int]:
    """Off-event-loop worker: decrypt, full-decode validate, CRC32 checksum, and atomically write tile."""
    decrypted = decrypt_tile_if_needed(payload)
    validate_tile_bytes(decrypted, max_width=max_width, max_height=max_height)
    crc = zlib.crc32(decrypted) & 0xFFFFFFFF
    atomic_write_bytes(tile_path, decrypted)
    return len(decrypted), crc


class CacheLock:
    """Cross-process advisory file lock on `<cache_dir>/.lock`."""

    def __init__(self, cache_dir: Path, *, timeout: float = 10.0) -> None:
        self.lock_path = cache_dir / ".lock"
        self.timeout = timeout
        self._handle: IO[bytes] | None = None

    def acquire(self) -> None:
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.lock_path, "a+b")
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                _try_lock_file(handle)
                self._handle = handle
                return
            except OSError:
                if time.monotonic() >= deadline:
                    handle.close()
                    raise CacheLockError(
                        f"Cache directory '{self.lock_path.parent}' is locked by another process.",
                        hint="Wait for the other ArtX process to finish or specify a separate --cache-dir.",
                    ) from None
                time.sleep(0.05)

    def release(self) -> None:
        if self._handle is not None:
            try:
                _unlock_file(self._handle)
            finally:
                self._handle.close()
                self._handle = None

    def __enter__(self) -> CacheLock:
        self.acquire()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.release()


def _try_lock_file(handle: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle: IO[bytes]) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


async def run_blocking[**P, T](operation: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run blocking CPU/disk work in a thread, ensuring started writes finish even under cancellation."""
    task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()
        raise


def resolve_cache_dir(cache_root: Path, manifest: Manifest) -> Path:
    """Return the isolated cache directory for a manifest's unique `cache_key`."""
    return cache_root / manifest.cache_key


async def _download_and_store_single_tile(
    client: httpx.AsyncClient,
    spec: TileSpec,
    tile_path: Path,
    *,
    headers: dict[str, str],
    max_width: int,
    max_height: int,
    retry_policy: RetryPolicy,
    max_tile_bytes: int,
) -> tuple[int, int]:
    """Fetch, decrypt, validate, and atomically store a single tile without blocking the event loop."""
    last_error: Exception | None = None

    for attempt in range(1, retry_policy.max_attempts + 1):
        try:
            payload = await _fetch_tile_bytes_once(
                client,
                spec.url,
                headers=headers,
                max_bytes=max_tile_bytes,
            )
            return await run_blocking(
                _decrypt_validate_and_store_tile,
                payload,
                tile_path,
                max_width=max_width,
                max_height=max_height,
            )
        except _RetryableHttpError as exc:
            last_error = exc
            if attempt >= retry_policy.max_attempts:
                break
            delay = retry_policy.compute_delay(attempt, retry_after_header=exc.retry_after)
            await asyncio.sleep(delay)
        except (httpx.RequestError, TileCorruptionError) as exc:
            last_error = exc
            if attempt >= retry_policy.max_attempts:
                break
            delay = retry_policy.compute_delay(attempt)
            await asyncio.sleep(delay)

    raise FetchError(
        f"Tile ({spec.x}, {spec.y}) at z={spec.z} failed after {retry_policy.max_attempts} attempt(s): {last_error}",
        details={"x": spec.x, "y": spec.y, "z": spec.z},
    ) from last_error


class _RetryableHttpError(Exception):
    def __init__(self, status_code: int, retry_after: str | None = None) -> None:
        super().__init__(f"HTTP {status_code}")
        self.status_code = status_code
        self.retry_after = retry_after


async def _fetch_tile_bytes_once(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    max_bytes: int,
) -> bytes:
    current_url = url

    for hop in range(MAX_REDIRECTS + 1):
        async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as response:
            if response.is_redirect:
                location = response.headers.get("location")
                if not location:
                    raise FetchError("Tile server returned redirect without Location header")
                if hop >= MAX_REDIRECTS:
                    raise FetchError(f"Tile redirect exceeded maximum hops ({MAX_REDIRECTS})")
                next_url = urllib.parse.urljoin(current_url, location)
                validate_tile_base_url(next_url)
                current_url = next_url
                continue

            status = response.status_code
            if status in RETRYABLE_HTTP_STATUSES:
                raise _RetryableHttpError(status, retry_after=response.headers.get("retry-after"))
            if status >= 400:
                raise FetchError(
                    f"Tile request failed with non-retryable HTTP {status}",
                    details={"status_code": status, "url": current_url},
                )

            content_type = response.headers.get("content-type", "").lower()
            if content_type and not ("image" in content_type or "octet-stream" in content_type):
                raise TileCorruptionError(
                    f"Unexpected non-image Content-Type {content_type!r} for tile response"
                )

            content_length = response.headers.get("content-length")
            if content_length is not None:
                try:
                    if int(content_length) > max_bytes:
                        raise TileCorruptionError(
                            f"Tile Content-Length ({content_length} bytes) exceeds limit ({max_bytes} bytes)"
                        )
                except ValueError:
                    pass

            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                total += len(chunk)
                if total > max_bytes:
                    raise TileCorruptionError(
                        f"Tile response exceeded maximum allowed size ({max_bytes} bytes)"
                    )
                chunks.append(chunk)
            return chunks[0] if len(chunks) == 1 else b"".join(chunks)

    raise FetchError(f"Tile request exceeded maximum redirects ({MAX_REDIRECTS})")


def _scan_existing_cache(
    specs: list[TileSpec],
    tiles_dir: Path,
    tile_index: dict[str, tuple[int, int]],
    *,
    max_width: int,
    max_height: int,
) -> tuple[int, int, list[TileSpec], dict[str, tuple[int, int]], bool]:
    """Validate existing cached tiles in parallel using fast CRC32 index with Pillow fallback."""
    existing: list[TileSpec] = []
    missing: list[TileSpec] = []
    for spec in specs:
        if (tiles_dir / spec.filename).exists():
            existing.append(spec)
        else:
            missing.append(spec)

    if not existing:
        return 0, 0, missing, dict(tile_index), False

    updated_index = dict(tile_index)
    index_dirty = False
    cached_count = 0
    repaired_count = 0

    def _check(spec: TileSpec) -> tuple[TileSpec, bool, tuple[int, int] | None]:
        path = tiles_dir / spec.filename
        ok, entry = _verify_cached_tile_entry(
            path,
            tile_index.get(spec.filename),
            max_width=max_width,
            max_height=max_height,
        )
        return spec, ok, entry

    max_threads = min(os.cpu_count() or 4, 8, len(existing))
    if max_threads <= 1:
        results = [_check(spec) for spec in existing]
    else:
        with ThreadPoolExecutor(max_workers=max_threads) as pool:
            results = list(pool.map(_check, existing))

    for spec, ok, entry in results:
        if ok and entry is not None:
            cached_count += 1
            if tile_index.get(spec.filename) != entry:
                updated_index[spec.filename] = entry
                index_dirty = True
        else:
            (tiles_dir / spec.filename).unlink(missing_ok=True)
            if spec.filename in updated_index:
                del updated_index[spec.filename]
                index_dirty = True
            repaired_count += 1
            missing.append(spec)

    return cached_count, repaired_count, missing, updated_index, index_dirty


async def fetch_tiles_async(
    manifest: Manifest,
    *,
    cache_dir: Path,
    workers: int = DEFAULT_WORKERS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    retry_policy: RetryPolicy | None = None,
    proxy_url: str | None = None,
    max_tile_bytes: int = MAX_TILE_BYTES,
    fail_fast: bool = False,
    lock_timeout: float = 10.0,
    on_progress: ProgressCallback | None = None,
    client: httpx.AsyncClient | None = None,
) -> FetchResult:
    """Fetch all missing or corrupted tiles for `manifest` into `cache_dir` with bounded concurrency."""
    if workers < 1:
        raise InvalidInputError("workers must be at least 1")

    policy = retry_policy or RetryPolicy()
    cache_dir.mkdir(parents=True, exist_ok=True)
    tiles_dir = cache_dir / "tiles"
    tiles_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = cache_dir / "manifest.json"

    tile_width = manifest.tile_info.tile_width
    tile_height = manifest.tile_info.tile_height

    with CacheLock(cache_dir, timeout=lock_timeout):
        manifest.save_atomic(manifest_path)

        specs = list(iter_tile_specs(manifest))
        total = len(specs)
        tile_index = _load_tile_index(cache_dir)

        cached_count, repaired_count, missing_specs, updated_index, index_dirty = await run_blocking(
            _scan_existing_cache,
            specs,
            tiles_dir,
            tile_index,
            max_width=tile_width,
            max_height=tile_height,
        )

        completed = cached_count
        if on_progress is not None and cached_count > 0:
            on_progress(completed, total)

        if not missing_specs:
            if index_dirty:
                await run_blocking(_save_tile_index, cache_dir, updated_index)
            return FetchResult(
                cache_dir=cache_dir,
                manifest_path=manifest_path,
                tiles_dir=tiles_dir,
                cache_key=manifest.cache_key,
                total_tiles=total,
                cached_tiles=cached_count,
                downloaded_tiles=0,
                repaired_tiles=repaired_count,
                failed_tiles=0,
                status="complete",
            )

        downloaded_count = 0
        errors: list[str] = []
        pending_iter = iter(missing_specs)
        tile_headers = {
            "Referer": manifest.canonical_url,
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        }

        owns_client = client is None
        limits = httpx.Limits(
            max_connections=workers,
            max_keepalive_connections=workers,
        )
        http_client = client or httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            timeout=timeout,
            limits=limits,
            proxy=proxy_url,
            trust_env=proxy_url is None,
        )

        async def _worker() -> None:
            nonlocal completed, downloaded_count, index_dirty
            for spec in pending_iter:
                try:
                    tile_path = tiles_dir / spec.filename
                    entry = await _download_and_store_single_tile(
                        http_client,
                        spec,
                        tile_path,
                        headers=tile_headers,
                        max_width=tile_width,
                        max_height=tile_height,
                        retry_policy=policy,
                        max_tile_bytes=max_tile_bytes,
                    )
                    updated_index[spec.filename] = entry
                    index_dirty = True
                    downloaded_count += 1
                    completed += 1
                    if on_progress is not None:
                        on_progress(completed, total)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    errors.append(str(exc))
                    if fail_fast:
                        raise

        worker_count = min(workers, len(missing_specs))
        try:
            async with asyncio.TaskGroup() as tg:
                for _ in range(worker_count):
                    tg.create_task(_worker())
        except* Exception as exc_group:
            if fail_fast:
                for sub in exc_group.exceptions:
                    msg = str(sub)
                    if msg not in errors:
                        errors.append(msg)
        finally:
            if index_dirty:
                await run_blocking(_save_tile_index, cache_dir, updated_index)
            if owns_client:
                await http_client.aclose()

        failed_count = total - (cached_count + downloaded_count)
        if failed_count == 0:
            status = "complete"
        elif cached_count + downloaded_count > 0:
            status = "partial"
        else:
            status = "failed"

        return FetchResult(
            cache_dir=cache_dir,
            manifest_path=manifest_path,
            tiles_dir=tiles_dir,
            cache_key=manifest.cache_key,
            total_tiles=total,
            cached_tiles=cached_count,
            downloaded_tiles=downloaded_count,
            repaired_tiles=repaired_count,
            failed_tiles=failed_count,
            status=status,
            errors=tuple(errors[:20]),
        )


def fetch_tiles(
    manifest: Manifest,
    *,
    cache_dir: Path,
    workers: int = DEFAULT_WORKERS,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    retry_policy: RetryPolicy | None = None,
    proxy_url: str | None = None,
    max_tile_bytes: int = MAX_TILE_BYTES,
    fail_fast: bool = False,
    lock_timeout: float = 10.0,
    on_progress: ProgressCallback | None = None,
    client: httpx.AsyncClient | None = None,
) -> FetchResult:
    """Synchronous wrapper around `fetch_tiles_async` (single underlying implementation)."""
    return asyncio.run(
        fetch_tiles_async(
            manifest,
            cache_dir=cache_dir,
            workers=workers,
            timeout=timeout,
            retry_policy=retry_policy,
            proxy_url=proxy_url,
            max_tile_bytes=max_tile_bytes,
            fail_fast=fail_fast,
            lock_timeout=lock_timeout,
            on_progress=on_progress,
            client=client,
        )
    )


def describe_fetch_summary(result: FetchResult) -> dict[str, Any]:
    return result.to_dict()
