"""Stage 1: Bilibili URL parsing, metadata fetching, optional subtitles, and video download."""

from __future__ import annotations

import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from bili_foodie.cache import StageCache, cache_scope_id, compute_cache_key
from bili_foodie.config import Settings
from bili_foodie.models import SubtitleLine, VideoMeta

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
_BVID_RE = re.compile(r"(BV[0-9A-Za-z]{10})")
_AVID_RE = re.compile(r"(?:^|/)av(\d+)(?:\b|/)", re.IGNORECASE)


class BilibiliIngestError(RuntimeError):
    """Raised when Bilibili metadata or video stream ingestion fails."""


@dataclass(frozen=True)
class ParsedBiliRef:
    bvid: str | None
    aid: int | None
    page: int = 1


def _extract_page(url: str) -> int:
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    if "p" in qs and qs["p"]:
        try:
            p = int(qs["p"][0])
            return p if p >= 1 else 1
        except ValueError:
            return 1
    return 1


def parse_bilibili_url(url_or_id: str, client: httpx.Client | None = None) -> ParsedBiliRef:
    """Parse BV ID, av ID, full Bilibili URL (including ?p=N), or b23.tv short link."""
    text = url_or_id.strip()
    if not text:
        raise BilibiliIngestError("Empty Bilibili URL or video ID.")

    if re.match(r"^(?:www\.)?b23\.tv/", text, re.IGNORECASE):
        text = "https://" + text

    parsed = urlparse(text)
    if parsed.scheme in ("http", "https") and parsed.netloc.lower().endswith("b23.tv"):
        own_client = client is None
        http = client or httpx.Client(timeout=15.0, headers={"User-Agent": DEFAULT_USER_AGENT})
        try:
            cur_url = text
            for _ in range(5):
                resp = http.get(cur_url, follow_redirects=False)
                location = resp.headers.get("Location") or resp.headers.get("location")
                if not location:
                    if resp.is_redirect:
                        raise BilibiliIngestError(f"Could not resolve b23.tv redirect for {url_or_id}")
                    break
                cur_url = location
                if _BVID_RE.search(cur_url) or _AVID_RE.search(cur_url):
                    break
                if not urlparse(cur_url).netloc.lower().endswith("b23.tv"):
                    break
            text = cur_url
        finally:
            if own_client:
                http.close()

    page = _extract_page(text)
    bv_match = _BVID_RE.search(text)
    if bv_match:
        return ParsedBiliRef(bvid=bv_match.group(1), aid=None, page=page)

    av_match = _AVID_RE.search(text)
    if av_match:
        return ParsedBiliRef(bvid=None, aid=int(av_match.group(1)), page=page)

    raise BilibiliIngestError(f"Could not extract a Bilibili BV or av ID from: {url_or_id}")


def build_bilibili_jump_url(bvid: str, seconds: int, page: int = 1) -> str:
    """Construct a safe Bilibili jump-to-timestamp URL preserving multi-part ?p=N."""
    if not _BVID_RE.fullmatch(bvid):
        raise ValueError(f"Invalid Bilibili BV ID: {bvid!r}")
    sec = max(0, int(seconds))
    if page > 1:
        return f"https://www.bilibili.com/video/{bvid}?p={int(page)}&t={sec}"
    return f"https://www.bilibili.com/video/{bvid}?t={sec}"


def _build_headers(settings: Settings, referer: str = "https://www.bilibili.com/") -> dict[str, str]:
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Referer": referer,
    }
    if settings.bilibili_cookie:
        cookie = settings.bilibili_cookie.strip()
        if "=" not in cookie:
            cookie = f"SESSDATA={cookie}"
        headers["Cookie"] = cookie
    return headers


