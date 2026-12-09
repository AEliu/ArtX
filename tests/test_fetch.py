from __future__ import annotations

import asyncio
import io
import multiprocessing
from pathlib import Path

import httpx
import pytest
from Crypto.Cipher import AES
from PIL import Image

from artx.errors import CacheLockError, TileCorruptionError
from artx.fetch import (
    AES_IV,
    AES_KEY,
    ENCRYPTION_MARKER,
    CacheLock,
    RetryPolicy,
    decrypt_tile_if_needed,
    fetch_tiles_async,
    parse_retry_after,
)
from artx.models import (
    MANIFEST_SCHEMA_VERSION,
    ArtworkMetadata,
    Manifest,
    PyramidLevel,
    TileInfo,
    compute_cache_key,
)


def _make_jpeg_bytes(color: tuple[int, int, int] = (10, 20, 30), size: tuple[int, int] = (64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def _encrypt_tile_payload(plain: bytes) -> bytes:
    header = plain[:8]
    body_len = ((len(plain) - 8) // 16) * 16
    to_encrypt = plain[8 : 8 + body_len]
    footer = plain[8 + body_len :]
    cipher = AES.new(AES_KEY, AES.MODE_CBC, iv=AES_IV)
    encrypted = cipher.encrypt(to_encrypt)
    return (
        ENCRYPTION_MARKER
        + header
        + len(encrypted).to_bytes(4, "little")
        + encrypted
        + footer
        + len(header).to_bytes(4, "little")
    )


def _sample_manifest(nx: int = 2, ny: int = 2, tile_size: int = 64) -> Manifest:
    lvl = PyramidLevel(z=0, num_tiles_x=nx, num_tiles_y=ny, empty_pels_x=0, empty_pels_y=0)
    tile_info = TileInfo(tile_width=tile_size, tile_height=tile_size, levels=(lvl,))
    canonical = "https://artsandculture.google.com/asset/sample/3QFHLJgXCmQm2Q"
    return Manifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        asset_id="3QFHLJgXCmQm2Q",
        asset_url=canonical,
        canonical_url=canonical,
        base_url="https://lh3.googleusercontent.com/ci/TestArtwork",
        token="TestTok",
        tile_info=tile_info,
        selected_level_z=0,
        metadata=ArtworkMetadata(title="Test Artwork"),
        resolved_at="2026-01-01T00:00:00+00:00",
        cache_key=compute_cache_key(canonical_url=canonical, level=lvl, tile_width=tile_size, tile_height=tile_size),
    )


def test_decrypt_tile_round_trip_and_corruption_guards() -> None:
    plain = _make_jpeg_bytes()
    encrypted = _encrypt_tile_payload(plain)
    assert decrypt_tile_if_needed(encrypted) == plain
    assert decrypt_tile_if_needed(plain) == plain

    with pytest.raises(TileCorruptionError):
        decrypt_tile_if_needed(ENCRYPTION_MARKER + b"short")
    with pytest.raises(TileCorruptionError):
        decrypt_tile_if_needed(ENCRYPTION_MARKER + b"\x00" * 16 + (9999).to_bytes(4, "little"))
    with pytest.raises(TileCorruptionError):
        # Unaligned encrypted size (15 bytes)
        bad = ENCRYPTION_MARKER + b"1234" + (15).to_bytes(4, "little") + b"x" * 15 + (4).to_bytes(4, "little")
        decrypt_tile_if_needed(bad)


def test_parse_retry_after_formats() -> None:
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("0.5") == 0.5
    assert parse_retry_after("invalid") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0


def test_fetch_normal_encrypted_and_bounded_concurrency(tmp_path: Path) -> None:
    manifest = _sample_manifest(nx=4, ny=3)  # 12 tiles
    tile_bytes = _encrypt_tile_payload(_make_jpeg_bytes())

    active = 0
    max_active = 0
    requests_seen = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active, max_active, requests_seen
        active += 1
        max_active = max(max_active, active)
        requests_seen += 1
        await asyncio.sleep(0.01)
        active -= 1
        return httpx.Response(200, content=tile_bytes, headers={"Content-Type": "image/jpeg"})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await fetch_tiles_async(
                manifest,
                cache_dir=tmp_path / "cache",
                workers=3,
                retry_policy=RetryPolicy(max_attempts=2, base_delay=0.0, jitter=False),
                client=client,
            )
            assert res.is_complete
            assert res.downloaded_tiles == 12
            assert res.cached_tiles == 0
            assert max_active <= 3
            assert requests_seen == 12

            # Second run reuses all 12 cached tiles with 0 HTTP requests
            res2 = await fetch_tiles_async(
                manifest,
                cache_dir=tmp_path / "cache",
                workers=3,
                client=client,
            )
            assert res2.is_complete
            assert res2.cached_tiles == 12
            assert res2.downloaded_tiles == 0
            assert requests_seen == 12

    asyncio.run(_run())


def test_fetch_retries_429_503_and_repairs_corrupted_cache(tmp_path: Path) -> None:
    manifest = _sample_manifest(nx=2, ny=1)
    good_jpeg = _make_jpeg_bytes()
    cache_dir = tmp_path / "cache"
    tiles_dir = cache_dir / "tiles"
    tiles_dir.mkdir(parents=True)
    # Plant a corrupted (truncated) tile in cache for (0, 0)
    (tiles_dir / "0-0-0.tile").write_bytes(b"\xff\xd8\xff\xe0corrupt")
    # Plant a valid tile in cache for (1, 0)
    (tiles_dir / "0-1-0.tile").write_bytes(good_jpeg)

    attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        if attempts == 2:
            return httpx.Response(503)
        return httpx.Response(200, content=good_jpeg, headers={"Content-Type": "image/jpeg"})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await fetch_tiles_async(
                manifest,
                cache_dir=cache_dir,
                workers=2,
                retry_policy=RetryPolicy(max_attempts=4, base_delay=0.0, jitter=False),
                client=client,
            )
            assert res.is_complete
            assert res.cached_tiles == 1
            assert res.repaired_tiles == 1
            assert res.downloaded_tiles == 1
            assert attempts == 3

    asyncio.run(_run())


def test_fetch_preserves_partial_progress_on_tile_failure(tmp_path: Path) -> None:
    manifest = _sample_manifest(nx=2, ny=2)
    good_jpeg = _make_jpeg_bytes()

    async def handler(request: httpx.Request) -> httpx.Response:
        if "x1-y1" in str(request.url):
            return httpx.Response(500)
        return httpx.Response(200, content=good_jpeg, headers={"Content-Type": "image/jpeg"})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await fetch_tiles_async(
                manifest,
                cache_dir=tmp_path / "cache",
                workers=2,
                retry_policy=RetryPolicy(max_attempts=2, base_delay=0.0, jitter=False),
                client=client,
            )
            assert res.status == "partial"
            assert res.downloaded_tiles == 3
            assert res.failed_tiles == 1
            assert (tmp_path / "cache" / "tiles" / "0-0-0.tile").exists()
            assert not (tmp_path / "cache" / "tiles" / "0-1-1.tile").exists()

    asyncio.run(_run())


def test_fetch_rejects_oversized_response_non_image_and_bad_redirect(tmp_path: Path) -> None:
    manifest = _sample_manifest(nx=1, ny=1)

    async def oversized_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048, headers={"Content-Type": "image/jpeg"})

    async def bad_redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/tile.jpg"})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(oversized_handler)) as client:
            res = await fetch_tiles_async(
                manifest,
                cache_dir=tmp_path / "c1",
                max_tile_bytes=1024,
                retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, jitter=False),
                client=client,
            )
            assert res.status == "failed"
            assert res.failed_tiles == 1

        async with httpx.AsyncClient(transport=httpx.MockTransport(bad_redirect_handler)) as client:
            res2 = await fetch_tiles_async(
                manifest,
                cache_dir=tmp_path / "c2",
                retry_policy=RetryPolicy(max_attempts=1, base_delay=0.0, jitter=False),
                client=client,
            )
            assert res2.status == "failed"
            assert res2.failed_tiles == 1

    asyncio.run(_run())


