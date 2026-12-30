"""CLI entrypoint for bili-foodie (`doctor` and `analyze`)."""

from __future__ import annotations

import argparse
import shutil
import sys
import time
from pathlib import Path
from typing import Literal

from bili_foodie.amap_client import AmapClient, AmapError
from bili_foodie.cache import StageCache, cache_scope_id
from bili_foodie.config import Settings
from bili_foodie.enrich import BailianSearchDianpingEnricher, enrich_stores
from bili_foodie.extract import extract_stores
from bili_foodie.ingest import BilibiliIngestError, ingest_video, parse_bilibili_url
from bili_foodie.media import prepare_media
from bili_foodie.merge import merge_video_results
from bili_foodie.models import (
    EnrichmentResult,
    ExtractionResult,
    MediaManifest,
    RoutingResult,
    UsageStats,
    VideoMeta,
)
from bili_foodie.qwen_client import BailianClient
from bili_foodie.render import render_report_html
from bili_foodie.routing import build_routing_matrices, estimate_amap_call_count

_STAGES = ("ingest", "media", "extract", "enrich", "route", "render")


def _parse_transit_neighbors(raw: str) -> int | Literal["all"]:
    text = raw.strip().lower()
    if text == "all":
        return "all"
    val = int(text)
    if val < 1:
        raise argparse.ArgumentTypeError("--transit-neighbors must be 'all' or a positive integer")
    return val


def _run_doctor(settings: Settings) -> int:
    ok = True
    print("=== bili-foodie doctor ===")

    ffmpeg_path = shutil.which("ffmpeg")
    print(f"[{'OK' if ffmpeg_path else 'FAIL'}] ffmpeg: {ffmpeg_path or 'not found on PATH'}")
    if not ffmpeg_path:
        ok = False

    ytdlp_path = shutil.which("yt-dlp") or (
        str(Path(sys.executable).parent / "yt-dlp") if (Path(sys.executable).parent / "yt-dlp").exists() else None
    )
    print(f"[{'OK' if ytdlp_path else 'FAIL'}] yt-dlp: {ytdlp_path or 'not found'}")
    if not ytdlp_path:
        ok = False

    if not settings.dashscope_api_key:
        print("[FAIL] DASHSCOPE_API_KEY: missing (set in environment or .env)")
        ok = False
    else:
        try:
            bailian = BailianClient(settings)
            probes = bailian.probe_models()
            for k, v in probes.items():
                print(f"[OK] Bailian {k}: {v}")
        except Exception as exc:
            print(f"[FAIL] Bailian probe ({settings.dashscope_base_url}): {exc}")
            ok = False

    if not settings.amap_api_key:
        print("[FAIL] AMAP_API_KEY: missing (register a free Amap Web服务 key at https://lbs.amap.com/)")
        ok = False
    else:
        amap = None
        try:
            amap = AmapClient(api_key=settings.amap_api_key, qps=settings.amap_qps)
            amap.probe_key()
            print("[OK] Amap Web服务 API key verified")
        except AmapError as exc:
            print(f"[FAIL] Amap Web服务 probe: {exc}")
            ok = False
        finally:
            if amap is not None:
                amap.close()

    return 0 if ok else 1


