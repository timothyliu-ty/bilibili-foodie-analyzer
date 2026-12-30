import express from 'express';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { initializeApp, applicationDefault, getApps } from 'firebase-admin/app';
import { getAuth } from 'firebase-admin/auth';
import { getFirestore } from 'firebase-admin/firestore';
import { planTimeWindowRoute } from './lib/planner.js';
import { gcj02ToWgs84, outOfChina } from './lib/geo.js';

const __filename = fileURLToPath(import.meta.url);
const __dirname = path.dirname(__filename);

const ALLOWED_OWNER_EMAIL = (process.env.ALLOWED_OWNER_EMAIL || '').trim().toLowerCase();
if (!ALLOWED_OWNER_EMAIL) {
  throw new Error('ALLOWED_OWNER_EMAIL environment variable is required (fail-closed).');
}

const ENV_AMAP_KEY = (process.env.AMAP_WEBSERVICE_KEY || '').trim();
const GOOGLE_MAPS_API_KEY = (process.env.GOOGLE_MAPS_API_KEY || '').trim();
const NOMINATIM_CONTACT = (
  process.env.NOMINATIM_CONTACT || 'https://github.com/timothyliu-ty/bilibili-foodie-analyzer'
).trim();

const firebaseConfigPath = path.join(__dirname, 'firebase-applet-config.json');
const firebaseConfig = JSON.parse(fs.readFileSync(firebaseConfigPath, 'utf8'));
const seedDataPath = path.join(__dirname, 'data', 'nanjing_seed.json');
const seedData = JSON.parse(fs.readFileSync(seedDataPath, 'utf8'));

const adminApp = getApps().length
  ? getApps()[0]
  : initializeApp({
      credential: applicationDefault(),
      projectId: firebaseConfig.projectId,
    });

const adminAuth = getAuth(adminApp);
const adminDb = getFirestore(adminApp, firebaseConfig.firestoreDatabaseId);

let catalogSeedPromise = null;

// In-memory cache of the owner's server-only Amap key (never exposed to browser)
const ownerAmapKeyCache = new Map();

// Shared 10-min TTL LRU cache for place search results
const SEARCH_CACHE_TTL_MS = 10 * 60 * 1000;
const SEARCH_CACHE_MAX = 250;
const searchCache = new Map();
let lastNominatimCallMs = 0;
let nominatimQueue = Promise.resolve();

function getCachedSearch(key) {
  const entry = searchCache.get(key);
  if (!entry) return null;
  if (Date.now() - entry.ts > SEARCH_CACHE_TTL_MS) {
    searchCache.delete(key);
    return null;
  }
  searchCache.delete(key);
  searchCache.set(key, entry);
  return entry.results;
}

function setCachedSearch(key, results) {
  if (searchCache.size >= SEARCH_CACHE_MAX) {
    const oldestKey = searchCache.keys().next().value;
    if (oldestKey !== undefined) searchCache.delete(oldestKey);
  }
  searchCache.set(key, { ts: Date.now(), results });
}

function normalizeChinaGcjCoords(lat, lng) {
  if (!outOfChina(lng, lat)) {
    const [wgsLng, wgsLat] = gcj02ToWgs84(lng, lat);
    return { lat: Number(wgsLat.toFixed(6)), lon: Number(wgsLng.toFixed(6)) };
  }
  return { lat: Number(lat.toFixed(6)), lon: Number(lng.toFixed(6)) };
}

async function getOwnerAmapKey(uid) {
  if (ENV_AMAP_KEY) return ENV_AMAP_KEY;
  if (ownerAmapKeyCache.has(uid)) {
    return ownerAmapKeyCache.get(uid);
  }
  try {
    const snap = await adminDb.collection('ownerSecrets').doc(uid).get();
    const key = snap.exists ? String(snap.data()?.amapKey || '').trim() : '';
    ownerAmapKeyCache.set(uid, key);
    return key;
  } catch (err) {
    console.warn('Could not read ownerSecrets doc:', err?.message || err);
    return '';
  }
}

async function validateAmapWebServiceKey(key) {
  const params = new URLSearchParams({
    keywords: '南京',
    city: '南京',
    offset: '1',
    key,
  });
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 7000);
  try {
    const resp = await fetch(`https://restapi.amap.com/v3/place/text?${params.toString()}`, {
      signal: controller.signal,
    });
    if (!resp.ok) {
      return { ok: false, error: `Amap returned HTTP ${resp.status}` };
    }
    const data = await resp.json();
    if (data.status === '1') {
      return { ok: true };
    }
    return { ok: false, error: data.info || data.infocode || 'Invalid Amap WebService key' };
  } catch (err) {
    return { ok: false, error: err?.message || 'Failed to reach Amap API' };
  } finally {
    clearTimeout(timer);
  }
}

