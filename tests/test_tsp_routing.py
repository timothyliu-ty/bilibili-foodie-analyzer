from datetime import datetime, timezone
from pathlib import Path
import json
import random

import pytest

from bili_foodie.amap_client import AmapQuotaError
from bili_foodie.cache import StageCache
from bili_foodie.models import EnrichedStore, EnrichmentResult
from bili_foodie.routing import (
    build_routing_matrices,
    estimate_amap_call_count,
    next_weekday_cst_date,
)
from bili_foodie.tsp import compute_path_cost, solve_tsp


def _make_store(idx: int, lng: float, lat: float, city: str = "南京市") -> EnrichedStore:
    return EnrichedStore(
        id=f"s{idx}",
        extracted_name=f"Store {idx}",
        verified_name=f"Store {idx}",
        mapped=True,
        city=city,
        gcj_lng=lng,
        gcj_lat=lat,
        wgs_lng=lng,
        wgs_lat=lat,
    )


def test_tsp_shared_vectors_and_random_asymmetric_matrices() -> None:
    fixtures_path = Path(__file__).parent / "fixtures" / "tsp_vectors.json"
    vectors = json.loads(fixtures_path.read_text(encoding="utf-8"))["vectors"]
    for vec in vectors:
        sol = solve_tsp(vec["durations"], vec["distances"], start_idx=vec["start_idx"])
        assert sol.exact is vec["exact"]
        assert sol.order == vec["expected_order"], vec["name"]
        assert sol.total_duration_sec == pytest.approx(vec["expected_duration"])
        assert sol.total_distance_m == pytest.approx(vec["expected_distance"])
        re_dur, re_dist = compute_path_cost(sol.order, vec["durations"], vec["distances"])
        assert re_dur == pytest.approx(sol.total_duration_sec)
        assert re_dist == pytest.approx(sol.total_distance_m)

    # 20 random 15-node asymmetric matrices (> exact_limit=13)
    rng = random.Random(42)
    for _ in range(20):
        n = 15
        dur = [[0.0 if i == j else float(rng.randint(60, 2400)) for j in range(n)] for i in range(n)]
        dist = [[0.0 if i == j else float(rng.randint(200, 15000)) for j in range(n)] for i in range(n)]
        sol = solve_tsp(dur, dist, start_idx=None, exact_limit=13)
        assert sol.exact is False
        assert sorted(sol.order) == list(range(n))
        re_dur, re_dist = compute_path_cost(sol.order, dur, dist)
        assert sol.total_duration_sec == pytest.approx(re_dur)
        assert sol.total_distance_m == pytest.approx(re_dist)


def test_walking_matrix_handles_5km_cap_and_colocated_zero_distance(tmp_path: Path) -> None:
    # s0 and s1 are co-located (same stall market), s2 is ~12 km away (>5 km Amap walking cap)
    stores = [
        _make_store(0, 118.7820, 32.0250),
        _make_store(1, 118.7820, 32.0250),
        _make_store(2, 118.9000, 32.0800),
    ]
    enrichment = EnrichmentResult(bvid="BV1walk001", primary_city="南京", mapped_stores=stores, total_extracted=3)

    class FakeAmap:
        calls_made = 0

        def distance(self, origins, destination, mode_type):
            self.calls_made += 1
            rows = []
            for idx, orig in enumerate(origins, start=1):
                if orig == destination:
                    rows.append({"origin_id": str(idx), "distance": "0", "duration": "0"})
                elif mode_type == 3:
                    # Simulate Amap walking >5 km cap returning 0 / error
                    rows.append({"origin_id": str(idx), "distance": "0", "duration": "0", "info": "distance too far"})
                else:
                    rows.append({"origin_id": str(idx), "distance": "13500", "duration": "1500"})
            return rows

        def transit(self, origin, destination, city, cityd, date, time_str):
            self.calls_made += 1
            return {
                "route": {
                    "transits": [
                        {
                            "duration": "2400",
                            "distance": "14000",
                            "walking_distance": "600",
                            "segments": [{"bus": {"buslines": [{"name": "地铁2号线"}]}}],
                        }
                    ]
                }
            }

    routing = build_routing_matrices("BV1walk001", enrichment, FakeAmap(), StageCache(tmp_path), force_refresh=True)
    walk = routing.modes["walking"]
    assert walk.available is True
    # Co-located distinct stores keep 0 m exact distance
    assert walk.edges[0][1].distance_m == 0.0
    assert walk.edges[0][1].duration_sec == 0.0
    assert walk.edges[0][1].estimated is False
    # Distinct >5 km pair must NOT stay 0; falls back to Haversine * 1.3 @ 5 km/h
    assert walk.edges[0][2].estimated is True
    assert walk.edges[0][2].estimate_kind == "haversine"
    assert walk.edges[0][2].distance_m > 12_000.0
    assert walk.edges[0][2].duration_sec > 8_000.0