def _run_single_video_to_enrichment(
    url: str,
    start_idx: int,
    args: argparse.Namespace,
    settings: Settings,
    cache: StageCache,
    bailian_holder: list[BailianClient | None],
    amap_holder: list[AmapClient | None],
    timings: dict[str, float],
) -> tuple[VideoMeta, EnrichmentResult, str, UsageStats]:
    """Run Stages 1..4 (or load from cache according to start_idx) for one video URL."""
    usage = UsageStats()
    bvid: str | None = None
    scope: str | None = None
    requested_page = 1

    if start_idx > 0:
        ref = parse_bilibili_url(url)
        bvid = ref.bvid
        requested_page = ref.page
        if not bvid:
            raise ValueError("--from-stage > ingest requires a BV ID or URL containing a BV ID.")
        scope = cache_scope_id(bvid, requested_page)

    video_path: Path | None = None
    manifest: MediaManifest | None = None
    extraction: ExtractionResult | None = None

    # Stage 1: Ingest
    if start_idx <= 0:
        t0 = time.monotonic()
        meta, video_path = ingest_video(
            url,
            settings=settings,
            cache=cache,
            force_refresh=args.force_refresh,
            download=True,
        )
        bvid = meta.bvid
        scope = cache_scope_id(meta.bvid, meta.page)
        timings["ingest"] = timings.get("ingest", 0.0) + (time.monotonic() - t0)
        print(f"[1/6 Ingest] {meta.bvid} (p={meta.page}) — {meta.title} ({meta.duration_sec}s)")
    else:
        assert bvid is not None and scope is not None
        meta = cache.load_any_key(scope, "01_meta", VideoMeta)
        if meta is None or meta.page != requested_page:
            raise LookupError(
                f"No cached 01_meta found for {bvid} (p={requested_page}). Run from --from-stage ingest first."
            )

    assert meta is not None and bvid is not None and scope is not None

    # Stage 2: Media Prep
    if start_idx <= 1:
        t0 = time.monotonic()
        if video_path is None or not video_path.exists():
            meta, video_path = ingest_video(url, settings=settings, cache=cache, download=True)
        assert video_path is not None
        manifest = prepare_media(
            meta=meta,
            video_path=video_path,
            work_dir=cache.video_dir(scope) / "media",
            cache=cache,
            keep_video=args.keep_video,
            force_refresh=args.force_refresh,
        )
        timings["media"] = timings.get("media", 0.0) + (time.monotonic() - t0)
        print(
            f"[2/6 Media] {meta.bvid}: {len(manifest.audio_chunks)} audio chunks, "
            f"{len(manifest.keyframes)} deduplicated keyframes"
        )
    elif start_idx == 2:
        manifest = cache.load_any_key(scope, "02_media", MediaManifest)
        if manifest is None:
            raise LookupError(f"No cached 02_media found for {scope}.")

    # Stage 3: Multimodal Extraction
    if start_idx <= 2:
        assert manifest is not None
        t0 = time.monotonic()
        if bailian_holder[0] is None:
            bailian_holder[0] = BailianClient(settings)
        extraction, usage3 = extract_stores(
            meta=meta,
            manifest=manifest,
            client=bailian_holder[0],
            settings=settings,
            cache=cache,
            force_refresh=args.force_refresh,
        )
        usage = usage.add(usage3)
        timings["extract"] = timings.get("extract", 0.0) + (time.monotonic() - t0)
        print(
            f"[3/6 Extract] {meta.bvid}: {len(extraction.stores)} visited stores "
            f"(primary city: {extraction.primary_city or 'unknown'})"
        )
    elif start_idx == 3:
        extraction = cache.load_any_key(scope, "03_extracted", ExtractionResult)
        if extraction is None:
            raise LookupError(f"No cached 03_extracted found for {scope}.")

    # Stage 4: Enrichment
    if start_idx <= 3:
        assert extraction is not None
        if not settings.amap_api_key:
            raise ValueError("AMAP_API_KEY is required for Stage 4/5. Run `bili-foodie doctor`.")
        t0 = time.monotonic()
        if amap_holder[0] is None:
            amap_holder[0] = AmapClient(api_key=settings.amap_api_key, qps=settings.amap_qps)
        enrichers = []
        if not args.skip_dianping_search:
            if bailian_holder[0] is None:
                bailian_holder[0] = BailianClient(settings)
            enrichers.append(BailianSearchDianpingEnricher(bailian_holder[0], model=settings.qwen_search_model))
        enrichment, usage4 = enrich_stores(
            meta=meta,
            extraction=extraction,
            amap=amap_holder[0],
            enrichers=enrichers,
            cache=cache,
            force_refresh=args.force_refresh,
        )
        usage = usage.add(usage4)
        timings["enrich"] = timings.get("enrich", 0.0) + (time.monotonic() - t0)
        print(
            f"[4/6 Enrich] {meta.bvid}: Mapped {len(enrichment.mapped_stores)}/{enrichment.total_extracted} stores "
            f"({len(enrichment.unmapped_stores)} unmapped)"
        )
    else:
        enrichment = cache.load_any_key(scope, "04_enriched", EnrichmentResult)
        if enrichment is None:
            raise LookupError(f"No cached 04_enriched found for {scope}.")

    return meta, enrichment, scope, usage


