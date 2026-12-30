import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import {
  parseOpenHours,
  parseTimeToMin,
  formatMinToTime,
  planTimeWindowRoute,
  haversineMeters,
} from '../lib/planner.js';
import { wgs84ToGcj02, gcj02ToWgs84 } from '../lib/geo.js';

const seedPath = path.resolve(process.cwd(), 'data/nanjing_seed.json');
const seedData = JSON.parse(fs.readFileSync(seedPath, 'utf8'));

test('parseOpenHours handles breakfast, split shifts, overlapping, midnight, 24h, closed, and unknown', () => {
  assert.deepEqual(parseOpenHours('04:30-12:00').windows, [[270, 720]]);
  assert.deepEqual(parseOpenHours('10:00-14:00 16:30-22:00').windows, [
    [600, 840],
    [990, 1320],
  ]);
  assert.deepEqual(parseOpenHours('05:30-19:30 05:30-17:30').windows, [[330, 1170]]);
  // Past-midnight closing includes early-morning wraparound [0, 120] AND [660, 1560]
  assert.deepEqual(parseOpenHours('11:00-02:00').windows, [
    [0, 120],
    [660, 1560],
  ]);
  assert.deepEqual(parseOpenHours('11:00-次日02:00').windows, [
    [0, 120],
    [660, 1560],
  ]);
  assert.equal(parseOpenHours('24小时营业').alwaysOpen, true);
  assert.equal(parseOpenHours('00:00-23:59').alwaysOpen, true);
  assert.equal(parseOpenHours('').alwaysOpen, true);
  // Explicitly closed strings must NOT become alwaysOpen
  const closed = parseOpenHours('暂停营业');
  assert.equal(closed.closed, true);
  assert.equal(closed.alwaysOpen, false);
  assert.deepEqual(closed.windows, []);
  // Unparseable non-empty strings mark unknown: true
  const unknown = parseOpenHours('不定休');
  assert.equal(unknown.unknown, true);
});

test('all 23 real Nanjing seed stores parse cleanly without throwing', () => {
  assert.equal(seedData.stores.length, 23);
  for (const s of seedData.stores) {
    const parsed = parseOpenHours(s.openHours);
    assert.ok(parsed.windows.length >= 1, `Expected windows for ${s.name}: ${s.openHours}`);
    for (const [open, close] of parsed.windows) {
      assert.ok(close > open, `Invalid window [${open}, ${close}] for ${s.name}`);
    }
  }
});

test('time formatting supports next-day past-midnight hours', () => {
  assert.equal(parseTimeToMin('08:30'), 510);
  assert.equal(formatMinToTime(510), '08:30');
  assert.equal(formatMinToTime(1500), '+1d 01:00');
});

test('early-morning departure at 00:30 can visit 11:00-02:00 late-night shop immediately', () => {
  const plan = planTimeWindowRoute({
    stops: [
      {
        id: 'steak',
        name: '地摊牛排',
        lat: 32.04,
        lon: 118.79,
        openHours: '11:00-02:00',
        stayMinutes: 40,
      },
    ],
    departureTime: '00:30',
    mode: 'driving',
  });
  assert.equal(plan.summary.closedCount, 0);
  assert.equal(plan.timeline[0].status, 'open');
  assert.equal(plan.timeline[0].waitMin, 0);
});

test('split-shift visit prefers waiting for next shift when current shift cannot fit stay', () => {
  const plan = planTimeWindowRoute({
    stops: [
      {
        id: 'split_shop',
        name: '怪味焖锅',
        lat: 32.04,
        lon: 118.79,
        openHours: '10:00-14:00 17:00-21:00',
        stayMinutes: 45,
      },
    ],
    departureTime: '13:50',
    mode: 'driving',
  });
  assert.equal(plan.summary.closedCount, 0);
  assert.equal(plan.summary.closingSoonCount, 0);
  assert.equal(plan.timeline[0].status, 'wait');
  assert.equal(plan.timeline[0].serviceStartTime, '17:00');
});

