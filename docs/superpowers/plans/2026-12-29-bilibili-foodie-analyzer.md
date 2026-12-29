# Bilibili Foodie Vlog Analyzer Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the `bili-foodie` Python CLI tool and repeatable `/home/antigravity/env-setup.sh` environment setup that analyzes any public Bilibili foodie vlog (metadata, speech, captions, storefront signage), enriches stores with Amap WebService POIs and Bailian search-grounded Dianping details, computes driving/walking/public-transit matrices, and generates a single self-contained interactive HTML map with in-browser subset re-routing.

**Architecture:** A 6-stage cached Python package (`src/bili_foodie/`) under `/home/antigravity/bilibili-foodie-analyzer/` where each stage (`ingest` → `media` → `extract` → `enrich` → `routing` → `render`) persists versioned JSON into `cache/<bvid>/`. Alibaba Cloud Bailian (OpenAI-compatible SDK) handles streaming audio extraction, batched keyframe signage vision, canonical fusion, and web-search Dianping enrichment; Amap WebService API handles Chinese POI resolution plus driving, walking, and daytime CST public-transit matrices; an identical directed TSP solver runs in Python (for iterative transit-leg exactification) and inlined browser JS (single source of truth on page load and subset re-routing) inside an XSS-hardened, Leaflet-inlined standalone HTML file.

**Tech Stack:** Python 3.12, `pydantic>=2`, `httpx`, `openai`, `yt-dlp`, `ffmpeg`, `Pillow`, `imagehash`, `Jinja2`, `python-dotenv`, `pytest`, Node.js 22 (for testing the browser JS TSP solver), inlined Leaflet 1.9.x JS/CSS.

**Spec:** `/home/antigravity/docs/superpowers/specs/2026-12-29-bilibili-foodie-analyzer-design.md`

## Global Constraints

- Workspace path: `/home/antigravity/bilibili-foodie-analyzer/`; repeatable setup script at `/home/antigravity/env-setup.sh` (`set -euo pipefail`, idempotent across repeated runs, no hardcoded secrets).
- Python 3.12 + Node.js 22 preinstalled on Ubuntu 24.04 CPU-only VM; install `ffmpeg` via `apt-get` and upgrade `yt-dlp` via `pip install -U yt-dlp`.
- Secrets strictly from environment / `.env` (`.env` gitignored; `chmod 600` documented); redact `key=` from all logs and cached request URLs; never embed API keys in generated HTML.
- Bailian defaults: `DASHSCOPE_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1` (overridable for intl/workspace domains); `QWEN_AUDIO_MODEL=qwen3.8-omni-flash` (MUST use `stream=True`); `QWEN_VISION_MODEL=qwen3.8-flash` (`enable_thinking=False`); `QWEN_SEARCH_MODEL=qwen3.8-flash` (`enable_search=True`, `enable_thinking=False`, `search_options={"enable_source": True}`).
- Amap WebService (`AMAP_API_KEY`): single shared token bucket (`burst=1`, default `AMAP_QPS=2.5`); retry ONLY on infocodes `10021`/`10019`/`10020`; fail fast on `10001`, `10009` (`USERKEY_PLAT_NOMATCH`), `10003`/`10044`; `v3/distance` walking `type=3` caps at ≤5 km; `v3/direction/transit/integrated` MUST pass explicit daytime CST `date`/`time` (default next weekday `12:00`), `nightflag=0`, and `cityd` when cross-city.
- Dianping comments/reviews are excluded; no anti-bot or `verify.meituan.com` bypassing.
- HTML output must inline Leaflet JS/CSS (zero runtime CDN dependency), default to Amap GCJ-02 tiles with Carto WGS-84 alternate layer + offline canvas fallback, use Jinja autoescape + JSON `<`/`>`/`&`/U+2028/U+2029 escaping + `textContent`-only DOM rendering + allowlisted programmatically built URLs (`bilibili.com`, `uri.amap.com`, `dianping.com`, `m.dianping.com`).
- Exact directed Held-Karp DP cutoff is `<= 13` stops; directed-safe local search above `13`; tie-breaking is lexicographic `(duration_sec, distance_m)`.

## Review Focus

1. **Zero or single mapped store (or all stores unmapped):** Pipeline must skip pairwise matrix/TSP calls cleanly and still render a valid interactive HTML showing mapped pins (if 1) and the Unmapped list without crashing JS or Python. *(Pinned in Task 6 & Task 7)*
2. **Co-located stalls sharing identical coordinates (food street / market):** A `0 m` walking distance between distinct stores at identical coordinates must NOT be misclassified as an Amap >5 km error fallback, and Leaflet markers must spiderfy/offset so every stall stays clickable. *(Pinned in Task 6 & Task 7)*
3. **Untrusted vlog/LLM XSS & unsafe URL payloads:** Store names, titles, or dishes containing `</script><img src=x onerror=alert(1)>` or `javascript:alert(1)` must be escaped in embedded JSON, never passed to `innerHTML`, and rejected by programmatic URL builders. *(Pinned in Task 5 & Task 7)*
4. **Multi-part Bilibili URLs (`?p=N`) & noisy `enable_search` JSON:** `?p=3` must propagate into `https://www.bilibili.com/video/<bvid>?p=3&t=<sec>`, and markdown-fenced or prose-wrapped JSON from Bailian `enable_search` must parse reliably without crashing enrichment. *(Pinned in Task 2 & Task 4)*
5. **Asymmetric directed matrices & partial mode quota failure:** On random asymmetric matrices (`d[i][j] != d[j][i]`), Python and Node JS solvers must return exact recomputed directed costs (no symmetric 2-opt bug), and if transit fails due to quota exhaustion, the HTML must disable the Transit button with a tooltip while Driving and Walking remain fully interactive. *(Pinned in Task 6 & Task 7)*

