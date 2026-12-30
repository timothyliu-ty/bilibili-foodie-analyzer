/**
 * Business-hours parser and Single-Day Time-Window Route Planner (TSPTW).
 *
 * Supports:
 * - Fixed optional starting point (restaurant, custom stop, or map click)
 * - Fixed optional ending point (including round trip when start == end)
 * - Arbitrary custom middle ("play" or "food") stops
 * - Visiting every selected stop strictly once
 * - Respecting split-shift, overlapping, 24h, past-midnight, and explicitly closed hours
 * - Preferring open windows that fit the full stay duration, waiting when early,
 *   and flagging closed-at-arrival conflicts
 */

const DAY_MINUTES = 1440;
const EPS = 1e-6;

export function parseTimeToMin(str) {
  if (typeof str !== 'string') return null;
  const normalized = str.trim().replace(/：/g, ':');
  const m = normalized.match(/^(\d{1,2}):(\d{2})$/);
  if (!m) return null;
  const h = Number(m[1]);
  const mm = Number(m[2]);
  if (!Number.isInteger(h) || !Number.isInteger(mm) || mm < 0 || mm > 59 || h < 0 || h > 24) {
    return null;
  }
  if (h === 24 && mm !== 0) return null;
  return h * 60 + mm;
}

export function formatMinToTime(totalMin) {
  if (!Number.isFinite(totalMin)) return '--:--';
  const rounded = Math.max(0, Math.round(totalMin));
  const dayOffset = Math.floor(rounded / DAY_MINUTES);
  const inDay = rounded % DAY_MINUTES;
  const hh = String(Math.floor(inDay / 60)).padStart(2, '0');
  const mm = String(inDay % 60).padStart(2, '0');
  return dayOffset > 0 ? `+${dayOffset}d ${hh}:${mm}` : `${hh}:${mm}`;
}

/**
 * Parse real-world Chinese / Amap / Dianping business hour strings into merged intervals.
 * Note: Day-of-week qualifiers (e.g. 周一至周五) are treated as daily schedules for single-day planning.
 *
 * Examples:
 * - "04:30-12:00" -> [[270, 720]]
 * - "10:00-14:00 16:30-22:00" -> [[600, 840], [990, 1320]]
 * - "05:30-19:30 05:30-17:30" -> [[330, 1170]]
 * - "11:00-02:00" or "11:00-次日02:00" -> [[0, 120], [660, 1560]]
 * - "24小时营业" / "00:00-23:59" -> alwaysOpen: true, windows: [[0, 1440]]
 * - "休息" / "暂停营业" / "closed" -> closed: true, windows: []
 */
export function parseOpenHours(hoursStr) {
  if (!hoursStr || typeof hoursStr !== 'string') {
    return { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: '' };
  }
  const clean = hoursStr
    .trim()
    .replace(/：/g, ':')
    .replace(/[—–~至到]/g, '-')
    .replace(/次日|凌晨/g, '');

  if (!clean) {
    return { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: hoursStr };
  }

  if (/休息|暂停营业|暂停|歇业|闭店|\bclosed\b/i.test(clean) && !/\d{1,2}:\d{2}/.test(clean)) {
    return { alwaysOpen: false, closed: true, unknown: false, windows: [], raw: hoursStr };
  }

  if (/24\s*小时|全天|00:00\s*-\s*(24:00|23:59)/.test(clean)) {
    return { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: hoursStr };
  }

  const regex = /(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})/g;
  const rawIntervals = [];
  let match;
  while ((match = regex.exec(clean)) !== null) {
    const start = parseTimeToMin(match[1]);
    let end = parseTimeToMin(match[2]);
    if (start === null || end === null) continue;
    if (end <= start) {
      // Past-midnight closing (e.g. 11:00-02:00 -> 660..1560 AND early-morning 0..120)
      end += DAY_MINUTES;
    }
    rawIntervals.push([start, end]);
    if (end > DAY_MINUTES) {
      const carryEnd = Math.min(DAY_MINUTES, end - DAY_MINUTES);
      if (carryEnd > 0) {
        rawIntervals.push([0, carryEnd]);
      }
    }
  }

  if (rawIntervals.length === 0) {
    return { alwaysOpen: true, closed: false, unknown: true, windows: [[0, DAY_MINUTES]], raw: hoursStr };
  }

  // Sort and merge overlapping or adjacent intervals
  rawIntervals.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
  const merged = [rawIntervals[0].slice()];
  for (let i = 1; i < rawIntervals.length; i++) {
    const [s, e] = rawIntervals[i];
    const last = merged[merged.length - 1];
    if (s <= last[1]) {
      last[1] = Math.max(last[1], e);
    } else {
      merged.push([s, e]);
    }
  }

  const coversWholeDay = merged.length === 1 && merged[0][0] === 0 && merged[0][1] >= DAY_MINUTES - 1;
  return { alwaysOpen: coversWholeDay, closed: false, unknown: false, windows: merged, raw: hoursStr };
}

