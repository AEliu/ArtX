# ArtX v2 Architecture & Engineering Governance Report

## 1. Legacy Codebase Audit Summary

Before refactoring, the `master` branch (`0.4.2.dev0`) shipped **three overlapping Python packages** (`src/artx/`, `src/google_art/`, `src/googleart_download/`), two CLI entry points (`artx` and `google-art`), 40+ source modules, and 59 installed runtime packages (~136.1 MiB).

| Component | Legacy State | Audit Classification | v2 Action |
| --- | --- | --- | --- |
| `src/googleart_download/` | 25 deprecation shim files forwarding to `artx` | Historical compatibility baggage | **Removed** (preserved in Git history/tags `v0.1.0`–`v0.4.1`) |
| `src/google_art/` | Full duplicate downloader (`typer` CLI, sync+async downloaders, `assemblers.py`, `parser.py`, `service.py`) | Duplicate implementation | **Retired**; valuable ideas (`html.unescape`, `staged_output` atomic `os.link`/`os.rename`, tile `Content-Type` checks) merged into `artx` |
| `src/artx/reporting/` (CLI + TUI) | Rich progress bars, live TUI layout, telemetry hooks coupled into `downloader.py` and `tiles.py` | Non-core presentation coupled to core | **Removed** from core; replaced with a zero-dependency `ProgressCallback` protocol + plain stderr / `--json` |
| `src/artx/batch/` | Separate batch state machine + artwork pipelining | Over-engineered for core scope | **Removed** to keep core focused on single-artwork Resolve/Fetch/Stitch reliability |
| `src/artx/download/http_client.py` & `tiles.py` | Duplicate sync (`HttpClient` + `ThreadPoolExecutor`) and async (`AsyncHttpClient` + `TaskGroup`) engines; no `Retry-After`, no jitter, no response body cap, existence-only cache check, fixed `.part` temp files, cache key missing zoom level | Defective + duplicated | **Replaced** with single async engine in `src/artx/fetch.py` (+ thin `asyncio.run` wrapper) |
| `src/artx/download/concurrency.py` (`run_blocking`) | Cancellation-shielded thread execution | Mature & sound | **Retained** in `src/artx/fetch.py` |
| `src/artx/metadata/parsers.py` | Manual 5-entity `html_unescape()`, UTF-8-corrupting `decode_js_escapes()`, unvalidated XML/redirects | Defective | **Rewritten** in `src/artx/resolve.py` using stdlib `html.unescape`, JSON-safe JS escape decoding, strict XML & host/redirect validation |
| `src/artx/download/image_writer.py` | Host-only `/proc/meminfo` check, no disk space check, no tile dimension verification | Partially sound, missing guards | **Rewritten** in `src/artx/stitch.py` with cgroup v1/v2 + host memory checks, `shutil.disk_usage`, strict tile validation, and unique-temp atomic publish |

## 2. Core Architecture (`src/artx/`)

```text
artx.cli (stdlib argparse, lazy imports)
  └── artx.workflow (end-to-end orchestration + pre-flight checks)
        ├── artx.resolve   ──► Manifest (schema v2)
        ├── artx.fetch     ──► Integrity-verified local tile cache (.lock + atomic tiles)
        └── artx.stitch    ──► Atomic image output (Pillow default; BigTIFF/pyvips optional)
```

### Data Contract (`Manifest`, schema_version = 2)
- **Stable fields**: `schema_version`, `asset_id`, `asset_url`, `canonical_url`, `tile_info`, `selected_level_z`, `metadata`, `cache_key`.
- **Refreshable upstream protocol fields**: `protocol.base_url`, `protocol.token`, `resolved_at`. If Google expires tile tokens, re-running `artx resolve` refreshes `protocol` while producing the exact same `cache_key`, allowing already-fetched tiles to be reused.
- **Excluded data**: Signed tile URLs are derived deterministically on demand (`iter_tile_specs`) rather than bloating `manifest.json`; proxy URLs and credentials are **never** persisted.
- **Cache identity (`cache_key`)**: SHA-256 of `(canonical_url, z, tile_width, tile_height, num_tiles_x, num_tiles_y, empty_pels_x, empty_pels_y)`, preventing cross-resolution or cross-layout cache collisions.

## 3. Dependency Governance Audit