---

## File Map

```text
/home/antigravity/env-setup.sh
/home/antigravity/bilibili-foodie-analyzer/
├── pyproject.toml
├── .gitignore
├── .env.example
├── README.md
├── src/bili_foodie/
│   ├── __init__.py
│   ├── config.py              # Settings from env/.env, URL/model/QPS defaults
│   ├── models.py              # Pydantic schemas across all 6 stages + Amap [] coercers
│   ├── cache.py               # Versioned per-stage & per-pair disk JSON cache
│   ├── ingest.py              # Stage 1: URL/b23/av/p parser, Bilibili API, yt-dlp download
│   ├── media.py               # Stage 2: ffmpeg 32kbps MP3 chunking + scene∪interval pHash keyframes
│   ├── qwen_client.py         # Bailian OpenAI-compatible wrapper (streaming Omni, vision, search, JSON extract)
│   ├── extract.py             # Stage 3: audio + vision signage + fusion/dedup/timestamps
│   ├── geo.py                 # Iterative GCJ-02 <-> WGS-84 (<1m), out_of_china, Haversine
│   ├── amap_client.py         # Shared burst=1 token-bucket Amap client, error classification, key redaction
│   ├── enrich.py              # Stage 4: Amap POI + branch disambiguation + StoreEnricher + Bailian Dianping + URLs
│   ├── tsp.py                 # Directed Held-Karp (<=13) & directed-safe NN+Or-opt/2-opt (>13)
│   ├── routing.py             # Stage 5: driving/walking/transit matrices, calibration, iterative exactification
│   ├── render.py              # Stage 6: XSS-safe Jinja HTML renderer + inlined Leaflet/JS assets
│   ├── cli.py                 # `bili-foodie doctor` & `bili-foodie analyze` + cost/latency report
│   ├── assets/
│   │   ├── leaflet.js         # Vendored Leaflet 1.9.x JS (downloaded during setup, committed)
│   │   ├── leaflet.css        # Vendored Leaflet 1.9.x CSS
│   │   └── tsp.js             # Browser directed TSP solver (tested under Node against shared vectors)
│   └── templates/
│       └── report.html.j2     # Self-contained interactive HTML template
└── tests/
    ├── fixtures/
    │   └── tsp_vectors.json   # Shared directed/asymmetric TSP test vectors for Python & Node
    ├── test_config_models_cache.py
    ├── test_ingest.py
    ├── test_media.py
    ├── test_extract.py
    ├── test_geo_amap_enrich.py
    ├── test_tsp_routing.py
    ├── test_tsp_js.py
    ├── test_render.py
    └── test_cli_e2e.py
```

---

### Task 1: Project Scaffolding, Environment Setup Script, Core Config, Models & Versioned Cache

