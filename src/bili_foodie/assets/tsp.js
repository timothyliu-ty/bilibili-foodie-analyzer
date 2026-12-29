(function (root) {
  "use strict";

  const EPS = 1e-9;

  function isBetter(durA, distA, durB, distB) {
    if (durA < durB - EPS) return true;
    if (Math.abs(durA - durB) <= EPS && distA < distB - EPS) return true;
    return false;
  }

  function computePathCost(order, durations, distances) {
    let totalDur = 0;
    let totalDist = 0;
    for (let i = 0; i < order.length - 1; i++) {
      const a = order[i];
      const b = order[i + 1];
      totalDur += Number(durations[a][b]);
      totalDist += Number(distances[a][b]);
    }
    return [totalDur, totalDist];
  }

  function solveHeldKarp(durations, distances, startIdx) {
    const n = durations.length;
    const size = 1 << n;
    const totalStates = size * n;
    const dpDur = new Float64Array(totalStates);
    const dpDist = new Float64Array(totalStates);
    const parent = new Int32Array(totalStates);
    dpDur.fill(Infinity);
    dpDist.fill(Infinity);
    parent.fill(-1);

    if (startIdx !== null && startIdx !== undefined) {
      const idx = (1 << startIdx) * n + startIdx;
      dpDur[idx] = 0;
      dpDist[idx] = 0;
    } else {
      for (let s = 0; s < n; s++) {
        const idx = (1 << s) * n + s;
        dpDur[idx] = 0;
        dpDist[idx] = 0;
      }
    }

    const full = size - 1;
    for (let mask = 1; mask < size; mask++) {
      const base = mask * n;
      for (let u = 0; u < n; u++) {
        const curDur = dpDur[base + u];
        if (!Number.isFinite(curDur)) continue;
        const curDist = dpDist[base + u];
        const du = durations[u];
        const di = distances[u];
        let rem = full ^ mask;
        while (rem) {
          const lsb = rem & -rem;
          const v = 31 - Math.clz32(lsb);
          rem ^= lsb;
          const nmask = mask | lsb;
          const nidx = nmask * n + v;
          const ndur = curDur + Number(du[v]);
          const ndist = curDist + Number(di[v]);
          if (isBetter(ndur, ndist, dpDur[nidx], dpDist[nidx])) {
            dpDur[nidx] = ndur;
            dpDist[nidx] = ndist;
            parent[nidx] = u;
          }
        }
      }
    }

    let bestEnd = -1;
    let bestDur = Infinity;
    let bestDist = Infinity;
    const fullBase = full * n;
    for (let u = 0; u < n; u++) {
      if (isBetter(dpDur[fullBase + u], dpDist[fullBase + u], bestDur, bestDist)) {
        bestDur = dpDur[fullBase + u];
        bestDist = dpDist[fullBase + u];
        bestEnd = u;
      }
    }

    const order = [];
    let mask = full;
    let cur = bestEnd;
    while (cur !== -1) {
      order.push(cur);
      const prev = parent[mask * n + cur];
      mask ^= 1 << cur;
      cur = prev;
    }
    order.reverse();
    const [finalDur, finalDist] = computePathCost(order, durations, distances);
    return {
      order,
      totalDurationSec: finalDur,
      totalDistanceM: finalDist,
      exact: true,
    };
  }

  function nearestNeighbor(durations, distances, start) {
    const n = durations.length;
    const visited = new Uint8Array(n);
    const order = [start];
    visited[start] = 1;
    let cur = start;
    for (let step = 0; step < n - 1; step++) {
      let bestNext = -1;
      let bestDur = Infinity;
      let bestDist = Infinity;
      for (let nxt = 0; nxt < n; nxt++) {
        if (visited[nxt]) continue;
        const d = Number(durations[cur][nxt]);
        const dist = Number(distances[cur][nxt]);
        if (isBetter(d, dist, bestDur, bestDist)) {
          bestDur = d;
          bestDist = dist;
          bestNext = nxt;
        }
      }
      order.push(bestNext);
      visited[bestNext] = 1;
      cur = bestNext;
    }
    return order;
  }

  function improveDirected(order, durations, distances, fixedStart) {
    let best = order.slice();
    let [bestDur, bestDist] = computePathCost(best, durations, distances);
    const n = best.length;
    const minI = fixedStart ? 1 : 0;

    let improved = true;
    while (improved) {
      improved = false;

      // 1. Or-opt (len 1..3)
      for (let segLen = 1; segLen <= 3 && !improved; segLen++) {
        if (segLen >= n) continue;
        for (let i = minI; i <= n - segLen && !improved; i++) {
          const seg = best.slice(i, i + segLen);
          const rem = best.slice(0, i).concat(best.slice(i + segLen));
          for (let j = minI; j <= rem.length; j++) {
            if (j === i) continue;
            const cand = rem.slice(0, j).concat(seg, rem.slice(j));
            const [cdur, cdist] = computePathCost(cand, durations, distances);
            if (isBetter(cdur, cdist, bestDur, bestDist)) {
              best = cand;
              bestDur = cdur;
              bestDist = cdist;
              improved = true;
              break;
            }
          }
        }
      }

      if (improved) continue;

      // 2. Full-recomputed directed 2-opt (asymmetry-safe)
      for (let i = minI; i < n - 1 && !improved; i++) {
        for (let j = i + 1; j < n; j++) {
          const mid = best.slice(i, j + 1).reverse();
          const cand = best.slice(0, i).concat(mid, best.slice(j + 1));
          const [cdur, cdist] = computePathCost(cand, durations, distances);
          if (isBetter(cdur, cdist, bestDur, bestDist)) {
            best = cand;
            bestDur = cdur;
            bestDist = cdist;
            improved = true;
            break;
          }
        }
      }
    }
    return best;
  }

  function solveTsp(durations, distances, startIdx, exactLimit) {
    const limit = exactLimit === undefined ? 13 : exactLimit;
    const n = durations.length;
    if (n === 0) {
      return { order: [], totalDurationSec: 0, totalDistanceM: 0, exact: true };
    }
    if (n === 1) {
      return { order: [0], totalDurationSec: 0, totalDistanceM: 0, exact: true };
    }
    const hasStart = startIdx !== null && startIdx !== undefined;
    if (n <= limit) {
      return solveHeldKarp(durations, distances, hasStart ? startIdx : null);
    }

    const starts = hasStart ? [startIdx] : Array.from({ length: n }, (_, i) => i);
    let bestOrder = [];
    let bestDur = Infinity;
    let bestDist = Infinity;
    for (const s of starts) {
      const seed = nearestNeighbor(durations, distances, s);
      const refined = improveDirected(seed, durations, distances, hasStart);
      const [cdur, cdist] = computePathCost(refined, durations, distances);
      if (isBetter(cdur, cdist, bestDur, bestDist)) {
        bestOrder = refined;
        bestDur = cdur;
        bestDist = cdist;
      }
    }
    return {
      order: bestOrder,
      totalDurationSec: bestDur,
      totalDistanceM: bestDist,
      exact: false,
    };
  }

  const api = { solveTsp, computePathCost };
  if (typeof module !== "undefined" && module.exports) {
    module.exports = api;
  } else {
    root.BiliTsp = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this);