async function queryAmapPlacesAndGeocode(query, amapKey) {
  if (!amapKey) return [];
  const cacheKey = `amap::${query.toLowerCase()}`;
  const cached = getCachedSearch(cacheKey);
  if (cached) return cached;

  const results = [];
  const seen = new Set();

  // 1. Amap POI Text Search (best for hotels, shops, addresses, landmarks, attractions in Nanjing)
  {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const params = new URLSearchParams({
        keywords: query,
        city: '南京',
        citylimit: 'true',
        offset: '8',
        extensions: 'all',
        key: amapKey,
      });
      const resp = await fetch(`https://restapi.amap.com/v3/place/text?${params.toString()}`, {
        signal: controller.signal,
      });
      if (resp.ok) {
        const data = await resp.json();
        if (data.status === '1' && Array.isArray(data.pois)) {
          for (const poi of data.pois) {
            const locStr = typeof poi.location === 'string' ? poi.location : '';
            const [lngStr, latStr] = locStr.split(',');
            const gcjLng = Number(lngStr);
            const gcjLat = Number(latStr);
            if (!Number.isFinite(gcjLat) || !Number.isFinite(gcjLng)) continue;
            const coords = normalizeChinaGcjCoords(gcjLat, gcjLng);
            const name = String(poi.name || query).trim().slice(0, 160);
            const rawAddr = typeof poi.address === 'string' ? poi.address : '';
            const district = typeof poi.adname === 'string' ? poi.adname : '';
            const fullAddr = [district, rawAddr].filter(Boolean).join(' · ').slice(0, 220);
            const biz = poi.biz_ext && typeof poi.biz_ext === 'object' ? poi.biz_ext : {};
            const openHours =
              typeof biz.open_time === 'string'
                ? biz.open_time.trim().slice(0, 120)
                : typeof biz.opentime2 === 'string'
                ? biz.opentime2.trim().slice(0, 120)
                : '';
            const dedupKey = `${name}::${coords.lat.toFixed(4)},${coords.lon.toFixed(4)}`;
            if (seen.has(dedupKey)) continue;
            seen.add(dedupKey);
            const typeStr = String(poi.type || '');
            const isFood = /餐饮|小吃|咖啡|茶艺|甜品|火锅|面馆/.test(typeStr);
            const isAnchor = /住宿|酒店|宾馆|火车站|地铁站|机场|公交|商务住宅/.test(typeStr);
            results.push({
              id: `amap_${String(poi.id || results.length).slice(0, 80)}`,
              name,
              address: fullAddr || rawAddr,
              lat: coords.lat,
              lon: coords.lon,
              openHours,
              category: isFood ? 'food' : isAnchor ? 'anchor' : 'play',
              source: 'amap',
            });
          }
        }
      }
    } catch (err) {
      console.warn('Amap place/text warning:', err?.message || err);
    } finally {
      clearTimeout(timer);
    }
  }

  // 2. Amap Geocode fallback for pure street addresses if POI search returned < 2 results
  if (results.length < 2) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const params = new URLSearchParams({
        address: query,
        city: '南京',
        key: amapKey,
      });
      const resp = await fetch(`https://restapi.amap.com/v3/geocode/geo?${params.toString()}`, {
        signal: controller.signal,
      });
      if (resp.ok) {
        const data = await resp.json();
        if (data.status === '1' && Array.isArray(data.geocodes)) {
          for (const g of data.geocodes.slice(0, 3)) {
            const locStr = typeof g.location === 'string' ? g.location : '';
            const [lngStr, latStr] = locStr.split(',');
            const gcjLng = Number(lngStr);
            const gcjLat = Number(latStr);
            if (!Number.isFinite(gcjLat) || !Number.isFinite(gcjLng)) continue;
            const coords = normalizeChinaGcjCoords(gcjLat, gcjLng);
            const formatted = String(g.formatted_address || query).slice(0, 220);
            const dedupKey = `${formatted}::${coords.lat.toFixed(4)},${coords.lon.toFixed(4)}`;
            if (seen.has(dedupKey)) continue;
            seen.add(dedupKey);
            results.push({
              id: `amapgeo_${results.length}_${Math.round(coords.lat * 1e4)}`,
              name: formatted.slice(0, 160),
              address: formatted,
              lat: coords.lat,
              lon: coords.lon,
              openHours: '',
              category: 'anchor',
              source: 'amap',
            });
          }
        }
      }
    } catch (err) {
      console.warn('Amap geocode warning:', err?.message || err);
    } finally {
      clearTimeout(timer);
    }
  }

  if (results.length > 0) {
    setCachedSearch(cacheKey, results);
  }
  return results;
}