export function haversineMeters(lat1, lon1, lat2, lon2) {
  const R = 6371000;
  const toRad = (deg) => (deg * Math.PI) / 180;
  const dLat = toRad(lat2 - lat1);
  const dLon = toRad(lon2 - lon1);
  const a =
    Math.sin(dLat / 2) ** 2 +
    Math.cos(toRad(lat1)) * Math.cos(toRad(lat2)) * Math.sin(dLon / 2) ** 2;
  return 2 * R * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
}

export function estimateFallbackTravel(a, b, mode = 'transit') {
  if (!a || !b) return { durationSec: 0, distanceM: 0, estimated: true };
  if (Math.abs(a.lat - b.lat) < 1e-6 && Math.abs(a.lon - b.lon) < 1e-6) {
    return { durationSec: 0, distanceM: 0, estimated: false };
  }
  const straight = haversineMeters(a.lat, a.lon, b.lat, b.lon);
  const roadFactor = mode === 'walking' ? 1.24 : 1.32;
  const distanceM = Math.max(50, Math.round(straight * roadFactor));
  if (mode === 'driving') {
    const speedMps = 26000 / 3600;
    return { durationSec: Math.round(distanceM / speedMps + 180), distanceM, estimated: true };
  }
  if (mode === 'walking') {
    const speedMps = 4500 / 3600;
    return { durationSec: Math.round(distanceM / speedMps), distanceM, estimated: true };
  }
  const speedMps = 18000 / 3600;
  return { durationSec: Math.round(distanceM / speedMps + 360), distanceM, estimated: true };
}

/**
 * Create a fast lookup function legCost(nodeA, nodeB) -> { durationSec, distanceM, estimated }
 */
export function buildLegCostFn(mode, matrixDoc) {
  const indexById = new Map();
  const storeIds = Array.isArray(matrixDoc?.storeIds) ? matrixDoc.storeIds : [];
  const size = Number(matrixDoc?.size) || 0;
  const durs = Array.isArray(matrixDoc?.durationsSecFlat) ? matrixDoc.durationsSecFlat : null;
  const dists = Array.isArray(matrixDoc?.distancesMFlat) ? matrixDoc.distancesMFlat : null;
  const matrixValid =
    size > 0 &&
    size === storeIds.length &&
    durs &&
    dists &&
    durs.length >= size * size &&
    dists.length >= size * size;

  if (matrixValid) {
    storeIds.forEach((sid, idx) => indexById.set(sid, idx));
  }

  return function legCost(a, b) {
    if (!a || !b) return { durationSec: 0, distanceM: 0, estimated: false };
    if (a.id && b.id && a.id === b.id) {
      return { durationSec: 0, distanceM: 0, estimated: false };
    }
    const ia = indexById.get(a.catalogStoreId || a.id);
    const ib = indexById.get(b.catalogStoreId || b.id);
    if (matrixValid && ia !== undefined && ib !== undefined) {
      const flatIdx = ia * size + ib;
      const dur = Number(durs[flatIdx]);
      const dist = Number(dists[flatIdx]);
      if (Number.isFinite(dur) && Number.isFinite(dist) && (ia === ib || dur > 0)) {
        return { durationSec: dur, distanceM: dist, estimated: false };
      }
    }
    return estimateFallbackTravel(a, b, mode);
  };
}

/**
 * Given arrival time (min) at a node and its parsed hours, compute visit timing & status.
 * Prefers the earliest open window that fits the entire dwell duration; falls back to
 * the earliest open window with arrival < close if none fits the full stay.
 */