| Dependency | Legacy Role | Core? | Decision | Rationale |
| --- | --- | --- | --- | --- |
| `httpx` | Sync/async HTTP + HTTP/1.1 pooling + proxy | Yes | **Keep (default)** | Mature async client with connection pooling and streaming |
| `pillow` | Tile decode, stitch canvas, EXIF, JPG/PNG/WebP/TIFF encode | Yes | **Keep (default)** | Mature, zero-native-install wheel for core image pipeline |
| `pycryptodome` | AES-128-CBC decryption for Google Arts tiles | Yes | **Keep (default)** | Verified against live Google Arts tiles (real tiles are AES-CBC encrypted) |
| `artfetch` | **Unused** (0 imports in `src/`) | No | **Removed** | Pulled in 50+ unrelated packages (`beets`, `scipy`, `llvmlite`, `numba`, `numpy`, `aiohttp`, etc., ~110+ MiB!) |
| `json5` | **Unused** (0 imports in `src/`) | No | **Removed** | Dead dependency |
| `typer` | Only used by legacy `google-art` CLI | No | **Removed** | Replaced by stdlib `argparse` |
| `rich` | Terminal progress bars & TUI | No | **Removed** | Non-core UI; removing cuts cold start and transitive deps (`pygments`, `markdown-it-py`) |
| `numpy` | BigTIFF memmap array | Optional | **Optional (`large-images`)** | Isolated behind pre-flight `check_backend_available()` |
| `tifffile` | Disk-backed BigTIFF writer | Optional | **Optional (`large-images`)** | Isolated behind pre-flight `check_backend_available()` |
| `pyvips` | Streaming libvips backend | Optional | **Optional (`vips`)** | Separated from `large-images` because it requires native OS `libvips` |

## 4. Performance Benchmarks (Baseline `master` vs Refactored v2)

Measured on the same Linux x86_64 VM (Python 3.12.16 for runtime venv comparison; Python 3.13.18 for stage microbenchmarks):

| Metric | Baseline (`master`) | Refactored (`v2`) | Delta |
| --- | --- | --- | --- |
| Direct runtime dependencies | 7 | **3** | -57% |
| Total installed runtime packages | 59 | **10** | **-83.1%** |
| Runtime-only venv install size | 136.1 MiB | **24.8 MiB** | **-81.8%** |
| CLI cold start (`artx --help`, median of 7) | 368.5 ms | **74.7 ms** | **4.9x faster** |
| Live preview download (`3QFHLJgXCmQm2Q`, `z=2`, 9 tiles, `workers=8`) | 0.94 s | 1.41 s | +0.47 s (includes full per-tile Pillow decode verification + JPEG `optimize=True`) |
| Live pre-flight skip (`--conflict skip`, existing output) | N/A | **0.68 s** | Skips tile fetch entirely after resolve |

### Stage-by-Stage Breakdown (v2, `3QFHLJgXCmQm2Q`, `z=2`, 1209×1421, 9 tiles)
- **Resolve (network HTML + XML + parse)**: `0.655 s` (network RTT dominated)
- **Fetch (9 encrypted tiles, `workers=8`, decrypt + verify + atomic write)**: `0.181 s`
- **Cache resume verification (9 cached tiles full Pillow decode)**: `0.028 s` (~3.1 ms/tile)
- **Stitch (Pillow RGB canvas + JPEG `optimize=True`)**: `0.063 s` (627 KB)

### Offline 4K Stitch Benchmark (4096×4096, 64 tiles of 512×512)
- **JPEG (`optimize=True`)**: `0.925 s` (encode-dominated)
- **PNG**: `0.613 s` (Python heap overhead `0.1 MiB`; native Pillow canvas `~48 MiB`)

### 120-Tile Real Artwork Optimization (`3QFHLJgXCmQm2Q`, `z=4`, 4833×5684, 2-core Linux VM)

| Stage | v2 Initial | v2 Optimized | Speedup | What Changed |
| --- | --- | --- | --- | --- |
| `fetch` (best concurrency) | `1.581 s` (75.9 tiles/s) | **`1.180 s` (101.7 tiles/s)** | **1.34x** | Offloaded AES decrypt + Pillow decode + write off the asyncio event loop; 64 KiB stream chunks + upfront `Content-Length` check |
| `resume_verify` (120 cached tiles) | `0.416 s` | **`0.036 s`** | **11.5x** | Parallel verification + atomic CRC32 integrity index (`tiles.index.json`) with full Pillow fallback |
| `stitch` (4833×5684 JPEG) | `2.599 s` | **`1.324 s`** | **1.96x** | Removed redundant `raw.copy()`, bounded parallel tile decoding (`ThreadPoolExecutor`), fast single-pass JPEG default (`optimize=False`) |

*Benchmark limitation*: Live network timings depend on upstream Google CDN latency and vary run-to-run; install size, package count, CLI cold start, resume verification, and offline stitch are deterministic local measurements.

## 5. Known Limitations & Future Considerations

1. **Multi-artwork batching**: Intentionally removed from the core library to avoid complex batch state machines. Users and AI Agents can compose shell loops, `xargs -P`, or Python `asyncio` around `artx download --json`.
2. **EXIF on BigTIFF / pyvips**: Pillow supports EXIF embedding for JPEG/WebP/TIFF; BigTIFF and pyvips users should use `--write-sidecar`.