**Files:**
- Create: `/home/antigravity/env-setup.sh`
- Create: `/home/antigravity/bilibili-foodie-analyzer/pyproject.toml`
- Create: `/home/antigravity/bilibili-foodie-analyzer/.gitignore`
- Create: `/home/antigravity/bilibili-foodie-analyzer/.env.example`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/__init__.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/config.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/models.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/cache.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_config_models_cache.py`

**Interfaces:**
- Consumes: None (foundation task).
- Produces:
  - `Settings` (in `config.py`): `Settings.from_env(env_file: Path | None = None) -> Settings` with fields `dashscope_api_key: str | None`, `dashscope_base_url: str`, `qwen_audio_model: str`, `qwen_vision_model: str`, `qwen_search_model: str`, `amap_api_key: str | None`, `amap_qps: float`, `bilibili_cookie: str | None`, `cache_dir: Path`, `prompt_version: str`.
  - Core Pydantic models (in `models.py`): `VideoMeta`, `AudioChunk`, `Keyframe`, `MediaManifest`, `RawMention`, `ExtractedStore`, `ExtractionResult`, `FieldSource`, `CandidatePOI`, `EnrichedStore`, `EnrichmentResult`, `MatrixEdge`, `ModeMatrix`, `RoutingResult`, `UsageStats`, `coerce_amap_str(value: Any) -> str | None`.
  - `StageCache` (in `cache.py`): `load(bvid: str, stage: str, cache_key: str, model_cls: type[T]) -> T | None`, `save(bvid: str, stage: str, cache_key: str, data: BaseModel) -> Path`, `load_pair(key: str) -> dict | None`, `save_pair(key: str, value: dict) -> None`, `compute_cache_key(parts: dict[str, Any]) -> str`.

- [ ] **Step 1: Initialize repo scaffolding and `/home/antigravity/env-setup.sh`**

Create `/home/antigravity/bilibili-foodie-analyzer/` with `git init`, `.gitignore` (`.env`, `cache/`, `.venv/`, `__pycache__/`, `*.mp4`, `*.html`), `.env.example` (documenting all env vars + `chmod 600 .env` note), and `pyproject.toml` (Python `>=3.12`, dependencies: `pydantic>=2.7`, `httpx>=0.27`, `openai>=1.50`, `yt-dlp`, `Pillow>=10.0`, `imagehash>=4.3`, `Jinja2>=3.1`, `python-dotenv>=1.0`; dev dependency: `pytest>=8.0`; console script `bili-foodie = "bili_foodie.cli:main"`).
Write `/home/antigravity/env-setup.sh` (`set -euo pipefail`) to: check `sudo apt-get` and install `ffmpeg` non-interactively if missing; create/reuse `/home/antigravity/bilibili-foodie-analyzer/.venv`; install/upgrade `yt-dlp` (`pip install -U yt-dlp`); install the package editable with dev deps (`pip install -e ".[dev]"`); strip `~/.bashrc` non-interactive early-return guard and idempotently append venv `PATH`; print versions of `python`, `ffmpeg`, `yt-dlp`, `node`, and `pytest`.

- [ ] **Step 2: Run `/home/antigravity/env-setup.sh` twice to verify installation and idempotency**

Run: `bash /home/antigravity/env-setup.sh && bash /home/antigravity/env-setup.sh`
Expected: Exit code 0 on both runs, printing tool versions and no duplicate `~/.bashrc` `PATH` lines.

- [ ] **Step 3: Write failing tests for config, models (including Amap `[]` coercer), and versioned cache**

Create `tests/test_config_models_cache.py` testing:
- `test_settings_defaults_and_env_override`: defaults `dashscope_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"`, `qwen_audio_model == "qwen3.8-omni-flash"`, `qwen_vision_model == "qwen3.8-flash"`, `qwen_search_model == "qwen3.8-flash"`, `amap_qps == 2.5`; honors env overrides.
- `test_coerce_amap_str_handles_empty_lists_and_whitespace`: `coerce_amap_str([]) is None`, `coerce_amap_str(["  "]) is None`, `coerce_amap_str("4.7") == "4.7"`.
- `test_stage_cache_invalidates_on_key_change`: saving `VideoMeta` with key A loads cleanly on key A, returns `None` on key B (e.g. different model or transit time), and `save_pair`/`load_pair` round-trips JSON.

- [ ] **Step 4: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_config_models_cache.py -v`
Expected: FAIL (`ModuleNotFoundError` / `ImportError`).

- [ ] **Step 5: Implement `config.py`, `models.py`, and `cache.py`**

Implement the exact signatures listed in **Interfaces** above. Keep all models strictly typed with Pydantic v2 (`model_dump(mode="json")` / `model_validate`), including `branch_confidence: Literal["high", "medium", "low"]`, `estimated: bool`, `estimate_kind: Literal["exact", "mirrored", "calibrated", "haversine"]`, and `field_sources: dict[str, FieldSource]` on `EnrichedStore`.

- [ ] **Step 6: Run tests to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_config_models_cache.py -v`
Expected: 3 passed.

- [ ] **Step 7: Commit**

```bash
git add .gitignore .env.example pyproject.toml src/ tests/
git commit -m "feat: scaffold project, core config, Pydantic schemas, and versioned cache"
```

---

### Task 2: Bilibili URL Parser, Metadata & Video Ingestion

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/ingest.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_ingest.py`

**Interfaces:**
- Consumes: `VideoMeta`, `Settings`, `StageCache` (Task 1).
- Produces:
  - `ParsedBiliRef` dataclass: `bvid: str | None`, `aid: int | None`, `page: int` (1-indexed, default `1`).
  - `parse_bilibili_url(url_or_id: str, client: httpx.Client | None = None) -> ParsedBiliRef` (handles raw `BV...`, `av12345`, `bilibili.com/video/BV...?p=3`, and follows `b23.tv` redirects).
  - `build_bilibili_jump_url(bvid: str, seconds: int, page: int = 1) -> str` (emits `?t=<sec>` when `page == 1`, `?p=<page>&t=<sec>` when `page > 1`).
  - `BilibiliIngestError(RuntimeError)` with clear messages for HTTP 412 risk control, mainland-only region block, and missing/private videos.
  - `ingest_video(url_or_id: str, settings: Settings, cache: StageCache, force_refresh: bool = False, download: bool = True, http_client: httpx.Client | None = None) -> tuple[VideoMeta, Path | None]`.

- [ ] **Step 1: Write failing tests in `tests/test_ingest.py`**

Include tests:
- `test_parse_bilibili_url_variants`: bare `BV1tkJU6qEvU`, full URL with tracking params, `av117446065325732`, multi-part `?p=3`, and mocked `b23.tv` HTTP 302 redirect resolving to `BV...` + `p=2`.
- `test_build_bilibili_jump_url_multipart`: verifies `page=1, seconds=95` -> `https://www.bilibili.com/video/BV1tkJU6qEvU?t=95` and `page=3, seconds=95` -> `https://www.bilibili.com/video/BV1tkJU6qEvU?p=3&t=95`.
- `test_ingest_parses_view_api_and_handles_412_and_region_block`: mocked `api.bilibili.com/x/web-interface/view` extracts `bvid`, `cid`, `title`, `desc`, `duration`, `owner`, `page`, optional `subtitles`; HTTP 412 raises `BilibiliIngestError` mentioning risk-control/cookie; region-blocked `code=-10403` raises `BilibiliIngestError` mentioning mainland-only.
- `test_ingest_warns_when_unauth_quality_capped_at_480p`: verifies `quality_note` records resolution cap when unauthenticated without crashing.

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_ingest.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `src/bili_foodie/ingest.py`**

