"""Stage 4: Amap POI verification, anchor-based branch disambiguation, and Dianping enrichment."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
from difflib import SequenceMatcher
from typing import Any, Protocol
from urllib.parse import quote, urlencode

from bili_foodie.amap_client import AmapAuthError, AmapClient, AmapError, AmapQuotaError
from bili_foodie.cache import StageCache, cache_scope_id, compute_cache_key
from bili_foodie.geo import gcj02_to_wgs84, haversine_m
from bili_foodie.ingest import build_bilibili_jump_url
from bili_foodie.models import (
    CandidatePOI,
    EnrichedStore,
    EnrichmentResult,
    ExtractedStore,
    ExtractionResult,
    FieldSource,
    UsageStats,
    VideoMeta,
    coerce_amap_str,
)

# Bundled Dianping city IDs for major Chinese food destinations
DIANPING_CITY_IDS: dict[str, int] = {
    "上海": 1,
    "北京": 2,
    "杭州": 3,
    "广州": 4,
    "南京": 5,
    "苏州": 6,
    "深圳": 7,
    "成都": 8,
    "重庆": 9,
    "天津": 10,
    "宁波": 11,
    "无锡": 13,
    "福州": 14,
    "厦门": 15,
    "武汉": 16,
    "西安": 17,
    "沈阳": 18,
    "大连": 19,
    "青岛": 21,
    "济南": 22,
    "哈尔滨": 79,
    "长沙": 344,
    "郑州": 160,
    "合肥": 110,
    "昆明": 267,
    "贵阳": 258,
    "泉州": 156,
    "潮州": 219,
    "汕头": 208,
    "佛山": 205,
    "扬州": 92,
    "常州": 93,
}

_PAREN_RE = re.compile(r"[（(][^）)]*[）)]")
_SUFFIX_RE = re.compile(r"(?:总店|老店|分店|直营店|旗舰店|餐饮店|小吃店|面馆|饭馆|餐厅|饭店|小吃|馆|店)$")
_STRIP_RE = re.compile(r"[\s·•\-—_'\"“”《》,，。.!！?？/\\<>]+")
_UNSAFE_SCHEME_RE = re.compile(r"(?i)javascript:|data:|vbscript:")


def _normalize_store_name(name: str) -> str:
    text = _PAREN_RE.sub("", name)
    text = _STRIP_RE.sub("", text)
    text = _SUFFIX_RE.sub("", text)
    return text.lower().strip()


def _name_similarity(a: str, b: str) -> float:
    na = _normalize_store_name(a)
    nb = _normalize_store_name(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        shorter = min(len(na), len(nb))
        longer = max(len(na), len(nb))
        ratio = shorter / longer
        if shorter >= 2 and ratio >= 0.5:
            return max(0.78, ratio)
        return ratio
    return SequenceMatcher(None, na, nb).ratio()


def build_amap_marker_url(gcj_lng: float, gcj_lat: float, name: str) -> str:
    """Build a safe allowlisted Amap marker deep link (coordinate=gaode)."""
    clean_name = _UNSAFE_SCHEME_RE.sub("", name).strip() or "Restaurant"
    qs = urlencode(
        {
            "position": f"{gcj_lng:.6f},{gcj_lat:.6f}",
            "name": clean_name,
            "coordinate": "gaode",
            "callnative": "1",
        }
    )
    return f"https://uri.amap.com/marker?{qs}"


def build_amap_search_url(name: str, city: str | None) -> str:
    clean_query = _UNSAFE_SCHEME_RE.sub("", f"{city or ''} {name}").strip()
    qs = urlencode({"keywords": clean_query})
    return f"https://uri.amap.com/search?{qs}"


def build_dianping_search_url(name: str, city: str | None) -> str:
    """Build a safe Dianping search URL using city ID when known, else m.dianping.com."""
    clean_name = _UNSAFE_SCHEME_RE.sub("", name).strip()
    city_key = (city or "").replace("市", "").strip()
    city_id = DIANPING_CITY_IDS.get(city_key)
    if city_id is not None:
        return f"https://www.dianping.com/search/keyword/{city_id}/0_{quote(clean_name, safe='')}"
    qs = urlencode({"keyword": f"{city_key} {clean_name}".strip()})
    return f"https://m.dianping.com/shoplist/search?{qs}"


class StoreEnricher(Protocol):
    """Pluggable interface for enriching a store (e.g. Bailian search or local Dianping export)."""

    def enrich_store(
        self,
        store: ExtractedStore,
        amap_poi: CandidatePOI | None,
    ) -> tuple[dict[str, Any], UsageStats]: ...


class BailianSearchDianpingEnricher:
    """Uses Alibaba Cloud Bailian web search (enable_search=True) to gather Dianping fields (no comments)."""

    def __init__(self, bailian_client: Any, model: str) -> None:
        self._client = bailian_client
        self._model = model

    def enrich_store(
        self,
        store: ExtractedStore,
        amap_poi: CandidatePOI | None,
    ) -> tuple[dict[str, Any], UsageStats]:
        city = (amap_poi.city if amap_poi and amap_poi.city else store.city) or ""
        name = amap_poi.name if amap_poi else store.name
        address = amap_poi.address if amap_poi and amap_poi.address else (store.branch_clue or "")

        messages = [
            {
                "role": "system",
                "content": (
                    "请联网搜索这家中国餐厅/小吃店在大众点评上的公开信息，核实地址并提取评分、人均消费、营业时间、"
                    "以及3到5道最受欢迎的推荐菜。不要返回用户评论内容。\n"
                    "如果查不到某项信息，请填 null，严禁编造。\n"
                    "只输出严格JSON：{\"rating\": \"4.7或null\", \"avg_price\": \"¥35或null\", "
                    "\"open_hours\": \"08:00-20:00或null\", \"top_dishes\": [\"招牌菜1\", \"招牌菜2\"]}"
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"city": city, "store_name": name, "address_hint": address},
                    ensure_ascii=False,
                ),
            },
        ]
        try:
            data, citations, usage = self._client.chat_json(
                messages=messages,
                model=self._model,
                enable_search=True,
            )
        except Exception:
            return {}, UsageStats()

        if not isinstance(data, dict):
            return {}, usage

        citation_urls = [
            str(c.get("url"))
            for c in citations
            if isinstance(c, dict) and isinstance(c.get("url"), str) and str(c.get("url")).startswith("https://")
        ]
        verified = len(citation_urls) > 0
        source_label = "大众点评/网络搜索" if verified else "AI web search (unverified)"
        src_meta = FieldSource(source=source_label, verified=verified, citation_urls=citation_urls[:3])

        out: dict[str, Any] = {"_field_source": src_meta}
        for key in ("rating", "avg_price", "open_hours"):
            val = coerce_amap_str(data.get(key))
            if val is not None and val.lower() not in ("null", "none", "未知", "n/a"):
                out[key] = val
        dishes_raw = data.get("top_dishes")
        if isinstance(dishes_raw, list):
            dishes = [str(d).strip() for d in dishes_raw if str(d).strip()][:5]
            if dishes:
                out["top_dishes"] = dishes
        return out, usage


def _parse_amap_poi(raw: dict[str, Any], target_names: list[str]) -> CandidatePOI | None:
    loc = coerce_amap_str(raw.get("location"))
    if not loc or "," not in loc:
        return None
    parts = loc.split(",")
    try:
        gcj_lng, gcj_lat = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    wgs_lng, wgs_lat = gcj02_to_wgs84(gcj_lng, gcj_lat)

    name = coerce_amap_str(raw.get("name")) or ""
    if not name:
        return None
    best_sim = max((_name_similarity(t, name) for t in target_names), default=0.0)
    biz = raw.get("biz_ext") if isinstance(raw.get("biz_ext"), dict) else {}
    return CandidatePOI(
        poi_id=coerce_amap_str(raw.get("id")) or f"{gcj_lng:.5f},{gcj_lat:.5f}",
        name=name,
        address=coerce_amap_str(raw.get("address")),
        city=coerce_amap_str(raw.get("cityname")),
        district=coerce_amap_str(raw.get("adname")),
        gcj_lng=gcj_lng,
        gcj_lat=gcj_lat,
        wgs_lng=wgs_lng,
        wgs_lat=wgs_lat,
        rating=coerce_amap_str(biz.get("rating")),
        avg_price=coerce_amap_str(biz.get("cost")),
        open_hours=coerce_amap_str(biz.get("open_time") or biz.get("opentime2")),
        tel=coerce_amap_str(raw.get("tel")),
        type_code=coerce_amap_str(raw.get("typecode")),
        similarity=round(best_sim, 3),
    )


def _clue_matches_candidate(clue: str | None, cand: CandidatePOI) -> bool:
    if not clue:
        return False
    norm_clue = _STRIP_RE.sub("", clue).lower()
    if len(norm_clue) < 2:
        return False
    haystack = _STRIP_RE.sub("", f"{cand.name} {cand.address or ''} {cand.district or ''}").lower()
    return norm_clue in haystack


def _disambiguate_branches(
    stores: list[ExtractedStore],
    candidate_lists: list[list[CandidatePOI]],
) -> tuple[list[CandidatePOI | None], list[str]]:
    """Anchor unambiguous/clue-matched stores first, then run coordinate descent on remaining chains."""
    n = len(stores)
    chosen: list[CandidatePOI | None] = [None] * n
    confidence: list[str] = ["low"] * n
    ambiguous_indices: list[int] = []

    for i, (store, cands) in enumerate(zip(stores, candidate_lists)):
        if not cands:
            continue
        clue_hits = [c for c in cands if _clue_matches_candidate(store.branch_clue, c)]
        if len(clue_hits) == 1:
            chosen[i] = clue_hits[0]
            confidence[i] = "high"
        elif len(cands) == 1:
            chosen[i] = cands[0]
            confidence[i] = "high"
        else:
            pool = clue_hits if clue_hits else cands
            chosen[i] = pool[0]
            confidence[i] = "medium" if clue_hits else "low"
            ambiguous_indices.append(i)

    # Coordinate descent: minimize summed distance to nearest timeline-adjacent resolved stores in same city
    def _neighbor_cost(idx: int, cand: CandidatePOI) -> float:
        cost = 0.0
        count = 0
        for step in (-1, 1):
            j = idx + step
            while 0 <= j < n:
                other = chosen[j]
                if other is not None and (
                    not cand.city or not other.city or cand.city.replace("市", "") == other.city.replace("市", "")
                ):
                    cost += haversine_m(cand.wgs_lng, cand.wgs_lat, other.wgs_lng, other.wgs_lat)
                    count += 1
                    break
                j += step
        # Slight preference for higher name similarity when distances tie
        return (cost / max(1, count)) - cand.similarity * 250.0

    has_anchors = any(c is not None and conf == "high" for c, conf in zip(chosen, confidence))
    for _ in range(4):
        changed = False
        for i in ambiguous_indices:
            cands = candidate_lists[i]
            clue_hits = [c for c in cands if _clue_matches_candidate(stores[i].branch_clue, c)]
            pool = clue_hits if clue_hits else cands
            best = min(pool, key=lambda c: _neighbor_cost(i, c))
            if chosen[i] is None or best.poi_id != chosen[i].poi_id:
                chosen[i] = best
                changed = True
            if has_anchors:
                confidence[i] = "medium"
        if not changed:
            break

    return chosen, confidence


def enrich_stores(
    meta: VideoMeta,
    extraction: ExtractionResult,
    amap: AmapClient,
    enrichers: list[StoreEnricher],
    cache: StageCache,
    force_refresh: bool = False,
    similarity_threshold: float = 0.65,
    max_cluster_outlier_km: float = 60.0,
) -> tuple[EnrichmentResult, UsageStats]:
    """Resolve Amap POIs, disambiguate chain branches, merge Dianping enrichment, and keep unmapped stores."""
    scope = cache_scope_id(meta.bvid, meta.page)
    cache_key = compute_cache_key(
        {
            "stage": "04_enriched",
            "bvid": meta.bvid,
            "page": meta.page,
            "stores": [
                (s.id, s.name, s.first_seen_sec, s.branch_clue, s.city) for s in extraction.stores
            ],
            "enricher_count": len(enrichers),
        }
    )
    if not force_refresh:
        cached = cache.load(scope, "04_enriched", cache_key, EnrichmentResult)
        if cached is not None:
            return cached, UsageStats()

    total_usage = UsageStats()
    stores = extraction.stores
    raw_top_candidates: list[list[CandidatePOI]] = []
    filtered_candidates: list[list[CandidatePOI]] = []

    for store in stores:
        city = store.city or extraction.primary_city
        target_names = [store.name, *store.aliases]
        query = f"{store.name} {store.branch_clue}".strip() if store.branch_clue else store.name
        try:
            raw_pois = amap.place_text(query, city=city)
            if not raw_pois and store.branch_clue:
                raw_pois = amap.place_text(store.name, city=city)
        except (AmapAuthError, AmapQuotaError):
            raise
        except AmapError:
            raw_pois = []

        parsed = [p for r in raw_pois if (p := _parse_amap_poi(r, target_names)) is not None]
        parsed.sort(key=lambda p: p.similarity, reverse=True)
        raw_top_candidates.append(parsed[:3])
        good = [p for p in parsed if p.similarity >= similarity_threshold]
        filtered_candidates.append(good)

    chosen_pois, confidences = _disambiguate_branches(stores, filtered_candidates)

    # Cluster outlier sanity check per city (reject matches >60 km from median of >=3 same-city anchors)
    city_coords: dict[str, list[tuple[float, float]]] = {}
    for store, poi in zip(stores, chosen_pois):
        if poi is not None:
            ckey = (poi.city or store.city or "").replace("市", "")
            city_coords.setdefault(ckey, []).append((poi.wgs_lng, poi.wgs_lat))

    city_medians: dict[str, tuple[float, float]] = {}
    for ckey, pts in city_coords.items():
        if len(pts) >= 3:
            lngs = sorted(p[0] for p in pts)
            lats = sorted(p[1] for p in pts)
            city_medians[ckey] = (lngs[len(lngs) // 2], lats[len(lats) // 2])

    # Run cluster outlier filter first so enrichers see the final verified POI per store
    final_pois: list[CandidatePOI | None] = []
    for i, store in enumerate(stores):
        poi = chosen_pois[i]
        if poi is not None:
            ckey = (poi.city or store.city or "").replace("市", "")
            median = city_medians.get(ckey)
            if median is not None:
                dist_km = haversine_m(poi.wgs_lng, poi.wgs_lat, median[0], median[1]) / 1000.0
                if dist_km > max_cluster_outlier_km and not _clue_matches_candidate(store.branch_clue, poi):
                    poi = None
        final_pois.append(poi)

    # Pre-fetch pluggable enrichers (e.g., Bailian web search) concurrently across stores
    enricher_results: list[list[tuple[dict[str, Any], UsageStats]]] = [[] for _ in stores]
    if enrichers and stores:
        def _run_store_enrichers(idx: int) -> list[tuple[dict[str, Any], UsageStats]]:
            return [enr.enrich_store(stores[idx], final_pois[idx]) for enr in enrichers]

        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_run_store_enrichers, i) for i in range(len(stores))]
            for i, fut in enumerate(futs):
                enricher_results[i] = fut.result()

    mapped_stores: list[EnrichedStore] = []
    unmapped_stores: list[EnrichedStore] = []

    for i, store in enumerate(stores):
        poi = final_pois[i]
        conf = confidences[i]

        field_sources: dict[str, FieldSource] = {}
        rating: str | None = None
        avg_price: str | None = None
        open_hours: str | None = None
        top_dishes: list[str] = []

        if poi is not None:
            field_sources["address"] = FieldSource(source="高德", verified=True)
            if poi.rating:
                rating = poi.rating
                field_sources["rating"] = FieldSource(source="高德", verified=True)
            if poi.avg_price:
                avg_price = f"¥{poi.avg_price}" if not poi.avg_price.startswith("¥") else poi.avg_price
                field_sources["avg_price"] = FieldSource(source="高德", verified=True)
            if poi.open_hours:
                open_hours = poi.open_hours
                field_sources["open_hours"] = FieldSource(source="高德", verified=True)

        for extra, usage in enricher_results[i]:
            total_usage = total_usage.add(usage)
            src_meta = extra.get("_field_source")
            if not isinstance(src_meta, FieldSource):
                src_meta = FieldSource(source="external", verified=False)
            if extra.get("rating") and (rating is None or src_meta.verified):
                rating = str(extra["rating"])
                field_sources["rating"] = src_meta
            if extra.get("avg_price") and (avg_price is None or src_meta.verified):
                ap = str(extra["avg_price"])
                avg_price = ap if ap.startswith("¥") else f"¥{ap}"
                field_sources["avg_price"] = src_meta
            if extra.get("open_hours") and (open_hours is None or src_meta.verified):
                open_hours = str(extra["open_hours"])
                field_sources["open_hours"] = src_meta
            if extra.get("top_dishes"):
                top_dishes = list(extra["top_dishes"])[:5]
                field_sources["top_dishes"] = src_meta

        city = (poi.city if poi and poi.city else store.city or extraction.primary_city)
        bili_url = build_bilibili_jump_url(meta.bvid, store.first_seen_sec, page=meta.page)
        dp_url = build_dianping_search_url(poi.name if poi else store.name, city)

        if poi is not None:
            enriched = EnrichedStore(
                id=store.id,
                extracted_name=store.name,
                verified_name=poi.name,
                mapped=True,
                city=city,
                district=poi.district,
                address=poi.address,
                gcj_lng=poi.gcj_lng,
                gcj_lat=poi.gcj_lat,
                wgs_lng=poi.wgs_lng,
                wgs_lat=poi.wgs_lat,
                poi_id=poi.poi_id,
                rating=rating,
                avg_price=avg_price,
                open_hours=open_hours,
                top_dishes=top_dishes,
                dishes_mentioned_in_video=store.dishes_mentioned_in_video,
                branch_confidence=conf,  # type: ignore[arg-type]
                branch_candidate_count=len(filtered_candidates[i]),
                top_candidates=raw_top_candidates[i],
                field_sources=field_sources,
                first_seen_sec=store.first_seen_sec,
                timestamp_source=store.timestamp_source,
                evidence_sources=store.evidence_sources,
                bilibili_url=bili_url,
                amap_url=build_amap_marker_url(poi.gcj_lng, poi.gcj_lat, poi.name),
                dianping_url=dp_url,
            )
            mapped_stores.append(enriched)
        else:
            approx_gcj = amap.geocode(store.branch_clue, city=city) if store.branch_clue else None
            approx_wgs = gcj02_to_wgs84(approx_gcj[0], approx_gcj[1]) if approx_gcj else None
            unmapped = EnrichedStore(
                id=store.id,
                extracted_name=store.name,
                verified_name=None,
                mapped=False,
                city=city,
                address=store.branch_clue,
                approx_gcj_lng=approx_gcj[0] if approx_gcj else None,
                approx_gcj_lat=approx_gcj[1] if approx_gcj else None,
                approx_wgs_lng=approx_wgs[0] if approx_wgs else None,
                approx_wgs_lat=approx_wgs[1] if approx_wgs else None,
                rating=rating,
                avg_price=avg_price,
                open_hours=open_hours,
                top_dishes=top_dishes,
                dishes_mentioned_in_video=store.dishes_mentioned_in_video,
                branch_confidence="low",
                branch_candidate_count=len(raw_top_candidates[i]),
                top_candidates=raw_top_candidates[i],
                field_sources=field_sources,
                first_seen_sec=store.first_seen_sec,
                timestamp_source=store.timestamp_source,
                evidence_sources=store.evidence_sources,
                bilibili_url=bili_url,
                amap_url=build_amap_search_url(store.name, city),
                dianping_url=dp_url,
            )
            unmapped_stores.append(unmapped)

    total_usage = total_usage.add(UsageStats(amap_calls=getattr(amap, "calls_made", 0)))
    result = EnrichmentResult(
        bvid=meta.bvid,
        primary_city=extraction.primary_city,
        mapped_stores=mapped_stores,
        unmapped_stores=unmapped_stores,
        total_extracted=len(stores),
    )
    cache.save(scope, "04_enriched", cache_key, result)
    return result, total_usage