async function queryGooglePlacesAndGeocode(query) {
  if (!GOOGLE_MAPS_API_KEY) return [];
  const cacheKey = `gmaps::${query.toLowerCase()}`;
  const cached = getCachedSearch(cacheKey);
  if (cached) return cached;

  const results = [];
  const seen = new Set();

  {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const resp = await fetch('https://places.googleapis.com/v1/places:searchText', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Goog-Api-Key': GOOGLE_MAPS_API_KEY,
          'X-Goog-FieldMask': 'places.id,places.displayName,places.formattedAddress,places.location,places.types',
        },
        body: JSON.stringify({
          textQuery: query.includes('南京') ? query : `南京 ${query}`,
          languageCode: 'zh-CN',
          regionCode: 'CN',
          pageSize: 6,
          locationBias: {
            circle: {
              center: { latitude: 32.0418, longitude: 118.7841 },
              radius: 50000.0,
            },
          },
        }),
        signal: controller.signal,
      });
      if (resp.ok) {
        const data = await resp.json();
        for (const p of Array.isArray(data.places) ? data.places : []) {
          const lat = Number(p.location?.latitude);
          const lng = Number(p.location?.longitude);
          if (!Number.isFinite(lat) || !Number.isFinite(lng)) continue;
          const coords = normalizeChinaGcjCoords(lat, lng);
          const name = String(p.displayName?.text || query).trim().slice(0, 160);
          const address = String(p.formattedAddress || '').slice(0, 220);
          const dedupKey = `${name}::${coords.lat.toFixed(4)},${coords.lon.toFixed(4)}`;
          if (seen.has(dedupKey)) continue;
          seen.add(dedupKey);
          const types = Array.isArray(p.types) ? p.types : [];
          const isFood = types.some((t) => /restaurant|cafe|bakery|food|meal/.test(String(t)));
          results.push({
            id: `gplace_${String(p.id || results.length).slice(0, 80)}`,
            name,
            address,
            lat: coords.lat,
            lon: coords.lon,
            openHours: '',
            category: isFood ? 'food' : 'play',
            source: 'map_search',
          });
        }
      }
    } catch (err) {
      console.warn('Google Places search warning:', err?.message || err);
    } finally {
      clearTimeout(timer);
    }
  }

  if (results.length < 3) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const params = new URLSearchParams({
        address: query.includes('南京') ? query : `南京 ${query}`,
        language: 'zh-CN',
        region: 'cn',
        bounds: '31.55,118.35|32.45,119.25',
        key: GOOGLE_MAPS_API_KEY,
      });
      const resp = await fetch(
        `https://maps.googleapis.com/maps/api/geocode/json?${params.toString()}`,
        { signal: controller.signal }
      );
      if (resp.ok) {
        const data = await resp.json();
        for (const item of Array.isArray(data.results) ? data.results.slice(0, 4) : []) {
          const lat = Number(item.geometry?.location?.lat);
          const lng = Number(item.geometry?.location?.lng);
          if (!Number.isFinite(lat) || !Number.isFinite(lng)) continue;
          const coords = normalizeChinaGcjCoords(lat, lng);
          const addr = String(item.formatted_address || '').slice(0, 220);
          const shortName =
            String(item.address_components?.[0]?.long_name || query).trim().slice(0, 160);
          const dedupKey = `${shortName}::${coords.lat.toFixed(4)},${coords.lon.toFixed(4)}`;
          if (seen.has(dedupKey)) continue;
          seen.add(dedupKey);
          results.push({
            id: `ggeo_${String(item.place_id || results.length).slice(0, 80)}`,
            name: shortName,
            address: addr,
            lat: coords.lat,
            lon: coords.lon,
            openHours: '',
            category: 'anchor',
            source: 'map_search',
          });
        }
      }
    } catch (err) {
      console.warn('Google Geocode warning:', err?.message || err);
    } finally {
      clearTimeout(timer);
    }
  }

  if (results.length > 0) {
    setCachedSearch(cacheKey, results);
  }
  return results;
}