function visitNodeAt(arrivalMin, node) {
  const dwellMin = Number.isFinite(node.stayMinutes) ? Math.max(0, node.stayMinutes) : 0;
  if (node.isAnchor) {
    return {
      arrivalMin,
      waitMin: 0,
      serviceStartMin: arrivalMin,
      departMin: arrivalMin + dwellMin,
      status: 'anchor',
      matchedWindow: null,
      conflictReason: null,
    };
  }

  if (node.parsedHours?.closed) {
    return {
      arrivalMin,
      waitMin: 0,
      serviceStartMin: arrivalMin,
      departMin: arrivalMin + dwellMin,
      status: 'closed',
      matchedWindow: null,
      conflictReason: `Closed (${node.openHours || 'closed today'})`,
    };
  }

  if (!node.parsedHours || node.parsedHours.alwaysOpen) {
    return {
      arrivalMin,
      waitMin: 0,
      serviceStartMin: arrivalMin,
      departMin: arrivalMin + dwellMin,
      status: 'open',
      matchedWindow: null,
      conflictReason: null,
    };
  }

  const windows = node.parsedHours.windows;
  // Pass 1: prefer the earliest window where the full stay fits before close
  for (const [open, close] of windows) {
    if (arrivalMin < close) {
      const waitMin = arrivalMin < open ? open - arrivalMin : 0;
      const serviceStartMin = arrivalMin + waitMin;
      const departMin = serviceStartMin + dwellMin;
      if (departMin <= close + EPS) {
        return {
          arrivalMin,
          waitMin,
          serviceStartMin,
          departMin,
          status: waitMin > 0 ? 'wait' : 'open',
          matchedWindow: [open, close],
          conflictReason: null,
        };
      }
    }
  }

  // Pass 2: fallback to earliest window where arrival < close (closing_soon)
  for (const [open, close] of windows) {
    if (arrivalMin < close) {
      const waitMin = arrivalMin < open ? open - arrivalMin : 0;
      const serviceStartMin = arrivalMin + waitMin;
      const departMin = serviceStartMin + dwellMin;
      return {
        arrivalMin,
        waitMin,
        serviceStartMin,
        departMin,
        status: 'closing_soon',
        matchedWindow: [open, close],
        conflictReason: `Closes at ${formatMinToTime(close)} before ${dwellMin}m stay ends`,
      };
    }
  }

  const lastClose = windows[windows.length - 1][1];
  return {
    arrivalMin,
    waitMin: 0,
    serviceStartMin: arrivalMin,
    departMin: arrivalMin + dwellMin,
    status: 'closed',
    matchedWindow: null,
    conflictReason: `Closed at arrival (closed ${formatMinToTime(lastClose)})`,
  };
}

function isBetterMetric(a, b) {
  if (a.closedCount !== b.closedCount) return a.closedCount < b.closedCount;
  if (a.closingSoonCount !== b.closingSoonCount) return a.closingSoonCount < b.closingSoonCount;
  if (Math.abs(a.finishMin - b.finishMin) > EPS) return a.finishMin < b.finishMin;
  if (Math.abs(a.totalTravelSec - b.totalTravelSec) > EPS) return a.totalTravelSec < b.totalTravelSec;
  return a.totalDistanceM < b.totalDistanceM - EPS;
}

function simulateIndexed(orderIndices, nodes, durMat, distMat, departureMin) {
  let curMin = departureMin;
  let closedCount = 0;
  let closingSoonCount = 0;
  let totalTravelSec = 0;
  let totalDistanceM = 0;

  for (let pos = 0; pos < orderIndices.length; pos++) {
    const idx = orderIndices[pos];
    const node = nodes[idx];
    if (pos > 0) {
      const prevIdx = orderIndices[pos - 1];
      const legSec = durMat[prevIdx][idx];
      const legDist = distMat[prevIdx][idx];
      totalTravelSec += legSec;
      totalDistanceM += legDist;
      curMin += legSec / 60;
    }
    const visit = visitNodeAt(curMin, node);
    if (visit.status === 'closed') closedCount += 1;
    if (visit.status === 'closing_soon') closingSoonCount += 1;
    curMin = visit.departMin;
  }

  return {
    closedCount,
    closingSoonCount,
    finishMin: curMin,
    totalTravelSec,
    totalDistanceM,
  };
}

