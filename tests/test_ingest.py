from pathlib import Path
import httpx
import pytest

from bili_foodie.cache import StageCache
from bili_foodie.config import Settings
from bili_foodie.ingest import (
    BilibiliIngestError,
    ParsedBiliRef,
    build_bilibili_jump_url,
    ingest_video,
    parse_bilibili_url,
)


def test_parse_bilibili_url_variants() -> None:
    assert parse_bilibili_url("BV1tkJU6qEvU") == ParsedBiliRef(bvid="BV1tkJU6qEvU", aid=None, page=1)
    assert parse_bilibili_url(
        "https://www.bilibili.com/video/BV1tkJU6qEvU/?spm_id_from=333.1387&vd_source=abc"
    ) == ParsedBiliRef(bvid="BV1tkJU6qEvU", aid=None, page=1)
    assert parse_bilibili_url("https://www.bilibili.com/video/BV1tkJU6qEvU/?p=3") == ParsedBiliRef(
        bvid="BV1tkJU6qEvU", aid=None, page=3
    )
    assert parse_bilibili_url("av117446065325732") == ParsedBiliRef(bvid=None, aid=117446065325732, page=1)
    assert parse_bilibili_url("https://www.bilibili.com/video/av12345?p=2") == ParsedBiliRef(
        bvid=None, aid=12345, page=2
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "b23.tv"
        return httpx.Response(
            302,
            headers={"Location": "https://www.bilibili.com/video/BV1tkJU6qEvU?p=2&share_source=copy"},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert parse_bilibili_url("https://b23.tv/abc123", client=client) == ParsedBiliRef(
        bvid="BV1tkJU6qEvU", aid=None, page=2
    )


def test_build_bilibili_jump_url_multipart() -> None:
    assert build_bilibili_jump_url("BV1tkJU6qEvU", 95, page=1) == "https://www.bilibili.com/video/BV1tkJU6qEvU?t=95"
    assert (
        build_bilibili_jump_url("BV1tkJU6qEvU", 95, page=3)
        == "https://www.bilibili.com/video/BV1tkJU6qEvU?p=3&t=95"
    )
    assert build_bilibili_jump_url("BV1tkJU6qEvU", -5, page=1) == "https://www.bilibili.com/video/BV1tkJU6qEvU?t=0"


def test_ingest_parses_view_api_and_handles_412_and_region_block(tmp_path: Path) -> None:
    settings = Settings(cache_dir=tmp_path)
    cache = StageCache(tmp_path)

    def ok_handler(request: httpx.Request) -> httpx.Response:
        if "x/web-interface/view" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1tkJU6qEvU",
                        "aid": 117446065325732,
                        "cid": 42774103859,
                        "title": "南京美食",
                        "desc": "李记清真馆，宏伟小吃",
                        "duration": 934,
                        "owner": {"name": "汤氏熊"},
                        "pages": [
                            {"page": 1, "cid": 42774103859, "duration": 934, "part": "P1"},
                            {"page": 2, "cid": 999999, "duration": 500, "part": "P2"},
                        ],
                    },
                },
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(ok_handler))
    meta, video_path = ingest_video(
        "https://www.bilibili.com/video/BV1tkJU6qEvU/?p=2",
        settings=settings,
        cache=cache,
        download=False,
        http_client=client,
    )
    assert video_path is None
    assert meta.bvid == "BV1tkJU6qEvU"
    assert meta.cid == 999999
    assert meta.page == 2
    assert meta.owner_name == "汤氏熊"

    client_412 = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(412, text="blocked")))
    with pytest.raises(BilibiliIngestError, match="412"):
        ingest_video("BV1tkJU6qEvU", settings=settings, cache=cache, force_refresh=True, download=False, http_client=client_412)

    client_region = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"code": -10403, "message": "地区限制"})
        )
    )
    with pytest.raises(BilibiliIngestError, match="mainland"):
        ingest_video("BV1tkJU6qEvU", settings=settings, cache=cache, force_refresh=True, download=False, http_client=client_region)


def test_ingest_warns_when_unauth_quality_capped_at_480p(tmp_path: Path) -> None:
    settings = Settings(cache_dir=tmp_path)
    cache = StageCache(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "x/web-interface/view" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "bvid": "BV1tkJU6qEvU",
                        "aid": 1,
                        "cid": 2,
                        "title": "Test",
                        "desc": "",
                        "duration": 10,
                        "owner": {"name": "UP"},
                        "pages": [{"page": 1, "cid": 2, "duration": 10, "part": "P1"}],
                    },
                },
            )
        if "x/player/playurl" in url:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "quality": 32,
                        "accept_quality": [32, 16],
                        "durl": [{"url": "https://cdn.example.com/v.mp4"}],
                    },
                },
            )
        if "cdn.example.com/v.mp4" in url:
            return httpx.Response(200, content=b"fake-mp4-bytes")
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    meta, video_path = ingest_video(
        "BV1tkJU6qEvU",
        settings=settings,
        cache=cache,
        download=True,
        http_client=client,
        use_ytdlp=False,
    )
    assert video_path is not None and video_path.exists()
    assert meta.quality_note is not None and "480p" in meta.quality_note.lower()


def test_parse_bilibili_url_bare_b23_and_multihop_redirect() -> None:
    hops = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        hops["n"] += 1
        if hops["n"] == 1:
            assert request.url.scheme == "https" and request.url.host == "b23.tv"
            return httpx.Response(301, headers={"Location": "https://b23.tv/hop2"})
        return httpx.Response(302, headers={"Location": "https://www.bilibili.com/video/BV1tkJU6qEvU?p=4"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ref = parse_bilibili_url("b23.tv/short1", client=client)
    assert ref == ParsedBiliRef(bvid="BV1tkJU6qEvU", aid=None, page=4)
    assert hops["n"] == 2
