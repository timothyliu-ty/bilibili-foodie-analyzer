import L from 'leaflet';
import 'leaflet/dist/leaflet.css';
import './styles.css';
import { onAuthStateChanged } from 'firebase/auth';
import {
  addDoc,
  collection,
  deleteDoc,
  doc,
  onSnapshot,
  query,
  where,
} from 'firebase/firestore';
import {
  auth,
  db,
  OperationType,
  reportFirestoreError,
  signInWithGooglePopup,
  signOutUser,
} from './firebase.js';
import { planTimeWindowRoute } from '../lib/planner.js';
import { wgs84ToGcj02, gcj02ToWgs84 } from '../lib/geo.js';

const state = {
  user: null,
  stores: [],
  matrices: {},
  customStops: [],
  savedTrips: [],
  selectedStoreIds: new Set(),
  selectedCustomStopIds: new Set(),
  stayMinutesById: {},
  startPoint: null,
  endPoint: null,
  sameStartEnd: false,
  departureTime: '08:30',
  mode: 'transit',
  mapMode: 'browse', // 'browse' | 'start' | 'end' | 'play'
  pendingPin: null,
  currentPlan: null,
  unsubscribers: [],
  initializedSelection: false,
  hasFitBoundsOnce: false,
  amapConfigured: false,
};

// DOM references
const el = {
  authGate: document.getElementById('auth-gate'),
  authLoading: document.getElementById('auth-status-loading'),
  authSignin: document.getElementById('auth-status-signin'),
  authDenied: document.getElementById('auth-status-denied'),
  authPopupFallback: document.getElementById('auth-popup-fallback'),
  authErrorText: document.getElementById('auth-error-text'),
  openStandaloneLink: document.getElementById('open-standalone-link'),
  deniedEmailText: document.getElementById('denied-email-text'),
  btnGoogleSignin: document.getElementById('btn-google-signin'),
  btnDeniedSignout: document.getElementById('btn-denied-signout'),
  appShell: document.getElementById('app-shell'),
  topbarMeta: document.getElementById('topbar-meta'),
  btnAmapSettings: document.getElementById('btn-amap-settings'),
  amapModal: document.getElementById('amap-modal'),
  amapModalStatus: document.getElementById('amap-modal-status'),
  amapModalForm: document.getElementById('amap-modal-form'),
  amapKeyInput: document.getElementById('amap-key-input'),
  amapModalError: document.getElementById('amap-modal-error'),
  btnAmapRemove: document.getElementById('btn-amap-remove'),
  btnAmapCancel: document.getElementById('btn-amap-cancel'),
  btnAmapSave: document.getElementById('btn-amap-save'),
  userEmailLabel: document.getElementById('user-email-label'),
  btnSignout: document.getElementById('btn-signout'),
  departureTime: document.getElementById('departure-time'),
  sameStartEnd: document.getElementById('same-start-end'),
  startAddressInput: document.getElementById('start-address-input'),
  endAddressInput: document.getElementById('end-address-input'),
  startSuggestions: document.getElementById('start-suggestions'),
  endSuggestions: document.getElementById('end-suggestions'),
  btnSearchStart: document.getElementById('btn-search-start'),
  btnSearchEnd: document.getElementById('btn-search-end'),
  endPointRow: document.getElementById('end-point-row'),
  btnPickStartMap: document.getElementById('btn-pick-start-map'),
  btnPickEndMap: document.getElementById('btn-pick-end-map'),
  btnClearStart: document.getElementById('btn-clear-start'),
  btnClearEnd: document.getElementById('btn-clear-end'),
  searchForm: document.getElementById('search-form'),
  searchInput: document.getElementById('search-input'),
  searchResults: document.getElementById('search-results'),
  selectedCountBadge: document.getElementById('selected-count-badge'),
  metricStops: document.getElementById('metric-stops'),
  metricTravel: document.getElementById('metric-travel'),
  metricDistance: document.getElementById('metric-distance'),
  metricFinish: document.getElementById('metric-finish'),
  metricWait: document.getElementById('metric-wait'),
  metricConflicts: document.getElementById('metric-conflicts'),
  timelineList: document.getElementById('timeline-list'),
  customStopsList: document.getElementById('custom-stops-list'),
  catalogStopsList: document.getElementById('catalog-stops-list'),
  savedTripsList: document.getElementById('saved-trips-list'),
  saveTripForm: document.getElementById('save-trip-form'),
  tripNameInput: document.getElementById('trip-name-input'),
  btnOpenSaveTrip: document.getElementById('btn-open-save-trip'),
  btnReplan: document.getElementById('btn-replan'),
  btnSelectAll: document.getElementById('btn-select-all'),
  btnSelectCompact: document.getElementById('btn-select-compact'),
  btnClearAll: document.getElementById('btn-clear-all'),
  mapPickBanner: document.getElementById('map-pick-banner'),
  mapPickText: document.getElementById('map-pick-text'),
  btnCancelMapPick: document.getElementById('btn-cancel-map-pick'),
  pinModal: document.getElementById('pin-modal'),
  pinModalTitle: document.getElementById('pin-modal-title'),
  pinModalForm: document.getElementById('pin-modal-form'),
  pinName: document.getElementById('pin-name'),
  pinCategory: document.getElementById('pin-category'),
  pinHours: document.getElementById('pin-hours'),
  pinStay: document.getElementById('pin-stay'),
  pinCoordsCaption: document.getElementById('pin-coords-caption'),
  btnPinCancel: document.getElementById('btn-pin-cancel'),
  toast: document.getElementById('toast'),
};

let map = null;
let markersLayer = null;
let routeLayer = null;
let toastTimer = null;

function toMapLatLng(wgsLat, wgsLon) {
  const [gcjLng, gcjLat] = wgs84ToGcj02(Number(wgsLon), Number(wgsLat));
  return [gcjLat, gcjLng];
}

function showToast(msg) {
  el.toast.textContent = msg;
  el.toast.classList.remove('hidden');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.toast.classList.add('hidden'), 2800);
}

function handleUiFirestoreError(err, op, path, userMessage) {
  reportFirestoreError(err, op, path);
  showToast(userMessage || 'Unable to sync with database');
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatDurationSec(sec) {
  const mins = Math.round((sec || 0) / 60);
  if (mins < 60) return `${mins}m`;
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return m ? `${h}h ${m}m` : `${h}h`;
}

function formatDistanceM(meters) {
  const m = meters || 0;
  if (m < 1000) return `${Math.round(m)} m`;
  return `${(m / 1000).toFixed(1)} km`;
}

function showStandaloneFallback(message) {
  const standaloneUrl = new URL(window.location.href);
  if (standaloneUrl.hostname === '127.0.0.1') {
    standaloneUrl.hostname = 'localhost';
  }
  el.openStandaloneLink.href = standaloneUrl.toString();
  el.authErrorText.textContent = message;
  el.authPopupFallback.classList.remove('hidden');
}

function initMap() {
  if (map) return;
  const centerGcj = toMapLatLng(32.0418, 118.7841);
  map = L.map('map', { zoomControl: true }).setView(centerGcj, 13);
  L.tileLayer(
    'https://webrd0{s}.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}',
    {
      subdomains: ['1', '2', '3', '4'],
      attribution: '&copy; 高德地图 Amap',
      maxZoom: 18,
    }
  ).addTo(map);
  routeLayer = L.layerGroup().addTo(map);
  markersLayer = L.layerGroup().addTo(map);

  map.on('click', (ev) => {
    if (state.mapMode === 'browse') return;
    // Map renders in GCJ-02 (Amap); convert clicked point back to WGS-84 for storage & routing
    const [wgsLng, wgsLat] = gcj02ToWgs84(ev.latlng.lng, ev.latlng.lat);
    openPinModal({
      lat: Number(wgsLat.toFixed(6)),
      lon: Number(wgsLng.toFixed(6)),
      targetRole: state.mapMode,
    });
  });
}

function setMapMode(mode) {
  state.mapMode = mode;
  document.querySelectorAll('.map-mode-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.mapMode === mode);
  });
  const labels = {
    start: 'Click anywhere on the map to set your Starting Point.',
    end: 'Click anywhere on the map to set your Final Destination.',
    play: 'Click anywhere on the map to add a Middle ("Play" / custom) Stop.',
  };
  if (mode === 'browse') {
    el.mapPickBanner.classList.add('hidden');
  } else {
    el.mapPickText.textContent = labels[mode];
    el.mapPickBanner.classList.remove('hidden');
  }
}