Implement URL parsing (`BV`/`av`/`b23.tv`/`?p=N`), `api.bilibili.com/x/web-interface/view` metadata fetch, optional CC/AI subtitle fetch when `settings.bilibili_cookie` is present, and video download preferring 720p+ MP4 via `yt-dlp` (with Bilibili `playurl` fallback and proper `Referer`/`User-Agent` headers; attach `Cookie: SESSDATA=...` only when configured).

- [ ] **Step 4: Run test to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_ingest.py -v`
Expected: 4 passed.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/ingest.py tests/test_ingest.py
git commit -m "feat: add Bilibili URL parser, metadata fetcher, and video downloader"
```

---

### Task 3: Media Preprocessing (`ffmpeg` Audio Chunking & Deduplicated Keyframes)

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/media.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_media.py`

**Interfaces:**
- Consumes: `AudioChunk`, `Keyframe`, `MediaManifest`, `VideoMeta`, `StageCache` (Task 1).
- Produces:
  - `extract_audio_chunks(video_path: Path, out_dir: Path, max_chunk_sec: int = 180, max_chunk_bytes: int = 7_000_000) -> list[AudioChunk]` (produces 16 kHz mono 32 kbps MP3 chunks; splits further if any chunk exceeds `max_chunk_bytes`, recording exact `start_sec` and `end_sec`).
  - `extract_keyframes(video_path: Path, out_dir: Path, interval_sec: float = 2.5, scene_threshold: float = 0.30, phash_cutoff: int = 6, max_frames: int = 150, max_long_side: int = 960) -> list[Keyframe]` (extracts `scene-change ∪ fixed interval` with exact `pts_sec` via `ffmpeg showinfo`, deduplicates near-identical frames with perceptual hash `imagehash.phash`, uniformly subsamples if still above `max_frames`, resizes long side `<= max_long_side`).
  - `prepare_media(meta: VideoMeta, video_path: Path, work_dir: Path, cache: StageCache, keep_video: bool = False, force_refresh: bool = False) -> MediaManifest` (deletes `video_path` after extraction succeeds unless `keep_video=True`).

- [ ] **Step 1: Write failing tests in `tests/test_media.py`**

Generate a real tiny synthetic 8-second test MP4 using `ffmpeg` (e.g., color bars switching at t=4s + sine wave audio, ~40 KB, runs in <1s in `tmp_path`) and test:
- `test_extract_audio_chunks_respects_duration_and_byte_cap`: creates valid MP3 chunks with `start_sec`/`end_sec` offsets and respects `max_chunk_sec=3` (splitting an 8s video into 3 chunks) and `max_chunk_bytes`.
- `test_extract_keyframes_dedupes_resizes_and_records_pts`: verifies extracted JPEG keyframes have `max(width, height) <= 960`, monotonically increasing `pts_sec`, perceptual deduplication collapses identical consecutive frames, and total count `<= max_frames`.
- `test_prepare_media_deletes_mp4_unless_keep_video`: verifies raw MP4 is deleted by default after manifest creation and preserved when `keep_video=True`.

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_media.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `src/bili_foodie/media.py`**

Run `ffmpeg` via `subprocess.run(..., check=True)` to transcode mono 16 kHz 32 kbps MP3 chunks (`-ac 1 -ar 16000 -b:a 32k`) and extract `select='gt(scene,T)+isnan(prev_selected_t)+gte(t-prev_selected_t,I)'` frames with `showinfo` `pts_time` parsing (falling back to fixed-interval timestamps if `showinfo` yields none), followed by `Pillow` + `imagehash.phash` deduplication and resizing.

- [ ] **Step 4: Run test to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_media.py -v`
Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/media.py tests/test_media.py
git commit -m "feat: add ffmpeg audio chunking and pHash-deduplicated keyframe extraction"
```

---

### Task 4: Bailian/Qwen Multimodal Client & Store Extraction/Fusion

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/qwen_client.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/extract.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_extract.py`