function queryNominatimThrottled(searchQuery, limit = '6') {
  const cacheKey = `osm::${searchQuery.toLowerCase()}::${limit}`;
  const cached = getCachedSearch(cacheKey);
  if (cached) return Promise.resolve(cached);

  const task = nominatimQueue.then(async () => {
    const recheck = getCachedSearch(cacheKey);
    if (recheck) return recheck;

    const elapsed = Date.now() - lastNominatimCallMs;
    if (elapsed < 1050) {
      await new Promise((resolve) => setTimeout(resolve, 1050 - elapsed));
    }
    lastNominatimCallMs = Date.now();

    const params = new URLSearchParams({
      q: searchQuery,
      format: 'jsonv2',
      limit,
      'accept-language': 'zh-CN,en',
      countrycodes: 'cn',
      viewbox: '118.35,32.45,119.25,31.55',
      bounded: '0',
    });

    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 7000);
    try {
      const resp = await fetch(`https://nominatim.openstreetmap.org/search?${params.toString()}`, {
        headers: { 'User-Agent': `NanjingFoodieRoutePlanner/1.0 (+${NOMINATIM_CONTACT})` },
        signal: controller.signal,
      });
      if (!resp.ok) return [];
      const items = await resp.json();
      const mapped = (Array.isArray(items) ? items : [])
        .filter((item) => Number.isFinite(Number(item.lat)) && Number.isFinite(Number(item.lon)))
        .map((item) => ({
          id: `osm_${item.place_id}`,
          name: item.name || String(item.display_name || '').split(',')[0].trim() || searchQuery,
          address: String(item.display_name || '').slice(0, 220),
          lat: Number(item.lat),
          lon: Number(item.lon),
          openHours: '',
          category:
            item.class === 'amenity' && /restaurant|cafe|fast_food/.test(item.type || '')
              ? 'food'
              : 'play',
          source: 'map_search',
        }));
      setCachedSearch(cacheKey, mapped);
      return mapped;
    } catch (err) {
      console.warn('Nominatim search warning:', err?.message || err);
      return [];
    } finally {
      clearTimeout(timer);
    }
  });

  nominatimQueue = task.catch(() => {});
  return task;
}

/**
 * Idempotently seed the Nanjing catalog stores and pairwise travel matrices into Firestore.
 */
async function ensureCatalogSeeded() {
  if (!catalogSeedPromise) {
    catalogSeedPromise = (async () => {
      const probe = await adminDb.collection('catalogStores').limit(1).get();
      if (!probe.empty) {
        const matProbe = await adminDb.collection('routeMatrices').doc('transit').get();
        if (matProbe.exists) return;
      }

      const batch = adminDb.batch();
      for (const store of seedData.stores) {
        const ref = adminDb.collection('catalogStores').doc(store.storeId);
        batch.set(ref, store, { merge: true });
      }
      for (const [mode, matrix] of Object.entries(seedData.matrices)) {
        const ref = adminDb.collection('routeMatrices').doc(mode);
        batch.set(ref, matrix, { merge: true });
      }
      await batch.commit();
      console.log(
        `Seeded ${seedData.stores.length} catalogStores and ${Object.keys(seedData.matrices).length} routeMatrices into ${firebaseConfig.firestoreDatabaseId}`
      );
    })().catch((err) => {
      catalogSeedPromise = null;
      throw err;
    });
  }
  return catalogSeedPromise;
}

async function requireAuthorizedOwner(req, res, next) {
  try {
    const authHeader = req.headers.authorization || '';
    const match = authHeader.match(/^Bearer\s+(.+)$/i);
    if (!match) {
      return res.status(401).json({ error: 'Authentication required' });
    }
    const decoded = await adminAuth.verifyIdToken(match[1]);
    const email = (decoded.email || '').toLowerCase();
    if (!decoded.email_verified || email !== ALLOWED_OWNER_EMAIL) {
      return res.status(403).json({
        error: 'Access restricted to the authorized owner account',
        email,
      });
    }
    req.user = {
      uid: decoded.uid,
      email,
      name: decoded.name || '',
    };
    return next();
  } catch {
    return res.status(401).json({ error: 'Invalid or expired authentication token' });
  }
}

