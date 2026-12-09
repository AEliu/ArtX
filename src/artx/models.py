"""Stable data contracts shared between Resolve, Fetch, and Stitch."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from .errors import InvalidInputError, ProtocolError

MANIFEST_SCHEMA_VERSION = 2
MAX_SUPPORTED_TILES = 1_000_000


class SizePreset(StrEnum):
    PREVIEW = "preview"
    MEDIUM = "medium"
    LARGE = "large"
    MAX = "max"


class StitchBackend(StrEnum):
    AUTO = "auto"
    PILLOW = "pillow"
    BIGTIFF = "bigtiff"
    PYVIPS = "pyvips"


class ConflictPolicy(StrEnum):
    SKIP = "skip"
    OVERWRITE = "overwrite"
    RENAME = "rename"


class OutputFormat(StrEnum):
    JPG = "jpg"
    PNG = "png"
    WEBP = "webp"
    TIF = "tif"

    @classmethod
    def from_str(cls, raw: str) -> OutputFormat:
        normalized = raw.strip().lower().lstrip(".")
        aliases = {"jpeg": "jpg", "tiff": "tif"}
        normalized = aliases.get(normalized, normalized)
        try:
            return cls(normalized)
        except ValueError as exc:
            raise InvalidInputError(
                f"Unsupported output format: {raw!r}. Expected one of: jpg, png, webp, tif."
            ) from exc

    @property
    def extension(self) -> str:
        return f".{self.value}"


@dataclass(frozen=True)
class ArtworkMetadata:
    """Extracted artwork metadata. All fields are stable descriptive attributes."""

    title: str
    creator: str | None = None
    description: str | None = None
    source_url: str | None = None
    date_created: str | None = None
    rights: str | None = None
    external_link: str | None = None
    partner: str | None = None

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {"title": self.title}
        for key in ("creator", "description", "source_url", "date_created", "rights", "external_link", "partner"):
            val = getattr(self, key)
            if val:
                data[key] = val
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ArtworkMetadata:
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            title = "google-art"
        return cls(
            title=title.strip(),
            creator=_opt_str(data.get("creator")),
            description=_opt_str(data.get("description")),
            source_url=_opt_str(data.get("source_url")),
            date_created=_opt_str(data.get("date_created")),
            rights=_opt_str(data.get("rights")),
            external_link=_opt_str(data.get("external_link")),
            partner=_opt_str(data.get("partner")),
        )


@dataclass(frozen=True)
class PyramidLevel:
    """One resolution level in the image tile pyramid."""

    z: int
    num_tiles_x: int
    num_tiles_y: int
    empty_pels_x: int = 0
    empty_pels_y: int = 0

    def __post_init__(self) -> None:
        if self.z < 0:
            raise ProtocolError(f"Invalid pyramid level z={self.z}: must be >= 0")
        if self.num_tiles_x <= 0 or self.num_tiles_y <= 0:
            raise ProtocolError(
                f"Invalid tile counts at level z={self.z}: ({self.num_tiles_x}, {self.num_tiles_y})"
            )
        if self.empty_pels_x < 0 or self.empty_pels_y < 0:
            raise ProtocolError(
                f"Invalid empty_pels at level z={self.z}: ({self.empty_pels_x}, {self.empty_pels_y})"
            )
        if self.tile_count > MAX_SUPPORTED_TILES:
            raise ProtocolError(
                f"Tile count {self.tile_count} at level z={self.z} exceeds safety limit ({MAX_SUPPORTED_TILES})"
            )

    @property
    def tile_count(self) -> int:
        return self.num_tiles_x * self.num_tiles_y

    def image_width(self, tile_width: int) -> int:
        return tile_width * self.num_tiles_x - self.empty_pels_x

    def image_height(self, tile_height: int) -> int:
        return tile_height * self.num_tiles_y - self.empty_pels_y

    def to_dict(self) -> dict[str, int]:
        return {
            "z": self.z,
            "num_tiles_x": self.num_tiles_x,
            "num_tiles_y": self.num_tiles_y,
            "empty_pels_x": self.empty_pels_x,
            "empty_pels_y": self.empty_pels_y,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PyramidLevel:
        try:
            return cls(
                z=_req_int(data, "z"),
                num_tiles_x=_req_int(data, "num_tiles_x"),
                num_tiles_y=_req_int(data, "num_tiles_y"),
                empty_pels_x=_req_int(data, "empty_pels_x", default=0),
                empty_pels_y=_req_int(data, "empty_pels_y", default=0),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError(f"Invalid pyramid level object: {exc}") from exc


@dataclass(frozen=True)
class TileInfo:
    """Validated tile grid geometry and pyramid levels."""

    tile_width: int
    tile_height: int
    levels: tuple[PyramidLevel, ...]

    def __post_init__(self) -> None:
        if self.tile_width <= 0 or self.tile_height <= 0:
            raise ProtocolError(f"Invalid tile dimensions: {self.tile_width}x{self.tile_height}")
        if not self.levels:
            raise ProtocolError("TileInfo must contain at least one pyramid level")
        for level in self.levels:
            width = level.image_width(self.tile_width)
            height = level.image_height(self.tile_height)
            if width <= 0 or height <= 0:
                raise ProtocolError(
                    f"Invalid image dimensions {width}x{height} at level z={level.z} "
                    f"(tile={self.tile_width}x{self.tile_height}, empty=({level.empty_pels_x},{level.empty_pels_y}))"
                )
            if level.empty_pels_x >= self.tile_width or level.empty_pels_y >= self.tile_height:
                raise ProtocolError(
                    f"empty_pels ({level.empty_pels_x}, {level.empty_pels_y}) must be smaller than "
                    f"tile dimensions ({self.tile_width}, {self.tile_height}) at level z={level.z}"
                )

    @property
    def highest_level(self) -> PyramidLevel:
        return self.levels[-1]

    def level_by_z(self, z: int) -> PyramidLevel:
        for level in self.levels:
            if level.z == z:
                return level
        raise InvalidInputError(
            f"Pyramid level z={z} does not exist (available: 0..{self.levels[-1].z})."
        )

    def image_size_for(self, level: PyramidLevel) -> tuple[int, int]:
        return level.image_width(self.tile_width), level.image_height(self.tile_height)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tile_width": self.tile_width,
            "tile_height": self.tile_height,
            "levels": [level.to_dict() for level in self.levels],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TileInfo:
        raw_levels = data.get("levels")
        if not isinstance(raw_levels, list) or not raw_levels:
            raise ProtocolError("Manifest tile_info.levels must be a non-empty list")
        levels = tuple(PyramidLevel.from_dict(item) for item in raw_levels if isinstance(item, dict))
        if len(levels) != len(raw_levels):
            raise ProtocolError("Manifest tile_info.levels contains invalid entries")
        return cls(
            tile_width=_req_int(data, "tile_width"),
            tile_height=_req_int(data, "tile_height"),
            levels=levels,
        )


@dataclass(frozen=True)
class TileSpec:
    """Derived description of one tile to fetch and place on the canvas."""

    z: int
    x: int
    y: int
    url: str

    @property
    def filename(self) -> str:
        return f"{self.z}-{self.x}-{self.y}.tile"


@dataclass(frozen=True)
class PageInfo:
    """Parsed artwork page protocol parameters and metadata."""

    title: str
    base_url: str
    token: str
    asset_url: str
    canonical_url: str
    asset_id: str | None
    metadata: ArtworkMetadata

    @property
    def tile_path(self) -> str:
        parts = self.base_url.split("/", 3)
        if len(parts) < 4 or not parts[3]:
            raise ProtocolError(f"Invalid tile base URL: {self.base_url}")
        return parts[3]

    @property
    def tile_info_url(self) -> str:
        return f"{self.base_url}=g"


def compute_cache_key(
    *,
    canonical_url: str,
    level: PyramidLevel,
    tile_width: int,
    tile_height: int,
) -> str:
    """Compute a collision-resistant cache identity covering artwork, zoom level, and tile geometry."""
    identity_payload = (
        f"{canonical_url}|z={level.z}|tw={tile_width}|th={tile_height}|"
        f"nx={level.num_tiles_x}|ny={level.num_tiles_y}|"
        f"ex={level.empty_pels_x}|ey={level.empty_pels_y}"
    )
    digest = hashlib.sha256(identity_payload.encode("utf-8")).hexdigest()[:16]
    slug = canonical_url.rstrip("/").rsplit("/", 1)[-1]
    safe_slug = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in slug)[:48] or "artwork"
    return f"{safe_slug}-z{level.z}-{digest}"


@dataclass(frozen=True)
class Manifest:
    """Versioned intermediate contract persisted between Resolve, Fetch, and Stitch.

    Stable fields:
      - schema_version, asset_id, asset_url, canonical_url, tile_info,
        selected_level_z, metadata, cache_key

    Ephemeral/upstream-refreshable fields:
      - base_url, token, resolved_at (tile signing parameters from Google Arts HTML;
        if upstream expires them, re-running `artx resolve` refreshes them while
        keeping `cache_key` identical so already-fetched tiles remain reusable).

    Sensitive credentials (such as proxy auth) are NEVER stored in Manifest.
    """

    schema_version: int
    asset_id: str | None
    asset_url: str
    canonical_url: str
    base_url: str
    token: str
    tile_info: TileInfo
    selected_level_z: int
    metadata: ArtworkMetadata
    resolved_at: str
    cache_key: str

    @property
    def selected_level(self) -> PyramidLevel:
        return self.tile_info.level_by_z(self.selected_level_z)

    @property
    def image_width(self) -> int:
        return self.selected_level.image_width(self.tile_info.tile_width)

    @property
    def image_height(self) -> int:
        return self.selected_level.image_height(self.tile_info.tile_height)

    @property
    def tile_count(self) -> int:
        return self.selected_level.tile_count

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "asset_id": self.asset_id,
            "asset_url": self.asset_url,
            "canonical_url": self.canonical_url,
            "cache_key": self.cache_key,
            "resolved_at": self.resolved_at,
            "protocol": {
                "base_url": self.base_url,
                "token": self.token,
            },
            "selected_level_z": self.selected_level_z,
            "image": {
                "width": self.image_width,
                "height": self.image_height,
                "tile_count": self.tile_count,
            },
            "tile_info": self.tile_info.to_dict(),
            "metadata": self.metadata.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Manifest:
        if not isinstance(data, dict):
            raise InvalidInputError("Manifest JSON must be an object")
        version = data.get("schema_version")
        if version != MANIFEST_SCHEMA_VERSION:
            raise InvalidInputError(
                f"Unsupported manifest schema_version={version!r} (expected {MANIFEST_SCHEMA_VERSION})."
            )
        protocol = data.get("protocol")
        if not isinstance(protocol, dict):
            raise InvalidInputError("Manifest is missing 'protocol' object")
        base_url = protocol.get("base_url")
        token = protocol.get("token", "")
        if not isinstance(base_url, str) or not base_url.startswith("https://"):
            raise InvalidInputError("Manifest protocol.base_url must be an https:// URL")
        if not isinstance(token, str):
            raise InvalidInputError("Manifest protocol.token must be a string")

        tile_info_raw = data.get("tile_info")
        if not isinstance(tile_info_raw, dict):
            raise InvalidInputError("Manifest is missing 'tile_info' object")
        tile_info = TileInfo.from_dict(tile_info_raw)
        selected_z = _req_int(data, "selected_level_z")
        level = tile_info.level_by_z(selected_z)

        canonical_url = data.get("canonical_url")
        asset_url = data.get("asset_url") or canonical_url
        if not isinstance(canonical_url, str) or not canonical_url:
            raise InvalidInputError("Manifest is missing 'canonical_url'")
        if not isinstance(asset_url, str):
            raise InvalidInputError("Manifest 'asset_url' must be a string")

        metadata_raw = data.get("metadata")
        metadata = ArtworkMetadata.from_dict(metadata_raw if isinstance(metadata_raw, dict) else {})

        cache_key = data.get("cache_key")
        if not isinstance(cache_key, str) or not cache_key:
            cache_key = compute_cache_key(
                canonical_url=canonical_url,
                level=level,
                tile_width=tile_info.tile_width,
                tile_height=tile_info.tile_height,
            )

        resolved_at = data.get("resolved_at")
        if not isinstance(resolved_at, str) or not resolved_at:
            resolved_at = datetime.now(UTC).isoformat()

        return cls(
            schema_version=MANIFEST_SCHEMA_VERSION,
            asset_id=_opt_str(data.get("asset_id")),
            asset_url=asset_url,
            canonical_url=canonical_url,
            base_url=base_url,
            token=token,
            tile_info=tile_info,
            selected_level_z=selected_z,
            metadata=metadata,
            resolved_at=resolved_at,
            cache_key=cache_key,
        )

    def save_atomic(self, path: Path) -> Path:
        """Persist manifest atomically using a unique temporary file in the same directory."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2) + "\n"
        atomic_write_text(path, payload)
        return path

    @classmethod
    def load(cls, path: Path) -> Manifest:
        """Load a manifest from either a manifest.json file or a directory containing manifest.json."""
        target = path / "manifest.json" if path.is_dir() else path
        if not target.exists():
            raise InvalidInputError(f"Manifest file not found: {target}")
        try:
            raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise InvalidInputError(f"Failed to read manifest '{target}': {exc}") from exc
        return cls.from_dict(raw)


