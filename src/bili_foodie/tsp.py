"""Directed (asymmetry-safe) open-path TSP solver: exact Held-Karp (<=13) & directed local search (>13)."""

from __future__ import annotations

from dataclasses import dataclass

_EPS = 1e-9


@dataclass(frozen=True)
class TspSolution:
    order: list[int]
    total_duration_sec: float
    total_distance_m: float
    exact: bool


def _is_better(dur_a: float, dist_a: float, dur_b: float, dist_b: float) -> bool:
    if dur_a < dur_b - _EPS:
        return True
    if abs(dur_a - dur_b) <= _EPS and dist_a < dist_b - _EPS:
        return True
    return False


def compute_path_cost(
    order: list[int],
    durations: list[list[float]],
    distances: list[list[float]],
) -> tuple[float, float]:
    """Compute exact directed (duration_sec, distance_m) along an open path."""
    total_dur = 0.0
    total_dist = 0.0
    for i in range(len(order) - 1):
        a = order[i]
        b = order[i + 1]
        total_dur += float(durations[a][b])
        total_dist += float(distances[a][b])
    return (total_dur, total_dist)


def _solve_held_karp(
    durations: list[list[float]],
    distances: list[list[float]],
    start_idx: int | None,
) -> TspSolution:
    n = len(durations)
    size = 1 << n
    inf = float("inf")
    dp_dur = [[inf] * n for _ in range(size)]
    dp_dist = [[inf] * n for _ in range(size)]
    parent = [[-1] * n for _ in range(size)]

    starts = [start_idx] if start_idx is not None else list(range(n))
    for s in starts:
        dp_dur[1 << s][s] = 0.0
        dp_dist[1 << s][s] = 0.0

    for mask in range(1, size):
        row_dur = dp_dur[mask]
        row_dist = dp_dist[mask]
        for u in range(n):
            cur_dur = row_dur[u]
            if cur_dur == inf:
                continue
            cur_dist = row_dist[u]
            du = durations[u]
            di = distances[u]
            rem = ((size - 1) ^ mask)
            while rem:
                lsb = rem & -rem
                v = lsb.bit_length() - 1
                rem ^= lsb
                nmask = mask | lsb
                ndur = cur_dur + float(du[v])
                ndist = cur_dist + float(di[v])
                if _is_better(ndur, ndist, dp_dur[nmask][v], dp_dist[nmask][v]):
                    dp_dur[nmask][v] = ndur
                    dp_dist[nmask][v] = ndist
                    parent[nmask][v] = u

    full = size - 1
    best_end = -1
    best_dur = inf
    best_dist = inf
    for u in range(n):
        if _is_better(dp_dur[full][u], dp_dist[full][u], best_dur, best_dist):
            best_dur = dp_dur[full][u]
            best_dist = dp_dist[full][u]
            best_end = u

    order: list[int] = []
    mask = full
    cur = best_end
    while cur != -1:
        order.append(cur)
        prev = parent[mask][cur]
        mask ^= 1 << cur
        cur = prev
    order.reverse()

    final_dur, final_dist = compute_path_cost(order, durations, distances)
    return TspSolution(order=order, total_duration_sec=final_dur, total_distance_m=final_dist, exact=True)


def _nearest_neighbor(
    durations: list[list[float]],
    distances: list[list[float]],
    start: int,
) -> list[int]:
    n = len(durations)
    visited = [False] * n
    order = [start]
    visited[start] = True
    cur = start
    for _ in range(n - 1):
        best_next = -1
        best_dur = float("inf")
        best_dist = float("inf")
        for nxt in range(n):
            if visited[nxt]:
                continue
            d = float(durations[cur][nxt])
            dist = float(distances[cur][nxt])
            if _is_better(d, dist, best_dur, best_dist):
                best_dur = d
                best_dist = dist
                best_next = nxt
        order.append(best_next)
        visited[best_next] = True
        cur = best_next
    return order


def _improve_directed(
    order: list[int],
    durations: list[list[float]],
    distances: list[list[float]],
    fixed_start: bool,
) -> list[int]:
    """Directed-safe local search: Or-opt (len 1..3) + full-recomputed 2-opt."""
    best = list(order)
    best_dur, best_dist = compute_path_cost(best, durations, distances)
    n = len(best)
    min_i = 1 if fixed_start else 0

    improved = True
    while improved:
        improved = False

        # 1. Or-opt segment relocation (preserves internal directed edge orientation)
        for seg_len in (1, 2, 3):
            if seg_len >= n:
                continue
            for i in range(min_i, n - seg_len + 1):
                seg = best[i : i + seg_len]
                rem = best[:i] + best[i + seg_len :]
                insert_min = 1 if fixed_start else 0
                for j in range(insert_min, len(rem) + 1):
                    if j == i:
                        continue
                    cand = rem[:j] + seg + rem[j:]
                    cdur, cdist = compute_path_cost(cand, durations, distances)
                    if _is_better(cdur, cdist, best_dur, best_dist):
                        best = cand
                        best_dur, best_dist = cdur, cdist
                        improved = True
                        break
                if improved:
                    break
            if improved:
                break

        if improved:
            continue

        # 2. Directed 2-opt: recompute full directed path cost on every reversal (asymmetry-safe!)
        for i in range(min_i, n - 1):
            for j in range(i + 1, n):
                cand = best[:i] + list(reversed(best[i : j + 1])) + best[j + 1 :]
                cdur, cdist = compute_path_cost(cand, durations, distances)
                if _is_better(cdur, cdist, best_dur, best_dist):
                    best = cand
                    best_dur, best_dist = cdur, cdist
                    improved = True
                    break
            if improved:
                break

    return best


def solve_tsp(
    durations: list[list[float]],
    distances: list[list[float]],
    start_idx: int | None = None,
    exact_limit: int = 13,
) -> TspSolution:
    """Solve open-path directed TSP minimizing (total_duration_sec, total_distance_m)."""
    n = len(durations)
    if n == 0:
        return TspSolution(order=[], total_duration_sec=0.0, total_distance_m=0.0, exact=True)
    if n == 1:
        return TspSolution(order=[0], total_duration_sec=0.0, total_distance_m=0.0, exact=True)
    if start_idx is not None and not (0 <= start_idx < n):
        raise ValueError(f"start_idx {start_idx} out of bounds for n={n}")

    if n <= exact_limit:
        return _solve_held_karp(durations, distances, start_idx)

    fixed_start = start_idx is not None
    starts = [start_idx] if start_idx is not None else list(range(n))
    best_order: list[int] = []
    best_dur = float("inf")
    best_dist = float("inf")
    for s in starts:
        seed = _nearest_neighbor(durations, distances, s)
        refined = _improve_directed(seed, durations, distances, fixed_start=fixed_start)
        cdur, cdist = compute_path_cost(refined, durations, distances)
        if _is_better(cdur, cdist, best_dur, best_dist):
            best_order = refined
            best_dur, best_dist = cdur, cdist

    return TspSolution(
        order=best_order,
        total_duration_sec=best_dur,
        total_distance_m=best_dist,
        exact=False,
    )