function validatePlanStop(s) {
  if (!s || typeof s !== 'object') return null;
  const id = typeof s.id === 'string' ? s.id.trim() : '';
  const lat = Number(s.lat);
  const lon = Number(s.lon);
  if (!id || id.length > 128) return null;
  if (!Number.isFinite(lat) || lat < -90 || lat > 90) return null;
  if (!Number.isFinite(lon) || lon < -180 || lon > 180) return null;
  const stayRaw = s.stayMinutes === undefined ? undefined : Math.round(Number(s.stayMinutes));
  if (stayRaw !== undefined && (!Number.isFinite(stayRaw) || stayRaw < 0 || stayRaw > 480)) {
    return null;
  }
  return {
    id,
    catalogStoreId: typeof s.catalogStoreId === 'string' ? s.catalogStoreId.slice(0, 64) : undefined,
    name: String(s.name || id).slice(0, 160),
    address: String(s.address || '').slice(0, 320),
    lat,
    lon,
    openHours: String(s.openHours || '').slice(0, 120),
    category: ['food', 'play', 'anchor'].includes(s.category) ? s.category : 'food',
    stayMinutes: stayRaw,
    isAnchor: Boolean(s.isAnchor),
  };
}

const app = express();
app.disable('x-powered-by');
app.use(express.json({ limit: '256kb' }));

app.use((_req, res, next) => {
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Referrer-Policy', 'strict-origin-when-cross-origin');
  next();
});

app.get('/api/health', (_req, res) => {
  res.json({ ok: true });
});

// Verify session, seed catalog, and report whether Amap search is configured (never returns key)
app.get('/api/me', requireAuthorizedOwner, async (req, res) => {
  try {
    await ensureCatalogSeeded();
    const amapKey = await getOwnerAmapKey(req.user.uid);
    res.json({
      authorized: true,
      uid: req.user.uid,
      email: req.user.email,
      amapConfigured: Boolean(amapKey),
      city: seedData.city,
      videos: seedData.videos,
      unmappedStores: seedData.unmappedStores,
    });
  } catch (err) {
    console.error('Bootstrap error:', err);
    res.status(500).json({ error: 'Failed to initialize planner workspace' });
  }
});

// Save & validate the owner's Amap WebService key in server-only Firestore ownerSecrets/{uid}
app.post('/api/settings/amap-key', requireAuthorizedOwner, async (req, res) => {
  try {
    const rawKey = typeof req.body?.amapKey === 'string' ? req.body.amapKey.trim() : '';
    if (!rawKey || rawKey.length < 16 || rawKey.length > 128) {
      return res.status(400).json({ error: 'Please provide a valid Amap WebService API key.' });
    }
    const check = await validateAmapWebServiceKey(rawKey);
    if (!check.ok) {
      return res.status(400).json({
        error: `Amap key verification failed: ${check.error}. Make sure it is a Web服务 (WebService) key.`,
      });
    }
    await adminDb.collection('ownerSecrets').doc(req.user.uid).set(
      {
        amapKey: rawKey,
        updatedAt: new Date().toISOString(),
      },
      { merge: true }
    );
    ownerAmapKeyCache.set(req.user.uid, rawKey);
    searchCache.clear();
    return res.json({ ok: true, amapConfigured: true });
  } catch (err) {
    console.error('Save Amap key error:', err);
    return res.status(500).json({ error: 'Failed to save Amap search key' });
  }
});

app.delete('/api/settings/amap-key', requireAuthorizedOwner, async (req, res) => {
  try {
    await adminDb.collection('ownerSecrets').doc(req.user.uid).delete();
    ownerAmapKeyCache.set(req.user.uid, '');
    searchCache.clear();
    return res.json({ ok: true, amapConfigured: Boolean(ENV_AMAP_KEY) });
  } catch (err) {
    console.error('Delete Amap key error:', err);
    return res.status(500).json({ error: 'Failed to remove Amap search key' });
  }
});

