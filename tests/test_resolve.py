from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from artx.errors import InvalidInputError, ProtocolError, UnsafeUrlError, UnsupportedPageError
from artx.models import MANIFEST_SCHEMA_VERSION, Manifest, PyramidLevel, SizePreset, TileInfo
from artx.resolve import (
    build_manifest,
    build_tile_url,
    decode_js_string,
    iter_tile_specs,
    normalize_asset_url,
    parse_page_html,
    parse_tile_info_xml,
    resolve_artwork_async,
    select_level,
)

SAMPLE_HTML = """<!doctype html>
<html>
<head>
  <title>The Starry Night &amp; Friends — Google Arts &amp; Culture</title>
  <meta property="og:url" content="https://artsandculture.google.com/asset/the-starry-night/bgEuwDxel93-Pg?ms=%7B%7D">
  <script type="application/ld+json">
  [{
    "@type": "CreativeWork",
    "name": "The Starry Night &amp; 星夜",
    "author": {"@type": "Person", "name": "Vincent van Gogh"},
    "description": "Oil on canvas\\u0026mdash;1889",
    "url": "https://artsandculture.google.com/asset/the-starry-night/bgEuwDxel93-Pg"
  }]
  </script>
</head>
<body>
  <script>
    var data = [123]\n,"//lh3.googleusercontent.com/ci/ExampleTileBasePath","SecreTT0ken"];
    var meta = [
      ["Date Created",[["1889"]],0],
      ["Rights",[["Public Domain \\u0026 Open Access"]],0],
      ["Provider",[["MoMA — 纽约现代艺术博物馆"]],0]
    ];
  </script>
</body>
</html>
"""

SAMPLE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<TileInfo tile_width="512" tile_height="512" full_pyramid_depth="3">
  <pyramid_level num_tiles_x="1" num_tiles_y="1" empty_pels_x="100" empty_pels_y="200"/>
  <pyramid_level num_tiles_x="2" num_tiles_y="2" empty_pels_x="12" empty_pels_y="24"/>
  <pyramid_level num_tiles_x="4" num_tiles_y="4" empty_pels_x="0" empty_pels_y="0"/>