function buildDetailedSchedule(orderIndices, nodes, durMat, distMat, estMat, departureMin) {
  const timeline = [];
  let curMin = departureMin;
  let closedCount = 0;
  let closingSoonCount = 0;
  let waitTotalMin = 0;
  let totalTravelSec = 0;
  let totalDistanceM = 0;
  let totalDwellMin = 0;

  for (let pos = 0; pos < orderIndices.length; pos++) {
    const idx = orderIndices[pos];
    const node = nodes[idx];
    let legDurationSec = 0;
    let legDistanceM = 0;
    let legEstimated = false;
    if (pos > 0) {
      const prevIdx = orderIndices[pos - 1];
      legDurationSec = durMat[prevIdx][idx];
      legDistanceM = distMat[prevIdx][idx];
      legEstimated = Boolean(estMat[prevIdx][idx]);
      totalTravelSec += legDurationSec;
      totalDistanceM += legDistanceM;
      curMin += legDurationSec / 60;
    }
    const visit = visitNodeAt(curMin, node);
    if (visit.status === 'closed') closedCount += 1;
    if (visit.status === 'closing_soon') closingSoonCount += 1;
    waitTotalMin += visit.waitMin;
    totalDwellMin += Math.max(0, visit.departMin - visit.serviceStartMin);
    curMin = visit.departMin;

    timeline.push({
      step: pos + 1,
      id: String(node.id || `node_${pos}`),
      name: String(node.name || 'Stop'),
      role: node.role,
      category: node.category || 'food',
      lat: node.lat,
      lon: node.lon,
      address: node.address || '',
      openHours: node.openHours || '',
      hoursUnknown: Boolean(node.parsedHours?.unknown),
      stayMinutes: node.stayMinutes || 0,
      legDurationSec,
      legDistanceM,
      legEstimated,
      arrivalMin: Math.round(visit.arrivalMin),
      arrivalTime: formatMinToTime(visit.arrivalMin),
      waitMin: Math.round(visit.waitMin),
      serviceStartMin: Math.round(visit.serviceStartMin),
      serviceStartTime: formatMinToTime(visit.serviceStartMin),
      departMin: Math.round(visit.departMin),
      departTime: formatMinToTime(visit.departMin),
      status: visit.status,
      conflictReason: visit.conflictReason,
    });
  }

  return {
    timeline,
    summary: {
      stopCount: timeline.length,
      closedCount,
      closingSoonCount,
      waitTotalMin: Math.round(waitTotalMin),
      totalDwellMin: Math.round(totalDwellMin),
      totalTravelSec: Math.round(totalTravelSec),
      totalDistanceM: Math.round(totalDistanceM),
      departureMin: Math.round(departureMin),
      departureTime: formatMinToTime(departureMin),
      finishMin: Math.round(curMin),
      finishTime: formatMinToTime(curMin),
    },
  };
}

/**
 * Bitmask Held-Karp DP over the free middle nodes (M <= 12).
 * Exact for finish time when conflict-free; polished with local search for multi-criteria labels.
 */
