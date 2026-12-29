"""Stage 2: ffmpeg audio chunking and pHash-deduplicated keyframe extraction."""

from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

import imagehash
from PIL import Image

from bili_foodie.cache import StageCache, cache_scope_id, compute_cache_key
from bili_foodie.models import AudioChunk, Keyframe, MediaManifest, VideoMeta

_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def _probe_duration_sec(video_path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    text = proc.stdout.strip()
    return max(0.0, float(text)) if text else 0.0


def _encode_audio_slice(video_path: Path, out_path: Path, start_sec: float, duration_sec: float) -> int:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{start_sec:.3f}",
            "-t",
            f"{duration_sec:.3f}",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "32k",
            "-f",
            "mp3",
            str(out_path),
        ],
        check=True,
        capture_output=True,
    )
    return out_path.stat().st_size


def extract_audio_chunks(
    video_path: Path,
    out_dir: Path,
    max_chunk_sec: int = 180,
    max_chunk_bytes: int = 7_000_000,
) -> list[AudioChunk]:
    """Extract mono 16 kHz 32 kbps MP3 chunks bounded by both duration and byte size."""
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("chunk_*.mp3"):
        old.unlink()

    total_sec = _probe_duration_sec(video_path)
    if total_sec <= 0.0:
        return []

    windows: list[tuple[float, float]] = []
    t = 0.0
    while t < total_sec - 0.05:
        end = min(total_sec, t + max_chunk_sec)
        windows.append((t, end))
        t = end

    chunks: list[AudioChunk] = []
    idx = 0
    queue = list(windows)
    while queue:
        start, end = queue.pop(0)
        dur = end - start
        if dur <= 0.05:
            continue
        out_path = out_dir / f"chunk_{idx:04d}.mp3"
        size = _encode_audio_slice(video_path, out_path, start, dur)
        if size > max_chunk_bytes and dur > 1.0:
            out_path.unlink(missing_ok=True)
            mid = start + dur / 2.0
            queue.insert(0, (mid, end))
            queue.insert(0, (start, mid))
            continue
        chunks.append(
            AudioChunk(
                index=idx,
                path=str(out_path),
                start_sec=round(start, 3),
                end_sec=round(end, 3),
                size_bytes=size,
            )
        )
        idx += 1

    return chunks


def extract_keyframes(
    video_path: Path,
    out_dir: Path,
    interval_sec: float = 2.5,
    scene_threshold: float = 0.30,
    phash_cutoff: int = 6,
    max_frames: int = 150,
    max_long_side: int = 960,
) -> list[Keyframe]:
    """Extract scene-change U fixed-interval keyframes, pHash-dedupe, cap, and resize."""
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = out_dir / "_raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    for old in raw_dir.glob("raw_*.jpg"):
        old.unlink()
    for old in out_dir.glob("frame_*.jpg"):
        old.unlink()

    select_expr = (
        f"select='gt(scene,{scene_threshold})+isnan(prev_selected_t)+gte(t-prev_selected_t,{interval_sec})',showinfo"
    )
    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            select_expr,
            "-vsync",
            "vfr",
            "-q:v",
            "3",
            str(raw_dir / "raw_%05d.jpg"),
        ],
        capture_output=True,
        text=True,
        check=True,
    )

    pts_values = [float(m.group(1)) for m in _PTS_RE.finditer(proc.stderr)]
    raw_files = sorted(raw_dir.glob("raw_*.jpg"))
    if not raw_files:
        return []

    # Pair each raw frame with its parsed pts_sec (fallback to interval estimate if mismatch)
    candidates: list[tuple[Path, float]] = []
    for i, path in enumerate(raw_files):
        pts = pts_values[i] if i < len(pts_values) else round(i * interval_sec, 3)
        candidates.append((path, round(pts, 3)))

    # Perceptual hash deduplication against the previous kept frame
    deduped: list[tuple[Path, float]] = []
    prev_hash = None
    for path, pts in candidates:
        with Image.open(path) as img:
            cur_hash = imagehash.phash(img)
        if prev_hash is not None and (cur_hash - prev_hash) <= phash_cutoff:
            continue
        deduped.append((path, pts))
        prev_hash = cur_hash

    # Uniformly subsample if still above max_frames while preserving first & last
    if len(deduped) > max_frames and max_frames >= 2:
        step = (len(deduped) - 1) / (max_frames - 1)
        picked_indices = sorted({round(i * step) for i in range(max_frames)})
        deduped = [deduped[i] for i in picked_indices]
    elif len(deduped) > max_frames:
        deduped = deduped[:max_frames]

    keyframes: list[Keyframe] = []
    for idx, (raw_path, pts) in enumerate(deduped):
        final_path = out_dir / f"frame_{idx:04d}.jpg"
        with Image.open(raw_path) as img:
            rgb = img.convert("RGB")
            w, h = rgb.size
            long_side = max(w, h)
            if long_side > max_long_side:
                scale = max_long_side / float(long_side)
                new_size = (max(1, int(math.floor(w * scale))), max(1, int(math.floor(h * scale))))
                rgb = rgb.resize(new_size, Image.Resampling.LANCZOS)
            rgb.save(final_path, format="JPEG", quality=82, optimize=True)
            fw, fh = rgb.size
        keyframes.append(
            Keyframe(index=idx, path=str(final_path), pts_sec=pts, width=fw, height=fh)
        )

    for old in raw_dir.glob("raw_*.jpg"):
        old.unlink()
    try:
        raw_dir.rmdir()
    except OSError:
        pass

    return keyframes


def prepare_media(
    meta: VideoMeta,
    video_path: Path,
    work_dir: Path,
    cache: StageCache,
    keep_video: bool = False,
    force_refresh: bool = False,
    max_chunk_sec: int = 180,
    max_chunk_bytes: int = 7_000_000,
    max_frames: int = 150,
) -> MediaManifest:
    """Extract audio chunks and deduplicated keyframes, caching the manifest and optionally deleting raw MP4."""
    scope = cache_scope_id(meta.bvid, meta.page)
    cache_key = compute_cache_key(
        {
            "stage": "02_media",
            "bvid": meta.bvid,
            "page": meta.page,
            "cid": meta.cid,
            "max_chunk_sec": max_chunk_sec,
            "max_chunk_bytes": max_chunk_bytes,
            "max_frames": max_frames,
        }
    )
    if not force_refresh:
        cached = cache.load(scope, "02_media", cache_key, MediaManifest)
        if cached is not None:
            all_exist = all(Path(c.path).exists() for c in cached.audio_chunks) and all(
                Path(f.path).exists() for f in cached.keyframes
            )
            if all_exist:
                return cached

    work_dir.mkdir(parents=True, exist_ok=True)
    audio_chunks = extract_audio_chunks(
        video_path,
        work_dir / "audio",
        max_chunk_sec=max_chunk_sec,
        max_chunk_bytes=max_chunk_bytes,
    )
    keyframes = extract_keyframes(
        video_path,
        work_dir / "frames",
        max_frames=max_frames,
    )

    video_deleted = False
    if not keep_video and video_path.exists():
        video_path.unlink()
        video_deleted = True

    manifest = MediaManifest(
        bvid=meta.bvid,
        audio_chunks=audio_chunks,
        keyframes=keyframes,
        video_deleted=video_deleted,
    )
    cache.save(scope, "02_media", cache_key, manifest)
    return manifest
