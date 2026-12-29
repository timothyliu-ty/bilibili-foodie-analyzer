from pathlib import Path
import json
import subprocess

import pytest

from bili_foodie.cli import main
from bili_foodie.models import AudioChunk, Keyframe, MediaManifest, UsageStats, VideoMeta


def test_cli_doctor_reports_missing_keys_and_passes_when_mocked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.delenv("BAILIAN_API_KEY", raising=False)
    monkeypatch.delenv("AMAP_API_KEY", raising=False)
    monkeypatch.delenv("AMAP_WEBSERVICE_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    rc = main(["doctor"])
    out = capsys.readouterr().out
    assert rc != 0
    assert "DASHSCOPE_API_KEY" in out
    assert "AMAP_API_KEY" in out

    # Now set keys and mock probes
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-ds")
    monkeypatch.setenv("AMAP_API_KEY", "fake-amap")

    class FakeBailian:
        def __init__(self, settings):
            pass

        def probe_models(self):
            return {"audio_model": "OK", "vision_model": "OK", "search_model": "OK"}

    class FakeAmap:
        def __init__(self, api_key, qps=2.5):
            pass

        def probe_key(self):
            return None

        def close(self):
            pass

    monkeypatch.setattr("bili_foodie.cli.BailianClient", FakeBailian)
    monkeypatch.setattr("bili_foodie.cli.AmapClient", FakeAmap)

    rc2 = main(["doctor"])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "OK" in out2


def test_cli_analyze_end_to_end_mocked_and_from_stage_render(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-ds")
    monkeypatch.setenv("AMAP_API_KEY", "fake-amap")
    monkeypatch.setenv("BILI_FOODIE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)

    # Create a tiny real MP4 via ffmpeg so Stage 2 runs for real
    sample_mp4 = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=320x240:d=3:r=5",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=3:sample_rate=16000",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(sample_mp4),
        ],
        check=True,
        capture_output=True,
    )

    api_counter = {"ingest": 0, "llm": 0, "amap": 0}

    def fake_ingest(url_or_id, settings, cache, force_refresh=False, download=True):
        api_counter["ingest"] += 1
        meta = VideoMeta(
            bvid="BV1e2etest01",
            aid=100,
            cid=200,
            page=1,
            title="南京探店E2E测试",
            desc="李记清真馆，宏伟小吃",
            duration_sec=3,
            owner_name="测试UP",
            source_url="https://www.bilibili.com/video/BV1e2etest01",
        )
        cache.save(meta.bvid, "01_meta", "e2e", meta)
        return meta, sample_mp4

    class FakeBailian:
        def __init__(self, settings):
            pass

        def analyze_audio_chunk(self, chunk_path, start_sec, end_sec, context_hint):
            api_counter["llm"] += 1
            return (
                json.dumps(
                    {
                        "mentions": [
                            {"name": "李记清真馆", "relative_sec": 1, "city_clue": "南京", "visited": True},
                            {"name": "宏伟小吃", "relative_sec": 2, "city_clue": "南京", "visited": True},
                        ]
                    },
                    ensure_ascii=False,
                ),
                UsageStats(prompt_tokens=10, completion_tokens=10, total_tokens=20, llm_calls=1),
            )

        def analyze_keyframe_batch(self, frames, context_hint):
            api_counter["llm"] += 1
            return (
                json.dumps({"detections": [{"pts_sec": frames[0].pts_sec, "name": "李记清真馆", "kind": "signage"}]}, ensure_ascii=False),
                UsageStats(prompt_tokens=10, completion_tokens=10, total_tokens=20, llm_calls=1),
            )

        def chat_json(self, messages, model, enable_search=False):
            api_counter["llm"] += 1
            if enable_search:
                return (
                    {"rating": "4.8", "avg_price": "¥30", "open_hours": "07:00-19:00", "top_dishes": ["牛肉锅贴"]},
                    [{"url": "https://www.dianping.com/shop/123"}],
                    UsageStats(prompt_tokens=10, completion_tokens=10, total_tokens=20, llm_calls=1),
                )
            return (
                {
                    "primary_city": "南京",
                    "stores": [
                        {"name": "李记清真馆", "aliases": [], "city": "南京", "first_seen_sec": 1, "evidence_sources": ["signage"]},
                        {"name": "宏伟小吃", "aliases": [], "city": "南京", "first_seen_sec": 2, "evidence_sources": ["audio"]},
                    ],
                    "excluded_mentions": [],
                },
                [],
                UsageStats(prompt_tokens=10, completion_tokens=10, total_tokens=20, llm_calls=1),
            )

    class FakeAmap:
        def __init__(self, api_key, qps=2.5):
            self.calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            self.calls_made += 1
            api_counter["amap"] += 1
            if "李记" in keywords:
                return [{"id": "P1", "name": "李记清真馆", "address": "打钉巷1号", "cityname": "南京市", "adname": "秦淮区", "location": "118.782,32.025", "biz_ext": {"rating": "4.8", "cost": "35"}}]
            return [{"id": "P2", "name": "宏伟小吃", "address": "升州路2号", "cityname": "南京市", "adname": "秦淮区", "location": "118.785,32.028", "biz_ext": {"rating": "4.6", "cost": "20"}}]

        def geocode(self, address, city):
            return None

        def distance(self, origins, destination, mode_type):
            self.calls_made += 1
            api_counter["amap"] += 1
            return [{"origin_id": str(i + 1), "distance": "600", "duration": "300"} for i in range(len(origins))]

        def transit(self, origin, destination, city, cityd, date, time_str):
            self.calls_made += 1
            api_counter["amap"] += 1
            return {"route": {"transits": [{"duration": "480", "distance": "750", "walking_distance": "200", "segments": []}]}}

        def close(self):
            pass

    monkeypatch.setattr("bili_foodie.cli.ingest_video", fake_ingest)
    monkeypatch.setattr("bili_foodie.cli.BailianClient", FakeBailian)
    monkeypatch.setattr("bili_foodie.cli.AmapClient", FakeAmap)

    out_html = tmp_path / "nanjing.html"
    rc = main(["analyze", "BV1e2etest01", "--output", str(out_html), "--transit-time", "12:00"])
    stdout = capsys.readouterr().out
    assert rc == 0
    assert out_html.exists()
    html_text = out_html.read_text(encoding="utf-8")
    assert "李记清真馆" in html_text
    assert "宏伟小吃" in html_text
    assert "Summary" in stdout or "tokens" in stdout.lower()

    # Re-run from stage render -> zero new API calls!
    before_llm = api_counter["llm"]
    before_amap = api_counter["amap"]
    out_html2 = tmp_path / "nanjing_rerender.html"
    rc2 = main(["analyze", "BV1e2etest01", "--from-stage", "render", "--output", str(out_html2)])
    assert rc2 == 0
    assert out_html2.exists()
    assert api_counter["llm"] == before_llm
    assert api_counter["amap"] == before_amap


def test_cli_multipart_cache_isolation_and_from_stage_render(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fake-ds")
    monkeypatch.setenv("AMAP_API_KEY", "fake-amap")
    monkeypatch.setenv("BILI_FOODIE_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.chdir(tmp_path)

    from bili_foodie.cache import StageCache
    from bili_foodie.models import EnrichedStore, EnrichmentResult, ModeMatrix, RoutingResult

    cache = StageCache(tmp_path / "cache")
    # Save page 1 and page 3 caches independently for the same BV ID
    meta_p1 = VideoMeta(bvid="BV1multi0001", aid=1, cid=11, page=1, title="Part 1", source_url="https://www.bilibili.com/video/BV1multi0001")
    meta_p3 = VideoMeta(bvid="BV1multi0001", aid=1, cid=33, page=3, title="Part 3", source_url="https://www.bilibili.com/video/BV1multi0001?p=3")

    for meta_p, key_id in ((meta_p1, "BV1multi0001"), (meta_p3, "BV1multi0001_p3")):
        cache.save(key_id, "01_meta", "k", meta_p)
        enr = EnrichmentResult(
            bvid=meta_p.bvid,
            primary_city="南京",
            mapped_stores=[
                EnrichedStore(
                    id="s1",
                    extracted_name=f"Store {meta_p.title}",
                    verified_name=f"Store {meta_p.title}",
                    mapped=True,
                    city="南京市",
                    gcj_lng=118.78,
                    gcj_lat=32.02,
                    wgs_lng=118.775,
                    wgs_lat=32.022,
                    bilibili_url=f"https://www.bilibili.com/video/BV1multi0001?p={meta_p.page}&t=10",
                )
            ],
            total_extracted=1,
        )
        cache.save(key_id, "04_enriched", "k", enr)
        cache.save(
            key_id,
            "05_matrices",
            "k",
            RoutingResult(
                bvid=meta_p.bvid,
                store_ids=["s1"],
                modes={"driving": ModeMatrix(mode="driving", available=True, edges=[])},
            ),
        )

    out_p3 = tmp_path / "p3.html"
    rc = main(["analyze", "https://www.bilibili.com/video/BV1multi0001?p=3", "--from-stage", "render", "--output", str(out_p3)])
    assert rc == 0
    html = out_p3.read_text(encoding="utf-8")
    assert "Store Part 3" in html
    assert "Store Part 1" not in html