function solveExactDP(freeIndices, startIdx, endIdx, nodes, durMat, distMat, departureMin) {
  const m = freeIndices.length;
  if (m === 0) {
    const seq = [];
    if (startIdx !== null) seq.push(startIdx);
    if (endIdx !== null) seq.push(endIdx);
    return seq;
  }

  const startBase =
    startIdx !== null
      ? (() => {
          const v = visitNodeAt(departureMin, nodes[startIdx]);
          return {
            closedCount: v.status === 'closed' ? 1 : 0,
            closingSoonCount: v.status === 'closing_soon' ? 1 : 0,
            finishMin: v.departMin,
            totalTravelSec: 0,
            totalDistanceM: 0,
          };
        })()
      : null;

  const size = 1 << m;
  const totalStates = size * m;
  const dpClosed = new Int16Array(totalStates).fill(32767);
  const dpSoon = new Int16Array(totalStates).fill(32767);
  const dpFinish = new Float64Array(totalStates).fill(Infinity);
  const dpTravel = new Float64Array(totalStates).fill(Infinity);
  const dpDist = new Float64Array(totalStates).fill(Infinity);
  const parent = new Int16Array(totalStates).fill(-1);

  for (let i = 0; i < m; i++) {
    const nodeIdx = freeIndices[i];
    const stateIdx = (1 << i) * m + i;
    let arrivalMin = departureMin;
    let closed = 0;
    let soon = 0;
    let travel = 0;
    let dist = 0;
    if (startIdx !== null) {
      travel = durMat[startIdx][nodeIdx];
      dist = distMat[startIdx][nodeIdx];
      arrivalMin = startBase.finishMin + travel / 60;
      closed = startBase.closedCount;
      soon = startBase.closingSoonCount;
    }
    const v = visitNodeAt(arrivalMin, nodes[nodeIdx]);
    dpClosed[stateIdx] = closed + (v.status === 'closed' ? 1 : 0);
    dpSoon[stateIdx] = soon + (v.status === 'closing_soon' ? 1 : 0);
    dpFinish[stateIdx] = v.departMin;
    dpTravel[stateIdx] = travel;
    dpDist[stateIdx] = dist;
  }

  const fullMask = size - 1;
  for (let mask = 1; mask < size; mask++) {
    const base = mask * m;
    for (let i = 0; i < m; i++) {
      const sIdx = base + i;
      const curFinish = dpFinish[sIdx];
      if (!Number.isFinite(curFinish)) continue;
      const uNode = freeIndices[i];
      const curClosed = dpClosed[sIdx];
      const curSoon = dpSoon[sIdx];
      const curTravel = dpTravel[sIdx];
      const curDist = dpDist[sIdx];

      let rem = fullMask ^ mask;
      while (rem) {
        const lsb = rem & -rem;
        const j = 31 - Math.clz32(lsb);
        rem ^= lsb;
        const vNode = freeIndices[j];
        const legSec = durMat[uNode][vNode];
        const legDist = distMat[uNode][vNode];
        const visit = visitNodeAt(curFinish + legSec / 60, nodes[vNode]);

        const cand = {
          closedCount: curClosed + (visit.status === 'closed' ? 1 : 0),
          closingSoonCount: curSoon + (visit.status === 'closing_soon' ? 1 : 0),
          finishMin: visit.departMin,
          totalTravelSec: curTravel + legSec,
          totalDistanceM: curDist + legDist,
        };

        const nIdx = (mask | lsb) * m + j;
        const prevBest = {
          closedCount: dpClosed[nIdx],
          closingSoonCount: dpSoon[nIdx],
          finishMin: dpFinish[nIdx],
          totalTravelSec: dpTravel[nIdx],
          totalDistanceM: dpDist[nIdx],
        };

        if (isBetterMetric(cand, prevBest)) {
          dpClosed[nIdx] = cand.closedCount;
          dpSoon[nIdx] = cand.closingSoonCount;
          dpFinish[nIdx] = cand.finishMin;
          dpTravel[nIdx] = cand.totalTravelSec;
          dpDist[nIdx] = cand.totalDistanceM;
          parent[nIdx] = i;
        }
      }
    }
  }

  let bestLast = 0;
  let bestMetric = {
    closedCount: Infinity,
    closingSoonCount: Infinity,
    finishMin: Infinity,
    totalTravelSec: Infinity,
    totalDistanceM: Infinity,
  };

  const fullBase = fullMask * m;
  for (let i = 0; i < m; i++) {
    const sIdx = fullBase + i;
    let metric = {
      closedCount: dpClosed[sIdx],
      closingSoonCount: dpSoon[sIdx],
      finishMin: dpFinish[sIdx],
      totalTravelSec: dpTravel[sIdx],
      totalDistanceM: dpDist[sIdx],
    };
    if (endIdx !== null) {
      const uNode = freeIndices[i];
      const legSec = durMat[uNode][endIdx];
      const legDist = distMat[uNode][endIdx];
      const visit = visitNodeAt(metric.finishMin + legSec / 60, nodes[endIdx]);
      metric = {
        closedCount: metric.closedCount + (visit.status === 'closed' ? 1 : 0),
        closingSoonCount: metric.closingSoonCount + (visit.status === 'closing_soon' ? 1 : 0),
        finishMin: visit.departMin,
        totalTravelSec: metric.totalTravelSec + legSec,
        totalDistanceM: metric.totalDistanceM + legDist,
      };
    }
    if (isBetterMetric(metric, bestMetric)) {
      bestMetric = metric;
      bestLast = i;
    }
  }

  const midOrder = [];
  let mask = fullMask;
  let cur = bestLast;
  while (cur !== -1) {
    midOrder.push(freeIndices[cur]);
    const prev = parent[mask * m + cur];
    mask ^= 1 << cur;
    cur = prev;
  }
  midOrder.reverse();

  const fullOrder = [];
  if (startIdx !== null) fullOrder.push(startIdx);
  fullOrder.push(...midOrder);
  if (endIdx !== null) fullOrder.push(endIdx);
  return fullOrder;
}

