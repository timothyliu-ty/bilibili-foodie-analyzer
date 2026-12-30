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

function normalizeChinaGoogleCoords(lat, lng) {
  // Google Maps returns GCJ-02 inside mainland China; convert to WGS-84 for unified storage & routing
  if (!outOfChina(lng, lat)) {
    const [wgsLng, wgsLat] = gcj02ToWgs84(lng, lat);
    return { lat: Number(wgsLat.toFixed(6)), lon: Number(wgsLng.toFixed(6)) };
  }
  return { lat: Number(lat.toFixed(6)), lon: Number(lng.toFixed(6)) };
}

async function queryGooglePlacesAndGeocode(query) {
  if (!GOOGLE_MAPS_API_KEY) return [];
  const cacheKey = `gmaps::${query.toLowerCase()}`;
  const cached = getCachedSearch(cacheKey);
  if (cached) return cached;

  const results = [];
  const seen = new Set();

  // 1. Places API (New) Text Search biased to Nanjing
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
          const coords = normalizeChinaGoogleCoords(lat, lng);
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

  // 2. Geocoding API fallback/supplement for exact street addresses (e.g. 江苏省南京市江宁区延祥路66号)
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
          const coords = normalizeChinaGoogleCoords(lat, lng);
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

// Minimal health endpoint (exposes no user or catalog data)
app.get('/api/health', (_req, res) => {
  res.json({ ok: true });
});

// Verify session & ensure catalog is seeded in Firestore
app.get('/api/me', requireAuthorizedOwner, async (req, res) => {
  try {
    await ensureCatalogSeeded();
    res.json({
      authorized: true,
      uid: req.user.uid,
      email: req.user.email,
      city: seedData.city,
      videos: seedData.videos,
      unmappedStores: seedData.unmappedStores,
    });
  } catch (err) {
    console.error('Bootstrap error:', err);
    res.status(500).json({ error: 'Failed to initialize planner workspace' });
  }
});

// Live place search: Nanjing catalog + Google Places & Geocoding (server-side) + Nominatim fallback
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

    let externalMatches = await queryGooglePlacesAndGeocode(query);
    if (externalMatches.length === 0) {
      const biasedQuery = query.includes('南京') ? query : `南京 ${query}`;
      externalMatches = await queryNominatimThrottled(biasedQuery, '6');
      if (externalMatches.length === 0 && !query.includes('南京')) {
        externalMatches = await queryNominatimThrottled(query, '6');
      }
    }

    return res.json({
      query,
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

// Explicit 404 JSON for unknown /api/* routes before SPA fallback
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
