"""Pydantic schemas shared across all six pipeline stages."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


def coerce_amap_str(value: Any) -> str | None:
    """Coerce Amap v3 fields (which use [] for empty values) into a clean str or None."""
    if value is None:
        return None
    if isinstance(value, list):
        for item in value:
            coerced = coerce_amap_str(item)
            if coerced is not None:
                return coerced
        return None
    text = str(value).strip()
    return text if text else None


class SubtitleLine(BaseModel):
    start_sec: float
    end_sec: float
    content: str


class VideoClipRef(BaseModel):
    bvid: str
    title: str = ""
    first_seen_sec: int = 0
    bilibili_url: str = ""


class VideoMeta(BaseModel):
    bvid: str
    aid: int
    cid: int
    page: int = 1
    title: str
    desc: str = ""
    duration_sec: int = 0
    owner_name: str = ""
    chapters: list[dict[str, Any]] = Field(default_factory=list)
    subtitles: list[SubtitleLine] = Field(default_factory=list)
    quality_note: str | None = None
    source_url: str = ""
    source_videos: list[VideoClipRef] = Field(default_factory=list)


class AudioChunk(BaseModel):
    index: int
    path: str
    start_sec: float
    end_sec: float
    size_bytes: int


class Keyframe(BaseModel):
    index: int
    path: str
    pts_sec: float
    width: int
    height: int


class MediaManifest(BaseModel):
    bvid: str
    audio_chunks: list[AudioChunk] = Field(default_factory=list)
    keyframes: list[Keyframe] = Field(default_factory=list)
    video_deleted: bool = False


class RawMention(BaseModel):
    name: str
    source: Literal["description", "subtitle", "audio", "signage", "caption"]
    timestamp_sec: float | None = None
    branch_clue: str | None = None
    city_clue: str | None = None
    dishes: list[str] = Field(default_factory=list)
    visited: bool = True
    raw_text: str = ""


class ExtractedStore(BaseModel):
    id: str
    name: str
    aliases: list[str] = Field(default_factory=list)
    city: str | None = None
    branch_clue: str | None = None
    first_seen_sec: int = 0
    timestamp_source: Literal["frame_pts", "subtitle", "audio_chunk", "description", "unknown"] = "unknown"
    evidence_sources: list[str] = Field(default_factory=list)
    dishes_mentioned_in_video: list[str] = Field(default_factory=list)


class ExtractionResult(BaseModel):
    bvid: str
    primary_city: str | None = None
    stores: list[ExtractedStore] = Field(default_factory=list)
    excluded_mentions: list[str] = Field(default_factory=list)
    raw_mentions: list[RawMention] = Field(default_factory=list)


class FieldSource(BaseModel):
    source: str
    verified: bool = True
    citation_urls: list[str] = Field(default_factory=list)


class CandidatePOI(BaseModel):
    poi_id: str
    name: str
    address: str | None = None
    city: str | None = None
    district: str | None = None
    gcj_lng: float
    gcj_lat: float
    wgs_lng: float
    wgs_lat: float
    rating: str | None = None
    avg_price: str | None = None
    open_hours: str | None = None
    tel: str | None = None
    type_code: str | None = None
    similarity: float = 0.0


class EnrichedStore(BaseModel):
    id: str
    extracted_name: str
    verified_name: str | None = None
    mapped: bool = False
    city: str | None = None
    district: str | None = None
    address: str | None = None
    gcj_lng: float | None = None
    gcj_lat: float | None = None
    wgs_lng: float | None = None
    wgs_lat: float | None = None
    approx_gcj_lng: float | None = None
    approx_gcj_lat: float | None = None
    approx_wgs_lng: float | None = None
    approx_wgs_lat: float | None = None
    poi_id: str | None = None
    rating: str | None = None
    avg_price: str | None = None
    open_hours: str | None = None
    top_dishes: list[str] = Field(default_factory=list)
    dishes_mentioned_in_video: list[str] = Field(default_factory=list)
    branch_confidence: Literal["high", "medium", "low"] = "low"
    branch_candidate_count: int = 0
    top_candidates: list[CandidatePOI] = Field(default_factory=list)
    field_sources: dict[str, FieldSource] = Field(default_factory=dict)
    first_seen_sec: int = 0
    timestamp_source: str = "unknown"
    evidence_sources: list[str] = Field(default_factory=list)
    bilibili_url: str = ""
    amap_url: str = ""
    dianping_url: str = ""
    video_refs: list[VideoClipRef] = Field(default_factory=list)


class EnrichmentResult(BaseModel):
    bvid: str
    primary_city: str | None = None
    mapped_stores: list[EnrichedStore] = Field(default_factory=list)
    unmapped_stores: list[EnrichedStore] = Field(default_factory=list)
    total_extracted: int = 0


class MatrixEdge(BaseModel):
    duration_sec: float
    distance_m: float
    estimated: bool = False
    estimate_kind: Literal["exact", "mirrored", "calibrated", "haversine"] = "exact"
    transit_hint: str | None = None


class ModeMatrix(BaseModel):
    mode: Literal["driving", "walking", "transit"]
    available: bool = True
    unavailable_reason: str | None = None
    edges: list[list[MatrixEdge]] = Field(default_factory=list)


class RoutingResult(BaseModel):
    bvid: str
    store_ids: list[str] = Field(default_factory=list)
    transit_date: str = ""
    transit_time: str = "12:00"
    modes: dict[str, ModeMatrix] = Field(default_factory=dict)
    amap_calls_made: int = 0


class UsageStats(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    llm_calls: int = 0
    amap_calls: int = 0

    def add(self, other: "UsageStats") -> "UsageStats":
        return UsageStats(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            llm_calls=self.llm_calls + other.llm_calls,
            amap_calls=self.amap_calls + other.amap_calls,
        )
