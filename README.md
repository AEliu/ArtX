# ArtX

**English** | [简体中文](docs/README.zh-CN.md)

A lightweight, reliable, high-efficiency CLI tool for resolving, fetching, and stitching high-resolution artwork images from Google Arts & Culture — designed for both humans and AI Agents.

## Core Architecture

ArtX is organized around three decoupled, independently testable stages connected by a versioned `Manifest` (schema v2):

1. **Resolve** (`artx.resolve`): Normalize URLs/Asset IDs/short links, validate Google hosts & redirects, parse HTML & tile pyramid XML with pure functions, select a resolution level, and emit a versioned manifest.
2. **Fetch** (`artx.fetch`): Single bounded-concurrency async tile downloader (`httpx.AsyncClient`), connection pooling, `Retry-After` + exponential backoff with jitter, response size caps, AES-128-CBC tile decryption, full Pillow integrity verification, atomic writes, and cross-process cache locking.
3. **Stitch** (`artx.stitch`): 100% offline tile validation, cgroup-aware memory & disk space checks, Pillow default stitching (+ optional BigTIFF / pyvips for ultra-large canvases), EXIF & JSON sidecar metadata, and atomic output publication.

See [docs/architecture-v2.md](docs/architecture-v2.md) for the full audit, dependency governance, and performance benchmarks, and [SKILL.md](SKILL.md) for AI Agent integration.

## Requirements & Installation

- Python **3.12+**
- Default runtime dependencies (3 direct packages, ~25 MiB installed):
  - `httpx` — HTTP/HTTPS client & connection pooling
  - `pillow` — image decoding, stitching, EXIF, and encoding
  - `pycryptodome` — AES-128-CBC decryption for encrypted Google Arts tiles

```bash
# Install with uv
uv sync

# Optional: BigTIFF disk-backed stitching for ultra-large images
uv sync --extra large-images

# Optional: pyvips streaming backend (requires native libvips)
uv sync --extra vips
```

## Quick Start

### One-step download

```bash
# Download by bare Asset ID, full URL, or g.co/arts short link
artx download 3QFHLJgXCmQm2Q --size preview -o ./downloads/

# Machine-readable JSON output (stdout = JSON only, stderr = diagnostics)
artx download "https://g.co/arts/Qfd8qwjbwKsC417o8" --max-dimension 4096 -o ./art.jpg --json
```

### Composable 3-stage workflow

```bash
# 1. Resolve artwork metadata & tile pyramid into a portable manifest
artx resolve 3QFHLJgXCmQm2Q --size large -o manifest.json

# 2. Fetch tiles into a resumable, integrity-checked cache
artx fetch manifest.json --cache-dir ./cache --workers 8 --retries 4

# 3. Stitch offline into PNG/JPG/WebP/TIFF
artx stitch ./cache -o ./artwork.png --format png --write-sidecar
```

## Exit Codes

| Code | Meaning |
| --- | --- |
| `0` | Success (or `skipped` under `--conflict skip`) |
| `2` | Invalid CLI usage or arguments |
| `3` | Resolve, unsafe URL, unsupported page, or protocol error |
| `4` | Fetch, network, or partial tile download failure |
| `5` | Stitch, corrupt tile, memory/disk limit, or missing optional backend error |
| `6` | Output conflict, filesystem, or cache lock error |
| `130` | Interrupted (`Ctrl+C`) |

## Development & Testing

```bash
uv sync --dev
uv run ruff check src tests
uv run mypy src/artx

# Fast offline test suite (no network required)
uv run pytest -m "not live"

# Live end-to-end smoke tests against Google Arts & Culture
uv run pytest -m live
```

## License

MIT License — see [LICENSE](LICENSE).