test('explicitly closed shop is flagged as closed conflict', () => {
  const plan = planTimeWindowRoute({
    stops: [
      {
        id: 'closed_shop',
        name: '某歇业店',
        lat: 32.04,
        lon: 118.79,
        openHours: '暂停营业',
        stayMinutes: 30,
      },
    ],
    departureTime: '10:00',
  });
  assert.equal(plan.summary.closedCount, 1);
  assert.equal(plan.timeline[0].status, 'closed');
});

test('planner schedules breakfast first, play stop midday, and dinner later in a round trip', () => {
  const hotel = {
    id: 'hotel_xinjiekou',
    name: '新街口酒店',
    lat: 32.0418,
    lon: 118.7841,
    isAnchor: true,
    openHours: '',
  };
  const stops = [
    {
      id: 'dinner_spot',
      name: '怪味焖锅',
      category: 'food',
      lat: 32.043,
      lon: 118.785,
      openHours: '16:30-22:00',
      stayMinutes: 45,
    },
    {
      id: 'play_museum',
      name: '南京博物院',
      category: 'play',
      lat: 32.0423,
      lon: 118.8199,
      openHours: '09:00-17:00',
      stayMinutes: 90,
    },
    {
      id: 'breakfast_spot',
      name: '夏记早点',
      category: 'food',
      lat: 32.045,
      lon: 118.782,
      openHours: '04:30-11:30',
      stayMinutes: 30,
    },
  ];

  const plan = planTimeWindowRoute({
    stops,
    startPoint: hotel,
    sameStartEnd: true,
    departureTime: '08:30',
    mode: 'driving',
  });

  assert.equal(plan.isRoundTrip, true);
  assert.equal(plan.summary.closedCount, 0);
  assert.equal(plan.timeline.length, 5);
  assert.equal(plan.timeline[0].id, 'hotel_xinjiekou');
  assert.equal(plan.timeline[0].role, 'start');
  assert.equal(plan.timeline[1].id, 'breakfast_spot');
  assert.equal(plan.timeline[2].id, 'play_museum');
  assert.equal(plan.timeline[3].id, 'dinner_spot');
  assert.equal(plan.timeline[4].role, 'return');
  assert.equal(plan.timeline[4].name, '新街口酒店');

  const middleIds = plan.timeline.slice(1, -1).map((t) => t.id);
  assert.equal(new Set(middleIds).size, 3);
});

test('distinct start and end ids with identical coordinates stay distinct (not round trip)', () => {
  const plan = planTimeWindowRoute({
    stops: [{ id: 's1', name: 'A', lat: 32.05, lon: 118.79, openHours: '08:00-20:00', stayMinutes: 30 }],
    startPoint: { id: 'station_north_exit', name: 'North Exit', lat: 32.04, lon: 118.78 },
    endPoint: { id: 'station_south_exit', name: 'South Exit', lat: 32.04, lon: 118.78 },
    sameStartEnd: false,
    departureTime: '09:00',
  });
  assert.equal(plan.isRoundTrip, false);
  assert.equal(plan.timeline[2].id, 'station_south_exit');
  assert.equal(plan.timeline[2].name, 'South Exit');
  assert.equal(plan.timeline[2].role, 'end');
});

test('planner supports distinct start and end anchors without revisiting stops', () => {
  const start = { id: 'nanjing_south', name: '南京南站', lat: 31.9712, lon: 118.7928, isAnchor: true };
  const end = { id: 'xuanwu_lake', name: '玄武湖', lat: 32.0744, lon: 118.7955, isAnchor: true };
  const stops = seedData.stores.slice(0, 5).map((s) => ({
    id: s.storeId,
    catalogStoreId: s.storeId,
    name: s.name,
    lat: s.lat,
    lon: s.lon,
    openHours: s.openHours,
    stayMinutes: 30,
    category: 'food',
  }));

  const plan = planTimeWindowRoute({
    stops,
    startPoint: start,
    endPoint: end,
    sameStartEnd: false,
    departureTime: '09:00',
    mode: 'transit',
    matrixDoc: seedData.matrices.transit,
  });

  assert.equal(plan.isRoundTrip, false);
  assert.equal(plan.timeline.length, 7);
  assert.equal(plan.timeline[0].id, 'nanjing_south');
  assert.equal(plan.timeline[plan.timeline.length - 1].id, 'xuanwu_lake');
  const visited = plan.timeline.map((x) => x.id);
  assert.equal(new Set(visited).size, 7);
});

