"""Stage 5: Multi-mode Amap distance & public transit matrices with calibration and iterative exactification."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from bili_foodie.amap_client import AmapClient, AmapError, AmapQuotaError
from bili_foodie.cache import StageCache, cache_scope_id, compute_cache_key
from bili_foodie.geo import haversine_m
from bili_foodie.models import EnrichedStore, EnrichmentResult, MatrixEdge, ModeMatrix, RoutingResult
from bili_foodie.tsp import solve_tsp

_CST = ZoneInfo("Asia/Shanghai")
_WALK_SPEED_MPS = 5000.0 / 3600.0  # 5 km/h
_DRIVE_SPEED_MPS = 30_000.0 / 3600.0  # 30 km/h urban fallback
_SHORT_WALK_CLAMP_M = 1200.0


def next_weekday_cst_date(now: datetime | None = None) -> str:
    """Return YYYY-MM-DD for a daytime Mon-Fri weekday in Asia/Shanghai (CST)."""
    current = (now or datetime.now(_CST)).astimezone(_CST)
    candidate = current.date()
    while candidate.weekday() >= 5:  # Sat=5, Sun=6
        candidate += timedelta(days=1)
    return candidate.isoformat()


def estimate_amap_call_count(num_stores: int, transit_neighbors: int | Literal["all"]) -> dict[str, int]:
    """Estimate Amap API call volume before Stage 5 runs."""
    if num_stores <= 1:
        return {"driving": 0, "walking": 0, "transit_max": 0, "total_max": 0}
    driving = num_stores
    walking = num_stores
    if transit_neighbors == "all" or num_stores <= 12:
        transit_max = num_stores * (num_stores - 1)
    else:
        k = min(int(transit_neighbors), num_stores - 1)
        # Directed kNN + up to 3 rounds of route-leg refinement
        transit_max = min(num_stores * (num_stores - 1), num_stores * k + 3 * (num_stores - 1))
    return {
        "driving": driving,
        "walking": walking,
        "transit_max": transit_max,
        "total_max": driving + walking + transit_max,
    }


def _coord_pair(store: EnrichedStore) -> tuple[float, float]:
    assert store.gcj_lng is not None and store.gcj_lat is not None
    return (store.gcj_lng, store.gcj_lat)


def _haversine_edge(a: EnrichedStore, b: EnrichedStore, mode: Literal["driving", "walking"]) -> MatrixEdge:
    assert a.wgs_lng is not None and a.wgs_lat is not None and b.wgs_lng is not None and b.wgs_lat is not None
    straight = haversine_m(a.wgs_lng, a.wgs_lat, b.wgs_lng, b.wgs_lat)
    if straight < 1.0:
        return MatrixEdge(duration_sec=0.0, distance_m=0.0, estimated=False, estimate_kind="exact")
    road_dist = round(straight * 1.3, 1)
    speed = _WALK_SPEED_MPS if mode == "walking" else _DRIVE_SPEED_MPS
    return MatrixEdge(
        duration_sec=round(road_dist / speed, 1),
        distance_m=road_dist,
        estimated=True,
        estimate_kind="haversine",
    )


def _build_distance_matrix(
    stores: list[EnrichedStore],
    amap: AmapClient,
    mode: Literal["driving", "walking"],
) -> ModeMatrix:
    n = len(stores)
    mode_type = 1 if mode == "driving" else 3
    edges: list[list[MatrixEdge]] = [
        [MatrixEdge(duration_sec=0.0, distance_m=0.0, estimated=False, estimate_kind="exact") for _ in range(n)]
        for _ in range(n)
    ]
    coords = [_coord_pair(s) for s in stores]

    try:
        for dest_idx in range(n):
            origin_indices = [i for i in range(n) if i != dest_idx]
            # Batch up to 100 origins per destination call
            for chunk_start in range(0, len(origin_indices), 100):
                batch_indices = origin_indices[chunk_start : chunk_start + 100]
                origins = [coords[i] for i in batch_indices]
                rows = amap.distance(origins, coords[dest_idx], mode_type=mode_type)
                row_by_oid: dict[int, dict[str, Any]] = {}
                for row in rows:
                    try:
                        oid = int(row.get("origin_id", 0))
                        if oid >= 1:
                            row_by_oid[oid] = row
                    except (TypeError, ValueError):
                        continue

                for local_pos, orig_idx in enumerate(batch_indices, start=1):
                    a, b = stores[orig_idx], stores[dest_idx]
                    straight = haversine_m(a.wgs_lng or 0.0, a.wgs_lat or 0.0, b.wgs_lng or 0.0, b.wgs_lat or 0.0)
                    if straight < 1.0:
                        edges[orig_idx][dest_idx] = MatrixEdge(
                            duration_sec=0.0, distance_m=0.0, estimated=False, estimate_kind="exact"
                        )
                        continue
                    row = row_by_oid.get(local_pos)
                    if row is None or row.get("info"):
                        edges[orig_idx][dest_idx] = _haversine_edge(a, b, mode)
                        continue
                    try:
                        dist = float(row.get("distance") or 0)
                        dur = float(row.get("duration") or 0)
                    except (TypeError, ValueError):
                        dist, dur = 0.0, 0.0

                    # Never treat 0 distance/duration on non-colocated stops as valid (handles Amap 5 km walking cap)
                    if dist <= 0.0 or dur <= 0.0:
                        edges[orig_idx][dest_idx] = _haversine_edge(a, b, mode)
                    else:
                        edges[orig_idx][dest_idx] = MatrixEdge(
                            duration_sec=dur,
                            distance_m=dist,
                            estimated=False,
                            estimate_kind="exact",
                        )
    except AmapQuotaError as exc:
        return ModeMatrix(mode=mode, available=False, unavailable_reason=str(exc), edges=[])

    return ModeMatrix(mode=mode, available=True, edges=edges)


def _summarize_transit_option(opt: dict[str, Any]) -> tuple[float, float, str]:
    dur = float(opt.get("duration") or 0.0)
    dist = float(opt.get("distance") or 0.0)
    walk_m = int(float(opt.get("walking_distance") or 0.0))

    lines: list[str] = []
    for seg in opt.get("segments") or []:
        if not isinstance(seg, dict):
            continue
        bus = seg.get("bus")
        if isinstance(bus, dict):
            for bl in bus.get("buslines") or []:
                if isinstance(bl, dict) and bl.get("name"):
                    raw_name = str(bl["name"]).split("(")[0].strip()
                    if raw_name and raw_name not in lines:
                        lines.append(raw_name)
        railway = seg.get("railway")
        if isinstance(railway, dict) and railway.get("name"):
            rname = str(railway["name"]).strip()
            if rname and rname not in lines:
                lines.append(rname)

    mins = max(1, round(dur / 60.0))
    prefix = " → ".join(lines[:3]) if lines else "公共交通"
    hint = f"{prefix} · 约{mins}分钟"
    if walk_m > 0:
        hint += f" · 步行{walk_m}米"
    return dur, dist, hint


def _fetch_single_transit_edge(
    a: EnrichedStore,
    b: EnrichedStore,
    primary_city: str,
    date_str: str,
    time_str: str,
    amap: AmapClient,
    cache: StageCache,
    walk_edge: MatrixEdge | None,
) -> MatrixEdge:
    straight = haversine_m(a.wgs_lng or 0.0, a.wgs_lat or 0.0, b.wgs_lng or 0.0, b.wgs_lat or 0.0)
    if straight < 1.0:
        return MatrixEdge(duration_sec=0.0, distance_m=0.0, estimated=False, estimate_kind="exact", transit_hint="同地点")

    orig = _coord_pair(a)
    dest = _coord_pair(b)
    city = (a.city or primary_city or "").strip()
    cityd = (b.city or city).strip()
    pair_key = (
        f"transit:{orig[0]:.5f},{orig[1]:.5f}->{dest[0]:.5f},{dest[1]:.5f}:"
        f"{city}:{cityd}:{date_str}:{time_str}:nf0"
    )

    cached = cache.load_pair(pair_key)
    if cached is not None:
        return MatrixEdge.model_validate(cached)

    try:
        resp = amap.transit(orig, dest, city=city, cityd=cityd, date=date_str, time_str=time_str)
    except AmapQuotaError:
        raise
    except AmapError:
        fallback = walk_edge or _haversine_edge(a, b, "walking")
        return MatrixEdge(
            duration_sec=fallback.duration_sec,
            distance_m=fallback.distance_m,
            estimated=True,
            estimate_kind="haversine",
            transit_hint="建议步行",
        )

    transits = ((resp.get("route") or {}).get("transits")) or []
    best_opt = None
    best_dur = float("inf")
    for opt in transits:
        if not isinstance(opt, dict):
            continue
        try:
            d = float(opt.get("duration") or 0.0)
        except (TypeError, ValueError):
            continue
        if 0.0 < d < best_dur:
            best_dur = d
            best_opt = opt

    if best_opt is None:
        # Very short hops often have no bus/subway route; walking is exact
        fallback = walk_edge or _haversine_edge(a, b, "walking")
        edge = MatrixEdge(
            duration_sec=fallback.duration_sec,
            distance_m=fallback.distance_m,
            estimated=fallback.estimated,
            estimate_kind=fallback.estimate_kind,
            transit_hint=f"步行约{max(1, round(fallback.duration_sec / 60.0))}分钟",
        )
    else:
        dur, dist, hint = _summarize_transit_option(best_opt)
        if walk_edge is not None and walk_edge.distance_m <= _SHORT_WALK_CLAMP_M and walk_edge.duration_sec < dur:
            edge = MatrixEdge(
                duration_sec=walk_edge.duration_sec,
                distance_m=walk_edge.distance_m,
                estimated=False,
                estimate_kind="exact",
                transit_hint=f"步行更快捷 · 约{max(1, round(walk_edge.duration_sec / 60.0))}分钟",
            )
        else:
            edge = MatrixEdge(
                duration_sec=dur,
                distance_m=dist,
                estimated=False,
                estimate_kind="exact",
                transit_hint=hint,
            )

    cache.save_pair(pair_key, edge.model_dump(mode="json"))
    return edge


def _fit_transit_regression(
    exact_edges: dict[tuple[int, int], MatrixEdge],
    driving: ModeMatrix,
) -> tuple[float, float]:
    """Fit t ≈ a + b * dist_drive from exact transit edges (>=8 samples), else urban default."""
    samples: list[tuple[float, float]] = []
    if driving.available and driving.edges:
        for (i, j), edge in exact_edges.items():
            if i == j or edge.estimated or edge.distance_m <= 0:
                continue
            d_drive = driving.edges[i][j].distance_m
            if d_drive > 300.0:
                samples.append((d_drive, edge.duration_sec))

    if len(samples) < 8:
        return (360.0, 1.0 / 4.5)  # 6 min overhead + ~16.2 km/h effective transit speed

    xs = [s[0] for s in samples]
    ys = [s[1] for s in samples]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    var_x = sum((x - mean_x) ** 2 for x in xs)
    if var_x <= 1e-6:
        return (360.0, 1.0 / 4.5)
    cov_xy = sum((x - mean_x) * (y - mean_y) for x, y in samples)
    b = max(1.0 / 12.0, min(1.0 / 1.5, cov_xy / var_x))
    a = max(120.0, min(1800.0, mean_y - b * mean_x))
    return (a, b)


def _fill_transit_matrix(
    stores: list[EnrichedStore],
    exact_edges: dict[tuple[int, int], MatrixEdge],
    driving: ModeMatrix,
    walking: ModeMatrix,
) -> list[list[MatrixEdge]]:
    n = len(stores)
    a_coef, b_coef = _fit_transit_regression(exact_edges, driving)
    matrix: list[list[MatrixEdge]] = []
    for i in range(n):
        row: list[MatrixEdge] = []
        for j in range(n):
            if i == j:
                row.append(MatrixEdge(duration_sec=0.0, distance_m=0.0, estimated=False, estimate_kind="exact"))
                continue
            if (i, j) in exact_edges:
                row.append(exact_edges[(i, j)])
                continue
            if (j, i) in exact_edges:
                rev = exact_edges[(j, i)]
                row.append(
                    MatrixEdge(
                        duration_sec=rev.duration_sec,
                        distance_m=rev.distance_m,
                        estimated=True,
                        estimate_kind="mirrored",
                        transit_hint=f"≈ {rev.transit_hint}" if rev.transit_hint else None,
                    )
                )
                continue

            # Calibrated linear estimate from driving distance + short-hop walking clamp
            walk_e = walking.edges[i][j] if walking.available and walking.edges else _haversine_edge(stores[i], stores[j], "walking")
            drive_e = driving.edges[i][j] if driving.available and driving.edges else _haversine_edge(stores[i], stores[j], "driving")
            est_dur = round(a_coef + b_coef * drive_e.distance_m, 1)
            est_dist = drive_e.distance_m
            if walk_e.distance_m <= _SHORT_WALK_CLAMP_M and walk_e.duration_sec < est_dur:
                est_dur = walk_e.duration_sec
                est_dist = walk_e.distance_m
            row.append(
                MatrixEdge(
                    duration_sec=est_dur,
                    distance_m=est_dist,
                    estimated=True,
                    estimate_kind="calibrated",
                )
            )
        matrix.append(row)
    return matrix


def build_routing_matrices(
    bvid: str,
    enrichment: EnrichmentResult,
    amap: AmapClient,
    cache: StageCache,
    transit_neighbors: int | Literal["all"] = 8,
    transit_time: str = "12:00",
    transit_date: str | None = None,
    force_refresh: bool = False,
    cache_id: str | None = None,
) -> RoutingResult:
    """Build driving, walking, and public transit matrices for all mapped stores."""
    stores = enrichment.mapped_stores
    date_str = transit_date or next_weekday_cst_date()
    store_ids = [s.id for s in stores]
    scope = cache_id or bvid

    cache_key = compute_cache_key(
        {
            "stage": "05_matrices",
            "scope": scope,
            "bvid": bvid,
            "coords": [(s.id, round(s.gcj_lng or 0.0, 5), round(s.gcj_lat or 0.0, 5)) for s in stores],
            "transit_neighbors": transit_neighbors,
            "transit_date": date_str,
            "transit_time": transit_time,
        }
    )

    if len(stores) <= 1:
        empty_edge = [[MatrixEdge(duration_sec=0.0, distance_m=0.0)]] if len(stores) == 1 else []
        result = RoutingResult(
            bvid=bvid,
            store_ids=store_ids,
            transit_date=date_str,
            transit_time=transit_time,
            modes={
                "driving": ModeMatrix(mode="driving", available=True, edges=empty_edge),
                "walking": ModeMatrix(mode="walking", available=True, edges=empty_edge),
                "transit": ModeMatrix(mode="transit", available=True, edges=empty_edge),
            },
            amap_calls_made=0,
        )
        cache.save(scope, "05_matrices", cache_key, result)
        return result

    if not force_refresh:
        cached = cache.load(scope, "05_matrices", cache_key, RoutingResult)
        if cached is not None:
            return cached

    calls_before = getattr(amap, "calls_made", 0)
    driving = _build_distance_matrix(stores, amap, mode="driving")
    walking = _build_distance_matrix(stores, amap, mode="walking")

    # Public transit matrix
    n = len(stores)
    primary_city = enrichment.primary_city or (stores[0].city or "")
    exact_transit: dict[tuple[int, int], MatrixEdge] = {}
    transit_mode: ModeMatrix

    try:
        pairs_to_fetch: list[tuple[int, int]] = []
        if transit_neighbors == "all" or n <= 12:
            for i in range(n):
                for j in range(n):
                    if i != j:
                        pairs_to_fetch.append((i, j))
        else:
            k = min(int(transit_neighbors), n - 1)
            for i in range(n):
                # Rank neighbors by driving duration (fallback Haversine)
                def _drive_key(j: int) -> float:
                    if driving.available and driving.edges:
                        return driving.edges[i][j].duration_sec
                    return haversine_m(
                        stores[i].wgs_lng or 0.0,
                        stores[i].wgs_lat or 0.0,
                        stores[j].wgs_lng or 0.0,
                        stores[j].wgs_lat or 0.0,
                    )

                neighbors = sorted((j for j in range(n) if j != i), key=_drive_key)[:k]
                for j in neighbors:
                    pairs_to_fetch.append((i, j))

        for i, j in pairs_to_fetch:
            walk_e = walking.edges[i][j] if walking.available and walking.edges else None
            exact_transit[(i, j)] = _fetch_single_transit_edge(
                stores[i], stores[j], primary_city, date_str, transit_time, amap, cache, walk_e
            )

        # Iterative exactification: up to 3 rounds of solve -> fetch missing route legs -> re-solve
        transit_edges = _fill_transit_matrix(stores, exact_transit, driving, walking)
        for _ in range(3):
            durs = [[e.duration_sec for e in row] for row in transit_edges]
            dists = [[e.distance_m for e in row] for row in transit_edges]
            sol = solve_tsp(durs, dists, start_idx=None, exact_limit=13)
            missing_legs = [
                (a, b)
                for a, b in zip(sol.order, sol.order[1:])
                if (a, b) not in exact_transit
            ]
            if not missing_legs:
                break
            for a, b in missing_legs:
                walk_e = walking.edges[a][b] if walking.available and walking.edges else None
                exact_transit[(a, b)] = _fetch_single_transit_edge(
                    stores[a], stores[b], primary_city, date_str, transit_time, amap, cache, walk_e
                )
            transit_edges = _fill_transit_matrix(stores, exact_transit, driving, walking)

        transit_mode = ModeMatrix(mode="transit", available=True, edges=transit_edges)
    except AmapQuotaError as exc:
        transit_mode = ModeMatrix(mode="transit", available=False, unavailable_reason=str(exc), edges=[])

    calls_delta = getattr(amap, "calls_made", 0) - calls_before
    result = RoutingResult(
        bvid=bvid,
        store_ids=store_ids,
        transit_date=date_str,
        transit_time=transit_time,
        modes={
            "driving": driving,
            "walking": walking,
            "transit": transit_mode,
        },
        amap_calls_made=max(0, calls_delta),
    )
    cache.save(scope, "05_matrices", cache_key, result)
    return result