def _run_analyze(args: argparse.Namespace, settings: Settings) -> int:
    cache = StageCache(settings.cache_dir)
    start_idx = _STAGES.index(args.from_stage)
    timings: dict[str, float] = {}
    total_usage = UsageStats()

    bailian_holder: list[BailianClient | None] = [None]
    amap_holder: list[AmapClient | None] = [None]

    try:
        per_video: list[tuple[VideoMeta, EnrichmentResult]] = []
        scopes: list[str] = []
        for url in args.urls:
            v_meta, v_enr, v_scope, v_usage = _run_single_video_to_enrichment(
                url=url,
                start_idx=start_idx,
                args=args,
                settings=settings,
                cache=cache,
                bailian_holder=bailian_holder,
                amap_holder=amap_holder,
                timings=timings,
            )
            per_video.append((v_meta, v_enr))
            scopes.append(v_scope)
            total_usage = total_usage.add(v_usage)

        if len(per_video) == 1:
            meta, enrichment = per_video[0]
            scope = scopes[0]
        else:
            meta, enrichment = merge_video_results(per_video)
            scope = "__".join(scopes)
            print(
                f"[Merge] Combined {len(per_video)} videos -> "
                f"{len(enrichment.mapped_stores)} unique mapped stores, "
                f"{len(enrichment.unmapped_stores)} unmapped"
            )

        # Stage 5: Multi-mode Routing Matrices
        if start_idx <= 4:
            if amap_holder[0] is None:
                if not settings.amap_api_key:
                    print("ERROR: AMAP_API_KEY is required for Stage 5.", file=sys.stderr)
                    return 2
                amap_holder[0] = AmapClient(api_key=settings.amap_api_key, qps=settings.amap_qps)
            est = estimate_amap_call_count(len(enrichment.mapped_stores), args.transit_neighbors)
            print(
                f"[5/6 Route] Estimated Amap calls (uncached): driving={est['driving']}, "
                f"walking={est['walking']}, transit<={est['transit_max']} (total<={est['total_max']})"
            )
            t0 = time.monotonic()
            routing = build_routing_matrices(
                bvid=meta.bvid,
                enrichment=enrichment,
                amap=amap_holder[0],
                cache=cache,
                transit_neighbors=args.transit_neighbors,
                transit_time=args.transit_time,
                force_refresh=args.force_refresh,
                cache_id=scope,
            )
            total_usage = total_usage.add(UsageStats(amap_calls=routing.amap_calls_made))
            timings["route"] = time.monotonic() - t0
            mode_status = ", ".join(
                f"{k}={'ok' if v.available else 'unavailable'}" for k, v in routing.modes.items()
            )
            print(f"[5/6 Route] Matrices ready ({mode_status})")
        else:
            routing = cache.load_any_key(scope, "05_matrices", RoutingResult)
            if routing is None:
                print(f"ERROR: No cached 05_matrices found for {scope}.", file=sys.stderr)
                return 2

        # Stage 6: Interactive HTML Render
        t0 = time.monotonic()
        output_path = Path(args.output) if args.output else Path(f"{scope}_route.html")
        render_report_html(
            meta=meta,
            enrichment=enrichment,
            routing=routing,
            default_mode=args.default_mode,
            output_path=output_path,
        )
        timings["render"] = time.monotonic() - t0
        print(f"[6/6 Render] Wrote interactive HTML map -> {output_path.resolve()}")

        # Per-stage latency & API cost summary
        timing_str = ", ".join(f"{k}={v:.2f}s" for k, v in timings.items())
        print(
            f"Summary: llm_calls={total_usage.llm_calls}, tokens={total_usage.total_tokens}, "
            f"amap_calls={total_usage.amap_calls} | timings: {timing_str}"
        )
        return 0
    except (ValueError, LookupError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except (BilibiliIngestError, AmapError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        if amap_holder[0] is not None:
            amap_holder[0].close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bili-foodie",
        description="Analyze Bilibili foodie vlogs and generate an interactive route-planning HTML map.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="Validate ffmpeg, yt-dlp, Bailian models, and Amap Web服务 API key.")

    an = sub.add_parser("analyze", help="Analyze one or more Bilibili foodie vlog URLs or BV IDs.")
    an.add_argument("urls", nargs="+", help="One or more Bilibili video URLs (BV/av/b23.tv/?p=N) or BV IDs.")
    an.add_argument("-o", "--output", default=None, help="Output standalone HTML file path.")
    an.add_argument(
        "--default-mode",
        choices=("driving", "walking", "transit"),
        default="transit",
        help="Default active travel mode in the HTML report.",
    )
    an.add_argument(
        "--transit-neighbors",
        type=_parse_transit_neighbors,
        default=8,
        help="Directed k-nearest neighbors for transit matrix when N>12, or 'all' for full pairwise.",
    )
    an.add_argument(
        "--transit-time",
        default="12:00",
        help="CST daytime query time (HH:MM) for Amap public transit routing (default: 12:00).",
    )
    an.add_argument(
        "--from-stage",
        choices=_STAGES,
        default="ingest",
        help="Resume pipeline starting from a specific stage using cached artifacts.",
    )
    an.add_argument("--keep-video", action="store_true", help="Keep downloaded raw MP4 after Stage 2.")
    an.add_argument("--force-refresh", action="store_true", help="Ignore stage caches and recompute.")
    an.add_argument(
        "--skip-dianping-search",
        action="store_true",
        help="Skip Bailian web-search Dianping enrichment (use Amap POI fields only).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env()
    if args.command == "doctor":
        return _run_doctor(settings)
    if args.command == "analyze":
        return _run_analyze(args, settings)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