@dataclass(frozen=True)
class FetchResult:
    """Outcome of the Fetch stage."""

    cache_dir: Path
    manifest_path: Path
    tiles_dir: Path
    cache_key: str
    total_tiles: int
    cached_tiles: int
    downloaded_tiles: int
    repaired_tiles: int
    failed_tiles: int
    status: str  # "complete" | "partial" | "failed"
    errors: tuple[str, ...] = ()

    @property
    def is_complete(self) -> bool:
        return self.status == "complete" and self.failed_tiles == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "cache_dir": str(self.cache_dir),
            "manifest_path": str(self.manifest_path),
            "tiles_dir": str(self.tiles_dir),
            "cache_key": self.cache_key,
            "total_tiles": self.total_tiles,
            "cached_tiles": self.cached_tiles,
            "downloaded_tiles": self.downloaded_tiles,
            "repaired_tiles": self.repaired_tiles,
            "failed_tiles": self.failed_tiles,
            "errors": list(self.errors),
        }


@dataclass(frozen=True)
class StitchResult:
    """Outcome of the Stitch stage."""

    output_path: Path
    width: int
    height: int
    format: str
    backend: str
    tile_count: int
    bytes_written: int
    skipped: bool = False
    sidecar_path: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "output_path": str(self.output_path),
            "width": self.width,
            "height": self.height,
            "format": self.format,
            "backend": self.backend,
            "tile_count": self.tile_count,
            "bytes_written": self.bytes_written,
            "skipped": self.skipped,
        }
        if self.sidecar_path is not None:
            payload["sidecar_path"] = str(self.sidecar_path)
        return payload


