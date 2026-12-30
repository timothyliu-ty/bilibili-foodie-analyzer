"""Stage 6: XSS-hardened, self-contained interactive HTML report renderer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup

from bili_foodie.models import EnrichedStore, EnrichmentResult, RoutingResult, VideoMeta

_PKG_DIR = Path(__file__).resolve().parent
_ASSETS_DIR = _PKG_DIR / "assets"
_TEMPLATES_DIR = _PKG_DIR / "templates"

_ALLOWED_LINK_HOSTS = {
    "www.bilibili.com",
    "bilibili.com",
    "uri.amap.com",
    "www.dianping.com",
    "m.dianping.com",
}


def safe_embed_json(obj: Any) -> str:
    """Serialize JSON safe for embedding inside an HTML <script> block."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _sanitize_external_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return ""
    host = (parsed.hostname or "").lower()
    if host not in _ALLOWED_LINK_HOSTS:
        return ""
    return url


def _sanitize_store(store: EnrichedStore) -> dict[str, Any]:
    data = store.model_dump(mode="json")
    data["bilibili_url"] = _sanitize_external_url(store.bilibili_url)
    data["amap_url"] = _sanitize_external_url(store.amap_url)
    data["dianping_url"] = _sanitize_external_url(store.dianping_url)
    for ref in data.get("video_refs", []):
        if isinstance(ref, dict):
            ref["bilibili_url"] = _sanitize_external_url(str(ref.get("bilibili_url") or ""))
    # Strip any citation URLs that aren't https
    for fs in data.get("field_sources", {}).values():
        fs["citation_urls"] = [u for u in fs.get("citation_urls", []) if isinstance(u, str) and u.startswith("https://")]
    return data


def _read_asset(name: str) -> str:
    path = _ASSETS_DIR / name
    if not path.exists():
        raise FileNotFoundError(f"Required bundled asset missing: {path}")
    return path.read_text(encoding="utf-8")


def render_report_html(
    meta: VideoMeta,
    enrichment: EnrichmentResult,
    routing: RoutingResult,
    default_mode: Literal["driving", "walking", "transit"] = "transit",
    output_path: Path | None = None,
) -> str:
    """Render a single self-contained interactive HTML map with inlined Leaflet and TSP solver."""
    leaflet_css = _read_asset("leaflet.css")
    leaflet_js = _read_asset("leaflet.js")
    tsp_js = _read_asset("tsp.js")

    # Ensure active default mode falls back cleanly if requested mode is unavailable
    available_modes = [m for m in ("transit", "driving", "walking") if routing.modes.get(m) and routing.modes[m].available]
    initial_mode = default_mode if default_mode in available_modes else (available_modes[0] if available_modes else "driving")

    source_videos = [
        {
            "bvid": v.bvid,
            "title": v.title,
            "bilibili_url": _sanitize_external_url(v.bilibili_url),
        }
        for v in meta.source_videos
    ]

    payload = {
        "video": {
            "bvid": meta.bvid,
            "page": meta.page,
            "title": meta.title,
            "owner": meta.owner_name,
            "duration_sec": meta.duration_sec,
            "source_url": _sanitize_external_url(meta.source_url) or f"https://www.bilibili.com/video/{meta.bvid}",
            "source_videos": source_videos,
            "quality_note": meta.quality_note,
        },
        "primary_city": enrichment.primary_city,
        "total_extracted": enrichment.total_extracted,
        "mapped_stores": [_sanitize_store(s) for s in enrichment.mapped_stores],
        "unmapped_stores": [_sanitize_store(s) for s in enrichment.unmapped_stores],
        "routing": {
            "store_ids": routing.store_ids,
            "transit_date": routing.transit_date,
            "transit_time": routing.transit_time,
            "default_mode": initial_mode,
            "modes": {k: v.model_dump(mode="json") for k, v in routing.modes.items()},
        },
    }

    env = Environment(
        loader=FileSystemLoader(str(_TEMPLATES_DIR)),
        autoescape=select_autoescape(enabled_extensions=("html", "j2"), default=True),
    )
    template = env.get_template("report.html.j2")
    html = template.render(
        page_title=meta.title or meta.bvid,
        leaflet_css=Markup(leaflet_css),
        leaflet_js=Markup(leaflet_js),
        tsp_js=Markup(tsp_js),
        payload_json=Markup(safe_embed_json(payload)),
    )

    if output_path is not None:
        output_path = Path(output_path)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(html, encoding="utf-8")

    return html