**Interfaces:**
- Consumes: `Settings`, `VideoMeta`, `MediaManifest`, `RawMention`, `ExtractedStore`, `ExtractionResult`, `UsageStats`, `StageCache` (Task 1).
- Produces:
  - `extract_json_payload(text: str) -> Any` (tolerant parser stripping ```json fences or locating outermost `{...}` / `[...]` from prose-wrapped responses).
  - `BailianClient` (in `qwen_client.py`):
    - `analyze_audio_chunk(chunk_path: Path, start_sec: float, end_sec: float, context_hint: str) -> tuple[str, UsageStats]` (base64 MP3 `input_audio`, MUST pass `stream=True` and join content deltas for `qwen3.8-omni-flash`).
    - `analyze_keyframe_batch(frames: list[Keyframe], context_hint: str) -> tuple[str, UsageStats]` (base64 JPEGs + per-frame `pts_sec` labels, `extra_body={"enable_thinking": False}`).
    - `chat_json(messages: list[dict], model: str, enable_search: bool = False) -> tuple[Any, list[dict], UsageStats]` (passes `enable_thinking: False`, and when `enable_search=True` passes `enable_search: True` + `search_options: {"enable_source": True}`, returning parsed JSON, any source citations, and token usage).
    - `probe_models() -> dict[str, str]` (lightweight live probe used by `bili-foodie doctor`).
  - `extract_stores(meta: VideoMeta, manifest: MediaManifest, client: BailianClient, settings: Settings, cache: StageCache, force_refresh: bool = False) -> tuple[ExtractionResult, UsageStats]`.

- [ ] **Step 1: Write failing tests in `tests/test_extract.py`**

Test with mocked `OpenAI` client responses:
- `test_extract_json_payload_handles_fences_and_wrapped_prose`: parses raw JSON, ```` ```json ... ``` ````, and prose-wrapped JSON (Review Focus #4); raises `ValueError` on invalid text.
- `test_audio_client_streams_deltas`: asserts `analyze_audio_chunk` invokes `chat.completions.create(..., stream=True)` and concatenates streamed chunks cleanly.
- `test_extract_stores_fuses_signals_excludes_unvisited_and_prioritizes_timestamps`: given description mentions + audio chunk mentions (`start_sec=120`) + vision signage hit (`pts_sec=114.2`) + CC subtitle hit + one revisit + one "next time I'll visit X" non-visited place:
  - Excludes the non-visited place
  - Deduplicates the revisit into one canonical store
  - Uses frame `pts` (`114`) over CC subtitle and over audio chunk offset as `first_seen_sec`
  - Preserves per-store `city` (testing a multi-city fixture) and `branch_clue`.

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_extract.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `qwen_client.py` and `extract.py`**

Implement `BailianClient` (with exponential backoff on HTTP 429/5xx, strict `stream=True` for Omni audio, `enable_thinking: False` for non-streaming calls, `enable_source: True` for search calls, and `UsageStats` accumulation) and `extract_stores` (audio chunks -> vision batches of 12 keyframes -> fusion prompt with deterministic Python post-processing to enforce authoritative timestamp precedence: frame `pts` > CC subtitle > chunk offset).

- [ ] **Step 4: Run test to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_extract.py -v`
Expected: 3 passed.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/qwen_client.py src/bili_foodie/extract.py tests/test_extract.py
git commit -m "feat: add Bailian Qwen multimodal client and store extraction/fusion pipeline"
```

---

### Task 5: Coordinate Math, Amap Client, POI Verification, Branch Disambiguation & Dianping Enrichment

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/geo.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/amap_client.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/enrich.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_geo_amap_enrich.py`

**Interfaces:**
- Consumes: `Settings`, `ExtractionResult`, `EnrichedStore`, `EnrichmentResult`, `CandidatePOI`, `FieldSource`, `UsageStats`, `StageCache`, `coerce_amap_str` (Task 1); `BailianClient` (Task 4); `build_bilibili_jump_url` (Task 2).
- Produces:
  - `geo.py`: `out_of_china(lng: float, lat: float) -> bool`, `wgs84_to_gcj02(lng: float, lat: float) -> tuple[float, float]`, `gcj02_to_wgs84(lng: float, lat: float) -> tuple[float, float]` (iterative inverse, `<1m` error), `haversine_m(lng1: float, lat1: float, lng2: float, lat2: float) -> float`.
  - `amap_client.py`: `AmapError(RuntimeError)` (with `infocode: str`), `AmapAuthError(AmapError)`, `AmapQuotaError(AmapError)`, `AmapClient`:
    - `place_text(keywords: str, city: str | None, types: str = "050000|060000") -> list[dict]`
    - `geocode(address: str, city: str | None) -> tuple[float, float] | None`
    - `distance(origins: list[tuple[float, float]], destination: tuple[float, float], mode_type: int) -> list[dict]`
    - `transit(origin: tuple[float, float], destination: tuple[float, float], city: str, cityd: str | None, date: str, time: str) -> dict`
    - `probe_key() -> None` (validates `Web服务` platform key for `doctor`)
    - Single shared token bucket (`burst=1`), retry ONLY on `10021`/`10019`/`10020`, fail fast on `10001`/`10009`/`10003`/`10044`, and `redact_url(url: str) -> str` stripping `key=`.
  - `enrich.py`:
    - `StoreEnricher` Protocol: `enrich_store(store: ExtractedStore, amap_poi: CandidatePOI | None) -> dict[str, Any]`
    - `BailianSearchDianpingEnricher(StoreEnricher)` (fetches rating, avg price, hours, top 3–5 dishes; omits comments; tags citation status)
    - `build_amap_marker_url(gcj_lng: float, gcj_lat: float, name: str) -> str`
    - `build_dianping_search_url(name: str, city: str | None) -> str` (uses bundled major-city Dianping city-ID map e.g. 南京=`5`, 北京=`2`, 上海=`1`, 广州=`4`, 成都=`8`, 杭州=`3`, 武汉=`16`, 西安=`17`, 重庆=`9`, 深圳=`7`, falling back to `https://m.dianping.com/shoplist/search?...`)
    - `enrich_stores(meta: VideoMeta, extraction: ExtractionResult, amap: AmapClient, enrichers: list[StoreEnricher], cache: StageCache, force_refresh: bool = False) -> tuple[EnrichmentResult, UsageStats]`.

- [ ] **Step 1: Write failing tests in `tests/test_geo_amap_enrich.py`**

Include tests:
- `test_gcj_wgs_roundtrip_under_one_meter_and_outside_china`: verifies `wgs84_to_gcj02` → `gcj02_to_wgs84` round-trip error `< 1.0 m` in Nanjing (`118.7969, 32.0603`), and `out_of_china` returns `True` (identity transform) for London (`-0.1276, 51.5072`).
- `test_amap_error_classification_and_key_redaction`: mocks `10021` (retries then succeeds), `10009` (fails fast with `AmapAuthError` mentioning `Web服务`), `10003` (fails fast with `AmapQuotaError`), and confirms exception strings / logs never contain the raw `AMAP_API_KEY`.
- `test_poi_similarity_rejects_false_positive_and_keeps_top3_candidates`: unrelated Amap result falls into `unmapped` with `top_candidates` populated (and optional `approx_gcj` if `v3/geocode/geo` resolves a street clue).
- `test_anchor_branch_disambiguation_picks_branch_near_unambiguous_neighbors`: given 2 unambiguous Nanjing stores around Xinjiekou and a chain (`刘长兴`) with 3 branches, coordinate descent picks the Xinjiekou branch over a 25 km suburban branch and records `branch_confidence`.
- `test_url_builders_reject_unsafe_schemes_and_use_city_id`: `build_dianping_search_url("李记清真馆", "南京")` uses city ID `5` on `www.dianping.com`; unlisted city uses `m.dianping.com`; malicious names never produce `javascript:` URLs (Review Focus #3).
- `test_dianping_search_attribution_marks_unverified_without_citations`: merges Amap `rating`/`cost`/`opentime` + Bailian search `top_dishes`, marking search fields without citations as `"AI web search (unverified)"`, and never includes comments.

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_geo_amap_enrich.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `geo.py`, `amap_client.py`, and `enrich.py`**

Implement the exact signatures in **Interfaces** above. In `geo.py`, use iterative fixed-point inversion (6 iterations, converges to `< 0.01 m`). In `enrich.py`, normalize store names by stripping whitespace, punctuation, parenthetical branch suffixes, and trailing `店`/`馆`/`餐厅`/`小吃` before computing character similarity.

- [ ] **Step 4: Run test to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_geo_amap_enrich.py -v`
Expected: 6 passed.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/geo.py src/bili_foodie/amap_client.py src/bili_foodie/enrich.py tests/test_geo_amap_enrich.py
git commit -m "feat: add GCJ/WGS math, rate-limited Amap client, branch disambiguation, and Dianping enricher"
```

---

### Task 6: Directed TSP Solver & Multi-Mode Distance/Transit Matrices

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/tsp.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/routing.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/tests/fixtures/tsp_vectors.json`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_tsp_routing.py`

**Interfaces:**
- Consumes: `EnrichmentResult`, `MatrixEdge`, `ModeMatrix`, `RoutingResult`, `StageCache` (Task 1); `AmapClient`, `AmapQuotaError` (Task 5); `haversine_m` (Task 5).
- Produces:
  - `tsp.py`: `TspSolution` dataclass (`order: list[int]`, `total_duration_sec: float`, `total_distance_m: float`, `exact: bool`), `compute_path_cost(order: list[int], durations: list[list[float]], distances: list[list[float]]) -> tuple[float, float]`, `solve_tsp(durations: list[list[float]], distances: list[list[float]], start_idx: int | None = None, exact_limit: int = 13) -> TspSolution`.
  - `routing.py`:
    - `next_weekday_cst_date(now: datetime | None = None) -> str` (returns `YYYY-MM-DD` for next Mon–Fri in Asia/Shanghai).
    - `estimate_amap_call_count(num_stores: int, transit_neighbors: int | Literal["all"]) -> dict[str, int]`
    - `build_routing_matrices(bvid: str, enrichment: EnrichmentResult, amap: AmapClient, cache: StageCache, transit_neighbors: int | Literal["all"] = 8, transit_time: str = "12:00", transit_date: str | None = None, force_refresh: bool = False) -> RoutingResult`.

- [ ] **Step 1: Create shared `tests/fixtures/tsp_vectors.json` and failing tests in `tests/test_tsp_routing.py`**

Create `tests/fixtures/tsp_vectors.json` containing: (a) 0-node and 1-node trivial cases, (b) a 5-node asymmetric matrix (free start & fixed start), (c) a tie-breaking case (equal duration, lower distance wins), and (d) a 16-node asymmetric matrix (exercising the heuristic path `> 13`).
Write tests in `tests/test_tsp_routing.py`:
- `test_tsp_shared_vectors_and_random_asymmetric_matrices`: validates every fixture vector AND 20 random asymmetric 15-node matrices verifying `solve_tsp` returns the exact cost matching `compute_path_cost(sol.order, ...)` (Review Focus #5) and improves on raw nearest-neighbor without symmetric 2-opt bugs.
- `test_walking_matrix_handles_5km_cap_and_colocated_zero_distance`: verifies an Amap walking row returning error or `0` on distinct coordinates >5 km apart falls back to `Haversine * 1.3 @ 5 km/h` (`estimated=True`, `estimate_kind="haversine"`), whereas two co-located stalls with identical coordinates keep `distance_m=0, duration_sec=0, estimated=False` (Review Focus #2).
- `test_transit_matrix_uses_daytime_cst_mirrored_calibration_and_iterative_exactification`: verifies `v3/direction/transit/integrated` receives `date`, `time="12:00"`, `nightflag=0`, `cityd`; unfetched reverse edge `(j, i)` uses mirrored `(i, j)` (`estimate_kind="mirrored"`); unfetched long pairs use fitted `a + b*dist_drive` clamped by walking time when `walk <= 1200 m`; iterative exactification fetches missing legs on the optimal route (up to 3 rounds) until the initial route has zero estimated legs and carries `transit_hint`.
- `test_routing_handles_zero_and_one_mapped_stores_and_transit_quota_degradation`: 0 or 1 mapped store makes zero Amap routing calls (Review Focus #1); if `AmapQuotaError` fires during transit, `modes["transit"]` is marked `available=False` with `unavailable_reason` while `driving` and `walking` remain valid (Review Focus #5).

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_tsp_routing.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `tsp.py` and `routing.py`**

Implement directed Held-Karp DP (`<= 13`, lexicographic `(duration, distance)` comparison, free-start or fixed `start_idx`) and directed-safe multi-start NN + Or-opt + full-recomputed 2-opt (`> 13`). Implement `build_routing_matrices` with pair-level disk caching keyed by `(origin_rounded, dest_rounded, date, time, nightflag)`, Amap call-count estimation, walking 5 km fallback, transit kNN (`<= 12` full, `> 12` directed `k` nearest by driving duration), mirrored + calibrated linear-regression fallback, short-hop walk clamping (`<= 1.2 km`), and up to 3 rounds of iterative route-leg exactification.

- [ ] **Step 4: Run test to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_tsp_routing.py -v`
Expected: 4 passed.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/tsp.py src/bili_foodie/routing.py tests/fixtures/tsp_vectors.json tests/test_tsp_routing.py
git commit -m "feat: add directed asymmetric TSP solver and multi-mode Amap routing matrices"
```

---

### Task 7: Self-Contained Interactive HTML Renderer & In-Browser JS Solver

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/assets/leaflet.js`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/assets/leaflet.css`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/assets/tsp.js`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/templates/report.html.j2`
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/render.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_tsp_js.py`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_render.py`

**Interfaces:**
- Consumes: `VideoMeta`, `EnrichmentResult`, `RoutingResult` (Task 1); `tsp_vectors.json` (Task 6).
- Produces:
  - `assets/tsp.js`: `solveTsp(durations, distances, startIdx, exactLimit = 13)` & `computePathCost(order, durations, distances)` (typed-array directed Held-Karp `<= 13` + directed-safe NN/Or-opt/2-opt `> 13`, exported for both browser global and Node `module.exports`).
  - `render.py`: `safe_embed_json(obj: Any) -> str` (escapes `<`, `>`, `&`, `\u2028`, `\u2029`), `render_report_html(meta: VideoMeta, enrichment: EnrichmentResult, routing: RoutingResult, default_mode: Literal["driving", "walking", "transit"] = "transit", output_path: Path | None = None) -> str`.

- [ ] **Step 1: Vendor Leaflet 1.9.4 JS & CSS into `src/bili_foodie/assets/`**

Download `leaflet@1.9.4` minified JS and CSS into `src/bili_foodie/assets/leaflet.js` and `src/bili_foodie/assets/leaflet.css` (and verify non-empty valid files; no external CDN URLs remain in the rendered HTML).

- [ ] **Step 2: Write failing tests in `tests/test_tsp_js.py` and `tests/test_render.py`**

In `tests/test_tsp_js.py`:
- `test_js_tsp_matches_python_shared_vectors_and_asymmetric_costs`: runs `node` against `src/bili_foodie/assets/tsp.js` on `tests/fixtures/tsp_vectors.json` and 10 random asymmetric 15-node matrices, asserting exact agreement with Python `solve_tsp` on exact vectors and exact cost consistency on heuristic matrices (Review Focus #5).

In `tests/test_render.py`:
- `test_render_self_contained_no_cdn_and_xss_escaped`: passes a malicious store name `</script><img src=x onerror=alert(1)>` and dish `<b>bad</b>` — asserts rendered HTML contains inlined Leaflet, contains zero `unpkg.com`/`jsdelivr.net` `<script>`/`<link>` tags, escapes `</script>` as `\u003c/script\u003e`, contains zero unsafe `innerHTML` assignments in template script, and never contains any `AMAP_API_KEY` or `DASHSCOPE_API_KEY` (Review Focus #3).
- `test_render_handles_zero_mapped_unmapped_colocated_and_disabled_mode`: verifies 0-mapped-store fixture renders cleanly, co-located stalls receive spiderfy logic, unavailable `transit` mode renders disabled mode button metadata, estimated legs use dashed styling + `≈` prefix, and Amap GCJ-02 + Carto WGS-84 tile switcher + offline banner are present (Review Focus #1, #2, #5).
- `test_render_valid_js_syntax_via_node`: extracts inline `<script>` blocks from rendered HTML and checks syntax via `node --check`.

- [ ] **Step 3: Run tests to verify they fail**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_tsp_js.py tests/test_render.py -v`
Expected: FAIL (`ModuleNotFoundError` / missing asset).

- [ ] **Step 4: Implement `assets/tsp.js`, `templates/report.html.j2`, and `render.py`**

Build the responsive split-pane interactive HTML matching the approved wireframe:
- Left sidebar: video title/city/count breakdown (`Total visited · Mapped · Unmapped · Selected`), travel mode tabs (`Driving`, `Walking`, `Transit` — greyed out with tooltip if unavailable), `[Select All]` / `[Clear]`, `"Start from"` dropdown, `[Regenerate Best Path]` button, rich store cards (rating, avg price, hours, top dishes, branch confidence badge, per-field source tag, Bilibili `?t=` jump link, Amap & Dianping links), and collapsible `"Unmapped / Needs Verification"` section with top-3 candidates.
- Right map pane: inlined Leaflet map defaulting to Amap GCJ-02 tiles (`webrd0{1-4}.is.autonavi.com`) + Carto WGS-84 alternate layer with automatic marker & polyline re-projection on layer switch + offline canvas fallback banner; numbered pins for selected stops, muted pins for unchecked stops, subtle coordinate jitter/spiderfy for co-located stalls; clean connector lines (solid for exact legs, dashed + `≈` label for estimated legs), route summary bar, and collapsible leg-by-leg breakdown drawer showing transit hints.
- Strictly use `document.createElement` + `textContent` for all dynamic text rendering (zero `innerHTML`).

- [ ] **Step 5: Run tests to verify pass**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_tsp_js.py tests/test_render.py -v`
Expected: All passed.

- [ ] **Step 6: Commit**

```bash
git add src/bili_foodie/assets/ src/bili_foodie/templates/ src/bili_foodie/render.py tests/test_tsp_js.py tests/test_render.py
git commit -m "feat: add self-contained Leaflet interactive HTML renderer and browser directed TSP solver"
```

---

### Task 8: CLI (`doctor` & `analyze`), Stage Resumption, Cost Summary & End-to-End Verification

**Files:**
- Create: `/home/antigravity/bilibili-foodie-analyzer/src/bili_foodie/cli.py`
- Create: `/home/antigravity/bilibili-foodie-analyzer/README.md`
- Test: `/home/antigravity/bilibili-foodie-analyzer/tests/test_cli_e2e.py`

**Interfaces:**
- Consumes: All previous modules (`config`, `models`, `cache`, `ingest`, `media`, `qwen_client`, `extract`, `amap_client`, `enrich`, `routing`, `render`).
- Produces:
  - `main(argv: list[str] | None = None) -> int` (`argparse` CLI with `bili-foodie doctor` and `bili-foodie analyze <url_or_bvid> [--output] [--default-mode] [--transit-neighbors] [--transit-time] [--from-stage] [--keep-video] [--force-refresh]`).

- [ ] **Step 1: Write failing tests in `tests/test_cli_e2e.py`**

Include tests:
- `test_cli_doctor_reports_missing_keys_and_passes_when_mocked`: verifies `doctor` fails with non-zero exit and actionable instructions when `DASHSCOPE_API_KEY` or `AMAP_API_KEY` is missing, and prints pass checklist when `BailianClient.probe_models` and `AmapClient.probe_key` succeed.
- `test_cli_analyze_end_to_end_mocked_and_from_stage_render`: runs full `analyze` pipeline end-to-end with mocked Bilibili/Bailian/Amap + synthetic `ffmpeg` video, verifies HTML output is written, stage JSON caches exist, per-stage token/Amap call/latency summary is printed, and re-running with `--from-stage render` succeeds using only cached JSON with zero API calls.

- [ ] **Step 2: Run test to verify it fails**

Run: `/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest tests/test_cli_e2e.py -v`
Expected: FAIL (`ModuleNotFoundError`).

- [ ] **Step 3: Implement `cli.py` and `README.md`**

Wire `doctor` (checks `ffmpeg`, `yt-dlp`, `DASHSCOPE_API_KEY` + configured audio/vision/search models, and `AMAP_API_KEY` WebService platform) and `analyze` (all 6 stages, call-count preview before Stage 5, `--from-stage` resume, per-stage elapsed time + token + Amap call summary). Write concise `README.md` covering setup, `.env` configuration (`chmod 600 .env`), Amap `Web服务` key instructions, `bili-foodie doctor`, `bili-foodie analyze`, and Amap tile ToS caveat.

- [ ] **Step 4: Run full test suite and verify `/home/antigravity/env-setup.sh` twice**

Run:
```bash
/home/antigravity/bilibili-foodie-analyzer/.venv/bin/pytest -v
bash /home/antigravity/env-setup.sh && bash /home/antigravity/env-setup.sh
bili-foodie --help
```
Expected: All pytest tests pass, both `env-setup.sh` runs exit 0, and `bili-foodie --help` prints `doctor` and `analyze` subcommands.

- [ ] **Step 5: Commit**

```bash
git add src/bili_foodie/cli.py README.md tests/test_cli_e2e.py
git commit -m "feat: wire bili-foodie CLI with doctor diagnostics, stage resumption, and docs"
```