function openPinModal({ lat, lon, targetRole, presetName = '', presetAddress = '', presetHours = '' }) {
  state.pendingPin = { lat, lon, targetRole, address: presetAddress };
  const titleMap = {
    start: 'Set Starting Point from Map',
    end: 'Set Final Destination from Map',
    play: 'Add Custom Middle Stop',
  };
  el.pinModalTitle.textContent = titleMap[targetRole] || 'Add Custom Place';
  el.pinName.value =
    presetName ||
    (targetRole === 'start' ? 'My Starting Point' : targetRole === 'end' ? 'My Destination' : 'Custom Play Stop');
  el.pinCategory.value = targetRole === 'play' ? 'play' : 'anchor';
  el.pinHours.value = presetHours;
  el.pinStay.value = targetRole === 'play' ? '60' : '0';
  el.pinCoordsCaption.textContent = `Coordinates: ${lat.toFixed(5)}, ${lon.toFixed(5)}`;
  el.pinModal.classList.remove('hidden');
  el.pinName.focus();
}

function closePinModal() {
  state.pendingPin = null;
  el.pinModal.classList.add('hidden');
}

async function saveCustomStopToFirestore({ name, category, address, lat, lon, openHours, stayMinutes }) {
  if (!state.user) return null;
  const now = new Date().toISOString();
  const payload = {
    ownerId: state.user.uid,
    name: String(name || 'Custom Stop').trim().slice(0, 160),
    category: ['play', 'food', 'anchor'].includes(category) ? category : 'play',
    address: String(address || `${lat.toFixed(5)}, ${lon.toFixed(5)}`).slice(0, 320),
    lat: Number(lat),
    lon: Number(lon),
    openHours: String(openHours || '').trim().slice(0, 120),
    stayMinutes: Math.max(0, Math.min(480, Math.round(Number(stayMinutes) || 0))),
    createdAt: now,
    updatedAt: now,
  };
  try {
    const docRef = await addDoc(collection(db, 'customStops'), payload);
    return { id: docRef.id, ...payload };
  } catch (err) {
    handleUiFirestoreError(err, OperationType.CREATE, 'customStops', 'Failed to save custom stop');
    return null;
  }
}

async function deleteCustomStop(stopId) {
  try {
    await deleteDoc(doc(db, 'customStops', stopId));
    state.selectedCustomStopIds.delete(stopId);
    if (state.startPoint?.id === stopId) state.startPoint = null;
    if (state.endPoint?.id === stopId) state.endPoint = null;
    replanAndRender();
    showToast('Removed custom stop');
  } catch (err) {
    handleUiFirestoreError(err, OperationType.DELETE, `customStops/${stopId}`, 'Failed to delete stop');
  }
}

async function authedFetch(url, options = {}) {
  if (!state.user) throw new Error('Not signed in');
  const token = await state.user.getIdToken();
  const headers = new Headers(options.headers || {});
  headers.set('Authorization', `Bearer ${token}`);
  if (options.body && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json');
  }
  const resp = await fetch(url, { ...options, headers });
  if (!resp.ok) {
    const data = await resp.json().catch(() => ({}));
    const err = new Error(data.error || `Request failed (${resp.status})`);
    err.status = resp.status;
    throw err;
  }
  return resp.json();
}

function getSelectedStopsArray() {
  const list = [];
  for (const s of state.stores) {
    if (!state.selectedStoreIds.has(s.storeId)) continue;
    const stay = state.stayMinutesById[s.storeId] ?? s.defaultStayMin ?? 35;
    list.push({
      id: s.storeId,
      catalogStoreId: s.storeId,
      name: s.name,
      address: s.address,
      lat: s.lat,
      lon: s.lon,
      openHours: s.openHours,
      rating: s.rating,
      avgPrice: s.avgPrice,
      topDishes: s.topDishes,
      stayMinutes: stay,
      category: 'food',
    });
  }
  for (const cs of state.customStops) {
    if (!state.selectedCustomStopIds.has(cs.id)) continue;
    const stay = state.stayMinutesById[cs.id] ?? cs.stayMinutes ?? 60;
    list.push({
      id: cs.id,
      name: cs.name,
      address: cs.address,
      lat: cs.lat,
      lon: cs.lon,
      openHours: cs.openHours,
      stayMinutes: stay,
      category: cs.category || 'play',
    });
  }
  return list;
}

function replanAndRender() {
  const selectedStops = getSelectedStopsArray();
  const matrixDoc = state.matrices[state.mode] || null;

  state.currentPlan = planTimeWindowRoute({
    stops: selectedStops,
    startPoint: state.startPoint,
    endPoint: state.sameStartEnd ? state.startPoint : state.endPoint,
    sameStartEnd: state.sameStartEnd,
    departureTime: state.departureTime,
    mode: state.mode,
    matrixDoc,
  });

  renderAnchors();
  renderSummary();
  renderTimeline();
  renderStopsCatalog();
  renderMap();
}

function renderAnchors() {
  if (document.activeElement !== el.startAddressInput) {
    el.startAddressInput.value = state.startPoint ? state.startPoint.name : '';
  }
  el.btnClearStart.classList.toggle('hidden', !state.startPoint);

  el.sameStartEnd.checked = state.sameStartEnd;
  if (state.sameStartEnd) {
    el.endAddressInput.value = state.startPoint ? `Return to ${state.startPoint.name}` : '';
    el.endAddressInput.placeholder = 'Set starting point for round trip';
    el.endAddressInput.disabled = true;
    el.btnSearchEnd.disabled = true;
    el.btnPickEndMap.disabled = true;
    el.btnClearEnd.classList.add('hidden');
    el.endSuggestions.classList.add('hidden');
  } else {
    el.endAddressInput.disabled = false;
    el.btnSearchEnd.disabled = false;
    el.btnPickEndMap.disabled = false;
    el.endAddressInput.placeholder = 'Type address, hotel, station (Auto if blank)';
    if (document.activeElement !== el.endAddressInput) {
      el.endAddressInput.value = state.endPoint ? state.endPoint.name : '';
    }
    el.btnClearEnd.classList.toggle('hidden', !state.endPoint);
  }
}