def _check_bili_response(resp: httpx.Response, context: str) -> dict[str, Any]:
    if resp.status_code == 412:
        raise BilibiliIngestError(
            f"Bilibili returned HTTP 412 risk-control during {context}. "
            "Try setting BILIBILI_COOKIE (SESSDATA) or retrying from a non-datacenter network."
        )
    if resp.status_code >= 400:
        raise BilibiliIngestError(f"Bilibili HTTP {resp.status_code} during {context}.")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise BilibiliIngestError(f"Invalid JSON from Bilibili during {context}.") from exc

    code = payload.get("code", 0)
    if code == 0:
        return payload
    msg = payload.get("message", "unknown error")
    if code == -10403:
        raise BilibiliIngestError(
            f"Bilibili video is mainland-China region restricted (code {code}: {msg})."
        )
    if code in (-404, 62002, 62004):
        raise BilibiliIngestError(f"Bilibili video not found or private (code {code}: {msg}).")
    if code == -412:
        raise BilibiliIngestError(
            f"Bilibili risk-control rejected request (code -412: {msg}). Try setting BILIBILI_COOKIE."
        )
    raise BilibiliIngestError(f"Bilibili API error during {context} (code {code}: {msg}).")


def _fetch_subtitles(
    client: httpx.Client,
    bvid: str,
    cid: int,
    headers: dict[str, str],
) -> list[SubtitleLine]:
    try:
        resp = client.get(
            "https://api.bilibili.com/x/player/v2",
            params={"bvid": bvid, "cid": cid},
            headers=headers,
        )
        if resp.status_code != 200:
            return []
        data = resp.json().get("data") or {}
        subs = (data.get("subtitle") or {}).get("subtitles") or []
        for sub in subs:
            sub_url = sub.get("subtitle_url")
            if not sub_url:
                continue
            if sub_url.startswith("//"):
                sub_url = "https:" + sub_url
            if not sub_url.startswith("https://"):
                continue
            sresp = client.get(sub_url, headers=headers)
            if sresp.status_code != 200:
                continue
            body = sresp.json().get("body") or []
            lines: list[SubtitleLine] = []
            for row in body:
                content = str(row.get("content") or "").strip()
                if content:
                    lines.append(
                        SubtitleLine(
                            start_sec=float(row.get("from", 0.0)),
                            end_sec=float(row.get("to", 0.0)),
                            content=content,
                        )
                    )
            if lines:
                return lines
    except Exception:
        return []
    return []


def _download_with_ytdlp(video_url: str, dest_path: Path, settings: Settings) -> bool:
    ytdlp_bin = Path(sys.executable).parent / "yt-dlp"
    cmd = [
        str(ytdlp_bin) if ytdlp_bin.exists() else "yt-dlp",
        "--no-playlist",
        "--no-warnings",
        "-f",
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        str(dest_path),
    ]
    if settings.bilibili_cookie:
        cookie = settings.bilibili_cookie.strip()
        if "=" not in cookie:
            cookie = f"SESSDATA={cookie}"
        cmd.extend(["--add-header", f"Cookie:{cookie}"])
    cmd.append(video_url)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=300)
        return proc.returncode == 0 and dest_path.exists() and dest_path.stat().st_size > 0
    except (OSError, subprocess.SubprocessError):
        return False


def _download_via_playurl(
    client: httpx.Client,
    meta: VideoMeta,
    dest_path: Path,
    headers: dict[str, str],
) -> str | None:
    resp = client.get(
        "https://api.bilibili.com/x/player/playurl",
        params={"bvid": meta.bvid, "cid": meta.cid, "qn": 64, "fnval": 1},
        headers=headers,
    )
    payload = _check_bili_response(resp, "playurl lookup")
    data = payload.get("data") or {}
    quality = int(data.get("quality") or 0)
    durl = data.get("durl") or []
    if not durl or not durl[0].get("url"):
        raise BilibiliIngestError("Bilibili playurl returned no downloadable stream URL.")

    stream_url = str(durl[0]["url"])
    with client.stream("GET", stream_url, headers=headers) as sresp:
        if sresp.status_code >= 400:
            raise BilibiliIngestError(f"Failed downloading video stream (HTTP {sresp.status_code}).")
        tmp = dest_path.with_suffix(".mp4.tmp")
        with tmp.open("wb") as fh:
            for chunk in sresp.iter_bytes(chunk_size=1 << 16):
                fh.write(chunk)
        tmp.replace(dest_path)

    if quality <= 32:
        return (
            f"Unauthenticated stream capped at 480p or lower (qn={quality}); "
            "set BILIBILI_COOKIE for sharper storefront signage."
        )
    return None


