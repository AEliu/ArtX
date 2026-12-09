"""Phase 1 — Resolve: URL normalization, pure HTML/XML parsing, pyramid selection, and tile URL signing."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as std_html
import json
import re
import urllib.parse
from collections.abc import Iterator
from datetime import UTC, datetime
from xml.etree import ElementTree

import httpx

from .errors import (
    InvalidInputError,
    ProtocolError,
    ResolveError,
    UnsafeUrlError,
    UnsupportedPageError,
)
from .models import (
    MANIFEST_SCHEMA_VERSION,
    ArtworkMetadata,
    Manifest,
    PageInfo,
    PyramidLevel,
    SizePreset,
    TileInfo,
    TileSpec,
    compute_cache_key,
)

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/135.0 Safari/537.36"
DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_PAGE_BYTES = 16 * 1024 * 1024  # 16 MiB cap for HTML page responses
MAX_XML_BYTES = 2 * 1024 * 1024  # 2 MiB cap for tile pyramid XML
MAX_REDIRECTS = 5

# Google Arts & Culture tile signing HMAC-SHA1 key (public client protocol constant)
SIGNING_KEY = bytes([123, 43, 78, 35, 222, 44, 197, 197])

ALLOWED_PAGE_HOSTS = frozenset({"artsandculture.google.com", "g.co"})
ALLOWED_FINAL_PAGE_HOSTS = frozenset({"artsandculture.google.com"})
ALLOWED_TILE_HOST_SUFFIXES = (
    ".googleusercontent.com",
    ".ggpht.com",
    ".gstatic.com",
)
ALLOWED_TILE_EXACT_HOSTS = frozenset(
    {
        "googleusercontent.com",
        "ggpht.com",
        "artsandculture.google.com",
    }
)

SIZE_TARGET_LONGEST_EDGE: dict[SizePreset, int | None] = {
    SizePreset.PREVIEW: 2_000,
    SizePreset.MEDIUM: 5_000,
    SizePreset.LARGE: 12_000,
    SizePreset.MAX: None,
}

_BARE_ASSET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{10,}$")
_SLUG_AND_ID_RE = re.compile(r"^[A-Za-z0-9._%-]+/[A-Za-z0-9_-]{10,}$")
_TILE_BASE_RE = re.compile(
    r']\s*,\s*"(//[A-Za-z0-9./_%-]+)"\s*,\s*(?:"([^"]*)"|null)'
)
_JSON_LD_RE = re.compile(
    r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.S | re.I,
)
_TITLE_TAG_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_OG_URL_RE = re.compile(
    r'<meta[^>]*property=["\']og:url["\'][^>]*content=["\']([^"\']+)["\']',
    re.I,
)
_OG_URL_ALT_RE = re.compile(
    r'<meta[^>]*content=["\']([^"\']+)["\'][^>]*property=["\']og:url["\']',
    re.I,
)
_JS_ESCAPE_RE = re.compile(
    r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])'
)


def _validate_hostname_no_userinfo(parsed: urllib.parse.ParseResult, *, context: str) -> str:
    if parsed.username or parsed.password:
        raise UnsafeUrlError(f"{context} must not contain embedded credentials")
    host = (parsed.hostname or "").lower()
    if not host:
        raise UnsafeUrlError(f"{context} is missing a hostname")
    return host


def normalize_asset_url(raw_input: str) -> str:
    """Normalize a bare asset ID, slug/ID, g.co short link, or full Google Arts URL."""
    cleaned = re.sub(r"\s+", "", raw_input or "")
    if not cleaned:
        raise InvalidInputError("Asset URL or ID must not be empty")

    if _BARE_ASSET_ID_RE.fullmatch(cleaned):
        return f"https://artsandculture.google.com/asset/{cleaned}"

    if _SLUG_AND_ID_RE.fullmatch(cleaned) and not cleaned.startswith(("http", "artsandculture.", "g.co/")):
        return f"https://artsandculture.google.com/asset/{cleaned}"

    parsed = urllib.parse.urlparse(cleaned)
    if not parsed.scheme:
        cleaned = f"https://{cleaned.lstrip('/')}"
        parsed = urllib.parse.urlparse(cleaned)

    if parsed.scheme not in {"http", "https"}:
        raise UnsafeUrlError(f"Unsupported URL scheme {parsed.scheme!r}: only https is supported")

    host = _validate_hostname_no_userinfo(parsed, context="Asset URL")
    if host not in ALLOWED_PAGE_HOSTS:
        raise UnsafeUrlError(
            f"Unsupported host {host!r}: only Google Arts & Culture "
            "(artsandculture.google.com, g.co) URLs are supported"
        )

    if host == "g.co" and not parsed.path.startswith("/arts/"):
        raise UnsafeUrlError("Only https://g.co/arts/... short links are supported")

    normalized = parsed._replace(
        scheme="https",
        netloc=host,
        params="",
        query="",
        fragment="",
    )
    return urllib.parse.urlunparse(normalized)


def validate_redirect_url(url: str, *, allow_short_host: bool = True) -> str:
    """Validate that a redirect target remains on allowed Google Arts hosts over HTTPS."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise UnsafeUrlError(f"Refusing non-HTTPS redirect target: {url}")
    host = _validate_hostname_no_userinfo(parsed, context="Redirect URL")
    allowed = ALLOWED_PAGE_HOSTS if allow_short_host else ALLOWED_FINAL_PAGE_HOSTS
    if host not in allowed:
        raise UnsafeUrlError(f"Refusing redirect to untrusted host {host!r}: {url}")
    return url


