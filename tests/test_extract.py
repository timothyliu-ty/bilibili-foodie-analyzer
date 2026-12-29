from pathlib import Path
from types import SimpleNamespace
import json

from PIL import Image
import pytest

from bili_foodie.cache import StageCache
from bili_foodie.config import Settings
from bili_foodie.extract import extract_stores
from bili_foodie.models import AudioChunk, Keyframe, MediaManifest, SubtitleLine, VideoMeta
from bili_foodie.qwen_client import BailianClient, extract_json_payload


def test_extract_json_payload_handles_fences_and_wrapped_prose() -> None:
    assert extract_json_payload('{"a": 1}') == {"a": 1}
    assert extract_json_payload('Here is the result:\n```json\n{"stores": ["A"]}\n```\nDone!') == {
        "stores": ["A"]
    }
    assert extract_json_payload('Sure! [{"name": "李记清真馆"}] hope this helps.') == [
        {"name": "李记清真馆"}
    ]
    with pytest.raises(ValueError):
        extract_json_payload("no json here at all")


def test_audio_client_streams_deltas(tmp_path: Path) -> None:
    audio_file = tmp_path / "chunk_0000.mp3"
    audio_file.write_bytes(b"ID3fake-mp3")

    captured_kwargs: dict = {}

    def fake_create(**kwargs):
        captured_kwargs.update(kwargs)
        assert kwargs.get("stream") is True
        return iter(
            [
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"mentions": ['))],
                    usage=None,
                ),
                SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content='{"name": "李记清真馆"}]}'))],
                    usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120),
                ),
            ]
        )

    fake_openai = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    settings = Settings(dashscope_api_key="test-key", cache_dir=tmp_path)
    client = BailianClient(settings=settings, openai_client=fake_openai)

    text, usage = client.analyze_audio_chunk(audio_file, 0.0, 180.0, "南京美食")
    assert text == '{"mentions": [{"name": "李记清真馆"}]}'
    assert usage.total_tokens == 120
    assert usage.llm_calls == 1
    assert captured_kwargs["model"] == settings.qwen_audio_model


def test_extract_stores_fuses_signals_excludes_unvisited_and_prioritizes_timestamps(tmp_path: Path) -> None:
    audio_file = tmp_path / "chunk_0000.mp3"
    audio_file.write_bytes(b"ID3fake-mp3")
    frame_file = tmp_path / "frame_0000.jpg"
    Image.new("RGB", (64, 64), color="white").save(frame_file)

    meta = VideoMeta(
        bvid="BV1extract001",
        aid=1,
        cid=1,
        title="南京和苏州美食之旅",
        desc="包括李记清真馆，同得兴面馆。",
        duration_sec=300,
        owner_name="Tester",
        subtitles=[
            SubtitleLine(start_sec=118.0, end_sec=122.0, content="我们来到打钉巷的李记清真馆"),
        ],
    )
    manifest = MediaManifest(
        bvid=meta.bvid,
        audio_chunks=[AudioChunk(index=0, path=str(audio_file), start_sec=100.0, end_sec=220.0, size_bytes=10)],
        keyframes=[Keyframe(index=0, path=str(frame_file), pts_sec=114.2, width=64, height=64)],
    )

    class FakeBailian:
        def analyze_audio_chunk(self, chunk_path, start_sec, end_sec, context_hint):
            payload = {
                "mentions": [
                    {
                        "name": "李记清真馆",
                        "relative_sec": 20,
                        "branch_clue": "打钉巷",
                        "city_clue": "南京",
                        "dishes": ["牛肉锅贴"],
                        "visited": True,
                    },
                    {
                        "name": "下次想去的老门东茶馆",
                        "relative_sec": 40,
                        "branch_clue": None,
                        "city_clue": "南京",
                        "dishes": [],
                        "visited": False,
                    },
                    {
                        "name": "李记清真馆",
                        "relative_sec": 60,
                        "branch_clue": "打钉巷",
                        "city_clue": "南京",
                        "dishes": ["牛肉馄饨"],
                        "visited": True,
                    },
                ]
            }
            return json.dumps(payload, ensure_ascii=False), SimpleNamespace(
                prompt_tokens=50, completion_tokens=30, total_tokens=80, llm_calls=1, amap_calls=0
            )

        def analyze_keyframe_batch(self, frames, context_hint):
            payload = {
                "detections": [
                    {
                        "pts_sec": 114.2,
                        "name": "李记清真馆",
                        "kind": "signage",
                        "branch_clue": "打钉巷1号",
                        "city_clue": "南京",
                        "raw_text": "李记清真馆 打钉巷",
                    }
                ]
            }
            return json.dumps(payload, ensure_ascii=False), SimpleNamespace(
                prompt_tokens=60, completion_tokens=20, total_tokens=80, llm_calls=1, amap_calls=0
            )

        def chat_json(self, messages, model, enable_search=False):
            payload = {
                "primary_city": "南京",
                "stores": [
                    {
                        "name": "李记清真馆",
                        "aliases": ["李记"],
                        "city": "南京",
                        "branch_clue": "打钉巷1号",
                        "first_seen_sec": 135,  # Intentionally drifted LLM guess; frame_pts 114.2 must win!
                        "evidence_sources": ["description", "audio", "signage", "subtitle"],
                        "dishes_mentioned_in_video": ["牛肉锅贴", "牛肉馄饨"],
                    },
                    {
                        "name": "同得兴面馆",
                        "aliases": [],
                        "city": "苏州",
                        "branch_clue": None,
                        "first_seen_sec": 210,
                        "evidence_sources": ["description"],
                        "dishes_mentioned_in_video": ["枫镇大肉面"],
                    },
                ],
                "excluded_mentions": ["下次想去的老门东茶馆"],
            }
            return payload, [], SimpleNamespace(
                prompt_tokens=100, completion_tokens=50, total_tokens=150, llm_calls=1, amap_calls=0
            )

    settings = Settings(dashscope_api_key="test-key", cache_dir=tmp_path)
    cache = StageCache(tmp_path)
    result, usage = extract_stores(meta, manifest, FakeBailian(), settings, cache, force_refresh=True)

    assert result.primary_city == "南京"
    assert len(result.stores) == 2
    assert "下次想去的老门东茶馆" in result.excluded_mentions
    liji = result.stores[0]
    assert liji.name == "李记清真馆"
    assert liji.city == "南京"
    assert liji.branch_clue == "打钉巷1号"
    assert liji.first_seen_sec == 114
    assert liji.timestamp_source == "frame_pts"
    assert result.stores[1].city == "苏州"
    assert usage.llm_calls == 3


def test_extract_json_payload_ignores_inline_citation_brackets() -> None:
    prose = '根据大众点评[1]与美团[2]的信息，结果如下：{"rating": "4.7", "top_dishes": ["牛肉锅贴"]}'
    assert extract_json_payload(prose) == {"rating": "4.7", "top_dishes": ["牛肉锅贴"]}