function improveTimeWindowOrder(order, hasFixedStart, hasFixedEnd, nodes, durMat, distMat, departureMin) {
  let best = order.slice();
  let bestMetric = simulateIndexed(best, nodes, durMat, distMat, departureMin);
  const n = best.length;
  const minPos = hasFixedStart ? 1 : 0;
  const maxPosExclusive = hasFixedEnd ? n - 1 : n;
  const movableLen = maxPosExclusive - minPos;
  if (movableLen <= 1) return best;

  let improved = true;
  let rounds = 0;
  while (improved && rounds < 40) {
    improved = false;
    rounds += 1;

    for (let segLen = 1; segLen <= 3 && !improved; segLen++) {
      if (segLen >= movableLen) continue;
      for (let i = minPos; i <= maxPosExclusive - segLen && !improved; i++) {
        const seg = best.slice(i, i + segLen);
        const rem = best.slice(0, i).concat(best.slice(i + segLen));
        const maxInsert = maxPosExclusive - segLen;
        for (let j = minPos; j <= maxInsert; j++) {
          if (j === i) continue;
          const cand = rem.slice(0, j).concat(seg, rem.slice(j));
          const m = simulateIndexed(cand, nodes, durMat, distMat, departureMin);
          if (isBetterMetric(m, bestMetric)) {
            best = cand;
            bestMetric = m;
            improved = true;
            break;
          }
        }
      }
    }
    if (improved) continue;

    for (let i = minPos; i < maxPosExclusive - 1 && !improved; i++) {
      for (let j = i + 1; j < maxPosExclusive; j++) {
        const cand = best.slice();
        const tmp = cand[i];
        cand[i] = cand[j];
        cand[j] = tmp;
        const m = simulateIndexed(cand, nodes, durMat, distMat, departureMin);
        if (isBetterMetric(m, bestMetric)) {
          best = cand;
          bestMetric = m;
          improved = true;
          break;
        }
      }
    }
    if (improved) continue;

    for (let i = minPos; i < maxPosExclusive - 1 && !improved; i++) {
      for (let j = i + 2; j < maxPosExclusive; j++) {
        const cand = best
          .slice(0, i)
          .concat(best.slice(i, j + 1).reverse(), best.slice(j + 1));
        const m = simulateIndexed(cand, nodes, durMat, distMat, departureMin);
        if (isBetterMetric(m, bestMetric)) {
          best = cand;
          bestMetric = m;
          improved = true;
          break;
        }
      }
    }
  }
  return best;
}

function getLatestClose(node) {
  if (node.parsedHours?.closed) return -1;
  if (!node.parsedHours || node.parsedHours.alwaysOpen) return DAY_MINUTES * 2;
  const w = node.parsedHours.windows;
  return w[w.length - 1][1];
}

function getEarliestOpen(node) {
  if (node.parsedHours?.closed) return DAY_MINUTES * 2;
  if (!node.parsedHours || node.parsedHours.alwaysOpen) return 0;
  return node.parsedHours.windows[0][0];
}