def _hold_lock_in_child(cache_dir_str: str, ready_evt: object, stop_evt: object) -> None:
    with CacheLock(Path(cache_dir_str), timeout=2.0):
        ready_evt.set()  # type: ignore[attr-defined]
        stop_evt.wait(timeout=5.0)  # type: ignore[attr-defined]


def test_cache_lock_prevents_concurrent_process_corruption(tmp_path: Path) -> None:
    cache_dir = tmp_path / "shared-cache"
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    stop = ctx.Event()
    proc = ctx.Process(target=_hold_lock_in_child, args=(str(cache_dir), ready, stop))
    proc.start()
    try:
        assert ready.wait(timeout=5.0)
        with pytest.raises(CacheLockError):
            with CacheLock(cache_dir, timeout=0.15):
                pass
    finally:
        stop.set()
        proc.join(timeout=5.0)


def test_fetch_crc32_index_detects_bitflip_and_repairs(tmp_path: Path) -> None:
    manifest = _sample_manifest(nx=2, ny=1)
    good_jpeg = _make_jpeg_bytes()
    cache_dir = tmp_path / "crc-cache"
    requests_seen = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests_seen
        requests_seen += 1
        return httpx.Response(200, content=good_jpeg, headers={"Content-Type": "image/jpeg"})

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            r1 = await fetch_tiles_async(manifest, cache_dir=cache_dir, workers=2, client=client)
            assert r1.downloaded_tiles == 2
            assert (cache_dir / "tiles.index.json").is_file()

            # Flip a single byte in tile (0, 0) while preserving exact file size
            t0 = cache_dir / "tiles" / "0-0-0.tile"
            raw = bytearray(t0.read_bytes())
            raw[len(raw) // 2] ^= 0xFF
            t0.write_bytes(bytes(raw))

            r2 = await fetch_tiles_async(manifest, cache_dir=cache_dir, workers=2, client=client)
            assert r2.is_complete
            assert r2.cached_tiles == 1
            assert r2.repaired_tiles == 1
            assert r2.downloaded_tiles == 1
            assert requests_seen == 3

    asyncio.run(_run())

