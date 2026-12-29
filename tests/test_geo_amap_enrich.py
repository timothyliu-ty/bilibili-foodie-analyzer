from pathlib import Path
import httpx
import pytest

from bili_foodie.amap_client import AmapAuthError, AmapClient, AmapQuotaError, redact_url
from bili_foodie.cache import StageCache
from bili_foodie.enrich import (
    BailianSearchDianpingEnricher,
    build_amap_marker_url,
    build_dianping_search_url,
    enrich_stores,
)
from bili_foodie.geo import gcj02_to_wgs84, haversine_m, out_of_china, wgs84_to_gcj02
from bili_foodie.models import ExtractedStore, ExtractionResult, UsageStats, VideoMeta


def test_gcj_wgs_roundtrip_under_one_meter_and_outside_china() -> None:
    lng, lat = 118.7969, 32.0603  # Nanjing
    assert out_of_china(lng, lat) is False
    gcj_lng, gcj_lat = wgs84_to_gcj02(lng, lat)
    assert haversine_m(lng, lat, gcj_lng, gcj_lat) > 50.0  # Real GCJ shift in Nanjing
    wgs_lng, wgs_lat = gcj02_to_wgs84(gcj_lng, gcj_lat)
    assert haversine_m(lng, lat, wgs_lng, wgs_lat) < 1.0

    # Outside China -> identity transform
    assert out_of_china(-0.1276, 51.5072) is True
    assert wgs84_to_gcj02(-0.1276, 51.5072) == (-0.1276, 51.5072)
    assert gcj02_to_wgs84(-0.1276, 51.5072) == (-0.1276, 51.5072)


def test_amap_error_classification_and_key_redaction() -> None:
    secret_key = "SUPER_SECRET_AMAP_KEY_999"
    assert secret_key not in redact_url(f"https://restapi.amap.com/v3/place/text?key={secret_key}&city=南京")

    calls = {"n": 0}

    def retry_then_ok(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, json={"status": "0", "infocode": "10021", "info": "CUQPS_HAS_EXCEEDED_THE_LIMIT"})
        return httpx.Response(200, json={"status": "1", "infocode": "10000", "pois": [{"id": "B1", "name": "李记清真馆"}]})

    c1 = AmapClient(
        api_key=secret_key,
        qps=100.0,
        http_client=httpx.Client(transport=httpx.MockTransport(retry_then_ok)),
        sleep_fn=lambda _: None,
    )
    pois = c1.place_text("李记清真馆", "南京")
    assert len(pois) == 1
    assert calls["n"] == 2

    c_plat = AmapClient(
        api_key=secret_key,
        qps=100.0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"status": "0", "infocode": "10009", "info": "USERKEY_PLAT_NOMATCH"})
            )
        ),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(AmapAuthError) as exc_info:
        c_plat.place_text("李记清真馆", "南京")
    assert "Web服务" in str(exc_info.value)
    assert secret_key not in str(exc_info.value)

    c_quota = AmapClient(
        api_key=secret_key,
        qps=100.0,
        http_client=httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"status": "0", "infocode": "10003", "info": "DAILY_QUERY_OVER_LIMIT"})
            )
        ),
        sleep_fn=lambda _: None,
    )
    with pytest.raises(AmapQuotaError) as q_exc:
        c_quota.place_text("李记清真馆", "南京")
    assert secret_key not in str(q_exc.value)


def test_poi_similarity_rejects_false_positive_and_keeps_top3_candidates(tmp_path: Path) -> None:
    meta = VideoMeta(bvid="BV1enrich001", aid=1, cid=1, title="南京美食")
    extraction = ExtractionResult(
        bvid=meta.bvid,
        primary_city="南京",
        stores=[
            ExtractedStore(
                id="s1",
                name="神秘地摊牛排",
                city="南京",
                branch_clue="三七八巷",
                first_seen_sec=45,
                timestamp_source="frame_pts",
            )
        ],
    )

    class FakeAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            self.calls_made += 1
            return [
                {
                    "id": "B99",
                    "name": "肯德基(新街口店)",
                    "address": "中山路1号",
                    "cityname": "南京市",
                    "adname": "玄武区",
                    "location": "118.784,32.042",
                    "biz_ext": {"rating": [], "cost": []},
                }
            ]

        def geocode(self, address, city):
            self.calls_made += 1
            return (118.791, 32.018)

    result, _ = enrich_stores(meta, extraction, FakeAmap(), [], StageCache(tmp_path), force_refresh=True)
    assert len(result.mapped_stores) == 0
    assert len(result.unmapped_stores) == 1
    u = result.unmapped_stores[0]
    assert u.mapped is False
    assert len(u.top_candidates) == 1
    assert u.approx_gcj_lng == pytest.approx(118.791)
    assert u.approx_wgs_lng is not None


