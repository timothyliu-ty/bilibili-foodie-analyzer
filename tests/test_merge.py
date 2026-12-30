from bili_foodie.merge import merge_video_results
from bili_foodie.models import EnrichedStore, EnrichmentResult, VideoMeta


def _mapped(
    sid: str,
    name: str,
    poi_id: str,
    lng: float,
    lat: float,
    bvid: str,
    sec: int,
    dishes: list[str] | None = None,
    top_dishes: list[str] | None = None,
) -> EnrichedStore:
    return EnrichedStore(
        id=sid,
        extracted_name=name,
        verified_name=name,
        mapped=True,
        city="南京市",
        district="秦淮区",
        address="测试路1号",
        gcj_lng=lng,
        gcj_lat=lat,
        wgs_lng=lng - 0.005,
        wgs_lat=lat + 0.002,
        poi_id=poi_id,
        rating="4.7",
        avg_price="¥30",
        top_dishes=top_dishes or [],
        dishes_mentioned_in_video=dishes or [],
        first_seen_sec=sec,
        bilibili_url=f"https://www.bilibili.com/video/{bvid}?t={sec}",
        amap_url=f"https://uri.amap.com/marker?position={lng},{lat}&coordinate=gaode",
        dianping_url="https://www.dianping.com/search/keyword/5/0_test",
    )


def test_merge_video_results_deduplicates_by_poi_id_and_merges_video_refs_and_dishes() -> None:
    m1 = VideoMeta(bvid="BV1tkJU6qEvU", aid=1, cid=1, title="南京20家", owner_name="汤氏熊", duration_sec=934, source_url="https://www.bilibili.com/video/BV1tkJU6qEvU")
    m2 = VideoMeta(bvid="BV1giJU6rEQQ", aid=2, cid=2, title="南京9家", owner_name="汤氏熊", duration_sec=586, source_url="https://www.bilibili.com/video/BV1giJU6rEQQ")

    e1 = EnrichmentResult(
        bvid=m1.bvid,
        primary_city="南京",
        mapped_stores=[
            _mapped("s1", "绿柳居(熙南里店)", "POI_LLJ", 118.781, 32.025, m1.bvid, 843, dishes=["素菜包"]),
            _mapped("s2", "李记清真馆(打钉巷店)", "POI_LJ", 118.782, 32.026, m1.bvid, 141, dishes=["牛肉锅贴"]),
        ],
        unmapped_stores=[
            EnrichedStore(
                id="u1",
                extracted_name="老米记酒酿铺",
                mapped=False,
                city="南京",
                first_seen_sec=50,
                bilibili_url=f"https://www.bilibili.com/video/{m1.bvid}?t=50",
            )
        ],
        total_extracted=3,
    )
    e2 = EnrichmentResult(
        bvid=m2.bvid,
        primary_city="南京",
        mapped_stores=[
            _mapped("s1", "绿柳居(熙南里店)", "POI_LLJ", 118.781, 32.025, m2.bvid, 510, dishes=["素菜包", "牛肉锅贴"], top_dishes=["素菜包", "绿柳居素什锦"]),
            _mapped("s2", "陆记小郑蒸儿糕", "POI_ZG", 118.790, 32.030, m2.bvid, 320, dishes=["芝麻蒸儿糕"]),
            _mapped("s3", "老米记酒酿铺", "POI_LMJ", 118.788, 32.029, m2.bvid, 400, dishes=["桂花酒酿"]),
        ],
        unmapped_stores=[],
        total_extracted=3,
    )

    combined_meta, combined_enr = merge_video_results([(m1, e1), (m2, e2)])

    assert combined_enr.primary_city == "南京"
    # 绿柳居 deduped by POI_LLJ, 老米记 upgraded from unmapped to mapped -> 4 unique mapped stores, 0 unmapped
    assert len(combined_enr.mapped_stores) == 4
    assert len(combined_enr.unmapped_stores) == 0
    assert combined_enr.total_extracted == 4
    assert len({s.id for s in combined_enr.mapped_stores}) == 4

    llj = next(s for s in combined_enr.mapped_stores if s.poi_id == "POI_LLJ")
    assert len(llj.video_refs) == 2
    assert {r.bvid for r in llj.video_refs} == {"BV1tkJU6qEvU", "BV1giJU6rEQQ"}
    assert "素菜包" in llj.dishes_mentioned_in_video
    assert "牛肉锅贴" in llj.dishes_mentioned_in_video
    assert "绿柳居素什锦" in llj.top_dishes

    lmj = next(s for s in combined_enr.mapped_stores if s.poi_id == "POI_LMJ")
    assert len(lmj.video_refs) == 2
    assert "南京20家" in combined_meta.title and "南京9家" in combined_meta.title


def test_merge_prefers_higher_branch_confidence_for_same_city_chain() -> None:
    m1 = VideoMeta(bvid="BV1tkJU6qEvU", aid=1, cid=1, title="V1", owner_name="汤氏熊")
    m2 = VideoMeta(bvid="BV1giJU6rEQQ", aid=2, cid=2, title="V2", owner_name="汤氏熊")

    s_guess = _mapped("s1", "雪花龙吊龙牛肉面(三山街分店)", "POI_SUB", 118.781, 32.021, m1.bvid, 823).model_copy(
        update={"extracted_name": "吊龙牛肉面", "branch_confidence": "medium"}
    )
    s_exact = _mapped("s1", "雪花龙吊龙牛肉面(五福街总店)", "POI_MAIN", 118.778, 32.015, m2.bvid, 321).model_copy(
        update={"extracted_name": "雪花龙吊龙牛肉面", "branch_confidence": "high"}
    )

    _, combined = merge_video_results(
        [
            (m1, EnrichmentResult(bvid=m1.bvid, primary_city="南京", mapped_stores=[s_guess], total_extracted=1)),
            (m2, EnrichmentResult(bvid=m2.bvid, primary_city="南京", mapped_stores=[s_exact], total_extracted=1)),
        ]
    )
    assert len(combined.mapped_stores) == 1
    winner = combined.mapped_stores[0]
    assert winner.poi_id == "POI_MAIN"
    assert winner.branch_confidence == "high"
    assert len(winner.video_refs) == 2
