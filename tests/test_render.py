from pathlib import Path
import re
import subprocess

from bili_foodie.models import (
    CandidatePOI,
    EnrichedStore,
    EnrichmentResult,
    FieldSource,
    MatrixEdge,
    ModeMatrix,
    RoutingResult,
    VideoMeta,
)
from bili_foodie.render import render_report_html, safe_embed_json


def _sample_meta() -> VideoMeta:
    return VideoMeta(
        bvid="BV1tkJU6qEvU",
        aid=1,
        cid=1,
        page=1,
        title="南京美食</script><img src=x onerror=alert(1)>",
        desc="测试",
        duration_sec=934,
        owner_name="汤氏熊",
        source_url="https://www.bilibili.com/video/BV1tkJU6qEvU",
    )


def test_render_self_contained_no_cdn_and_xss_escaped(tmp_path: Path) -> None:
    meta = _sample_meta()
    store = EnrichedStore(
        id="s1",
        extracted_name="李记清真馆</script><script>alert(1)</script>",
        verified_name="李记清真馆<b>bold</b>",
        mapped=True,
        city="南京市",
        district="秦淮区",
        address="打钉巷1号",
        gcj_lng=118.782,
        gcj_lat=32.025,
        wgs_lng=118.777,
        wgs_lat=32.027,
        poi_id="P1",
        rating="4.8",
        avg_price="¥35",
        open_hours="06:00-19:30",
        top_dishes=["<b>牛肉锅贴</b>", "牛肉馄饨"],
        branch_confidence="high",
        branch_candidate_count=1,
        field_sources={"rating": FieldSource(source="高德", verified=True)},
        first_seen_sec=95,
        bilibili_url="https://www.bilibili.com/video/BV1tkJU6qEvU?t=95",
        amap_url="https://uri.amap.com/marker?position=118.782000,32.025000&coordinate=gaode",
        dianping_url="https://www.dianping.com/search/keyword/5/0_%E6%9D%8E%E8%AE%B0",
    )
    enr = EnrichmentResult(bvid=meta.bvid, primary_city="南京", mapped_stores=[store], total_extracted=1)
    routing = RoutingResult(
        bvid=meta.bvid,
        store_ids=["s1"],
        modes={
            "driving": ModeMatrix(mode="driving", available=True, edges=[[MatrixEdge(duration_sec=0, distance_m=0)]]),
            "walking": ModeMatrix(mode="walking", available=True, edges=[[MatrixEdge(duration_sec=0, distance_m=0)]]),
            "transit": ModeMatrix(mode="transit", available=True, edges=[[MatrixEdge(duration_sec=0, distance_m=0)]]),
        },
    )

    out_file = tmp_path / "report.html"
    html = render_report_html(meta, enr, routing, default_mode="transit", output_path=out_file)
    assert out_file.exists()
    assert "unpkg.com" not in html
    assert "jsdelivr.net" not in html
    assert "L.map" in html
    assert "leaflet-container" in html
    # Untrusted closing script tags must be escaped inside embedded JSON
    assert "</script><script>alert(1)" not in html
    assert "\\u003c/script\\u003e" in safe_embed_json({"x": "</script>"})
    # Template JS must never use innerHTML
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
    app_script = scripts[-1]
    assert "innerHTML" not in app_script