test('planner deduplicates stops, handles empty list, and ignores NaN coordinates', () => {
  const empty = planTimeWindowRoute({ stops: [], departureTime: '09:00' });
  assert.equal(empty.timeline.length, 0);

  const plan = planTimeWindowRoute({
    stops: [
      { id: 'dup', name: 'Shop 1', lat: 32.04, lon: 118.78, openHours: '09:00-18:00', stayMinutes: 30 },
      { id: 'dup', name: 'Shop 1 Dup', lat: 32.04, lon: 118.78, openHours: '09:00-18:00', stayMinutes: 30 },
      { id: 'bad', name: 'Bad Coords', lat: Number.NaN, lon: 118.78, openHours: '09:00-18:00' },
    ],
    departureTime: Number.NaN,
  });
  assert.equal(plan.timeline.length, 1);
  assert.equal(plan.timeline[0].id, 'dup');
});

test('planner flags closed-at-arrival conflicts cleanly for afternoon departures', () => {
  const stops = [
    {
      id: 'breakfast_only',
      name: '夏记早点',
      lat: 32.03,
      lon: 118.78,
      openHours: '04:30-12:00',
      stayMinutes: 30,
      category: 'food',
    },
    {
      id: 'open_afternoon',
      name: '地摊牛排',
      lat: 32.04,
      lon: 118.79,
      openHours: '11:00-02:00',
      stayMinutes: 40,
      category: 'food',
    },
  ];

  const plan = planTimeWindowRoute({
    stops,
    departureTime: '14:00',
    mode: 'driving',
  });

  assert.equal(plan.summary.closedCount, 1);
  const breakfastStep = plan.timeline.find((t) => t.id === 'breakfast_only');
  assert.equal(breakfastStep.status, 'closed');
  assert.match(breakfastStep.conflictReason, /Closed at arrival/);
});

test('planner handles all 23 Nanjing stores + custom play stop cleanly with no duplicates', () => {
  const stops = [
    ...seedData.stores.map((s) => ({
      id: s.storeId,
      catalogStoreId: s.storeId,
      name: s.name,
      lat: s.lat,
      lon: s.lon,
      openHours: s.openHours,
      stayMinutes: 25,
      category: 'food',
    })),
    {
      id: 'play_fuzimiao',
      name: '夫子庙',
      lat: 32.0204,
      lon: 118.7828,
      openHours: '09:00-22:00',
      stayMinutes: 60,
      category: 'play',
    },
  ];
  const plan = planTimeWindowRoute({
    stops,
    startPoint: { id: 'station_south', name: '南京南站', lat: 31.9712, lon: 118.7928, isAnchor: true },
    sameStartEnd: true,
    departureTime: '07:30',
    mode: 'transit',
    matrixDoc: seedData.matrices.transit,
  });

  assert.equal(plan.exact, false);
  assert.equal(plan.timeline.length, 26);
  assert.equal(plan.timeline[0].id, 'station_south');
  assert.equal(plan.timeline[25].role, 'return');
  const middleIds = plan.timeline.slice(1, -1).map((x) => x.id);
  assert.equal(new Set(middleIds).size, 24);
});

test('GCJ-02 <-> WGS-84 conversion round-trips within 1 meter in Nanjing', () => {
  const wgsLng = 118.7841;
  const wgsLat = 32.0418;
  const [gcjLng, gcjLat] = wgs84ToGcj02(wgsLng, wgsLat);
  assert.ok(Math.abs(gcjLng - wgsLng) > 0.001, 'Expected non-zero GCJ-02 shift in Nanjing');
  const [backLng, backLat] = gcj02ToWgs84(gcjLng, gcjLat);
  const errM = haversineMeters(wgsLat, wgsLng, backLat, backLng);
  assert.ok(errM < 1.0, `Expected <1m round-trip error, got ${errM.toFixed(3)}m`);
});