// Live place search: Nanjing catalog + Amap (when configured) -> Google Places/Geocode -> Nominatim
app.get('/api/search-places', requireAuthorizedOwner, async (req, res) => {
  try {
    const query = String(req.query.q || '').trim();
    if (!query || query.length > 100) {
      return res.status(400).json({ error: 'Query must be between 1 and 100 characters' });
    }

    const lowerQ = query.toLowerCase();
    const catalogMatches = (Array.isArray(seedData.stores) ? seedData.stores : [])
      .filter(
        (s) =>
          String(s.name || '').toLowerCase().includes(lowerQ) ||
          String(s.extractedName || '').toLowerCase().includes(lowerQ) ||
          String(s.address || '').toLowerCase().includes(lowerQ) ||
          (Array.isArray(s.topDishes) ? s.topDishes : []).some((d) =>
            String(d || '').toLowerCase().includes(lowerQ)
          )
      )
      .slice(0, 6)
      .map((s) => ({
        id: s.storeId,
        catalogStoreId: s.storeId,
        name: s.name,
        address: s.address || '',
        lat: s.lat,
        lon: s.lon,
        openHours: s.openHours || '',
        category: 'food',
        source: 'catalog',
      }));

    const amapKey = await getOwnerAmapKey(req.user.uid);
    let externalMatches = [];
    let provider = 'none';

    if (amapKey) {
      externalMatches = await queryAmapPlacesAndGeocode(query, amapKey);
      provider = 'amap';
    }
    if (externalMatches.length === 0) {
      externalMatches = await queryGooglePlacesAndGeocode(query);
      if (externalMatches.length > 0) provider = 'google';
    }
    if (externalMatches.length === 0) {
      const biasedQuery = query.includes('南京') ? query : `南京 ${query}`;
      externalMatches = await queryNominatimThrottled(biasedQuery, '6');
      if (externalMatches.length === 0 && !query.includes('南京')) {
        externalMatches = await queryNominatimThrottled(query, '6');
      }
      if (externalMatches.length > 0) provider = 'osm';
    }

    return res.json({
      query,
      provider,
      amapConfigured: Boolean(amapKey),
      results: [...catalogMatches, ...externalMatches],
    });
  } catch (err) {
    console.error('Search places error:', err);
    return res.status(500).json({ error: 'Place search failed' });
  }
});

// Validated server-side route replanning endpoint
app.post('/api/plan-route', requireAuthorizedOwner, async (req, res) => {
  try {
    const body = req.body || {};
    if (!Array.isArray(body.stops) || body.stops.length > 40) {
      return res.status(400).json({ error: 'stops must be an array of at most 40 places' });
    }
    const cleanStops = [];
    for (const raw of body.stops) {
      const valid = validatePlanStop(raw);
      if (!valid) {
        return res.status(400).json({ error: 'Invalid stop payload in stops array' });
      }
      cleanStops.push(valid);
    }

    const startPoint = body.startPoint ? validatePlanStop(body.startPoint) : null;
    if (body.startPoint && !startPoint) {
      return res.status(400).json({ error: 'Invalid startPoint payload' });
    }
    const endPoint = body.endPoint ? validatePlanStop(body.endPoint) : null;
    if (body.endPoint && !endPoint) {
      return res.status(400).json({ error: 'Invalid endPoint payload' });
    }

    const departureTime = String(body.departureTime || '08:30');
    if (!/^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(departureTime)) {
      return res.status(400).json({ error: 'departureTime must match HH:MM (00:00-23:59)' });
    }

    const validMode = ['transit', 'driving', 'walking'].includes(body.mode) ? body.mode : 'transit';
    let matrixDoc = seedData.matrices[validMode];
    try {
      const snap = await adminDb.collection('routeMatrices').doc(validMode).get();
      if (snap.exists) {
        matrixDoc = snap.data();
      }
    } catch {
      // Fallback to in-memory seed copy if Firestore read transiently fails
    }

    const plan = planTimeWindowRoute({
      stops: cleanStops,
      startPoint,
      endPoint,
      sameStartEnd: Boolean(body.sameStartEnd),
      departureTime,
      mode: validMode,
      matrixDoc,
    });
    return res.json(plan);
  } catch (err) {
    console.error('Plan route error:', err);
    return res.status(500).json({ error: 'Failed to compute route plan' });
  }
});

app.use('/api', (_req, res) => {
  res.status(404).json({ error: 'Not found' });
});

const distDir = path.join(__dirname, 'dist');
app.use(express.static(distDir));
app.get('*', (_req, res) => {
  res.sendFile(path.join(distDir, 'index.html'));
});

const port = Number(process.env.PORT || 8080);
const host = process.env.K_SERVICE ? '0.0.0.0' : '127.0.0.1';
app.listen(port, host, () => {
  console.log(`Server listening at http://localhost:${port}`);
});
