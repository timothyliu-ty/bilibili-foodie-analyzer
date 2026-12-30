"""Merge and deduplicate enriched restaurant/store lists across multiple Bilibili foodie vlogs."""

from __future__ import annotations

from bili_foodie.enrich import _name_similarity, _normalize_store_name
from bili_foodie.geo import haversine_m
from bili_foodie.models import EnrichedStore, EnrichmentResult, VideoClipRef, VideoMeta


def _dedup_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        clean = item.strip()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out


def _ensure_video_refs(store: EnrichedStore, meta: VideoMeta) -> list[VideoClipRef]:
    if store.video_refs:
        return list(store.video_refs)
    return [
        VideoClipRef(
            bvid=meta.bvid,
            title=meta.title,
            first_seen_sec=store.first_seen_sec,
            bilibili_url=store.bilibili_url,
        )
    ]


def _merge_video_refs(a: list[VideoClipRef], b: list[VideoClipRef]) -> list[VideoClipRef]:
    by_bvid: dict[str, VideoClipRef] = {}
    order: list[str] = []
    for ref in [*a, *b]:
        if ref.bvid not in by_bvid:
            by_bvid[ref.bvid] = ref
            order.append(ref.bvid)
    return [by_bvid[k] for k in order]


def _is_same_mapped_store(a: EnrichedStore, b: EnrichedStore) -> bool:
    if a.poi_id and b.poi_id and a.poi_id == b.poi_id:
        return True
    if a.wgs_lng is not None and a.wgs_lat is not None and b.wgs_lng is not None and b.wgs_lat is not None:
        dist = haversine_m(a.wgs_lng, a.wgs_lat, b.wgs_lng, b.wgs_lat)
        if dist <= 150.0:
            name_a = a.verified_name or a.extracted_name
            name_b = b.verified_name or b.extracted_name
            if _name_similarity(name_a, name_b) >= 0.65 or _name_similarity(a.extracted_name, b.extracted_name) >= 0.65:
                return True
    return False


def _merge_two_stores(primary: EnrichedStore, incoming: EnrichedStore) -> EnrichedStore:
    merged_sources = dict(primary.field_sources)
    rating = primary.rating
    avg_price = primary.avg_price
    open_hours = primary.open_hours
    top_dishes = _dedup_list([*primary.top_dishes, *incoming.top_dishes])[:5]

    if not rating and incoming.rating:
        rating = incoming.rating
        if "rating" in incoming.field_sources:
            merged_sources["rating"] = incoming.field_sources["rating"]
    if not avg_price and incoming.avg_price:
        avg_price = incoming.avg_price
        if "avg_price" in incoming.field_sources:
            merged_sources["avg_price"] = incoming.field_sources["avg_price"]
    if not open_hours and incoming.open_hours:
        open_hours = incoming.open_hours
        if "open_hours" in incoming.field_sources:
            merged_sources["open_hours"] = incoming.field_sources["open_hours"]
    if "top_dishes" not in merged_sources and "top_dishes" in incoming.field_sources:
        merged_sources["top_dishes"] = incoming.field_sources["top_dishes"]

    conf_rank = {"high": 3, "medium": 2, "low": 1}
    best_conf = primary.branch_confidence
    if conf_rank.get(incoming.branch_confidence, 0) > conf_rank.get(best_conf, 0):
        best_conf = incoming.branch_confidence

    return primary.model_copy(
        update={
            "rating": rating,
            "avg_price": avg_price,
            "open_hours": open_hours,
            "top_dishes": top_dishes,
            "dishes_mentioned_in_video": _dedup_list(
                [*primary.dishes_mentioned_in_video, *incoming.dishes_mentioned_in_video]
            ),
            "evidence_sources": sorted({*primary.evidence_sources, *incoming.evidence_sources}),
            "field_sources": merged_sources,
            "branch_confidence": best_conf,
            "video_refs": _merge_video_refs(primary.video_refs, incoming.video_refs),
        }
    )