</TileInfo>
"""


def test_normalize_asset_url_variants() -> None:
    assert normalize_asset_url("3QFHLJgXCmQm2Q") == "https://artsandculture.google.com/asset/3QFHLJgXCmQm2Q"
    assert (
        normalize_asset_url("the-starry-night/bgEuwDxel93-Pg")
        == "https://artsandculture.google.com/asset/the-starry-night/bgEuwDxel93-Pg"
    )
    assert (
        normalize_asset_url("https://artsandculture.google.com/asset/foo/3QFHLJgXCmQm2Q?ms=1#frag")
        == "https://artsandculture.google.com/asset/foo/3QFHLJgXCmQm2Q"
    )
    assert normalize_asset_url("https://g.co/arts/Qfd8qwjbwKsC417o8") == "https://g.co/arts/Qfd8qwjbwKsC417o8"
    # Terminal-wrapped URL with embedded newline
    wrapped = "https://artsandculture.google.com/asset/foo/\n3QFHLJgXCmQm2Q"
    assert normalize_asset_url(wrapped) == "https://artsandculture.google.com/asset/foo/3QFHLJgXCmQm2Q"


@pytest.mark.parametrize(
    "bad_input,exc_type",
    [
        ("", InvalidInputError),
        ("   ", InvalidInputError),
        ("https://example.com/asset/1234567890", UnsafeUrlError),
        ("http://127.0.0.1/asset/1234567890", UnsafeUrlError),
        ("file:///etc/passwd", UnsafeUrlError),
        ("https://user:pass@artsandculture.google.com/asset/3QFHLJgXCmQm2Q", UnsafeUrlError),
        ("https://g.co/other/abc123", UnsafeUrlError),
    ],
)
def test_normalize_asset_url_rejects_unsafe_or_invalid(bad_input: str, exc_type: type[Exception]) -> None:
    with pytest.raises(exc_type):
        normalize_asset_url(bad_input)


def test_decode_js_string_preserves_utf8_and_decodes_escapes() -> None:
    raw = r"MoMA — 纽约现代艺术博物馆 \u0026 \"Café\" \uD83C\uDFA8"
    assert decode_js_string(raw) == 'MoMA — 纽约现代艺术博物馆 & "Café" 🎨'


def test_parse_page_html_extracts_protocol_and_metadata() -> None:
    page = parse_page_html(SAMPLE_HTML, fetched_url="https://artsandculture.google.com/asset/bgEuwDxel93-Pg")
    assert page.base_url == "https://lh3.googleusercontent.com/ci/ExampleTileBasePath"
    assert page.token == "SecreTT0ken"
    assert page.canonical_url == "https://artsandculture.google.com/asset/the-starry-night/bgEuwDxel93-Pg"
    assert page.asset_id == "bgEuwDxel93-Pg"
    assert page.metadata.title == "The Starry Night & 星夜"
    assert page.metadata.creator == "Vincent van Gogh"
    assert page.metadata.date_created == "1889"
    assert page.metadata.rights == "Public Domain & Open Access"
    assert page.metadata.partner == "MoMA — 纽约现代艺术博物馆"


def test_parse_page_html_supports_null_token_and_rejects_untrusted_tile_host() -> None:
    html_null = '<title>Art</title>],"//lh3.googleusercontent.com/ci/abc",null'
    page = parse_page_html(html_null, fetched_url="https://artsandculture.google.com/asset/3QFHLJgXCmQm2Q")
    assert page.token == ""

    html_evil = '<title>Art</title>],"//evil.example.com/ci/abc","tok"'
    with pytest.raises(UnsafeUrlError):
        parse_page_html(html_evil, fetched_url="https://artsandculture.google.com/asset/3QFHLJgXCmQm2Q")


def test_parse_page_html_detects_unsupported_and_consent_pages() -> None:
    with pytest.raises(UnsupportedPageError):
        parse_page_html("<html><body>No tile data here</body></html>", fetched_url="https://artsandculture.google.com/asset/3QFHLJgXCmQm2Q")
    with pytest.raises(UnsupportedPageError, match="consent"):
        parse_page_html(
            "<html><body>https://consent.google.com/ml</body></html>",
            fetched_url="https://artsandculture.google.com/asset/3QFHLJgXCmQm2Q",
        )


def test_parse_tile_info_xml_and_validation() -> None:
    info = parse_tile_info_xml(SAMPLE_XML)
    assert info.tile_width == 512
    assert info.tile_height == 512
    assert len(info.levels) == 3
    assert info.image_size_for(info.levels[0]) == (412, 312)
    assert info.image_size_for(info.levels[1]) == (1012, 1000)
    assert info.image_size_for(info.levels[2]) == (2048, 2048)


@pytest.mark.parametrize(
    "bad_xml",
    [
        b"",
        b"<not-xml",
        b"<OtherRoot tile_width='512' tile_height='512'/>",
        b"<TileInfo tile_width='0' tile_height='512'><pyramid_level num_tiles_x='1' num_tiles_y='1'/></TileInfo>",
        b"<TileInfo tile_width='512' tile_height='512'></TileInfo>",
        (
            b"<TileInfo tile_width='512' tile_height='512'>"
            b"<pyramid_level num_tiles_x='1' num_tiles_y='1' empty_pels_x='512' empty_pels_y='0'/></TileInfo>"
        ),
        (
            b"<TileInfo tile_width='512' tile_height='512'>"
            b"<pyramid_level num_tiles_x='2000' num_tiles_y='2000'/></TileInfo>"
        ),
    ],
)
def test_parse_tile_info_xml_rejects_invalid_inputs(bad_xml: bytes) -> None:
    with pytest.raises(ProtocolError):
        parse_tile_info_xml(bad_xml)


def test_select_level_and_tile_signing() -> None:
    info = parse_tile_info_xml(SAMPLE_XML)
    assert select_level(info, size=SizePreset.MAX).z == 2
    assert select_level(info, max_dimension=1024).z == 1
    assert select_level(info, max_dimension=100).z == 0
    assert select_level(info, level=0).z == 0

    with pytest.raises(InvalidInputError):
        select_level(info, level=99)

    url = build_tile_url("https://lh3.googleusercontent.com/ci/ExampleTileBasePath", "SecreTT0ken", 1, 2, 3)
    assert url.startswith("https://lh3.googleusercontent.com/ci/ExampleTileBasePath=x1-y2-z3-t")
    assert "=" not in url.split("-t", 1)[1]
    assert "-" not in url.split("-t", 1)[1]


def test_manifest_round_trip_and_cache_key_isolation(tmp_path: Path) -> None:
    page = parse_page_html(SAMPLE_HTML, fetched_url="https://artsandculture.google.com/asset/bgEuwDxel93-Pg")
    info = parse_tile_info_xml(SAMPLE_XML)
    m0 = build_manifest(page, info, selected_level=info.levels[0])
    m1 = build_manifest(page, info, selected_level=info.levels[1])

    assert m0.schema_version == MANIFEST_SCHEMA_VERSION
    assert m0.cache_key != m1.cache_key
    assert len(list(iter_tile_specs(m1))) == 4

    manifest_file = tmp_path / "manifest.json"
    m1.save_atomic(manifest_file)
    loaded = Manifest.load(manifest_file)
    assert loaded == m1

    raw = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert "proxy" not in raw
    raw["schema_version"] = 999
    manifest_file.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(InvalidInputError, match="schema_version"):
        Manifest.load(manifest_file)


def test_resolve_artwork_async_validates_redirects_and_builds_manifest() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://g.co/arts/Qfd8qwjbwKsC417o8":
            return httpx.Response(302, headers={"Location": "https://artsandculture.google.com/asset/bgEuwDxel93-Pg"})
        if url == "https://artsandculture.google.com/asset/bgEuwDxel93-Pg":
            return httpx.Response(200, text=SAMPLE_HTML)
        if url == "https://lh3.googleusercontent.com/ci/ExampleTileBasePath=g":
            return httpx.Response(200, content=SAMPLE_XML)
        return httpx.Response(404)

    import asyncio

    async def _run() -> Manifest:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await resolve_artwork_async(
                "https://g.co/arts/Qfd8qwjbwKsC417o8",
                size=SizePreset.PREVIEW,
                client=client,
            )

    manifest = asyncio.run(_run())
    assert manifest.asset_id == "bgEuwDxel93-Pg"
    assert manifest.selected_level_z == 1
    assert manifest.image_width == 1012


def test_resolve_artwork_async_blocks_untrusted_redirect() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/phish"})

    import asyncio

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await resolve_artwork_async("https://g.co/arts/Qfd8qwjbwKsC417o8", client=client)

    with pytest.raises(UnsafeUrlError):
        asyncio.run(_run())


def test_tile_info_model_validation() -> None:
    with pytest.raises(ProtocolError):
        TileInfo(
            tile_width=256,
            tile_height=256,
            levels=(PyramidLevel(z=0, num_tiles_x=1, num_tiles_y=1, empty_pels_x=300),),
        )