function solveHeuristicTSPTW(freeIndices, startIdx, endIdx, nodes, durMat, distMat, departureMin) {
  const candidates = [];
  const weights = [0.0, 0.15, 0.4, 0.8, 1.5];

  for (const urgencyWeight of weights) {
    const remaining = new Set(freeIndices);
    const seq = [];
    let curIdx = startIdx;
    let curMin = departureMin;
    if (startIdx !== null) {
      seq.push(startIdx);
      curMin = visitNodeAt(departureMin, nodes[startIdx]).departMin;
    }

    while (remaining.size > 0) {
      let bestPick = null;
      let bestScore = Infinity;
      for (const candIdx of remaining) {
        const node = nodes[candIdx];
        const travelMin = curIdx !== null ? durMat[curIdx][candIdx] / 60 : 0;
        const visit = visitNodeAt(curMin + travelMin, node);
        const closedPenalty = visit.status === 'closed' ? 100000 : 0;
        const soonPenalty = visit.status === 'closing_soon' ? 2000 : 0;
        const latestClose = getLatestClose(node);
        const slack = Math.max(0, latestClose - visit.serviceStartMin);
        const score =
          closedPenalty +
          soonPenalty +
          travelMin +
          visit.waitMin * 1.15 +
          urgencyWeight * slack * 0.25;
        if (score < bestScore) {
          bestScore = score;
          bestPick = candIdx;
        }
      }
      remaining.delete(bestPick);
      const travelMin = curIdx !== null ? durMat[curIdx][bestPick] / 60 : 0;
      curMin = visitNodeAt(curMin + travelMin, nodes[bestPick]).departMin;
      curIdx = bestPick;
      seq.push(bestPick);
    }
    if (endIdx !== null) seq.push(endIdx);
    candidates.push(seq);
  }

  const deadlineSeed = freeIndices
    .slice()
    .sort(
      (a, b) =>
        getLatestClose(nodes[a]) - getLatestClose(nodes[b]) ||
        getEarliestOpen(nodes[a]) - getEarliestOpen(nodes[b])
    );
  const deadlineSeq = [];
  if (startIdx !== null) deadlineSeq.push(startIdx);
  deadlineSeq.push(...deadlineSeed);
  if (endIdx !== null) deadlineSeq.push(endIdx);
  candidates.push(deadlineSeq);

  let bestOrder = candidates[0];
  let bestMetric = simulateIndexed(bestOrder, nodes, durMat, distMat, departureMin);

  for (const seed of candidates) {
    const refined = improveTimeWindowOrder(
      seed,
      startIdx !== null,
      endIdx !== null,
      nodes,
      durMat,
      distMat,
      departureMin
    );
    const m = simulateIndexed(refined, nodes, durMat, distMat, departureMin);
    if (isBetterMetric(m, bestMetric)) {
      bestOrder = refined;
      bestMetric = m;
    }
  }
  return bestOrder;
}

function normalizeAnchor(point, fallbackId) {
  if (!point || !Number.isFinite(Number(point.lat)) || !Number.isFinite(Number(point.lon))) {
    return null;
  }
  return {
    ...point,
    id: String(point.id || fallbackId),
    name: String(point.name || fallbackId),
    lat: Number(point.lat),
    lon: Number(point.lon),
  };
}