def validate_tile_base_url(url: str) -> str:
    """Validate that an extracted tile base URL points to a trusted Google image host over HTTPS."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise UnsafeUrlError(f"Tile base URL must use https: {url}")
    host = _validate_hostname_no_userinfo(parsed, context="Tile base URL")
    is_allowed = host in ALLOWED_TILE_EXACT_HOSTS or any(
        host.endswith(suffix) for suffix in ALLOWED_TILE_HOST_SUFFIXES
    )
    if not is_allowed:
        raise UnsafeUrlError(f"Refusing tile base URL on untrusted host {host!r}: {url}")
    if not parsed.path or parsed.path == "/":
        raise ProtocolError(f"Tile base URL is missing image path: {url}")
    return url


def extract_asset_id(url: str) -> str | None:
    """Extract the trailing asset ID from a normalized artsandculture.google.com asset URL."""
    parsed = urllib.parse.urlparse(url)
    if (parsed.hostname or "").lower() != "artsandculture.google.com":
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) >= 2 and parts[0] == "asset":
        return parts[-1] or None
    return None


def decode_js_string(raw: str) -> str:
    """Decode JavaScript string escapes (\\uXXXX, \\n, \\", etc.) without corrupting UTF-8 text."""
    if "\\" not in raw:
        return raw

    def _replace(match: re.Match[str]) -> str:
        seq = match.group(0)
        try:
            return str(json.loads(f'"{seq}"'))
        except json.JSONDecodeError:
            return seq

    # Handle surrogate pairs (\uD800-\uDBFF followed by \uDC00-\uDFFF) first via JSON decoder.
    surrogate_re = re.compile(r"\\u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][cdefCDEF][0-9a-fA-F]{2}")
    decoded = surrogate_re.sub(lambda m: str(json.loads(f'"{m.group(0)}"')), raw)
    return _JS_ESCAPE_RE.sub(_replace, decoded)


def clean_text(value: str | None) -> str | None:
    """Unescape HTML entities and collapse whitespace cleanly."""
    if value is None:
        return None
    unescaped = std_html.unescape(value)
    collapsed = re.sub(r"\s+", " ", unescaped).strip()
    return collapsed or None


def _extract_json_ld_creative_work(html_text: str) -> dict[str, object] | None:
    for raw in _JSON_LD_RE.findall(html_text):
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue
        items = payload if isinstance(payload, list) else [payload]
        for item in items:
            if isinstance(item, dict) and item.get("@type") in {"CreativeWork", "VisualArtwork", "Painting"}:
                return item
    return None


def _extract_author(data: dict[str, object]) -> str | None:
    author = data.get("author") or data.get("creator")
    if isinstance(author, str):
        return clean_text(author)
    if isinstance(author, dict):
        name = author.get("name")
        return clean_text(name) if isinstance(name, str) else None
    if isinstance(author, list):
        names: list[str] = []
        for entry in author:
            if isinstance(entry, str) and entry.strip():
                names.append(entry.strip())
            elif isinstance(entry, dict) and isinstance(entry.get("name"), str):
                names.append(entry["name"].strip())
        return clean_text(", ".join(names)) if names else None
    return None


def _extract_named_field(html_text: str, field_name: str) -> str | None:
    pattern = rf'\["{re.escape(field_name)}"\s*,\s*\[\["((?:[^"\\]|\\.)*)"'
    match = re.search(pattern, html_text)
    if not match:
        return None
    return clean_text(decode_js_string(match.group(1)))


def parse_artwork_metadata(html_text: str, *, fallback_url: str, fallback_title: str) -> ArtworkMetadata:
    """Pure parser extracting structured artwork metadata from page HTML."""
    ld = _extract_json_ld_creative_work(html_text) or {}

    raw_name = ld.get("name")
    title = clean_text(raw_name if isinstance(raw_name, str) else None) or clean_text(fallback_title) or "google-art"
    creator = _extract_author(ld)
    raw_desc = ld.get("description")
    description = clean_text(raw_desc if isinstance(raw_desc, str) else None)
    raw_url = ld.get("url")
    source_url = clean_text(raw_url if isinstance(raw_url, str) else None) or clean_text(fallback_url)

    return ArtworkMetadata(
        title=title,
        creator=creator,
        description=description,
        source_url=source_url,
        date_created=_extract_named_field(html_text, "Date Created"),
        rights=_extract_named_field(html_text, "Rights"),
        external_link=_extract_named_field(html_text, "External Link"),
        partner=_extract_named_field(html_text, "Provider"),
    )


def parse_page_html(html_text: str, *, fetched_url: str) -> PageInfo:
    """Pure function: parse artwork HTML into PageInfo (tile base URL, signing token, metadata)."""
    if not html_text or not html_text.strip():
        raise UnsupportedPageError("Artwork page HTML is empty")

    title_match = _TITLE_TAG_RE.search(html_text)
    raw_title = title_match.group(1) if title_match else "google-art"
    raw_title = re.sub(r"\s*[—–-]\s*Google Arts\s*&(?:amp;)?\s*Culture\s*$", "", raw_title, flags=re.I)
    title = clean_text(raw_title) or "google-art"

    tile_match = _TILE_BASE_RE.search(html_text)
    if not tile_match:
        lowered = html_text.lower()
        if "consent.google.com" in lowered or "accounts.google.com" in lowered:
            raise UnsupportedPageError(
                "Received a Google consent or login page instead of artwork HTML.",
                hint="Try again from a network/region with access to Google Arts & Culture.",
            )
        raise UnsupportedPageError(
            "Could not find tile pyramid base URL in page HTML. "
            "The page may not be a zoomable artwork asset or the upstream page format changed."
        )

    base_url = validate_tile_base_url(f"https:{tile_match.group(1)}")
    token = tile_match.group(2) or ""

    og_match = _OG_URL_RE.search(html_text) or _OG_URL_ALT_RE.search(html_text)
    canonical_candidate = std_html.unescape(og_match.group(1)) if og_match else fetched_url
    try:
        canonical_url = normalize_asset_url(canonical_candidate)
    except (InvalidInputError, UnsafeUrlError):
        canonical_url = normalize_asset_url(fetched_url)

    asset_id = extract_asset_id(canonical_url) or extract_asset_id(fetched_url)
    metadata = parse_artwork_metadata(html_text, fallback_url=canonical_url, fallback_title=title)

    return PageInfo(
        title=metadata.title,
        base_url=base_url,
        token=token,
        asset_url=fetched_url,
        canonical_url=canonical_url,
        asset_id=asset_id,
        metadata=metadata,
    )


def parse_tile_info_xml(xml_data: bytes | str) -> TileInfo:
    """Pure function: parse and strictly validate Google Arts `=g` tile pyramid XML."""
    if not xml_data:
        raise ProtocolError("Tile info XML response is empty")

    try:
        root = ElementTree.fromstring(xml_data)
    except ElementTree.ParseError as exc:
        raise ProtocolError(f"Malformed tile info XML: {exc}") from exc

    if root.tag != "TileInfo":
        raise ProtocolError(f"Unexpected tile XML root element <{root.tag}> (expected <TileInfo>)")

    raw_w = root.attrib.get("tile_width")
    if raw_w is None:
        raw_w = root.attrib.get("@tile_width")
    raw_h = root.attrib.get("tile_height")
    if raw_h is None:
        raw_h = root.attrib.get("@tile_height")
    if raw_w is None or raw_h is None:
        raise ProtocolError("TileInfo XML is missing tile_width / tile_height attributes")
    try:
        tile_width = int(raw_w)
        tile_height = int(raw_h)
    except ValueError as exc:
        raise ProtocolError("TileInfo XML has non-integer tile_width / tile_height attributes") from exc

    levels: list[PyramidLevel] = []
    for index, elem in enumerate(root.findall("pyramid_level")):
        try:
            num_x = int(elem.attrib["num_tiles_x"])
            num_y = int(elem.attrib["num_tiles_y"])
            empty_x = int(elem.attrib.get("empty_pels_x", "0"))
            empty_y = int(elem.attrib.get("empty_pels_y", "0"))
        except (KeyError, ValueError) as exc:
            raise ProtocolError(f"Invalid pyramid_level attributes at z={index}: {exc}") from exc
        levels.append(
            PyramidLevel(
                z=index,
                num_tiles_x=num_x,
                num_tiles_y=num_y,
                empty_pels_x=empty_x,
                empty_pels_y=empty_y,
            )
        )

    if not levels:
        raise ProtocolError("TileInfo XML contains no <pyramid_level> entries")

    return TileInfo(tile_width=tile_width, tile_height=tile_height, levels=tuple(levels))


def select_level(
    tile_info: TileInfo,
    *,
    size: SizePreset = SizePreset.MAX,
    max_dimension: int | None = None,
    level: int | None = None,
) -> PyramidLevel:
    """Pure function: select a pyramid level by explicit z, max_dimension, or SizePreset."""
    if level is not None:
        return tile_info.level_by_z(level)

    if max_dimension is not None:
        if max_dimension < 1:
            raise InvalidInputError("--max-dimension must be a positive integer")
        eligible = [
            lvl
            for lvl in tile_info.levels
            if max(tile_info.image_size_for(lvl)) <= max_dimension
        ]
        return eligible[-1] if eligible else tile_info.levels[0]

    target = SIZE_TARGET_LONGEST_EDGE[size]
    if target is None:
        return tile_info.highest_level
    eligible = [
        lvl
        for lvl in tile_info.levels
        if max(tile_info.image_size_for(lvl)) <= target
    ]
    return eligible[-1] if eligible else tile_info.levels[0]


def build_tile_url(base_url: str, token: str, x: int, y: int, z: int) -> str:
    """Pure function: generate a signed tile URL for coordinate (x, y) at zoom level z."""
    if x < 0 or y < 0 or z < 0:
        raise InvalidInputError(f"Tile coordinates must be non-negative: x={x}, y={y}, z={z}")
    validate_tile_base_url(base_url)
    path = base_url.split("/", 3)[3]
    suffix = f"=x{x}-y{y}-z{z}-t"
    message = f"{path}{suffix}{token}".encode()
    digest = hmac.new(SIGNING_KEY, message, hashlib.sha1).digest()
    signature = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=").replace("-", "_")
    return f"{base_url}{suffix}{signature}"


def iter_tile_specs(manifest: Manifest) -> Iterator[TileSpec]:
    """Derive all TileSpec entries for the manifest's selected pyramid level."""
    lvl = manifest.selected_level
    for y in range(lvl.num_tiles_y):
        for x in range(lvl.num_tiles_x):
            yield TileSpec(
                z=lvl.z,
                x=x,
                y=y,
                url=build_tile_url(manifest.base_url, manifest.token, x, y, lvl.z),
            )


def build_manifest(
    page: PageInfo,
    tile_info: TileInfo,
    *,
    selected_level: PyramidLevel,
    resolved_at: str | None = None,
) -> Manifest:
    """Build a versioned Manifest from resolved PageInfo, TileInfo, and selected PyramidLevel."""
    timestamp = resolved_at or datetime.now(UTC).isoformat()
    cache_key = compute_cache_key(
        canonical_url=page.canonical_url,
        level=selected_level,
        tile_width=tile_info.tile_width,
        tile_height=tile_info.tile_height,
    )
    return Manifest(
        schema_version=MANIFEST_SCHEMA_VERSION,
        asset_id=page.asset_id,
        asset_url=page.asset_url,
        canonical_url=page.canonical_url,
        base_url=page.base_url,
        token=page.token,
        tile_info=tile_info,
        selected_level_z=selected_level.z,
        metadata=page.metadata,
        resolved_at=timestamp,
        cache_key=cache_key,
    )


async def _fetch_validated_bytes(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_bytes: int,
    description: str,
    allow_short_host_redirects: bool,
    final_host_validator: str,  # "page" | "tile"
) -> tuple[bytes, str]:
    """Fetch URL with manual redirect host validation and strict response size cap."""
    current_url = url
    for hop in range(MAX_REDIRECTS + 1):
        try:
            async with client.stream("GET", current_url, follow_redirects=False) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise ResolveError(f"{description} returned redirect without Location header")
                    if hop >= MAX_REDIRECTS:
                        raise ResolveError(f"{description} exceeded maximum redirect hops ({MAX_REDIRECTS})")
                    next_url = urllib.parse.urljoin(current_url, location)
                    if final_host_validator == "page":
                        validate_redirect_url(next_url, allow_short_host=allow_short_host_redirects)
                    else:
                        validate_tile_base_url(next_url)
                    current_url = next_url
                    continue

                if response.status_code >= 400:
                    raise ResolveError(
                        f"{description} failed with HTTP {response.status_code}",
                        details={"url": current_url, "status_code": response.status_code},
                    )

                if final_host_validator == "page":
                    validate_redirect_url(current_url, allow_short_host=False)
                else:
                    validate_tile_base_url(current_url)

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise ProtocolError(
                            f"{description} exceeded maximum allowed response size ({max_bytes} bytes)"
                        )
                    chunks.append(chunk)
                return b"".join(chunks), current_url
        except httpx.RequestError as exc:
            raise ResolveError(f"{description} network error: {exc}", details={"url": current_url}) from exc

    raise ResolveError(f"{description} failed to resolve after {MAX_REDIRECTS} redirects")


async def resolve_artwork_async(
    raw_input: str,
    *,
    size: SizePreset = SizePreset.MAX,
    max_dimension: int | None = None,
    level: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    proxy_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> Manifest:
    """Network + pure parsing: resolve an artwork URL/ID into a validated Manifest."""
    normalized_url = normalize_asset_url(raw_input)
    owns_client = client is None
    http_client = client or httpx.AsyncClient(
        headers={"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        timeout=timeout,
        proxy=proxy_url,
        trust_env=proxy_url is None,
    )
    try:
        html_bytes, final_url = await _fetch_validated_bytes(
            http_client,
            normalized_url,
            max_bytes=MAX_PAGE_BYTES,
            description="Artwork page fetch",
            allow_short_host_redirects=True,
            final_host_validator="page",
        )
        html_text = html_bytes.decode("utf-8", errors="replace")
        page = parse_page_html(html_text, fetched_url=final_url)

        xml_bytes, _ = await _fetch_validated_bytes(
            http_client,
            page.tile_info_url,
            max_bytes=MAX_XML_BYTES,
            description="Tile pyramid XML fetch",
            allow_short_host_redirects=False,
            final_host_validator="tile",
        )
        tile_info = parse_tile_info_xml(xml_bytes)
        selected = select_level(tile_info, size=size, max_dimension=max_dimension, level=level)
        return build_manifest(page, tile_info, selected_level=selected)
    finally:
        if owns_client:
            await http_client.aclose()


def resolve_artwork(
    raw_input: str,
    *,
    size: SizePreset = SizePreset.MAX,
    max_dimension: int | None = None,
    level: int | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    proxy_url: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> Manifest:
    """Synchronous convenience wrapper around `resolve_artwork_async`."""
    return asyncio.run(
        resolve_artwork_async(
            raw_input,
            size=size,
            max_dimension=max_dimension,
            level=level,
            timeout=timeout,
            proxy_url=proxy_url,
            client=client,
        )
    )
