"""Stage 3: Multimodal store extraction (audio + storefront signage vision + fusion)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
from typing import Any

from bili_foodie.cache import StageCache, cache_scope_id, compute_cache_key
from bili_foodie.config import Settings
from bili_foodie.models import (
    ExtractedStore,
    ExtractionResult,
    MediaManifest,
    RawMention,
    UsageStats,
    VideoMeta,
)
from bili_foodie.qwen_client import BailianClient, extract_json_payload

_NORM_RE = re.compile(r"[\s·•\-—_()（）\[\]【】'\"“”《》,，。.!！?？]+")


def _norm_name(text: str) -> str:
    return _NORM_RE.sub("", text).lower()


def _matches_any(candidate: str, targets: list[str]) -> bool:
    nc = _norm_name(candidate)
    if not nc:
        return False
    for t in targets:
        nt = _norm_name(t)
        if not nt:
            continue
        if nc == nt or nc in nt or nt in nc:
            return True
    return False


def _resolve_authoritative_timestamp(
    store_names: list[str],
    raw_mentions: list[RawMention],
    meta: VideoMeta,
    fallback_sec: int,
) -> tuple[int, str]:
    """Enforce timestamp precedence: frame_pts > subtitle > audio_chunk > description."""
    # 1. Visual frame pts (signage or caption)
    frame_hits = [
        m.timestamp_sec
        for m in raw_mentions
        if m.source in ("signage", "caption")
        and m.timestamp_sec is not None
        and _matches_any(m.name, store_names)
    ]
    if frame_hits:
        return max(0, int(min(frame_hits))), "frame_pts"

    # 2. Bilibili CC / AI subtitles
    sub_hits = [
        line.start_sec
        for line in meta.subtitles
        if any(_norm_name(n) and _norm_name(n) in _norm_name(line.content) for n in store_names)
    ]
    if sub_hits:
        return max(0, int(min(sub_hits))), "subtitle"

    # 3. Grounded audio chunk timestamp
    audio_hits = [
        m.timestamp_sec
        for m in raw_mentions
        if m.source == "audio"
        and m.visited
        and m.timestamp_sec is not None
        and _matches_any(m.name, store_names)
    ]
    if audio_hits:
        return max(0, int(min(audio_hits))), "audio_chunk"

    if fallback_sec > 0:
        return max(0, int(fallback_sec)), "description"
    return 0, "unknown"


def extract_stores(
    meta: VideoMeta,
    manifest: MediaManifest,
    client: BailianClient,
    settings: Settings,
    cache: StageCache,
    force_refresh: bool = False,
    vision_batch_size: int = 12,
) -> tuple[ExtractionResult, UsageStats]:
    """Extract and deduplicate all visited restaurants/stores across metadata, audio, and keyframes."""
    scope = cache_scope_id(meta.bvid, meta.page)
    cache_key = compute_cache_key(
        {
            "stage": "03_extracted",
            "bvid": meta.bvid,
            "page": meta.page,
            "cid": meta.cid,
            "prompt_version": settings.prompt_version,
            "audio_model": settings.qwen_audio_model,
            "vision_model": settings.qwen_vision_model,
            "chunks": len(manifest.audio_chunks),
            "frames": len(manifest.keyframes),
        }
    )
    if not force_refresh:
        cached = cache.load(scope, "03_extracted", cache_key, ExtractionResult)
        if cached is not None:
            return cached, UsageStats()

    total_usage = UsageStats()
    raw_mentions: list[RawMention] = []
    context_hint = f"标题: {meta.title} | UP主: {meta.owner_name} | 简介: {meta.desc[:400]}"

    # 1. Audio pass (streaming Qwen-Omni per chunk in parallel, grounded by chunk start_sec)
    def _run_audio(chunk):
        text, usage = client.analyze_audio_chunk(
            chunk_path=chunk.path,  # type: ignore[arg-type]
            start_sec=chunk.start_sec,
            end_sec=chunk.end_sec,
            context_hint=context_hint,
        )
        mentions: list[RawMention] = []
        try:
            data = extract_json_payload(text)
        except ValueError:
            return mentions, usage
        items = data.get("mentions", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for row in items:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            rel = row.get("relative_sec")
            ts = chunk.start_sec
            if isinstance(rel, (int, float)):
                ts = min(chunk.end_sec, max(chunk.start_sec, chunk.start_sec + float(rel)))
            mentions.append(
                RawMention(
                    name=str(row["name"]).strip(),
                    source="audio",
                    timestamp_sec=round(ts, 2),
                    branch_clue=str(row["branch_clue"]).strip() if row.get("branch_clue") else None,
                    city_clue=str(row["city_clue"]).strip() if row.get("city_clue") else None,
                    dishes=[str(d).strip() for d in (row.get("dishes") or []) if str(d).strip()],
                    visited=bool(row.get("visited", True)),
                )
            )
        return mentions, usage

    # 2. Vision pass (batched keyframes in parallel with ground-truth ffmpeg pts_sec)
    frames = manifest.keyframes
    frame_batches = [frames[start : start + vision_batch_size] for start in range(0, len(frames), vision_batch_size)]

    def _run_vision(batch):
        text, usage = client.analyze_keyframe_batch(batch, context_hint=context_hint)
        mentions: list[RawMention] = []
        try:
            data = extract_json_payload(text)
        except ValueError:
            return mentions, usage
        items = data.get("detections", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        batch_pts = [f.pts_sec for f in batch]
        for row in items:
            if not isinstance(row, dict) or not row.get("name"):
                continue
            raw_pts = row.get("pts_sec")
            if isinstance(raw_pts, (int, float)) and batch_pts:
                snapped = min(batch_pts, key=lambda p: abs(p - float(raw_pts)))
            else:
                snapped = batch_pts[0] if batch_pts else None
            kind = "signage" if str(row.get("kind", "")).lower() == "signage" else "caption"
            mentions.append(
                RawMention(
                    name=str(row["name"]).strip(),
                    source=kind,
                    timestamp_sec=snapped,
                    branch_clue=str(row["branch_clue"]).strip() if row.get("branch_clue") else None,
                    city_clue=str(row["city_clue"]).strip() if row.get("city_clue") else None,
                    visited=True,
                    raw_text=str(row.get("raw_text") or "").strip(),
                )
            )
        return mentions, usage

    with ThreadPoolExecutor(max_workers=6) as pool:
        audio_futures = [pool.submit(_run_audio, c) for c in manifest.audio_chunks]
        vision_futures = [pool.submit(_run_vision, b) for b in frame_batches]
        for fut in audio_futures:
            mentions, usage = fut.result()
            total_usage = total_usage.add(usage)
            raw_mentions.extend(mentions)
        for fut in vision_futures:
            mentions, usage = fut.result()
            total_usage = total_usage.add(usage)
            raw_mentions.extend(mentions)

    # 3. Fusion & deduplication pass
    fusion_input = {
        "title": meta.title,
        "description": meta.desc,
        "owner": meta.owner_name,
        "subtitles_sample": [
            {"t": round(s.start_sec, 1), "text": s.content} for s in meta.subtitles[:120]
        ],
        "raw_mentions": [m.model_dump(mode="json") for m in raw_mentions],
    }
    fusion_messages = [
        {
            "role": "system",
            "content": (
                "你是中国美食探店视频分析专家。请把视频简介、字幕、口播和门头招牌识别结果融合去重，"
                "整理出UP主【实际到店探访/购买/品尝】的所有餐厅、小吃摊、甜品/饮品店或美食店铺。\n"
                "规则：\n"
                "1. 排除仅口头提及但未实际探访的店（放入 excluded_mentions），排除非美食景点。\n"
                "2. 同一家店多次出现合并为一条，保留最早出现的时间与所有提到的菜品和分店/街道线索。\n"
                "3. 为每家店推断所在城市 city（支持跨城市探店），同时给出视频主要城市 primary_city。\n"
                "4. 仅输出严格JSON对象：\n"
                "{\"primary_city\": \"城市或null\", \"stores\": [{\"name\": \"标准店名\", \"aliases\": [\"别名\"], "
                "\"city\": \"城市\", \"branch_clue\": \"分店或街道线索或null\", \"first_seen_sec\": 0, "
                "\"evidence_sources\": [\"description\", \"audio\", \"signage\", \"caption\", \"subtitle\"], "
                "\"dishes_mentioned_in_video\": [\"菜名\"]}], \"excluded_mentions\": [\"未实际探访的店名\"]}"
            ),
        },
        {
            "role": "user",
            "content": json.dumps(fusion_input, ensure_ascii=False),
        },
    ]

    fused, _, fusion_usage = client.chat_json(
        messages=fusion_messages,
        model=settings.qwen_vision_model,
        enable_search=False,
    )
    total_usage = total_usage.add(fusion_usage)

    primary_city = str(fused.get("primary_city")).strip() if isinstance(fused, dict) and fused.get("primary_city") else None
    raw_stores = fused.get("stores", []) if isinstance(fused, dict) else []
    excluded = [
        str(x).strip()
        for x in (fused.get("excluded_mentions", []) if isinstance(fused, dict) else [])
        if str(x).strip()
    ]

    # Deterministic deduplication & authoritative timestamp grounding
    stores: list[ExtractedStore] = []
    seen_norm: set[str] = set()
    for idx, item in enumerate(raw_stores):
        if not isinstance(item, dict) or not item.get("name"):
            continue
        name = str(item["name"]).strip()
        nkey = _norm_name(name)
        if not nkey or nkey in seen_norm:
            continue
        seen_norm.add(nkey)

        aliases = [str(a).strip() for a in (item.get("aliases") or []) if str(a).strip()]
        city = str(item["city"]).strip() if item.get("city") else primary_city
        branch_clue = str(item["branch_clue"]).strip() if item.get("branch_clue") else None
        fallback_sec = int(item.get("first_seen_sec") or 0)
        auth_sec, ts_source = _resolve_authoritative_timestamp(
            [name, *aliases],
            raw_mentions=raw_mentions,
            meta=meta,
            fallback_sec=fallback_sec,
        )
        stores.append(
            ExtractedStore(
                id=f"store_{len(stores) + 1:02d}",
                name=name,
                aliases=aliases,
                city=city,
                branch_clue=branch_clue,
                first_seen_sec=auth_sec,
                timestamp_source=ts_source,  # type: ignore[arg-type]
                evidence_sources=sorted({str(s).strip() for s in (item.get("evidence_sources") or []) if str(s).strip()}),
                dishes_mentioned_in_video=[
                    str(d).strip() for d in (item.get("dishes_mentioned_in_video") or []) if str(d).strip()
                ],
            )
        )

    result = ExtractionResult(
        bvid=meta.bvid,
        primary_city=primary_city,
        stores=stores,
        excluded_mentions=excluded,
        raw_mentions=raw_mentions,
    )
    cache.save(scope, "03_extracted", cache_key, result)
    return result, total_usage
