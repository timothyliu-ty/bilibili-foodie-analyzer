from pathlib import Path
import pytest

from bili_foodie.cache import StageCache, compute_cache_key
from bili_foodie.config import Settings
from bili_foodie.models import VideoMeta, coerce_amap_str


def test_settings_defaults_and_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for var in (
        "DASHSCOPE_API_KEY",
        "BAILIAN_API_KEY",
        "DASHSCOPE_BASE_URL",
        "QWEN_AUDIO_MODEL",
        "QWEN_VISION_MODEL",
        "QWEN_SEARCH_MODEL",
        "AMAP_API_KEY",
        "AMAP_WEBSERVICE_KEY",
        "AMAP_QPS",
        "BILIBILI_COOKIE",
    ):
        monkeypatch.delenv(var, raising=False)

    s = Settings.from_env(env_file=tmp_path / "missing.env")
    assert s.dashscope_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert s.qwen_audio_model == "qwen3.8-omni-flash"
    assert s.qwen_vision_model == "qwen3.8-flash"
    assert s.qwen_search_model == "qwen3.8-flash"
    assert s.amap_qps == 2.5
    assert s.dashscope_api_key is None
    assert s.amap_api_key is None

    monkeypatch.setenv("DASHSCOPE_BASE_URL", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1")
    monkeypatch.setenv("QWEN_VISION_MODEL", "qwen3-vl-plus")
    monkeypatch.setenv("AMAP_QPS", "1.5")
    s2 = Settings.from_env(env_file=tmp_path / "missing.env")
    assert s2.dashscope_base_url == "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"
    assert s2.qwen_vision_model == "qwen3-vl-plus"
    assert s2.amap_qps == 1.5


def test_coerce_amap_str_handles_empty_lists_and_whitespace() -> None:
    assert coerce_amap_str([]) is None
    assert coerce_amap_str(["  "]) is None
    assert coerce_amap_str("") is None
    assert coerce_amap_str("   ") is None
    assert coerce_amap_str(None) is None
    assert coerce_amap_str("4.7") == "4.7"
    assert coerce_amap_str(["4.7"]) == "4.7"
    assert coerce_amap_str(42) == "42"


def test_stage_cache_invalidates_on_key_change(tmp_path: Path) -> None:
    cache = StageCache(tmp_path)
    meta = VideoMeta(
        bvid="BV1tkJU6qEvU",
        aid=117446065325732,
        cid=42774103859,
        page=1,
        title="南京美食",
        desc="李记清真馆",
        duration_sec=934,
        owner_name="汤氏熊",
    )
    key_a = compute_cache_key({"model": "qwen3.8-flash", "v": "1"})
    key_b = compute_cache_key({"model": "qwen3-vl-plus", "v": "1"})
    assert key_a != key_b

    saved_path = cache.save("BV1tkJU6qEvU", "01_meta", key_a, meta)
    assert saved_path.exists()
    loaded = cache.load("BV1tkJU6qEvU", "01_meta", key_a, VideoMeta)
    assert loaded == meta
    assert cache.load("BV1tkJU6qEvU", "01_meta", key_b, VideoMeta) is None

    cache.save_pair("transit:a->b:12:00", {"duration_sec": 900, "distance_m": 4200})
    assert cache.load_pair("transit:a->b:12:00") == {"duration_sec": 900, "distance_m": 4200}
    assert cache.load_pair("transit:missing") is None


def test_settings_accepts_bailian_and_amap_webservice_alias_env_vars(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("DASHSCOPE_API_KEY", "old-ds")
    monkeypatch.setenv("AMAP_API_KEY", "old-amap")
    monkeypatch.setenv("BAILIAN_API_KEY", "new-bailian")
    monkeypatch.setenv("AMAP_WEBSERVICE_KEY", "new-amap-ws")
    s = Settings.from_env(env_file=tmp_path / "missing.env")
    assert s.dashscope_api_key == "new-bailian"
    assert s.amap_api_key == "new-amap-ws"