export function planTimeWindowRoute({
  stops = [],
  startPoint = null,
  endPoint = null,
  sameStartEnd = false,
  departureTime = '08:30',
  mode = 'transit',
  matrixDoc = null,
  exactLimit = 12,
} = {}) {
  let departureMin = 8 * 60 + 30;
  if (typeof departureTime === 'number' && Number.isFinite(departureTime)) {
    departureMin = Math.max(0, Math.min(DAY_MINUTES - 1, Math.round(departureTime)));
  } else if (typeof departureTime === 'string') {
    const parsed = parseTimeToMin(departureTime);
    if (parsed !== null) departureMin = parsed;
  }

  const normStart = normalizeAnchor(startPoint, 'start_anchor');
  const normEnd = sameStartEnd && normStart ? { ...normStart } : normalizeAnchor(endPoint, 'end_anchor');
  const isRoundTrip = Boolean(
    normStart && normEnd && (sameStartEnd || normStart.id === normEnd.id)
  );

  // Deduplicate stops by id so every stop is visited strictly once
  const uniqueStops = [];
  const seenIds = new Set();
  for (const s of Array.isArray(stops) ? stops : []) {
    if (!s || !s.id) continue;
    const sid = String(s.id);
    if (seenIds.has(sid)) continue;
    if (!Number.isFinite(Number(s.lat)) || !Number.isFinite(Number(s.lon))) continue;
    seenIds.add(sid);
    uniqueStops.push({
      ...s,
      id: sid,
      lat: Number(s.lat),
      lon: Number(s.lon),
      stayMinutes: Number.isFinite(Number(s.stayMinutes)) ? Math.max(0, Number(s.stayMinutes)) : undefined,
    });
  }

  const nodes = [];
  let startIdx = null;
  let endIdx = null;
  const freeIndices = [];

  const startMatchesStop = normStart ? uniqueStops.find((s) => s.id === normStart.id) : null;
  const endMatchesStop = normEnd ? uniqueStops.find((s) => s.id === normEnd.id) : null;

  if (normStart) {
    const src = startMatchesStop || normStart;
    const treatAsAnchor = !startMatchesStop;
    startIdx = nodes.length;
    nodes.push({
      ...src,
      role: 'start',
      isAnchor: treatAsAnchor,
      stayMinutes: startMatchesStop ? (src.stayMinutes ?? 35) : 0,
      parsedHours: treatAsAnchor ? { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: '' } : parseOpenHours(src.openHours),
    });
  }

  for (const s of uniqueStops) {
    if (startMatchesStop && s.id === startMatchesStop.id) continue;
    if (!isRoundTrip && endMatchesStop && s.id === endMatchesStop.id) continue;
    const idx = nodes.length;
    freeIndices.push(idx);
    nodes.push({
      ...s,
      role: s.category === 'play' ? 'play' : 'stop',
      isAnchor: false,
      stayMinutes: s.stayMinutes !== undefined ? s.stayMinutes : s.category === 'play' ? 60 : 35,
      parsedHours: parseOpenHours(s.openHours),
    });
  }

  if (normEnd) {
    if (isRoundTrip) {
      endIdx = nodes.length;
      nodes.push({
        ...nodes[startIdx],
        id: `${nodes[startIdx].id}__return`,
        catalogStoreId: nodes[startIdx].catalogStoreId || nodes[startIdx].id,
        role: 'return',
        isAnchor: true,
        stayMinutes: 0,
        parsedHours: { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: '' },
      });
    } else {
      const src = endMatchesStop || normEnd;
      const treatAsAnchor = !endMatchesStop;
      endIdx = nodes.length;
      nodes.push({
        ...src,
        role: 'end',
        isAnchor: treatAsAnchor,
        stayMinutes: endMatchesStop ? (src.stayMinutes ?? 35) : 0,
        parsedHours: treatAsAnchor ? { alwaysOpen: true, closed: false, unknown: false, windows: [[0, DAY_MINUTES]], raw: '' } : parseOpenHours(src.openHours),
      });
    }
  }

  if (nodes.length === 0) {
    return {
      mode,
      exact: true,
      isRoundTrip: false,
      timeline: [],
      summary: {
        stopCount: 0,
        closedCount: 0,
        closingSoonCount: 0,
        waitTotalMin: 0,
        totalDwellMin: 0,
        totalTravelSec: 0,
        totalDistanceM: 0,
        departureMin,
        departureTime: formatMinToTime(departureMin),
        finishMin: departureMin,
        finishTime: formatMinToTime(departureMin),
      },
    };
  }

  const legCost = buildLegCostFn(mode, matrixDoc);
  const N = nodes.length;
  const durMat = Array.from({ length: N }, () => new Float64Array(N));
  const distMat = Array.from({ length: N }, () => new Float64Array(N));
  const estMat = Array.from({ length: N }, () => new Uint8Array(N));

  for (let i = 0; i < N; i++) {
    for (let j = 0; j < N; j++) {
      if (i === j) continue;
      const c = legCost(nodes[i], nodes[j]);
      durMat[i][j] = c.durationSec;
      distMat[i][j] = c.distanceM;
      estMat[i][j] = c.estimated ? 1 : 0;
    }
  }

  let bestOrder;
  let exact = false;
  if (freeIndices.length <= exactLimit) {
    bestOrder = solveExactDP(freeIndices, startIdx, endIdx, nodes, durMat, distMat, departureMin);
    bestOrder = improveTimeWindowOrder(
      bestOrder,
      startIdx !== null,
      endIdx !== null,
      nodes,
      durMat,
      distMat,
      departureMin
    );
    exact = true;
  } else {
    bestOrder = solveHeuristicTSPTW(freeIndices, startIdx, endIdx, nodes, durMat, distMat, departureMin);
    exact = false;
  }

  const detailed = buildDetailedSchedule(bestOrder, nodes, durMat, distMat, estMat, departureMin);
  return {
    mode,
    exact,
    isRoundTrip,
    ...detailed,
  };
}