function renderSummary() {
  const sum = state.currentPlan?.summary;
  const totalSelected = state.selectedStoreIds.size + state.selectedCustomStopIds.size;
  el.selectedCountBadge.textContent = String(totalSelected);
  if (!sum) return;

  el.metricStops.textContent = String(sum.stopCount);
  el.metricTravel.textContent = formatDurationSec(sum.totalTravelSec);
  el.metricDistance.textContent = formatDistanceM(sum.totalDistanceM);
  el.metricFinish.textContent = sum.finishTime;
  el.metricWait.textContent = sum.waitTotalMin > 0 ? `Wait ${sum.waitTotalMin}m` : 'Finish';
  el.metricConflicts.textContent = String(sum.closedCount);
  el.metricConflicts.className = `metric-val ${sum.closedCount > 0 ? 'status-danger' : 'status-ok'}`;
}

function renderTimeline() {
  const timeline = state.currentPlan?.timeline || [];
  if (timeline.length === 0) {
    el.timelineList.innerHTML =
      '<div class="empty-note">Select stops from "All Stops" or search a place above to plan your route.</div>';
    return;
  }

  const modeIcon = state.mode === 'driving' ? '🚗' : state.mode === 'walking' ? '🚶' : '🚇';
  const html = [];

  timeline.forEach((item, idx) => {
    if (idx > 0) {
      const estTag = item.legEstimated ? ' · est.' : '';
      html.push(
        `<div class="leg-connector">${modeIcon} ${formatDurationSec(item.legDurationSec)} · ${formatDistanceM(
          item.legDistanceM
        )}${estTag}</div>`
      );
    }

    const pinClass =
      item.role === 'start'
        ? 'pin-start'
        : item.role === 'end' || item.role === 'return'
        ? 'pin-end'
        : item.category === 'play'
        ? 'pin-play'
        : 'pin-food';
    const pinLabel =
      item.role === 'start' ? 'S' : item.role === 'end' || item.role === 'return' ? 'E' : String(item.step);

    let statusBadge = '';
    if (item.status === 'closed') {
      statusBadge = `<span class="badge badge-closed">Closed at arrival</span>`;
    } else if (item.status === 'closing_soon') {
      statusBadge = `<span class="badge badge-wait">Closing soon</span>`;
    } else if (item.status === 'wait') {
      statusBadge = `<span class="badge badge-wait">Wait ${item.waitMin}m</span>`;
    } else if (item.status === 'anchor') {
      statusBadge = `<span class="badge badge-anchor">${item.role === 'return' ? 'Return' : 'Anchor'}</span>`;
    } else {
      statusBadge = `<span class="badge badge-open">Open</span>`;
    }

    const categoryBadge =
      item.category === 'play' ? `<span class="badge badge-play">Play Stop</span>` : '';

    const canEditStay = item.role !== 'return' && item.status !== 'anchor';
    const baseId = String(item.id || '').replace(/__return$/, '');
    const stayNum = Math.max(0, Math.min(480, Math.round(Number(item.stayMinutes) || 0)));
    const safeLat = Number(item.lat) || 0;
    const safeLon = Number(item.lon) || 0;
    const stayControl = canEditStay
      ? `<label class="stay-editor" onclick="event.stopPropagation()">
           Stay
           <input type="number" min="0" max="480" step="5" value="${stayNum}" data-stay-id="${escapeHtml(
             baseId
           )}" />
           min
         </label>`
      : `<span class="hint-text">${item.role === 'return' ? 'Round-trip return' : 'Start/End anchor'}</span>`;

    const clockText =
      stayNum > 0
        ? `${item.arrivalTime} → ${item.departTime}`
        : item.arrivalTime;

    html.push(`
      <article class="timeline-card status-${escapeHtml(item.status)}" data-focus-lat="${safeLat}" data-focus-lon="${safeLon}">
        <div class="card-top">
          <div class="card-title-row">
            <span class="pin-tag ${pinClass}">${pinLabel}</span>
            <span class="card-name">${escapeHtml(item.name)}</span>
          </div>
          <span class="card-clock">${escapeHtml(clockText)}</span>
        </div>
        <div class="card-meta">
          ${statusBadge}
          ${categoryBadge}
          ${item.openHours ? `<span>Hours: ${escapeHtml(item.openHours)}</span>` : ''}
        </div>
        ${
          item.conflictReason
            ? `<div class="card-meta" style="color: var(--red); font-weight: 600;">${escapeHtml(
                item.conflictReason
              )}</div>`
            : ''
        }
        <div class="card-controls">
          ${stayControl}
          ${
            canEditStay
              ? `<button class="btn btn-ghost btn-xs" type="button" data-remove-stop="${escapeHtml(
                  baseId
                )}">Remove</button>`
              : ''
          }
        </div>
      </article>
    `);
  });

  el.timelineList.innerHTML = html.join('');
}

function renderStopsCatalog() {
  if (state.customStops.length === 0) {
    el.customStopsList.innerHTML =
      '<div class="empty-note">No custom stops yet. Search above or click "Click Map: Play Stop".</div>';
  } else {
    el.customStopsList.innerHTML = state.customStops
      .map((cs) => {
        const checked = state.selectedCustomStopIds.has(cs.id) ? 'checked' : '';
        const stayMin = Math.max(0, Math.min(480, Math.round(Number(cs.stayMinutes) || 0)));
        return `
          <div class="stop-row">
            <div class="stop-row-top">
              <label>
                <input type="checkbox" data-toggle-custom="${escapeHtml(cs.id)}" ${checked} />
                <span>${escapeHtml(cs.name)}</span>
              </label>
              <span class="badge ${cs.category === 'play' ? 'badge-play' : 'badge-anchor'}">${escapeHtml(
                cs.category
              )}</span>
            </div>
            <div class="stop-row-meta">
              ${cs.openHours ? `Hours: ${escapeHtml(cs.openHours)} · ` : ''}Stay ${stayMin}m · ${escapeHtml(
                cs.address
              )}
            </div>
            <div class="stop-row-actions">
              <button class="btn btn-ghost btn-xs" type="button" data-set-start-custom="${escapeHtml(cs.id)}">Set Start</button>
              <button class="btn btn-ghost btn-xs" type="button" data-set-end-custom="${escapeHtml(cs.id)}">Set End</button>
              <button class="btn btn-ghost btn-xs" type="button" data-delete-custom="${escapeHtml(cs.id)}">Delete</button>
            </div>
          </div>
        `;
      })
      .join('');
  }

  el.catalogStopsList.innerHTML = state.stores
    .map((s) => {
      const checked = state.selectedStoreIds.has(s.storeId) ? 'checked' : '';
      const dishes = (s.topDishes || []).slice(0, 3).join(' · ');
      return `
        <div class="stop-row">
          <div class="stop-row-top">
            <label>
              <input type="checkbox" data-toggle-store="${escapeHtml(s.storeId)}" ${checked} />
              <span>${escapeHtml(s.name)}</span>
            </label>
            ${s.rating ? `<span class="badge badge-open">★ ${escapeHtml(s.rating)}</span>` : ''}
          </div>
          <div class="stop-row-meta">
            ${s.openHours ? `⏰ ${escapeHtml(s.openHours)}` : '⏰ Open daily'}
            ${s.avgPrice ? ` · ¥${escapeHtml(s.avgPrice)}` : ''}
            ${dishes ? ` · ${escapeHtml(dishes)}` : ''}
          </div>
          <div class="stop-row-actions">
            <button class="btn btn-ghost btn-xs" type="button" data-set-start-store="${escapeHtml(s.storeId)}">Set Start</button>
            <button class="btn btn-ghost btn-xs" type="button" data-set-end-store="${escapeHtml(s.storeId)}">Set End</button>
          </div>
        </div>
      `;
    })
    .join('');
}

function renderSavedTrips() {
  if (state.savedTrips.length === 0) {
    el.savedTripsList.innerHTML =
      '<div class="empty-note">No saved trips yet. Name your current route above and click Save.</div>';
    return;
  }

  el.savedTripsList.innerHTML = state.savedTrips
    .map((trip) => {
      let summary = {};
      try {
        summary = JSON.parse(trip.plannedSummaryJson || '{}');
      } catch {
        summary = {};
      }
      const stopCount = Math.max(0, Math.round(Number(summary.stopCount) || 0));
      return `
        <div class="trip-card">
          <div>
            <div class="trip-card-title">${escapeHtml(trip.name)}</div>
            <div class="trip-card-meta">
              ${escapeHtml(trip.departureTime)} · ${escapeHtml(trip.mode)} · ${stopCount} stops
              ${trip.sameStartEnd ? ' · Round trip' : ''}
            </div>
          </div>
          <div class="panel-actions">
            <button class="btn btn-secondary btn-xs" type="button" data-load-trip="${escapeHtml(trip.id)}">Load</button>
            <button class="btn btn-ghost btn-xs" type="button" data-delete-trip="${escapeHtml(trip.id)}">Delete</button>
          </div>
        </div>
      `;
    })
    .join('');
}

function renderMap() {
  if (!map || !markersLayer || !routeLayer) return;
  markersLayer.clearLayers();
  routeLayer.clearLayers();

  const timeline = state.currentPlan?.timeline || [];
  const plannedIds = new Set(timeline.map((t) => String(t.id || '').replace(/__return$/, '')));

  // Draw unselected catalog stores as subtle clickable dots
  for (const s of state.stores) {
    if (plannedIds.has(s.storeId)) continue;
    const icon = L.divIcon({
      className: '',
      html: `<div class="custom-pin pin-unselected"></div>`,
      iconSize: [14, 14],
      iconAnchor: [7, 7],
    });
    const m = L.marker(toMapLatLng(s.lat, s.lon), { icon }).addTo(markersLayer);
    m.bindPopup(`
      <strong>${escapeHtml(s.name)}</strong><br/>
      <small>${escapeHtml(s.openHours || 'Open daily')} ${s.avgPrice ? `· ¥${escapeHtml(s.avgPrice)}` : ''}</small><br/>
      <small>${escapeHtml(s.address)}</small>
    `);
  }

  // Draw route polyline
  const coords = timeline.map((t) => toMapLatLng(t.lat, t.lon));
  if (coords.length >= 2) {
    const lineColor =
      state.mode === 'driving' ? '#3b5bdb' : state.mode === 'walking' ? '#1f7a5c' : '#d95d39';
    L.polyline(coords, {
      color: lineColor,
      weight: 4,
      opacity: 0.85,
      dashArray: state.mode === 'walking' ? '6 6' : null,
    }).addTo(routeLayer);
  }

  // Draw planned markers (skip duplicate return pin on exact same coords; show S/E on start pin)
  const isRoundTrip = Boolean(state.currentPlan?.isRoundTrip);
  timeline.forEach((item) => {
    if (item.role === 'return') return;
    let pinClass = item.category === 'play' ? 'pin-play' : 'pin-food';
    let label = String(item.step);
    if (item.role === 'start') {
      pinClass = 'pin-start';
      label = isRoundTrip ? 'S/E' : 'S';
    } else if (item.role === 'end') {
      pinClass = 'pin-end';
      label = 'E';
    } else if (item.status === 'closed') {
      pinClass = 'pin-closed';
    } else if (item.status === 'wait' || item.status === 'closing_soon') {
      pinClass += ' pin-wait';
    }

    const icon = L.divIcon({
      className: '',
      html: `<div class="custom-pin ${pinClass}">${escapeHtml(label)}</div>`,
      iconSize: [30, 30],
      iconAnchor: [15, 15],
    });
    const marker = L.marker(toMapLatLng(item.lat, item.lon), { icon, zIndexOffset: 200 }).addTo(markersLayer);
    const storeExtra = state.stores.find((s) => s.storeId === item.id);
    const dishesHtml = storeExtra?.topDishes?.length
      ? `<br/><small>Top dishes: ${escapeHtml(storeExtra.topDishes.slice(0, 3).join(', '))}</small>`
      : '';
    marker.bindPopup(`
      <strong>#${Number(item.step) || 0} ${escapeHtml(item.name)}</strong><br/>
      <span>${escapeHtml(item.arrivalTime)}${Number(item.stayMinutes) > 0 ? ` → ${escapeHtml(item.departTime)}` : ''}</span>
      ${item.openHours ? `<br/><small>Hours: ${escapeHtml(item.openHours)}</small>` : ''}
      ${item.conflictReason ? `<br/><small style="color:#b91c1c">${escapeHtml(item.conflictReason)}</small>` : ''}
      ${dishesHtml}
    `);
  });

  if (coords.length >= 2 && !state.hasFitBoundsOnce) {
    map.fitBounds(coords, { padding: [44, 44], maxZoom: 14 });
    state.hasFitBoundsOnce = true;
  }
}

function attachFirestoreListeners(user) {
  detachFirestoreListeners();

  const unsubStores = onSnapshot(
    collection(db, 'catalogStores'),
    (snap) => {
      const items = snap.docs
        .map((d) => d.data())
        .sort((a, b) => (a.orderIndex ?? 0) - (b.orderIndex ?? 0));
      state.stores = items;
      if (!state.initializedSelection && items.length > 0) {
        items.slice(0, 8).forEach((s) => state.selectedStoreIds.add(s.storeId));
        state.initializedSelection = true;
      }
      el.topbarMeta.textContent = `${items.length} curated spots · Business-hours aware`;
      replanAndRender();
    },
    (err) => handleUiFirestoreError(err, OperationType.LIST, 'catalogStores', 'Could not load restaurant catalog')
  );

  const unsubMatrices = onSnapshot(
    collection(db, 'routeMatrices'),
    (snap) => {
      const mats = {};
      snap.docs.forEach((d) => {
        mats[d.id] = d.data();
      });
      state.matrices = mats;
      replanAndRender();
    },
    (err) => handleUiFirestoreError(err, OperationType.LIST, 'routeMatrices', 'Could not load travel matrices')
  );

  const unsubCustom = onSnapshot(
    query(collection(db, 'customStops'), where('ownerId', '==', user.uid)),
    (snap) => {
      state.customStops = snap.docs
        .map((d) => ({ id: d.id, ...d.data() }))
        .sort((a, b) => String(b.createdAt || '').localeCompare(String(a.createdAt || '')));
      replanAndRender();
    },
    (err) => handleUiFirestoreError(err, OperationType.LIST, 'customStops', 'Could not sync custom stops')
  );

  const unsubTrips = onSnapshot(
    query(collection(db, 'trips'), where('ownerId', '==', user.uid)),
    (snap) => {
      state.savedTrips = snap.docs
        .map((d) => ({ id: d.id, ...d.data() }))
        .sort((a, b) => String(b.updatedAt || '').localeCompare(String(a.updatedAt || '')));
      renderSavedTrips();
    },
    (err) => handleUiFirestoreError(err, OperationType.LIST, 'trips', 'Could not sync saved trips')
  );

  state.unsubscribers.push(unsubStores, unsubMatrices, unsubCustom, unsubTrips);
}

function detachFirestoreListeners() {
  state.unsubscribers.forEach((fn) => {
    try {
      fn();
    } catch {
      // ignore cleanup errors
    }
  });
  state.unsubscribers = [];
}

function renderSearchResults(results) {
  if (!results || results.length === 0) {
    el.searchResults.innerHTML = '<div class="search-item"><span class="hint-text">No matching places found. Try a Nanjing landmark or click the map directly.</span></div>';
    el.searchResults.classList.remove('hidden');
    return;
  }

  el.searchResults.innerHTML = results
    .map(
      (r, idx) => `
      <div class="search-item" data-search-idx="${idx}">
        <div class="search-item-head">
          <span class="search-item-name">${escapeHtml(r.name)}</span>
          <span class="badge ${r.source === 'catalog' ? 'badge-open' : 'badge-play'}">${
            r.source === 'catalog' ? 'Vlog Spot' : 'Map Place'
          }</span>
        </div>
        <div class="search-item-addr">${escapeHtml(r.address)}</div>
        <div class="search-item-actions">
          <button class="btn btn-secondary btn-xs" type="button" data-search-action="start" data-idx="${idx}">Set Start</button>
          <button class="btn btn-secondary btn-xs" type="button" data-search-action="end" data-idx="${idx}">Set End</button>
          <button class="btn btn-primary btn-xs" type="button" data-search-action="play" data-idx="${idx}">+ Add Play Stop</button>
        </div>
      </div>
    `
    )
    .join('');
  el.searchResults._lastResults = results;
  el.searchResults.classList.remove('hidden');
}

function bindEvents() {
  el.btnGoogleSignin.addEventListener('click', async () => {
    el.authPopupFallback.classList.add('hidden');
    try {
      await signInWithGooglePopup();
    } catch (err) {
      const code = err?.code || '';
      if (
        window.self !== window.top ||
        [
          'auth/popup-blocked',
          'auth/popup-closed-by-user',
          'auth/cancelled-popup-request',
          'auth/unauthorized-domain',
        ].includes(code)
      ) {
        showStandaloneFallback(
          `Sign-in popup could not complete (${code || 'blocked'}). Open in a full browser tab to sign in.`
        );
      } else {
        showStandaloneFallback(err?.message || 'Sign-in failed. Try opening in a full browser tab.');
      }
    }
  });

  el.btnDeniedSignout.addEventListener('click', () => signOutUser());
  el.btnSignout.addEventListener('click', () => signOutUser());

  // Travel mode buttons
  document.querySelectorAll('.mode-btn').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.mode = btn.dataset.mode;
      document.querySelectorAll('.mode-btn').forEach((b) => b.classList.toggle('active', b === btn));
      replanAndRender();
    });
  });

  // Departure time & round trip
  el.departureTime.addEventListener('change', () => {
    state.departureTime = el.departureTime.value || '08:30';
    replanAndRender();
  });

  el.sameStartEnd.addEventListener('change', () => {
    state.sameStartEnd = el.sameStartEnd.checked;
    if (state.sameStartEnd && !state.startPoint) {
      showToast('Pick or search a starting point to complete your round trip');
    }
    replanAndRender();
  });

function getLocalPlaceMatches(queryStr) {
  const q = queryStr.trim().toLowerCase();
  const matches = [];
  for (const cs of state.customStops) {
    if (!q || cs.name.toLowerCase().includes(q) || (cs.address || '').toLowerCase().includes(q)) {
      matches.push({
        id: cs.id,
        name: cs.name,
        address: cs.address || '',
        lat: cs.lat,
        lon: cs.lon,
        openHours: cs.openHours || '',
        source: 'custom',
      });
    }
  }
  for (const s of state.stores) {
    if (
      !q ||
      s.name.toLowerCase().includes(q) ||
      (s.address || '').toLowerCase().includes(q) ||
      (s.extractedName || '').toLowerCase().includes(q)
    ) {
      matches.push({
        id: s.storeId,
        catalogStoreId: s.storeId,
        name: s.name,
        address: s.address || '',
        lat: s.lat,
        lon: s.lon,
        openHours: s.openHours || '',
        source: 'catalog',
      });
    }
  }
  return matches.slice(0, 6);
}

function renderInlineSuggestions(container, results, role) {
  if (!results || results.length === 0) {
    container.innerHTML =
      '<div class="suggestion-item"><span class="suggestion-addr">No matches found — try a landmark or click Map.</span></div>';
    container.classList.remove('hidden');
    return;
  }
  container._items = results;
  container.innerHTML = results
    .map(
      (r, idx) => `
      <button class="suggestion-item" type="button" data-anchor-role="${role}" data-anchor-idx="${idx}">
        <span class="suggestion-name">${escapeHtml(r.name)}</span>
        <span class="suggestion-addr">${escapeHtml(r.address || `${r.lat.toFixed(4)}, ${r.lon.toFixed(4)}`)}</span>
      </button>
    `
    )
    .join('');
  container.classList.remove('hidden');
}

async function runAnchorSearch(role) {
  const input = role === 'start' ? el.startAddressInput : el.endAddressInput;
  const box = role === 'start' ? el.startSuggestions : el.endSuggestions;
  const q = input.value.trim();
  if (!q) {
    renderInlineSuggestions(box, getLocalPlaceMatches(''), role);
    return;
  }
  box.innerHTML = '<div class="suggestion-item"><span class="suggestion-addr">Searching Nanjing...</span></div>';
  box.classList.remove('hidden');
  try {
    const data = await authedFetch(`/api/search-places?q=${encodeURIComponent(q)}`);
    renderInlineSuggestions(box, data.results || [], role);
  } catch (err) {
    box.innerHTML = `<div class="suggestion-item"><span class="error-text">${escapeHtml(err.message)}</span></div>`;
  }
}

function applyAnchorSelection(role, item) {
  const anchorObj = {
    id: item.catalogStoreId || item.id,
    catalogStoreId: item.catalogStoreId || undefined,
    name: item.name,
    address: item.address || '',
    lat: item.lat,
    lon: item.lon,
    openHours: item.openHours || '',
    isAnchor: item.source !== 'catalog',
  };
  if (item.source === 'catalog' && item.catalogStoreId) {
    state.selectedStoreIds.add(item.catalogStoreId);
  }
  if (role === 'start') {
    state.startPoint = anchorObj;
    el.startAddressInput.value = anchorObj.name;
    el.startSuggestions.classList.add('hidden');
    showToast(`Starting point set to ${anchorObj.name}`);
  } else {
    state.sameStartEnd = false;
    state.endPoint = anchorObj;
    el.endAddressInput.value = anchorObj.name;
    el.endSuggestions.classList.add('hidden');
    showToast(`Final destination set to ${anchorObj.name}`);
  }
  if (map) {
    map.setView(toMapLatLng(anchorObj.lat, anchorObj.lon), 14, { animate: true });
  }
  replanAndRender();
}

  el.btnPickStartMap.addEventListener('click', () => setMapMode('start'));
  el.btnPickEndMap.addEventListener('click', () => setMapMode('end'));
  el.btnClearStart.addEventListener('click', () => {
    state.startPoint = null;
    el.startAddressInput.value = '';
    el.startSuggestions.classList.add('hidden');
    replanAndRender();
  });
  el.btnClearEnd.addEventListener('click', () => {
    state.endPoint = null;
    el.endAddressInput.value = '';
    el.endSuggestions.classList.add('hidden');
    replanAndRender();
  });

  // Editable Start & End address search handlers
  el.btnSearchStart.addEventListener('click', () => runAnchorSearch('start'));
  el.btnSearchEnd.addEventListener('click', () => runAnchorSearch('end'));

  el.startAddressInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      runAnchorSearch('start');
    } else if (ev.key === 'Escape') {
      el.startSuggestions.classList.add('hidden');
    }
  });
  el.endAddressInput.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      runAnchorSearch('end');
    } else if (ev.key === 'Escape') {
      el.endSuggestions.classList.add('hidden');
    }
  });

  el.startAddressInput.addEventListener('input', () => {
    const q = el.startAddressInput.value.trim();
    if (!q) {
      el.startSuggestions.classList.add('hidden');
      return;
    }
    const local = getLocalPlaceMatches(q);
    if (local.length > 0) renderInlineSuggestions(el.startSuggestions, local, 'start');
  });

  el.endAddressInput.addEventListener('input', () => {
    const q = el.endAddressInput.value.trim();
    if (!q) {
      el.endSuggestions.classList.add('hidden');
      return;
    }
    const local = getLocalPlaceMatches(q);
    if (local.length > 0) renderInlineSuggestions(el.endSuggestions, local, 'end');
  });

  [el.startSuggestions, el.endSuggestions].forEach((box) => {
    box.addEventListener('click', (ev) => {
      const btn = ev.target.closest('[data-anchor-idx]');
      if (!btn) return;
      const idx = Number(btn.dataset.anchorIdx);
      const role = btn.dataset.anchorRole;
      const item = box._items?.[idx];
      if (item) applyAnchorSelection(role, item);
    });
  });

  // Map click toolbar
  document.querySelectorAll('.map-mode-btn').forEach((btn) => {
    btn.addEventListener('click', () => setMapMode(btn.dataset.mapMode));
  });
  el.btnCancelMapPick.addEventListener('click', () => setMapMode('browse'));

  // Pin modal form
  el.btnPinCancel.addEventListener('click', () => {
    closePinModal();
    setMapMode('browse');
  });

  el.pinModalForm.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    if (!state.pendingPin) return;
    const { lat, lon, targetRole, address } = state.pendingPin;
    const name = el.pinName.value.trim() || 'Custom Place';
    const category = el.pinCategory.value;
    const openHours = el.pinHours.value.trim();
    const stayMinutes = Number(el.pinStay.value) || 0;

    try {
      const saved = await saveCustomStopToFirestore({
        name,
        category,
        address: address || `${lat.toFixed(5)}, ${lon.toFixed(5)}`,
        lat,
        lon,
        openHours,
        stayMinutes,
      });
      if (saved) {
        if (targetRole === 'start') {
          state.startPoint = { ...saved, isAnchor: true };
          showToast(`Starting point set to ${saved.name}`);
        } else if (targetRole === 'end') {
          state.sameStartEnd = false;
          state.endPoint = { ...saved, isAnchor: true };
          showToast(`Final destination set to ${saved.name}`);
        } else {
          state.selectedCustomStopIds.add(saved.id);
          state.stayMinutesById[saved.id] = saved.stayMinutes;
          showToast(`Added "${saved.name}" to your itinerary`);
        }
      }
    } finally {
      closePinModal();
      setMapMode('browse');
      replanAndRender();
    }
  });

  // Search places
  el.searchForm.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const q = el.searchInput.value.trim();
    if (!q) return;
    el.searchResults.innerHTML = '<div class="search-item"><span class="hint-text">Searching Nanjing...</span></div>';
    el.searchResults.classList.remove('hidden');
    try {
      const data = await authedFetch(`/api/search-places?q=${encodeURIComponent(q)}`);
      renderSearchResults(data.results || []);
    } catch (err) {
      el.searchResults.innerHTML = `<div class="search-item"><span class="error-text">${escapeHtml(
        err.message
      )}</span></div>`;
    }
  });

  // Search result actions
  el.searchResults.addEventListener('click', async (ev) => {
    const btn = ev.target.closest('[data-search-action]');
    if (!btn) return;
    const idx = Number(btn.dataset.idx);
    const action = btn.dataset.searchAction;
    const item = el.searchResults._lastResults?.[idx];
    if (!item) return;

    if (action === 'start') {
      state.startPoint = {
        id: item.catalogStoreId || item.id,
        catalogStoreId: item.catalogStoreId || undefined,
        name: item.name,
        address: item.address,
        lat: item.lat,
        lon: item.lon,
        openHours: item.openHours || '',
        isAnchor: item.source !== 'catalog',
      };
      el.searchResults.classList.add('hidden');
      replanAndRender();
      showToast(`Start set to ${item.name}`);
    } else if (action === 'end') {
      state.sameStartEnd = false;
      state.endPoint = {
        id: item.catalogStoreId || item.id,
        catalogStoreId: item.catalogStoreId || undefined,
        name: item.name,
        address: item.address,
        lat: item.lat,
        lon: item.lon,
        openHours: item.openHours || '',
        isAnchor: item.source !== 'catalog',
      };
      el.searchResults.classList.add('hidden');
      replanAndRender();
      showToast(`Destination set to ${item.name}`);
    } else if (action === 'play') {
      if (item.source === 'catalog' && item.catalogStoreId) {
        state.selectedStoreIds.add(item.catalogStoreId);
        el.searchResults.classList.add('hidden');
        replanAndRender();
        showToast(`Added ${item.name} to route`);
      } else {
        el.searchResults.classList.add('hidden');
        openPinModal({
          lat: item.lat,
          lon: item.lon,
          targetRole: 'play',
          presetName: item.name,
          presetAddress: item.address,
          presetHours: item.openHours || '09:00-17:30',
        });
      }
    }
  });

  // Tabs
  document.querySelectorAll('.tab-btn').forEach((btn) => {
    btn.addEventListener('click', () => switchTab(btn.dataset.tab));
  });

  el.btnOpenSaveTrip.addEventListener('click', () => {
    switchTab('trips');
    el.tripNameInput.focus();
  });

  el.btnReplan.addEventListener('click', () => {
    replanAndRender();
    showToast('Itinerary replanned');
  });

  // Bulk select buttons
  el.btnSelectAll.addEventListener('click', () => {
    state.stores.forEach((s) => state.selectedStoreIds.add(s.storeId));
    replanAndRender();
  });
  el.btnSelectCompact.addEventListener('click', () => {
    state.selectedStoreIds.clear();
    state.stores.slice(0, 8).forEach((s) => state.selectedStoreIds.add(s.storeId));
    replanAndRender();
  });
  el.btnClearAll.addEventListener('click', () => {
    state.selectedStoreIds.clear();
    state.selectedCustomStopIds.clear();
    replanAndRender();
  });

  // Timeline interactions (focus map, edit stay duration, remove stop)
  el.timelineList.addEventListener('click', (ev) => {
    const removeBtn = ev.target.closest('[data-remove-stop]');
    if (removeBtn) {
      ev.stopPropagation();
      const id = removeBtn.dataset.removeStop;
      state.selectedStoreIds.delete(id);
      state.selectedCustomStopIds.delete(id);
      if (state.startPoint?.id === id) state.startPoint = null;
      if (state.endPoint?.id === id) state.endPoint = null;
      replanAndRender();
      return;
    }
    const card = ev.target.closest('[data-focus-lat]');
    if (card && map) {
      const lat = Number(card.dataset.focusLat);
      const lon = Number(card.dataset.focusLon);
      map.setView(toMapLatLng(lat, lon), 15, { animate: true });
    }
  });

  el.timelineList.addEventListener('change', (ev) => {
    const input = ev.target.closest('[data-stay-id]');
    if (!input) return;
    const id = input.dataset.stayId;
    const val = Math.max(0, Math.min(480, Math.round(Number(input.value) || 0)));
    state.stayMinutesById[id] = val;
    replanAndRender();
  });

  // Catalog & custom stop interactions
  el.catalogStopsList.addEventListener('change', (ev) => {
    const cb = ev.target.closest('[data-toggle-store]');
    if (!cb) return;
    const sid = cb.dataset.toggleStore;
    if (cb.checked) state.selectedStoreIds.add(sid);
    else state.selectedStoreIds.delete(sid);
    replanAndRender();
  });

  el.catalogStopsList.addEventListener('click', (ev) => {
    const startBtn = ev.target.closest('[data-set-start-store]');
    if (startBtn) {
      const s = state.stores.find((x) => x.storeId === startBtn.dataset.setStartStore);
      if (s) {
        state.selectedStoreIds.add(s.storeId);
        state.startPoint = {
          id: s.storeId,
          catalogStoreId: s.storeId,
          name: s.name,
          address: s.address,
          lat: s.lat,
          lon: s.lon,
          openHours: s.openHours,
          isAnchor: false,
        };
        replanAndRender();
        showToast(`Start set to ${s.name}`);
      }
      return;
    }
    const endBtn = ev.target.closest('[data-set-end-store]');
    if (endBtn) {
      const s = state.stores.find((x) => x.storeId === endBtn.dataset.setEndStore);
      if (s) {
        state.sameStartEnd = false;
        state.selectedStoreIds.add(s.storeId);
        state.endPoint = {
          id: s.storeId,
          catalogStoreId: s.storeId,
          name: s.name,
          address: s.address,
          lat: s.lat,
          lon: s.lon,
          openHours: s.openHours,
          isAnchor: false,
        };
        replanAndRender();
        showToast(`Destination set to ${s.name}`);
      }
    }
  });

  el.customStopsList.addEventListener('change', (ev) => {
    const cb = ev.target.closest('[data-toggle-custom]');
    if (!cb) return;
    const cid = cb.dataset.toggleCustom;
    if (cb.checked) state.selectedCustomStopIds.add(cid);
    else state.selectedCustomStopIds.delete(cid);
    replanAndRender();
  });

  el.customStopsList.addEventListener('click', async (ev) => {
    const startBtn = ev.target.closest('[data-set-start-custom]');
    if (startBtn) {
      const cs = state.customStops.find((x) => x.id === startBtn.dataset.setStartCustom);
      if (cs) {
        state.startPoint = { ...cs, isAnchor: true };
        replanAndRender();
        showToast(`Start set to ${cs.name}`);
      }
      return;
    }
    const endBtn = ev.target.closest('[data-set-end-custom]');
    if (endBtn) {
      const cs = state.customStops.find((x) => x.id === endBtn.dataset.setEndCustom);
      if (cs) {
        state.sameStartEnd = false;
        state.endPoint = { ...cs, isAnchor: true };
        replanAndRender();
        showToast(`Destination set to ${cs.name}`);
      }
      return;
    }
    const delBtn = ev.target.closest('[data-delete-custom]');
    if (delBtn) {
      await deleteCustomStop(delBtn.dataset.deleteCustom);
    }
  });

  // Save trip to Firestore
  el.saveTripForm.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    if (!state.user) return;
    const name = el.tripNameInput.value.trim();
    if (!name) return;
    const now = new Date().toISOString();
    const payload = {
      ownerId: state.user.uid,
      name: name.slice(0, 160),
      mode: state.mode,
      departureTime: state.departureTime,
      sameStartEnd: Boolean(state.sameStartEnd),
      startPointJson: JSON.stringify(state.startPoint || null),
      endPointJson: JSON.stringify(state.endPoint || null),
      selectedStoreIds: Array.from(state.selectedStoreIds),
      selectedCustomStopIds: Array.from(state.selectedCustomStopIds),
      stayMinutesJson: JSON.stringify(state.stayMinutesById),
      plannedSummaryJson: JSON.stringify(state.currentPlan?.summary || {}),
      createdAt: now,
      updatedAt: now,
    };
    try {
      await addDoc(collection(db, 'trips'), payload);
      el.tripNameInput.value = '';
      showToast(`Saved "${name}"`);
    } catch (err) {
      handleUiFirestoreError(err, OperationType.CREATE, 'trips', 'Failed to save trip');
    }
  });

  function sanitizeParsedAnchor(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const lat = Number(raw.lat);
    const lon = Number(raw.lon);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
    return {
      id: String(raw.id || 'anchor'),
      catalogStoreId: typeof raw.catalogStoreId === 'string' ? raw.catalogStoreId : undefined,
      name: String(raw.name || 'Anchor').slice(0, 160),
      address: String(raw.address || '').slice(0, 320),
      lat,
      lon,
      openHours: String(raw.openHours || '').slice(0, 120),
      isAnchor: Boolean(raw.isAnchor),
    };
  }

  // Load / delete saved trips
  el.savedTripsList.addEventListener('click', async (ev) => {
    const loadBtn = ev.target.closest('[data-load-trip]');
    if (loadBtn) {
      const trip = state.savedTrips.find((t) => t.id === loadBtn.dataset.loadTrip);
      if (!trip) return;
      state.mode = ['transit', 'driving', 'walking'].includes(trip.mode) ? trip.mode : 'transit';
      state.departureTime =
        typeof trip.departureTime === 'string' && /^([01][0-9]|2[0-3]):[0-5][0-9]$/.test(trip.departureTime)
          ? trip.departureTime
          : '08:30';
      state.sameStartEnd = Boolean(trip.sameStartEnd);
      try {
        state.startPoint = sanitizeParsedAnchor(JSON.parse(trip.startPointJson || 'null'));
      } catch {
        state.startPoint = null;
      }
      try {
        state.endPoint = sanitizeParsedAnchor(JSON.parse(trip.endPointJson || 'null'));
      } catch {
        state.endPoint = null;
      }
      state.selectedStoreIds = new Set(
        Array.isArray(trip.selectedStoreIds) ? trip.selectedStoreIds.map(String) : []
      );
      state.selectedCustomStopIds = new Set(
        Array.isArray(trip.selectedCustomStopIds) ? trip.selectedCustomStopIds.map(String) : []
      );
      try {
        const parsedStays = JSON.parse(trip.stayMinutesJson || '{}');
        const cleanStays = {};
        if (parsedStays && typeof parsedStays === 'object') {
          for (const [k, v] of Object.entries(parsedStays)) {
            const n = Math.round(Number(v));
            if (Number.isFinite(n) && n >= 0 && n <= 480) cleanStays[String(k)] = n;
          }
        }
        state.stayMinutesById = cleanStays;
      } catch {
        state.stayMinutesById = {};
      }
      el.departureTime.value = state.departureTime;
      document.querySelectorAll('.mode-btn').forEach((b) => {
        b.classList.toggle('active', b.dataset.mode === state.mode);
      });
      state.hasFitBoundsOnce = false;
      replanAndRender();
      switchTab('timeline');
      showToast(`Loaded "${trip.name}"`);
      return;
    }

    const delBtn = ev.target.closest('[data-delete-trip]');
    if (delBtn) {
      const tripId = delBtn.dataset.deleteTrip;
      try {
        await deleteDoc(doc(db, 'trips', tripId));
        showToast('Deleted saved trip');
      } catch (err) {
        handleUiFirestoreError(err, OperationType.DELETE, `trips/${tripId}`, 'Failed to delete trip');
      }
    }
  });
}

function switchTab(tabName) {
  document.querySelectorAll('.tab-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tabName));
  document.querySelectorAll('.tab-panel').forEach((p) => {
    p.classList.toggle('hidden', p.id !== `tab-${tabName}`);
    p.classList.toggle('active', p.id === `tab-${tabName}`);
  });
}

function updateAmapBadge() {
  if (state.amapConfigured) {
    el.btnAmapSettings.textContent = '✓ Amap Search';
    el.btnAmapSettings.style.borderColor = 'var(--emerald)';
    el.btnAmapSettings.style.color = 'var(--emerald)';
    el.btnAmapRemove.classList.remove('hidden');
    el.amapModalStatus.textContent =
      'Amap WebService search is active for your account. Paste a new key below to update it, or remove it anytime.';
  } else {
    el.btnAmapSettings.textContent = '⚙ Setup Amap';
    el.btnAmapSettings.style.borderColor = '';
    el.btnAmapSettings.style.color = '';
    el.btnAmapRemove.classList.add('hidden');
    el.amapModalStatus.textContent =
      'Paste your Amap WebService (Web服务) key once for accurate Chinese addresses, hotels, and POI search. Stored server-side only for your account.';
  }
}

function openAmapModal() {
  el.amapKeyInput.value = '';
  el.amapModalError.classList.add('hidden');
  updateAmapBadge();
  el.amapModal.classList.remove('hidden');
  el.amapKeyInput.focus();
}

function closeAmapModal() {
  el.amapKeyInput.value = '';
  el.amapModalError.classList.add('hidden');
  el.amapModal.classList.add('hidden');
}

function bindAmapSettingsEvents() {
  el.btnAmapSettings.addEventListener('click', openAmapModal);
  el.btnAmapCancel.addEventListener('click', closeAmapModal);

  el.amapModalForm.addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const key = el.amapKeyInput.value.trim();
    if (!key) return;
    el.amapModalError.classList.add('hidden');
    el.btnAmapSave.disabled = true;
    el.btnAmapSave.textContent = 'Verifying...';
    try {
      const res = await authedFetch('/api/settings/amap-key', {
        method: 'POST',
        body: JSON.stringify({ amapKey: key }),
      });
      state.amapConfigured = Boolean(res.amapConfigured);
      updateAmapBadge();
      closeAmapModal();
      showToast('Amap place search enabled!');
    } catch (err) {
      el.amapModalError.textContent = err?.message || 'Failed to verify Amap key';
      el.amapModalError.classList.remove('hidden');
    } finally {
      el.btnAmapSave.disabled = false;
      el.btnAmapSave.textContent = 'Save & Verify';
    }
  });

  el.btnAmapRemove.addEventListener('click', async () => {
    el.amapModalError.classList.add('hidden');
    try {
      const res = await authedFetch('/api/settings/amap-key', { method: 'DELETE' });
      state.amapConfigured = Boolean(res.amapConfigured);
      updateAmapBadge();
      closeAmapModal();
      showToast('Removed saved Amap key');
    } catch (err) {
      el.amapModalError.textContent = err?.message || 'Failed to remove key';
      el.amapModalError.classList.remove('hidden');
    }
  });
}

function resetState() {
  state.user = null;
  state.stores = [];
  state.matrices = {};
  state.customStops = [];
  state.savedTrips = [];
  state.selectedStoreIds.clear();
  state.selectedCustomStopIds.clear();
  state.stayMinutesById = {};
  state.startPoint = null;
  state.endPoint = null;
  state.sameStartEnd = false;
  state.currentPlan = null;
  state.initializedSelection = false;
  state.hasFitBoundsOnce = false;
  state.amapConfigured = false;
  if (markersLayer) markersLayer.clearLayers();
  if (routeLayer) routeLayer.clearLayers();
}

// Initialize auth lifecycle
bindEvents();
bindAmapSettingsEvents();

if (window.self !== window.top) {
  showStandaloneFallback('Open this link in your browser window to complete Google Sign-In.');
}

onAuthStateChanged(auth, async (user) => {
  detachFirestoreListeners();

  if (!user) {
    resetState();
    el.authLoading.classList.add('hidden');
    el.appShell.classList.add('hidden');
    el.authGate.classList.remove('hidden');
    el.authDenied.classList.add('hidden');
    el.authSignin.classList.remove('hidden');
    return;
  }

  // Verify owner authorization via backend /api/me before revealing app or attaching Firestore listeners
  el.authSignin.classList.add('hidden');
  el.authDenied.classList.add('hidden');
  el.authLoading.classList.remove('hidden');
  state.user = user;

  try {
    const me = await authedFetch('/api/me');
    if (auth.currentUser?.uid !== user.uid) return;

    state.amapConfigured = Boolean(me?.amapConfigured);
    updateAmapBadge();
    el.authLoading.classList.add('hidden');
    el.userEmailLabel.textContent = user.email || '';
    el.authGate.classList.add('hidden');
    el.appShell.classList.remove('hidden');
    initMap();
    setTimeout(() => map?.invalidateSize(), 60);
    attachFirestoreListeners(user);
  } catch (err) {
    if (auth.currentUser?.uid !== user.uid) return;
    resetState();
    el.authLoading.classList.add('hidden');
    el.appShell.classList.add('hidden');
    el.authGate.classList.remove('hidden');
    if (err?.status === 403) {
      el.deniedEmailText.textContent = `Signed in as ${user.email || 'unknown account'}. This account is not authorized to view this planner.`;
      el.authDenied.classList.remove('hidden');
    } else {
      el.authSignin.classList.remove('hidden');
      showStandaloneFallback(err?.message || 'Unable to verify session. Please try signing in again.');
    }
  }
});