def test_anchor_branch_disambiguation_picks_branch_near_unambiguous_neighbors(tmp_path: Path) -> None:
    meta = VideoMeta(bvid="BV1enrich002", aid=1, cid=1, title="南京美食")
    extraction = ExtractionResult(
        bvid=meta.bvid,
        primary_city="南京",
        stores=[
            ExtractedStore(id="s1", name="李记清真馆", city="南京", first_seen_sec=10, timestamp_source="frame_pts"),
            ExtractedStore(id="s2", name="刘长兴", city="南京", first_seen_sec=60, timestamp_source="frame_pts"),
            ExtractedStore(id="s3", name="金中鸭血粉丝汤", city="南京", first_seen_sec=120, timestamp_source="frame_pts"),
        ],
    )

    class FakeAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            self.calls_made += 1
            if "李记清真馆" in keywords:
                return [
                    {
                        "id": "P1",
                        "name": "李记清真馆(打钉巷店)",
                        "address": "打钉巷1号",
                        "cityname": "南京市",
                        "adname": "秦淮区",
                        "location": "118.7820,32.0250",
                        "biz_ext": {"rating": "4.8", "cost": "35"},
                    }
                ]
            if "刘长兴" in keywords:
                return [
                    {
                        "id": "P2_FAR",
                        "name": "刘长兴(江北新区远郊店)",
                        "address": "江北大道999号",
                        "cityname": "南京市",
                        "adname": "浦口区",
                        "location": "118.6200,32.2100",
                        "biz_ext": {"rating": "4.5", "cost": "25"},
                    },
                    {
                        "id": "P2_NEAR",
                        "name": "刘长兴(许家巷店)",
                        "address": "许家巷2号",
                        "cityname": "南京市",
                        "adname": "秦淮区",
                        "location": "118.7845,32.0270",
                        "biz_ext": {"rating": "4.6", "cost": "28"},
                    },
                ]
            if "金中鸭血粉丝汤" in keywords:
                return [
                    {
                        "id": "P3",
                        "name": "金中鸭血粉丝汤",
                        "address": "评事街10号",
                        "cityname": "南京市",
                        "adname": "秦淮区",
                        "location": "118.7830,32.0290",
                        "biz_ext": {"rating": "4.7", "cost": "20"},
                    }
                ]
            return []

        def geocode(self, address, city):
            return None

    result, _ = enrich_stores(meta, extraction, FakeAmap(), [], StageCache(tmp_path), force_refresh=True)
    assert len(result.mapped_stores) == 3
    liuchangxing = [s for s in result.mapped_stores if s.id == "s2"][0]
    assert liuchangxing.poi_id == "P2_NEAR"
    assert liuchangxing.branch_candidate_count == 2
    assert liuchangxing.branch_confidence == "medium"


def test_url_builders_reject_unsafe_schemes_and_use_city_id() -> None:
    dp_nj = build_dianping_search_url("李记清真馆", "南京")
    assert dp_nj.startswith("https://www.dianping.com/search/keyword/5/0_")
    dp_other = build_dianping_search_url("无名小馆", "某小县城")
    assert dp_other.startswith("https://m.dianping.com/shoplist/search?")
    dp_evil = build_dianping_search_url("javascript:alert(1)</script>", "南京")
    assert dp_evil.startswith("https://www.dianping.com/")
    assert "javascript:" not in dp_evil.split("0_", 1)[0]

    amap_url = build_amap_marker_url(118.782, 32.025, "李记清真馆")
    assert amap_url.startswith("https://uri.amap.com/marker?")
    assert "coordinate=gaode" in amap_url


