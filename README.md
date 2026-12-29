# Bilibili Foodie Vlog Analyzer (`bili-foodie`)

Turn any Bilibili foodie vlog into a verified list of visited restaurants/stalls with Dianping-style details (rating, average price, business hours, top dishes) and a **single self-contained interactive HTML map** supporting **driving, walking, and public transit** route optimization plus instant in-browser subset re-routing.

## Quick Setup

```bash
bash /home/antigravity/env-setup.sh
```

Copy `.env.example` to `.env`, fill in your keys, and protect the file permissions:

```bash
cp .env.example .env
chmod 600 .env
```

Required environment variables:
- `DASHSCOPE_API_KEY`: Alibaba Cloud Bailian (Model Studio) API key. Set `DASHSCOPE_BASE_URL` if using International (`https://dashscope-intl.aliyuncs.com/compatible-mode/v1`) or a workspace-specific domain instead of the default Beijing endpoint.
- `AMAP_API_KEY`: Amap (高德开放平台) **`Web服务`** platform key (note: Web JS API keys fail with `10009 USERKEY_PLAT_NOMATCH`).
- Optional: `BILIBILI_COOKIE` (`SESSDATA`) for 1080p video streams (sharper storefront signage) and Bilibili CC/AI subtitles.

## Verify Keys & Tools

```bash
bili-foodie doctor
```

## Analyze a Video

```bash
bili-foodie analyze "https://www.bilibili.com/video/BV1tkJU6qEvU/" -o nanjing_food_map.html
```

Useful flags:
- `--default-mode transit|driving|walking` — initial active travel mode in the HTML report (all three are switchable in-browser).
- `--transit-neighbors 8|all` — directed kNN cap for >12 stops (default `8` with mirrored/calibrated fallback + iterative route-leg exactification).
- `--transit-time 12:00` — daytime CST query time for public transit routing.
- `--from-stage ingest|media|extract|enrich|route|render` — resume from cached stage JSON without re-spending API calls.
- `--keep-video` — keep the downloaded raw MP4 after Stage 2 (deleted by default).
- `--force-refresh` — bypass stage caches.

## Notes

- **Map tiles:** The generated HTML inlines Leaflet JS/CSS (zero CDN dependency) and defaults to Amap standard web tiles (`webrd0{1-4}.is.autonavi.com`, GCJ-02 native) with a Carto WGS-84 alternate layer and an offline canvas fallback. Note that direct Amap tile URL usage is intended for personal local viewing and may be subject to Amap's Terms of Service for commercial/public deployments.
- **Dianping enrichment:** Because automated requests to `dianping.com` from cloud IPs trigger `verify.meituan.com` anti-bot verification, this tool combines Amap POI business metadata with Alibaba Cloud Bailian web search (`enable_search: true`) and provides direct Dianping search links on every card (comments are omitted).