def ingest_video(
    url_or_id: str,
    settings: Settings,
    cache: StageCache,
    force_refresh: bool = False,
    download: bool = True,
    http_client: httpx.Client | None = None,
    use_ytdlp: bool = True,
) -> tuple[VideoMeta, Path | None]:
    """Fetch Bilibili video metadata (cached) and optionally download MP4."""
    own_client = http_client is None
    client = http_client or httpx.Client(timeout=30.0, follow_redirects=True)
    try:
        ref = parse_bilibili_url(url_or_id, client=client)
        cache_id = ref.bvid or f"av{ref.aid}"
        cache_key = compute_cache_key(
            {
                "stage": "01_meta",
                "id": cache_id,
                "page": ref.page,
                "has_cookie": bool(settings.bilibili_cookie),
            }
        )

        meta: VideoMeta | None = None
        if not force_refresh and ref.bvid:
            meta = cache.load(cache_scope_id(ref.bvid, ref.page), "01_meta", cache_key, VideoMeta)

        headers = _build_headers(settings)
        if meta is None:
            params: dict[str, Any] = {"bvid": ref.bvid} if ref.bvid else {"aid": ref.aid}
            resp = client.get("https://api.bilibili.com/x/web-interface/view", params=params, headers=headers)
            payload = _check_bili_response(resp, "video metadata lookup")
            data = payload.get("data") or {}
            bvid = str(data.get("bvid") or ref.bvid or "")
            if not bvid:
                raise BilibiliIngestError("Bilibili view API did not return a bvid.")
            pages = data.get("pages") or []
            selected_page = ref.page
            cid = int(data.get("cid") or 0)
            duration = int(data.get("duration") or 0)
            for p in pages:
                if int(p.get("page", 0)) == selected_page:
                    cid = int(p.get("cid") or cid)
                    duration = int(p.get("duration") or duration)
                    break

            subtitles: list[SubtitleLine] = []
            if settings.bilibili_cookie and cid:
                subtitles = _fetch_subtitles(client, bvid, cid, _build_headers(settings, f"https://www.bilibili.com/video/{bvid}/"))

            source_url = (
                f"https://www.bilibili.com/video/{bvid}?p={selected_page}"
                if selected_page > 1
                else f"https://www.bilibili.com/video/{bvid}"
            )
            meta = VideoMeta(
                bvid=bvid,
                aid=int(data.get("aid") or ref.aid or 0),
                cid=cid,
                page=selected_page,
                title=str(data.get("title") or ""),
                desc=str(data.get("desc") or ""),
                duration_sec=duration,
                owner_name=str((data.get("owner") or {}).get("name") or ""),
                chapters=list(data.get("ugc_season", {}).get("sections", [])) if isinstance(data.get("ugc_season"), dict) else [],
                subtitles=subtitles,
                source_url=source_url,
            )
            cache.save(cache_scope_id(meta.bvid, meta.page), "01_meta", cache_key, meta)

        if not download:
            return meta, None

        scope = cache_scope_id(meta.bvid, meta.page)
        dest_path = cache.video_dir(scope) / f"{scope}.mp4"
        if force_refresh or not dest_path.exists() or dest_path.stat().st_size == 0:
            downloaded = False
            if use_ytdlp:
                downloaded = _download_with_ytdlp(meta.source_url, dest_path, settings)
            if not downloaded:
                quality_note = _download_via_playurl(
                    client,
                    meta,
                    dest_path,
                    _build_headers(settings, f"https://www.bilibili.com/video/{meta.bvid}/"),
                )
                if quality_note and quality_note != meta.quality_note:
                    meta = meta.model_copy(update={"quality_note": quality_note})
                    cache.save(scope, "01_meta", cache_key, meta)
        return meta, dest_path
    finally:
        if own_client:
            client.close()