def merge_video_results(
    items: list[tuple[VideoMeta, EnrichmentResult]],
) -> tuple[VideoMeta, EnrichmentResult]:
    """Merge multiple analyzed Bilibili videos into one deduplicated VideoMeta & EnrichmentResult."""
    if not items:
        raise ValueError("merge_video_results requires at least one (VideoMeta, EnrichmentResult) item.")
    if len(items) == 1:
        meta, enr = items[0]
        mapped = [s.model_copy(update={"video_refs": _ensure_video_refs(s, meta)}) for s in enr.mapped_stores]
        unmapped = [s.model_copy(update={"video_refs": _ensure_video_refs(s, meta)}) for s in enr.unmapped_stores]
        return meta, enr.model_copy(update={"mapped_stores": mapped, "unmapped_stores": unmapped})

    merged_mapped: list[EnrichedStore] = []
    raw_unmapped: list[EnrichedStore] = []

    for meta, enr in items:
        for s in enr.mapped_stores:
            cur = s.model_copy(update={"video_refs": _ensure_video_refs(s, meta)})
            match_idx = next((idx for idx, existing in enumerate(merged_mapped) if _is_same_mapped_store(existing, cur)), None)
            if match_idx is not None:
                merged_mapped[match_idx] = _merge_two_stores(merged_mapped[match_idx], cur)
            else:
                merged_mapped.append(cur)
        for u in enr.unmapped_stores:
            raw_unmapped.append(u.model_copy(update={"video_refs": _ensure_video_refs(u, meta)}))

    # Reconcile unmapped stores: if mapped in another video, merge refs/dishes into the mapped store; else dedupe unmapped
    merged_unmapped: list[EnrichedStore] = []
    for u in raw_unmapped:
        mapped_match = next(
            (
                idx
                for idx, m in enumerate(merged_mapped)
                if _name_similarity(u.extracted_name, m.extracted_name) >= 0.75
                or (m.verified_name and _name_similarity(u.extracted_name, m.verified_name) >= 0.75)
            ),
            None,
        )
        if mapped_match is not None:
            merged_mapped[mapped_match] = _merge_two_stores(merged_mapped[mapped_match], u)
            continue

        unmapped_match = next(
            (
                idx
                for idx, existing in enumerate(merged_unmapped)
                if _normalize_store_name(existing.extracted_name) == _normalize_store_name(u.extracted_name)
                or _name_similarity(existing.extracted_name, u.extracted_name) >= 0.8
            ),
            None,
        )
        if unmapped_match is not None:
            merged_unmapped[unmapped_match] = _merge_two_stores(merged_unmapped[unmapped_match], u)
        else:
            merged_unmapped.append(u)

    # Reassign clean unique IDs across the combined store set
    final_mapped = [s.model_copy(update={"id": f"store_{i:02d}"}) for i, s in enumerate(merged_mapped, start=1)]
    final_unmapped = [
        u.model_copy(update={"id": f"unmapped_{i:02d}"}) for i, u in enumerate(merged_unmapped, start=1)
    ]

    first_meta = items[0][0]
    owners = _dedup_list([m.owner_name for m, _ in items if m.owner_name])
    cities = _dedup_list([e.primary_city for _, e in items if e.primary_city])
    primary_city = cities[0] if cities else None
    combined_bvid = "+".join(m.bvid for m, _ in items)
    source_videos = [
        VideoClipRef(
            bvid=m.bvid,
            title=m.title,
            first_seen_sec=0,
            bilibili_url=m.source_url or f"https://www.bilibili.com/video/{m.bvid}",
        )
        for m, _ in items
    ]
    combined_title = " + ".join(m.title for m, _ in items if m.title)

    combined_meta = VideoMeta(
        bvid=combined_bvid,
        aid=first_meta.aid,
        cid=first_meta.cid,
        page=1,
        title=combined_title,
        desc="",
        duration_sec=sum(m.duration_sec for m, _ in items),
        owner_name=" / ".join(owners),
        source_url=first_meta.source_url,
        source_videos=source_videos,
    )
    combined_enr = EnrichmentResult(
        bvid=combined_bvid,
        primary_city=primary_city,
        mapped_stores=final_mapped,
        unmapped_stores=final_unmapped,
        total_extracted=len(final_mapped) + len(final_unmapped),
    )
    return combined_meta, combined_enr