def test_transit_matrix_uses_daytime_cst_mirrored_calibration_and_iterative_exactification(tmp_path: Path) -> None:
    # 14 stores (>12 threshold) with k=2 neighbors to trigger directed kNN, mirroring, regression, and iterative exactification
    stores = [_make_store(i, 118.75 + i * 0.012, 32.01 + (i % 3) * 0.01) for i in range(14)]
    enrichment = EnrichmentResult(bvid="BV1tran001", primary_city="南京", mapped_stores=stores, total_extracted=14)

    transit_calls: list[dict] = []

    class FakeAmap:
        calls_made = 0

        def distance(self, origins, destination, mode_type):
            self.calls_made += 1
            rows = []
            for idx, (ox, oy) in enumerate(origins, start=1):
                dx = abs(ox - destination[0]) * 95_000
                dy = abs(oy - destination[1]) * 111_000
                d = int(dx + dy)
                speed = 8.0 if mode_type == 1 else 1.35
                dur = int(d / speed) if d > 0 else 0
                rows.append({"origin_id": str(idx), "distance": str(d), "duration": str(dur)})
            return rows

        def transit(self, origin, destination, city, cityd, date, time_str):
            self.calls_made += 1
            transit_calls.append({"city": city, "cityd": cityd, "date": date, "time": time_str})
            dx = abs(origin[0] - destination[0]) * 95_000
            dy = abs(origin[1] - destination[1]) * 111_000
            d = int(dx + dy) + 300
            dur = int(420 + d / 4.5)
            return {
                "route": {
                    "transits": [
                        {
                            "duration": str(dur + 600),
                            "distance": str(d + 500),
                            "walking_distance": "900",
                            "segments": [],
                        },
                        {
                            "duration": str(dur),
                            "distance": str(d),
                            "walking_distance": "350",
                            "segments": [{"bus": {"buslines": [{"name": "地铁1号线(迈皋桥方向)"}]}}],
                        },
                    ]
                }
            }

    date_str = next_weekday_cst_date(datetime(2026, 12, 26, 20, 0, tzinfo=timezone.utc))  # Sunday in CST -> Monday
    assert date_str == "2026-12-28"

    est = estimate_amap_call_count(14, transit_neighbors=2)
    assert est["driving"] == 14 and est["walking"] == 14 and est["transit_max"] >= 28

    routing = build_routing_matrices(
        "BV1tran001",
        enrichment,
        FakeAmap(),
        StageCache(tmp_path),
        transit_neighbors=2,
        transit_time="12:00",
        transit_date=date_str,
        force_refresh=True,
    )
    assert len(transit_calls) > 0
    assert all(c["date"] == "2026-12-28" and c["time"] == "12:00" for c in transit_calls)

    tmat = routing.modes["transit"]
    assert tmat.available is True
    # Confirm we have exact, mirrored/calibrated estimates across the 14x14 matrix
    kinds = {tmat.edges[i][j].estimate_kind for i in range(14) for j in range(14) if i != j}
    assert "exact" in kinds
    assert ("mirrored" in kinds) or ("calibrated" in kinds)

    # Confirm the optimal route under the final transit matrix has ZERO estimated legs and carries transit hints
    durs = [[e.duration_sec for e in row] for row in tmat.edges]
    dists = [[e.distance_m for e in row] for row in tmat.edges]
    sol = solve_tsp(durs, dists, start_idx=None, exact_limit=13)
    for a, b in zip(sol.order, sol.order[1:]):
        edge = tmat.edges[a][b]
        assert edge.estimated is False
        assert edge.transit_hint is not None and "地铁1号线" in edge.transit_hint


def test_routing_handles_zero_and_one_mapped_stores_and_transit_quota_degradation(tmp_path: Path) -> None:
    class NeverCalledAmap:
        calls_made = 0

        def distance(self, *args, **kwargs):
            raise AssertionError("Should not call Amap for <=1 store")

        def transit(self, *args, **kwargs):
            raise AssertionError("Should not call Amap for <=1 store")

    for count in (0, 1):
        stores = [_make_store(i, 118.78, 32.02) for i in range(count)]
        enr = EnrichmentResult(bvid=f"BV1zero{count}", primary_city="南京", mapped_stores=stores, total_extracted=count)
        res = build_routing_matrices(enr.bvid, enr, NeverCalledAmap(), StageCache(tmp_path), force_refresh=True)
        assert res.amap_calls_made == 0
        assert len(res.store_ids) == count

    # Transit quota failure degrades gracefully while keeping driving & walking available
    stores2 = [_make_store(0, 118.78, 32.02), _make_store(1, 118.80, 32.04)]
    enr2 = EnrichmentResult(bvid="BV1quota01", primary_city="南京", mapped_stores=stores2, total_extracted=2)

    class QuotaOnTransitAmap:
        calls_made = 0

        def distance(self, origins, destination, mode_type):
            self.calls_made += 1
            return [{"origin_id": str(i + 1), "distance": "2500", "duration": "400"} for i in range(len(origins))]

        def transit(self, *args, **kwargs):
            self.calls_made += 1
            raise AmapQuotaError("Daily quota exceeded", infocode="10003")

    res2 = build_routing_matrices(enr2.bvid, enr2, QuotaOnTransitAmap(), StageCache(tmp_path), force_refresh=True)
    assert res2.modes["driving"].available is True
    assert res2.modes["walking"].available is True
    assert res2.modes["transit"].available is False
    assert "quota" in (res2.modes["transit"].unavailable_reason or "").lower()


def test_routing_persists_05_matrices_for_zero_and_one_store(tmp_path: Path) -> None:
    class NeverCalledAmap:
        calls_made = 0

    cache = StageCache(tmp_path)
    for count in (0, 1):
        bvid = f"BV1persist{count}"
        stores = [_make_store(i, 118.78, 32.02) for i in range(count)]
        enr = EnrichmentResult(bvid=bvid, primary_city="南京", mapped_stores=stores, total_extracted=count)
        build_routing_matrices(bvid, enr, NeverCalledAmap(), cache, force_refresh=True)
        assert cache.stage_path(bvid, "05_matrices").exists()