def test_dianping_search_attribution_marks_unverified_without_citations(tmp_path: Path) -> None:
    meta = VideoMeta(bvid="BV1enrich003", aid=1, cid=1, title="南京美食")
    extraction = ExtractionResult(
        bvid=meta.bvid,
        primary_city="南京",
        stores=[ExtractedStore(id="s1", name="李记清真馆", city="南京", first_seen_sec=10, timestamp_source="frame_pts")],
    )

    class FakeAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            self.calls_made += 1
            return [
                {
                    "id": "P1",
                    "name": "李记清真馆",
                    "address": "打钉巷1号",
                    "cityname": "南京市",
                    "adname": "秦淮区",
                    "location": "118.782,32.025",
                    "biz_ext": {"rating": "4.8", "cost": "35", "open_time": "06:00-19:30"},
                }
            ]

        def geocode(self, address, city):
            return None

    class FakeBailian:
        def chat_json(self, messages, model, enable_search=False):
            assert enable_search is True
            return (
                {
                    "rating": "4.7",
                    "avg_price": "¥36",
                    "open_hours": "06:00-19:30",
                    "top_dishes": ["牛肉锅贴", "牛肉馄饨", "牛肉煎包"],
                },
                [],  # No citations returned!
                UsageStats(prompt_tokens=20, completion_tokens=20, total_tokens=40, llm_calls=1),
            )

    enricher = BailianSearchDianpingEnricher(FakeBailian(), model="qwen3.8-flash")
    result, usage = enrich_stores(meta, extraction, FakeAmap(), [enricher], StageCache(tmp_path), force_refresh=True)
    store = result.mapped_stores[0]
    assert store.top_dishes == ["牛肉锅贴", "牛肉馄饨", "牛肉煎包"]
    assert store.field_sources["top_dishes"].verified is False
    assert "unverified" in store.field_sources["top_dishes"].source.lower()
    assert store.field_sources["address"].source == "高德"
    assert usage.llm_calls == 1


def test_enrich_fails_fast_on_amap_auth_and_quota_without_caching(tmp_path: Path) -> None:
    meta = VideoMeta(bvid="BV1failfast1", aid=1, cid=1, title="南京")
    extraction = ExtractionResult(
        bvid=meta.bvid,
        primary_city="南京",
        stores=[ExtractedStore(id="s1", name="李记清真馆", city="南京", first_seen_sec=10)],
    )

    class AuthFailAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            raise AmapAuthError("10009 USERKEY_PLAT_NOMATCH Web服务", infocode="10009")

        def geocode(self, address, city):
            return None

    cache = StageCache(tmp_path)
    with pytest.raises(AmapAuthError):
        enrich_stores(meta, extraction, AuthFailAmap(), [], cache, force_refresh=True)
    assert not cache.stage_path(meta.bvid, "04_enriched").exists()

    class QuotaFailAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            raise AmapQuotaError("10003 DAILY_QUERY_OVER_LIMIT", infocode="10003")

        def geocode(self, address, city):
            return None

    with pytest.raises(AmapQuotaError):
        enrich_stores(meta, extraction, QuotaFailAmap(), [], cache, force_refresh=True)
    assert not cache.stage_path(meta.bvid, "04_enriched").exists()


def test_poi_similarity_rejects_generic_partial_match_ditan_niupai(tmp_path: Path) -> None:
    meta = VideoMeta(bvid="BV1simtest01", aid=1, cid=1, title="南京")
    extraction = ExtractionResult(
        bvid=meta.bvid,
        primary_city="南京",
        stores=[
            ExtractedStore(id="s1", name="地摊牛排", city="南京", first_seen_sec=10),
            ExtractedStore(id="s2", name="茶馆", city="南京", first_seen_sec=20),
        ],
    )

    class FakeAmap:
        calls_made = 0

        def place_text(self, keywords, city, types="050000|060000"):
            self.calls_made += 1
            if "牛排" in keywords:
                return [{"id": "W1", "name": "王品牛排(新街口店)", "address": "中山路", "cityname": "南京市", "location": "118.78,32.04", "biz_ext": {}}]
            return [{"id": "H1", "name": "喜茶(德基店)", "address": "中山路", "cityname": "南京市", "location": "118.78,32.04", "biz_ext": {}}]

        def geocode(self, address, city):
            return None

    res, _ = enrich_stores(meta, extraction, FakeAmap(), [], StageCache(tmp_path), force_refresh=True)
    assert len(res.mapped_stores) == 0
    assert len(res.unmapped_stores) == 2