def test_render_handles_zero_mapped_unmapped_colocated_and_disabled_mode() -> None:
    meta = _sample_meta()
    unmapped = EnrichedStore(
        id="u1",
        extracted_name="地摊牛排",
        mapped=False,
        city="南京",
        top_candidates=[
            CandidatePOI(
                poi_id="C1",
                name="牛排店",
                address="某路1号",
                gcj_lng=118.78,
                gcj_lat=32.02,
                wgs_lng=118.775,
                wgs_lat=32.022,
                similarity=0.35,
            )
        ],
        bilibili_url="https://www.bilibili.com/video/BV1tkJU6qEvU?t=12",
        amap_url="https://uri.amap.com/search?keywords=test",
        dianping_url="https://www.dianping.com/search/keyword/5/0_test",
    )
    enr = EnrichmentResult(bvid=meta.bvid, primary_city="南京", mapped_stores=[], unmapped_stores=[unmapped], total_extracted=1)
    routing = RoutingResult(
        bvid=meta.bvid,
        store_ids=[],
        modes={
            "driving": ModeMatrix(mode="driving", available=True, edges=[]),
            "walking": ModeMatrix(mode="walking", available=True, edges=[]),
            "transit": ModeMatrix(mode="transit", available=False, unavailable_reason="Daily quota exceeded", edges=[]),
        },
    )
    html = render_report_html(meta, enr, routing, default_mode="transit")
    assert "Daily quota exceeded" in html
    assert "webrd0" in html
    assert "cartocdn.com" in html
    assert "地摊牛排" in html


def test_render_valid_js_syntax_via_node() -> None:
    meta = _sample_meta()
    enr = EnrichmentResult(bvid=meta.bvid, primary_city="南京", mapped_stores=[], total_extracted=0)
    routing = RoutingResult(
        bvid=meta.bvid,
        store_ids=[],
        modes={
            "driving": ModeMatrix(mode="driving", available=True, edges=[]),
            "walking": ModeMatrix(mode="walking", available=True, edges=[]),
            "transit": ModeMatrix(mode="transit", available=True, edges=[]),
        },
    )
    html = render_report_html(meta, enr, routing)
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
    assert len(scripts) >= 3  # Leaflet + TSP + App script
    # Validate syntax of TSP and App scripts via `node --check`
    for script in scripts[-2:]:
        proc = subprocess.run(["node", "--check"], input=script, text=True, capture_output=True)
        assert proc.returncode == 0, proc.stderr


def test_render_tooltip_uses_dom_node_not_raw_string_and_shows_field_sources() -> None:
    meta = _sample_meta()
    store = EnrichedStore(
        id="s1",
        extracted_name="李记清真馆",
        verified_name="李记清真馆",
        mapped=True,
        city="南京市",
        address="打钉巷1号",
        gcj_lng=118.782,
        gcj_lat=32.025,
        wgs_lng=118.777,
        wgs_lat=32.027,
        rating="4.8",
        avg_price="¥35",
        open_hours=None,
        top_dishes=[],
        field_sources={
            "rating": FieldSource(source="AI web search (unverified)", verified=False),
            "avg_price": FieldSource(source="高德", verified=True),
        },
        bilibili_url="https://www.bilibili.com/video/BV1tkJU6qEvU?t=10",
        amap_url="https://uri.amap.com/marker?position=118.782,32.025&coordinate=gaode",
        dianping_url="https://www.dianping.com/search/keyword/5/0_test",
    )
    enr = EnrichmentResult(bvid=meta.bvid, primary_city="南京", mapped_stores=[store], total_extracted=1)
    routing = RoutingResult(
        bvid=meta.bvid,
        store_ids=["s1"],
        modes={"driving": ModeMatrix(mode="driving", available=True, edges=[[MatrixEdge(duration_sec=0, distance_m=0)]])},
    )
    html = render_report_html(meta, enr, routing)
    scripts = re.findall(r"<script[^>]*>([\s\S]*?)</script>", html)
    app_script = scripts[-1]
    # Finding #3: bindTooltip must wrap tip in a DOM node (not pass raw string into Leaflet innerHTML)
    assert 'line.bindTooltip(el("span", "", tip)' in app_script
    # Finding #7: field_sources rendered for rating/avg_price/open_hours and missing open_hours/top_dishes show 未知
    assert "field_sources.rating" in app_script
    assert "field_sources.avg_price" in app_script
    assert "营业: " in app_script and "未知" in app_script
    assert "推荐菜: " in app_script
