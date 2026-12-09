---
name: artx
description: Resolve, fetch, and stitch high-resolution artwork images from Google Arts & Culture via the ArtX CLI.
---

# ArtX Agent Skill

ArtX is a lightweight, deterministic CLI tool for downloading high-resolution artwork images from Google Arts & Culture across three composable stages: `resolve`, `fetch`, and `stitch` (plus the combined `download` command).

## Installation

```bash
# Default (httpx + Pillow + pycryptodome)
uv tool install artx
# Or inside a project:
uv sync

# Optional: BigTIFF backend for ultra-large images exceeding RAM
uv sync --extra large-images

# Optional: libvips backend (requires native libvips installed on OS)
uv sync --extra vips
```

## Recommended Agent Workflow

Always pass `--json` when calling `artx` programmatically. In `--json` mode:
- `stdout` contains **only** a single valid JSON object (no ANSI codes or progress bars).
- `stderr` contains optional diagnostics (only when `--verbose` is passed).

### One-step download (most common)

```bash
artx download "3QFHLJgXCmQm2Q" --size large -o ./downloads/ --write-sidecar --json
```

### Staged workflow (inspect before downloading, resume, or offline re-stitch)

```bash
# 1. Resolve URL / Asset ID / g.co short link into a versioned Manifest (no tiles downloaded)
artx resolve "https://g.co/arts/Qfd8qwjbwKsC417o8" --max-dimension 4096 -o manifest.json --json

# 2. Fetch tiles with bounded concurrency into a resumable cache
artx fetch manifest.json --cache-dir ./tile-cache --workers 8 --retries 4 --json

# 3. Stitch offline (no network access needed)
artx stitch ./tile-cache -o ./artwork.jpg --format jpg --quality 95 --conflict skip --json
```

## Key Flags

- Resolution selection (mutually exclusive):
  - `--size preview|medium|large|max` (default: `max`; longest edge targets: 2000 / 5000 / 12000 / full)
  - `--max-dimension N`: highest pyramid level with longest edge `<= N`
  - `--level Z`: explicit 0-indexed pyramid level
- Output & safety:
  - `-o, --output PATH`: output file path or directory
  - `--format jpg|png|webp|tif` (default: `jpg`)
  - `--conflict skip|overwrite|rename` (default: `skip`)
  - `--backend auto|pillow|bigtiff|pyvips` (default: `auto`)
  - `--write-exif` (JPEG/WebP/TIFF with Pillow) / `--write-sidecar` (`<output>.json`)
  - `--workers N` (default: `16`), `--retries N` (default: `4`), `--timeout S` (default: `30`)
  - `--proxy URL`: HTTP/HTTPS proxy (never persisted into `manifest.json`)

## JSON Output Contract

Success / Skipped:
```json
{
  "ok": true,
  "command": "download",
  "status": "succeeded",
  "data": {
    "status": "succeeded",
    "title": "Girl with a Pearl Earring",
    "output_path": "/path/to/Girl with a Pearl Earring.jpg",
    "width": 1209,
    "height": 1421,
    "format": "jpg",
    "tile_count": 9
  }
}
```

Error / Partial failure:
```json
{
  "ok": false,
  "command": "download",
  "status": "partial",
  "error": {
    "code": "partial_fetch",
    "message": "Download incomplete: ...",
    "exit_code": 4,
    "hint": "Re-run the same command to resume from cached tiles..."
  }
}
```

## Exit Codes & Error Handling

| Exit Code | Meaning | Recommended Agent Action |
| --- | --- | --- |
| `0` | Success or `skipped` (existing file under `--conflict skip`) | Read `data.output_path` or `data.status` |
| `2` | Invalid CLI usage or arguments | Fix arguments and retry |
| `3` | Resolve / unsafe URL / unsupported page / upstream protocol error | Verify the URL is a zoomable Google Arts asset; do not retry blindly |
| `4` | Network / fetch / partial tile failure | Re-run the same command to resume from cached tiles (lower `--workers` or raise `--retries`) |
| `5` | Stitch / corrupt tile / memory or disk limit / missing optional backend | Use smaller `--size` / `--max-dimension`, or install `artx[large-images]` |
| `6` | Output conflict / filesystem / cache lock error | Check target path, permissions, or concurrent ArtX processes |
| `130` | Interrupted by signal | Re-run to resume from preserved tile cache |