@dataclass(frozen=True)
class DownloadResult:
    """Outcome of the full end-to-end download workflow."""

    status: str  # "succeeded" | "skipped" | "partial" | "failed"
    manifest: Manifest
    fetch: FetchResult | None = None
    stitch: StitchResult | None = None
    tiles_dir: Path | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "title": self.manifest.metadata.title,
            "asset_url": self.manifest.canonical_url,
            "cache_key": self.manifest.cache_key,
            "level_z": self.manifest.selected_level_z,
            "width": self.manifest.image_width,
            "height": self.manifest.image_height,
            "tile_count": self.manifest.tile_count,
        }
        if self.fetch is not None:
            payload["fetch"] = self.fetch.to_dict()
        if self.stitch is not None:
            payload["stitch"] = self.stitch.to_dict()
            payload["output_path"] = str(self.stitch.output_path)
            payload["format"] = self.stitch.format
        elif self.tiles_dir is not None:
            payload["tiles_dir"] = str(self.tiles_dir)
        return payload


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Atomically write bytes to `path` using a unique temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def _opt_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _req_int(data: dict[str, Any], key: str, *, default: int | None = None) -> int:
    if key not in data:
        if default is not None:
            return default
        raise KeyError(f"missing required integer field {key!r}")
    val = data[key]
    if isinstance(val, bool) or not isinstance(val, int):
        raise ValueError(f"field {key!r} must be an integer, got {type(val).__name__}")
    return val
