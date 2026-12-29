from pathlib import Path
import subprocess

from PIL import Image

from bili_foodie.cache import StageCache
from bili_foodie.media import extract_audio_chunks, extract_keyframes, prepare_media
from bili_foodie.models import VideoMeta


def _make_synthetic_video(dest: Path) -> Path:
    """Create a real 8-second MP4 with a sharp scene change at t=4s and sine audio."""
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=1280x720:d=4:r=10",
        "-f",
        "lavfi",
        "-i",
        "testsrc=s=1280x720:d=4:r=10",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=8:sample_rate=16000",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-map",
        "2:a",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(dest),
    ]
    subprocess.run(cmd, check=True, capture_output=True)
    return dest


def test_extract_audio_chunks_respects_duration_and_byte_cap(tmp_path: Path) -> None:
    video = _make_synthetic_video(tmp_path / "sample.mp4")
    chunks = extract_audio_chunks(video, tmp_path / "audio", max_chunk_sec=3, max_chunk_bytes=50_000)
    assert len(chunks) >= 3
    assert chunks[0].start_sec == 0.0
    for c in chunks:
        p = Path(c.path)
        assert p.exists()
        assert c.size_bytes == p.stat().st_size
        assert c.size_bytes > 0
        assert c.size_bytes <= 50_000
        assert c.end_sec > c.start_sec


def test_extract_keyframes_dedupes_resizes_and_records_pts(tmp_path: Path) -> None:
    video = _make_synthetic_video(tmp_path / "sample.mp4")
    frames = extract_keyframes(
        video,
        tmp_path / "frames",
        interval_sec=1.0,
        scene_threshold=0.25,
        phash_cutoff=6,
        max_frames=10,
        max_long_side=640,
    )
    # 4 seconds of solid red should collapse via pHash dedupe, leaving far fewer than 8 frames
    assert 2 <= len(frames) <= 10
    pts_list = [f.pts_sec for f in frames]
    assert pts_list == sorted(pts_list)
    for f in frames:
        p = Path(f.path)
        assert p.exists()
        with Image.open(p) as img:
            assert max(img.size) <= 640
            assert f.width == img.width and f.height == img.height


def test_prepare_media_deletes_mp4_unless_keep_video(tmp_path: Path) -> None:
    cache = StageCache(tmp_path / "cache")
    meta = VideoMeta(bvid="BV1mediaTest1", aid=1, cid=1, title="Test", duration_sec=8)

    video1 = _make_synthetic_video(tmp_path / "v1.mp4")
    manifest1 = prepare_media(meta, video1, tmp_path / "work1", cache, keep_video=False, force_refresh=True)
    assert not video1.exists()
    assert manifest1.video_deleted is True
    assert len(manifest1.audio_chunks) >= 1
    assert len(manifest1.keyframes) >= 2

    video2 = _make_synthetic_video(tmp_path / "v2.mp4")
    manifest2 = prepare_media(meta, video2, tmp_path / "work2", cache, keep_video=True, force_refresh=True)
    assert video2.exists()
    assert manifest2.video_deleted is False
