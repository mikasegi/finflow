<script lang="ts">
    /**
     * FinFlow Explorer — main map view.
     *
     * Architecture
     * ────────────
     * A MapLibre GL basemap hosts a deck.gl MapboxOverlay, which renders all
     * geospatial layers without conflicting with MapLibre's own WebGL context.
     *
     *   MapLibre GL (CartoDB Dark Matter basemap)
     *   └── MapboxOverlay (deck.gl, interleaved mode)
     *       ├── GFW vessel layer   H3HexagonLayer  OR  ScatterplotLayer
     *       └── OBIS species (×17) H3HexagonLayer each
     *
     * Data flow
     * ─────────
     * 1. User enables a layer or changes a filter.
     * 2. loadLayer() identifies which years in [yearStart, yearEnd] have not
     *    yet been fetched for the current month filter.
     * 3. One Ray job is submitted per missing year (submitYearJob).
     *    Year-partitioned jobs stream results in as they complete.
     * 4. pollYearJob() polls /api/jobs/{id}/status every 2 s; on SUCCEEDED it
     *    fetches the Arrow IPC binary from /api/jobs/{id}/result.
     * 5. The Arrow table is decoded and fed into accumulate(), which deduplicates
     *    against already-stored cells and writes to layerPoints.
     * 6. updateDeckLayers() re-aggregates the raw points to H3 cells (or 0.1°
     *    cells for GFW points mode) and pushes new layers to the overlay.
     *
     * Caching
     * ───────
     * • In-memory: layerPoints (raw CachePoints) + render caches (gfwCache /
     *   gfwPtsCache) survive filter changes within the same session.
     * • IndexedDB: the full accumulated dataset is persisted after all jobs for
     *   a (layer, time-filter) combination finish, and restored instantly on the
     *   next page load before live jobs complete.
     *
     * Cancellation / stale guards
     * ───────────────────────────
     * Each loadLayer() call issues a fresh token (freshToken).  Every async
     * callback checks isStale() before writing state.  This ensures that an
     * in-flight job for a layer that was toggled off (or whose filter changed)
     * cannot corrupt the store with outdated data.
     */

    import { onMount } from 'svelte';
    import maplibregl from 'maplibre-gl';
    import { MapboxOverlay } from '@deck.gl/mapbox';
    import { H3HexagonLayer, ScatterplotLayer } from 'deck.gl';
    import { tableFromIPC } from 'apache-arrow';
    import { latLngToCell, cellToLatLng } from 'h3-js';
    import {
        OBIS_LAYERS, ALL_LAYER_KEYS, LAYER_COLORS, LAYER_DISPLAY_NAMES,
        toRgb, opacityForZoom, zoomLabel, h3ResForZoom, gfwCoverageForZoom,
        type LayerKey,
    } from '$lib/mapState.svelte';
    import { openCache, cacheLoad, cacheSave, makeCacheKey, type CachePoint } from '$lib/cache';
    import Timeline from '$lib/Timeline.svelte';
    import 'maplibre-gl/dist/maplibre-gl.css';

    // ── Timeline constants (also used by mobile vertical sliders) ────────────
    const YEAR_MIN = 2012;
    const YEAR_MAX = 2025;
    const MONTHS = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];

    // ── DOM ───────────────────────────────────────────────────────────────────
    let mapContainer: HTMLDivElement;
    let map: maplibregl.Map;
    let deckOverlay: MapboxOverlay;

    // ── Per-layer reactive UI state ───────────────────────────────────────────
    type Status = 'idle' | 'loading' | 'success' | 'error';

    let layerActive = $state<Record<string, boolean>>({});
    let layerStatus = $state<Record<string, Status>>({});
    let layerCounts = $state<Record<string, number>>({});
    let layerErrors = $state<Record<string, string>>({});

    for (const k of ALL_LAYER_KEYS) {
        layerActive[k] = false;
        layerStatus[k] = 'idle';
        layerCounts[k] = 0;
        layerErrors[k] = '';
    }

    // ── Filters (bound to Timeline) ───────────────────────────────────────────
    let yearStart  = $state(2024);
    let yearEnd    = $state(2025);
    let monthStart = $state(1);
    let monthEnd   = $state(12);

    // ── Performance mode (hex) vs standard (points) ───────────────────────────
    // Off = ScatterplotLayer for all layers (default). On = H3HexagonLayer for all.
    let performanceMode = $state(false);

    // ── Help / sidebar UI state ────────────────────────────────────────────────
    let infoOpen    = $state(false);
    let sidebarOpen = $state(false);

    // ── Device capability ─────────────────────────────────────────────────────
    // Evaluated once at load time. Mobile gets a capped row limit to avoid OOM.
    const isMobile = typeof window !== 'undefined'
        && (window.matchMedia('(pointer: coarse)').matches || window.innerWidth < 768);
    const GFW_ROW_LIMIT = isMobile ? 300_000 : 2_000_000;

    // ── Viewport ──────────────────────────────────────────────────────────────
    let bounds = { min_lon: -180, max_lon: 180, min_lat: -90, max_lat: 90 };
    let currentZoom = $state(2);

    // ── Anomaly events ────────────────────────────────────────────────────────
    type AnomalyEvent = {
        h3_index: string;
        year_month: string;   // "YYYY-MM"
        actual_hours: number;
        predicted_hours: number;
        residual: number;
    };
    type AnomalyPin = AnomalyEvent & { lon: number; lat: number };

    let allAnomalies    = $state<AnomalyEvent[]>([]);
    let anomalyActive   = $state(true);
    let anomalyTooltip  = $state<{ x: number; y: number; pin: AnomalyPin } | null>(null);

    const anomalyVisibleCount = $derived(
        allAnomalies.filter(a => {
            const [y, m] = a.year_month.split('-').map(Number);
            return y >= yearStart && y <= yearEnd && m >= monthStart && m <= monthEnd;
        }).length
    );

    // ── Point data (accumulated, not reactive) ────────────────────────────────
    // Dedup key = "cellX,cellY,year" — one entry per (0.1° cell, year).
    // Raw lon/lat points are kept here; H3 aggregation happens at render time.
    const layerPoints = new Map<string, CachePoint[]>();
    const layerCells  = new Map<string, Map<string, number>>(); // cellKey → pts index

    // Per-layer metadata
    const layerLoadedYears  = new Map<string, Set<number>>(); // years already fetched
    const layerMonthFilter  = new Map<string, { start: number; end: number }>();

    // GFW render caches — hex and points modes each track their own validity
    let gfwHexDirty  = true;
    let gfwPtsDirty  = true;
    let gfwCache:         { pts: { hexagonId: string; hours: number }[]; maxH: number } | null = null;
    let gfwCacheYears   = { start: -1, end: -1, res: -1 };
    let gfwPtsCache:      { pts: { lon: number; lat: number; hours: number }[]; maxH: number } | null = null;
    let gfwPtsCacheYears = { start: -1, end: -1 };

    /**
     * Merges an incoming batch of decoded Arrow points into the layer's
     * persistent in-memory store.
     *
     * Deduplication uses a compound key of (0.1° cell X, 0.1° cell Y, year).
     * This makes each insert idempotent: if the same geographic cell appears
     * in a second viewport query (e.g. after panning to a slightly overlapping
     * bbox), the duplicate is silently dropped instead of double-counting hours.
     * The year component ensures data from different calendar years coexists
     * correctly in the same store without cross-year aggregation at this stage.
     */
    function accumulate(key: string, incoming: CachePoint[]) {
        if (!layerPoints.has(key)) {
            layerPoints.set(key, []);
            layerCells.set(key, new Map());
        }
        const pts   = layerPoints.get(key)!;
        const cells = layerCells.get(key)!;

        for (const p of incoming) {
            const cellKey = `${Math.floor(p.lon * 100)},${Math.floor(p.lat * 100)},${p.year}`;
            if (!cells.has(cellKey)) {
                cells.set(cellKey, pts.length);
                pts.push({ lon: p.lon, lat: p.lat, year: p.year, hours: p.hours });
            }
            // Collision: same (cell, year) already stored → skip, never double-count
        }

        if (key === 'gfw_clean') { gfwHexDirty = true; gfwPtsDirty = true; }
        layerCounts[key] = pts.length;
    }

    /**
     * Wipes all accumulated data and render caches for a layer.
     *
     * Called when the month filter changes, because month is baked into the
     * DuckDB aggregation server-side and cannot be adjusted client-side —
     * different month ranges always require a fresh download.
     */
    function clearAccum(key: string) {
        layerPoints.delete(key);
        layerCells.delete(key);
        layerLoadedYears.delete(key);
        if (key === 'gfw_clean') { gfwHexDirty = true; gfwPtsDirty = true; gfwCache = null; gfwPtsCache = null; }
        layerCounts[key] = 0;
    }

    /**
     * GFW hex mode: aggregates accumulated raw points into H3 cells for the
     * density heatmap view.
     *
     * The result is memoised by (yearStart, yearEnd, H3 resolution).
     * gfwHexDirty is set true only when new raw data arrives, so re-renders
     * triggered by zoom changes hit the cache unless the resolution bucket
     * also changes (which happens at the zoom breakpoints in h3ResForZoom).
     */
    function gfwRenderHexes(ys: number, ye: number, res: number) {
        if (!gfwHexDirty && gfwCache && gfwCacheYears.start === ys && gfwCacheYears.end === ye && gfwCacheYears.res === res) {
            return gfwCache;
        }
        const raw    = layerPoints.get('gfw_clean') ?? [];
        const totals = new Map<string, number>(); // h3index → total hours
        for (const p of raw) {
            if (p.year < ys || p.year > ye) continue;
            const h = latLngToCell(p.lat, p.lon, res);
            totals.set(h, (totals.get(h) ?? 0) + (p.hours ?? 0));
        }
        const pts  = Array.from(totals.entries()).map(([hexagonId, hours]) => ({ hexagonId, hours }));
        const maxH = pts.reduce((m, p) => Math.max(m, p.hours), 0.001);
        gfwCache      = { pts, maxH };
        gfwCacheYears = { start: ys, end: ye, res };
        gfwHexDirty   = false;
        return gfwCache;
    }

    /**
     * GFW points mode: aggregates raw points to one dot per 0.1° cell for the
     * route-visibility view.
     *
     * Sums fishing hours across the selected year range so each cell has a
     * single heat value, then maps it through vesselColor.  The 0.1° cell key
     * matches the backend GROUP BY granularity, so repeated viewport queries
     * (pan, bbox expansion) add exactly zero extra weight to already-seen cells.
     */
    function gfwRenderPoints(ys: number, ye: number) {
        if (!gfwPtsDirty && gfwPtsCache && gfwPtsCacheYears.start === ys && gfwPtsCacheYears.end === ye) {
            return gfwPtsCache;
        }
        const raw    = layerPoints.get('gfw_clean') ?? [];
        const totals = new Map<string, { lon: number; lat: number; hours: number }>();
        for (const p of raw) {
            if (p.year < ys || p.year > ye) continue;
            const gk = `${Math.floor(p.lon * 100)},${Math.floor(p.lat * 100)}`;
            const ex = totals.get(gk);
            if (ex) { ex.hours += p.hours ?? 0; }
            else    { totals.set(gk, { lon: p.lon, lat: p.lat, hours: p.hours ?? 0 }); }
        }
        const pts  = Array.from(totals.values());
        const maxH = pts.reduce((m, p) => Math.max(m, p.hours), 0.001);
        gfwPtsCache      = { pts, maxH };
        gfwPtsCacheYears = { start: ys, end: ye };
        gfwPtsDirty      = false;
        return gfwPtsCache;
    }

    /** OBIS points mode: returns raw accumulated points filtered by year range. */
    function obisRenderPoints(key: string, ys: number, ye: number) {
        return (layerPoints.get(key) ?? []).filter(p => p.year >= ys && p.year <= ye);
    }

    /**
     * OBIS: counts observations per H3 cell for the density heatmap view.
     *
     * No memoisation — OBIS layers have no secondary rendering mode and the
     * per-zoom recompute is fast enough given typical dataset sizes.  Count
     * (not hours) drives cell alpha so densely observed areas appear opaque
     * and sparse sightings semi-transparent.
     */
    function obisRenderHexes(key: string, ys: number, ye: number, res: number) {
        const all    = layerPoints.get(key) ?? [];
        const counts = new Map<string, number>(); // h3index → observation count
        for (const p of all) {
            if (p.year < ys || p.year > ye) continue;
            const h = latLngToCell(p.lat, p.lon, res);
            counts.set(h, (counts.get(h) ?? 0) + 1);
        }
        return Array.from(counts.entries()).map(([hexagonId, count]) => ({ hexagonId, count }));
    }

    /**
     * Maps a fishing-hours value to an RGBA colour on a log scale.
     *
     * A log scale is used because fishing effort follows a power-law
     * distribution: a few cells accumulate extreme hours while the vast
     * majority have low values.  A linear scale would compress nearly all
     * data into the low end of the ramp, making lightly-fished areas invisible.
     *
     * Colour ramp (t = 0 → 1):
     *   near-transparent dark blue → dark orange → orange → gold → white-yellow
     */
    function vesselColor(hours: number, maxHours: number): [number, number, number, number] {
        const t = maxHours > 0 ? Math.min(1, Math.log1p(hours) / Math.log1p(maxHours)) : 0;
        const stops: [number, number, number, number][] = [
            [ 10,  10,  30,  10],
            [180,  40,   0,  70],
            [255, 120,   0, 150],
            [255, 210,  30, 220],
            [255, 255, 200, 255],
        ];
        const n    = stops.length - 1;
        const seg  = Math.min(n - 1, Math.floor(t * n));
        const frac = t * n - seg;
        const a    = stops[seg], b = stops[seg + 1];
        return [
            Math.round(a[0] + (b[0] - a[0]) * frac),
            Math.round(a[1] + (b[1] - a[1]) * frac),
            Math.round(a[2] + (b[2] - a[2]) * frac),
            Math.round(a[3] + (b[3] - a[3]) * frac),
        ];
    }

    // ── IndexedDB handle ──────────────────────────────────────────────────────
    let idb: IDBDatabase | null = null;

    // ── Token tracking ────────────────────────────────────────────────────────
    // Each call to loadLayer() issues a new integer token for that layer.
    // Every async step (submit, poll, result fetch) checks isStale() before
    // writing state.  If the user toggles a layer off, changes the month
    // filter, or triggers a new load while one is in flight, the stale token
    // causes all callbacks from the old load to be silently dropped.
    const layerTokens = new Map<string, number>();
    const pendingJobs = new Map<string, number>(); // `${key}:${token}` → jobs still running
    let tokenCounter = 0;

    /**
     * Issues a fresh load token for a layer and clears any pending-job
     * bookkeeping from the previous load of the same layer.
     */
    function freshToken(key: string): number {
        const t = ++tokenCounter;
        for (const k of pendingJobs.keys()) {
            if (k.startsWith(`${key}:`)) pendingJobs.delete(k);
        }
        layerTokens.set(key, t);
        return t;
    }

    /** Returns true if the given token no longer matches the layer's current token. */
    function isStale(key: string, token: number): boolean {
        return layerTokens.get(key) !== token;
    }

    // ── Debounce timers ───────────────────────────────────────────────────────
    let filterDebounce: ReturnType<typeof setTimeout> | null = null;

    // ── Layer lifecycle ───────────────────────────────────────────────────────

    /**
     * Toggles a layer on or off.
     *
     * ON  — marks the layer active and silently restores any cached data so the
     *       map is immediately populated from the last download.  No spinner, no
     *       server job.  The user triggers actual fetching with the Load button.
     * OFF — wipes all accumulated data and resets status to idle.
     */
    function toggleLayer(key: string) {
        if (layerActive[key]) {
            layerActive[key] = false;
            freshToken(key);
            clearAccum(key);
            layerStatus[key] = 'idle';
            layerErrors[key] = '';
            updateDeckLayers();
        } else {
            layerActive[key] = true;
            updateDeckLayers();
            // Silently restore cached data — no status change, no spinner
            if (idb) {
                const token = freshToken(key);
                const ck = makeCacheKey(key, yearStart, yearEnd, monthStart, monthEnd);
                cacheLoad(idb, ck)
                    .then(pts => {
                        if (pts && pts.length > 0 && layerActive[key] && !isStale(key, token)) {
                            accumulate(key, pts);
                            updateDeckLayers();
                        }
                    })
                    .catch(() => {});
            }
        }
    }

    /**
     * Initiates a data load for a layer.
     *
     * Determines which years in [yearStart, yearEnd] have not yet been fetched
     * for the layer's current month filter, then submits one Ray job per
     * missing year in parallel.  Already-loaded years are skipped so panning
     * and zooming trigger only incremental downloads.
     *
     * Month filter changes clear the accumulated store (clearAccum) because
     * month is baked into the server-side DuckDB aggregation — there is no
     * in-memory re-filter path for a different month range.
     *
     * Immediately after issuing live jobs, attempts a restore from IndexedDB
     * so the layer renders instantly while new data is still in flight.
     */
    async function loadLayer(key: string) {
        const token = freshToken(key);
        layerStatus[key] = 'loading';
        layerErrors[key] = '';

        // Month filter change for this layer → must re-download (month is baked into DuckDB aggregation)
        const prevMonth = layerMonthFilter.get(key);
        if (!prevMonth || prevMonth.start !== monthStart || prevMonth.end !== monthEnd) {
            clearAccum(key);
            layerMonthFilter.set(key, { start: monthStart, end: monthEnd });
        }

        // Restore from IndexedDB immediately while live jobs run.
        // Do NOT mark years as loaded here — cache gives instant display but
        // doesn't represent full viewport coverage; live jobs fill new areas.
        if (idb) {
            const ck  = makeCacheKey(key, yearStart, yearEnd, monthStart, monthEnd);
            const pts = await cacheLoad(idb, ck).catch(() => null);
            if (pts && pts.length > 0 && !isStale(key, token)) {
                accumulate(key, pts);
                updateDeckLayers();
            }
        }
        if (isStale(key, token)) return;

        const dataset = key === 'gfw_clean' ? 'gfw_clean' : 'obis_structured';
        const layer   = key === 'gfw_clean' ? 'Cephalopoda' : key;
        const jobKey  = `${key}:${token}`;

        // Only fetch years not yet loaded for the current month filter
        const loaded        = layerLoadedYears.get(key) ?? new Set<number>();
        const yearsToFetch  = [] as number[];
        for (let y = yearStart; y <= yearEnd; y++) {
            if (!loaded.has(y)) yearsToFetch.push(y);
        }

        if (yearsToFetch.length === 0) {
            if (layerStatus[key] === 'loading') layerStatus[key] = 'success';
            updateDeckLayers();
            return;
        }

        pendingJobs.set(jobKey, yearsToFetch.length);
        for (const year of yearsToFetch) {
            submitYearJob(key, token, dataset, layer, year);
        }
    }

    /**
     * Submits a single-year query job to /api/jobs/submit and begins polling.
     *
     * Each year is a separate HTTP request so results stream in as individual
     * years complete rather than waiting for the slowest year in a range query.
     * Stale-token checks at each await point ensure a cancelled load cannot
     * write into the store after a new load has been requested.
     */
    async function submitYearJob(
        key: string, token: number,
        dataset: string, layer: string, year: number,
    ) {
        const params = new URLSearchParams({
            dataset, layer,
            min_lon:     bounds.min_lon.toString(),
            max_lon:     bounds.max_lon.toString(),
            min_lat:     bounds.min_lat.toString(),
            max_lat:     bounds.max_lat.toString(),
            year_start:  year.toString(),
            year_end:    year.toString(),
            month_start: monthStart.toString(),
            month_end:   monthEnd.toString(),
            zoom:        currentZoom.toFixed(2),
            limit:       GFW_ROW_LIMIT.toString(),
        });
        try {
            if (isStale(key, token)) return;
            const r = await fetch(`/api/jobs/submit?${params}`);
            if (isStale(key, token)) return;
            if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail ?? r.statusText);
            const { job_id } = await r.json();
            if (isStale(key, token)) return;
            pollYearJob(key, token, job_id, year);
        } catch (e: any) {
            if (!isStale(key, token)) layerErrors[key] = e.message ?? 'Submit error';
            finishYearJob(key, token, year);
        }
    }

    /**
     * Polls /api/jobs/{jobId}/status every 2 s until the job reaches a
     * terminal state, then fetches the Arrow IPC binary from /result.
     *
     * On success, decodes the Arrow table and passes each row to accumulate().
     * Stale-token checks guard every await point so an old in-flight job
     * cannot write into the store after the layer was reset or toggled off.
     */
    function pollYearJob(key: string, token: number, jobId: string, year: number) {
        if (isStale(key, token)) return;
        fetch(`/api/jobs/${jobId}/status`)
            .then(r => r.json())
            .then(async (sd: { status: string; done: boolean }) => {
                if (isStale(key, token)) return;
                if (!sd.done) {
                    setTimeout(() => pollYearJob(key, token, jobId, year), 2000);
                    return;
                }
                if (sd.status !== 'SUCCEEDED') {
                    if (!isStale(key, token)) layerErrors[key] = `Job ${sd.status}`;
                    finishYearJob(key, token, year);
                    return;
                }
                try {
                    const r = await fetch(`/api/jobs/${jobId}/result`);
                    if (isStale(key, token)) return;
                    if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail ?? r.statusText);
                    const buf = await r.arrayBuffer();
                    if (isStale(key, token)) return;
                    const table    = tableFromIPC(new Uint8Array(buf));
                    const lonCol   = table.getChild('decimalLongitude');
                    const latCol   = table.getChild('decimalLatitude');
                    if (!lonCol || !latCol) throw new Error('Missing coordinate columns');
                    const yearCol  = table.getChild('year');
                    const hoursCol = table.getChild('fishing_hours');
                    const lons     = lonCol.toArray();
                    const lats     = latCol.toArray();
                    const years    = yearCol  ? yearCol.toArray()  : null;
                    const hoursArr = hoursCol ? hoursCol.toArray() : null;
                    const data: CachePoint[] = [];
                    for (let i = 0; i < lons.length; i++) {
                        if (Number.isFinite(lons[i]) && Number.isFinite(lats[i])) {
                            const pt: CachePoint = {
                                lon:  lons[i],
                                lat:  lats[i],
                                year: years ? (years[i] ?? year) : year,
                            };
                            if (hoursArr) pt.hours = hoursArr[i] ?? 0;
                            data.push(pt);
                        }
                    }
                    if (isStale(key, token)) return;
                    accumulate(key, data);
                    updateDeckLayers();
                } catch (e: any) {
                    if (!isStale(key, token)) layerErrors[key] = e.message ?? 'Result error';
                }
                finishYearJob(key, token, year);
            })
            .catch(e => {
                if (!isStale(key, token)) layerErrors[key] = `Poll error: ${e.message}`;
                finishYearJob(key, token, year);
            });
    }

    /**
     * Called when a year job reaches a terminal state (success or failure).
     *
     * Marks the year as loaded so future loadLayer calls skip it.  Once all
     * years for the current token have finished, persists the full accumulated
     * dataset to IndexedDB so it is available instantly on the next page load.
     */
    function finishYearJob(key: string, token: number, year: number) {
        if (isStale(key, token)) return;

        // Mark this year as loaded so it's skipped on future loadLayer calls
        if (!layerLoadedYears.has(key)) layerLoadedYears.set(key, new Set());
        layerLoadedYears.get(key)!.add(year);

        const jobKey = `${key}:${token}`;
        const rem    = (pendingJobs.get(jobKey) ?? 1) - 1;
        if (rem <= 0) {
            pendingJobs.delete(jobKey);
            if (layerStatus[key] === 'loading') layerStatus[key] = 'success';
            // Persist the full accumulated dataset to IndexedDB
            const pts = layerPoints.get(key);
            if (idb && pts && pts.length > 0) {
                const ck = makeCacheKey(key, yearStart, yearEnd, monthStart, monthEnd);
                cacheSave(idb, ck, pts).catch(() => {});
            }
        } else {
            pendingJobs.set(jobKey, rem);
        }
    }

    function refreshAllActive() {
        for (const key of ALL_LAYER_KEYS) {
            if (layerActive[key]) loadLayer(key);
        }
    }

    // ── Deck.gl layer sync ────────────────────────────────────────────────────

    /**
     * Rebuilds the entire deck.gl layer stack from current state and pushes it
     * to the MapboxOverlay in a single setProps call.
     *
     * GFW vessel layer (rendered first, appears below OBIS layers):
     *   hex mode    → H3HexagonLayer with zoom-adaptive coverage.  Large
     *                 hexes at global zoom show fishing intensity as a heatmap;
     *                 small hex-dots at local zoom reveal route corridors.
     *   points mode → ScatterplotLayer at 0.1° cell centroids, heat-coloured
     *                 by fishing hours.  Small dots with spacing let the eye
     *                 trace vessel route patterns directly.
     *
     * OBIS species layers (rendered on top):
     *   Always H3HexagonLayer.  Observation count drives cell alpha via a log
     *   scale so dense hotspots are opaque and sparse sightings are faint.
     *
     * Triggered by: new data arriving, year/month filter change, zoom change,
     * and GFW mode toggle.
     */
    function updateDeckLayers() {
        if (!deckOverlay) return;
        const opacity = opacityForZoom(currentZoom);
        const res     = h3ResForZoom(currentZoom);
        const layers  = [];
        // gfw_clean first (bottom), OBIS layers on top
        const ordered = ['gfw_clean', ...OBIS_LAYERS] as string[];
        for (const key of ordered) {
            if (!layerActive[key]) continue;

            if (key === 'gfw_clean') {
                if (performanceMode) {
                    const { pts, maxH } = gfwRenderHexes(yearStart, yearEnd, res);
                    const coverage = gfwCoverageForZoom(currentZoom);
                    layerCounts['gfw_clean'] = pts.length;
                    layers.push(new H3HexagonLayer({
                        id:             'ff-gfw_clean-hex',
                        data:           pts,
                        getHexagon:     (d: any) => d.hexagonId,
                        getFillColor:   (d: any) => vesselColor(d.hours, maxH),
                        extruded:       false,
                        filled:         true,
                        stroked:        false,
                        coverage,
                        opacity:        0.85,
                        pickable:       true,
                        updateTriggers: { getFillColor: [maxH, yearStart, yearEnd, res] },
                    }));
                } else {
                    const { pts, maxH } = gfwRenderPoints(yearStart, yearEnd);
                    layerCounts['gfw_clean'] = pts.length;
                    layers.push(new ScatterplotLayer({
                        id:              'ff-gfw_clean-pts',
                        data:            pts,
                        dataComparator:  () => false,
                        getPosition:     (d: any) => [d.lon, d.lat],
                        getFillColor:    (d: any) => vesselColor(d.hours, maxH),
                        getRadius:       2500,
                        radiusMinPixels: 1,
                        radiusMaxPixels: 5,
                        opacity:         0.9,
                        pickable:        true,
                        updateTriggers:  { getFillColor: [maxH, yearStart, yearEnd] },
                    }));
                }
            } else {
                const [r, g, b] = LAYER_COLORS[key as LayerKey];
                if (performanceMode) {
                    const hexes    = obisRenderHexes(key, yearStart, yearEnd, res);
                    layerCounts[key] = hexes.length;
                    const maxCount   = hexes.reduce((m, h) => Math.max(m, h.count), 1);
                    layers.push(new H3HexagonLayer({
                        id:             `ff-${key}`,
                        data:           hexes,
                        getHexagon:     (d: any) => d.hexagonId,
                        getFillColor:   (d: any) => {
                            const t = Math.min(1, Math.log1p(d.count) / Math.log1p(maxCount));
                            return [r, g, b, Math.round(40 + t * 215)];
                        },
                        extruded:       false,
                        filled:         true,
                        stroked:        false,
                        coverage:       0.92,
                        opacity,
                        pickable:       true,
                        updateTriggers: { getFillColor: [yearStart, yearEnd, res] },
                    }));
                } else {
                    const pts = obisRenderPoints(key, yearStart, yearEnd);
                    layerCounts[key] = pts.length;
                    layers.push(new ScatterplotLayer({
                        id:              `ff-${key}`,
                        data:            pts,
                        getPosition:     (d: any) => [d.lon, d.lat],
                        getFillColor:    [r, g, b, 180],
                        getRadius:       2000,
                        radiusMinPixels: 1,
                        radiusMaxPixels: 5,
                        opacity,
                        pickable:        true,
                    }));
                }
            }
        }
        // Anomaly pins — rendered on top of all data layers
        if (anomalyActive && allAnomalies.length > 0) {
            const pins: AnomalyPin[] = allAnomalies
                .filter(a => {
                    const [y, m] = a.year_month.split('-').map(Number);
                    return y >= yearStart && y <= yearEnd && m >= monthStart && m <= monthEnd;
                })
                .map(a => {
                    const [lat, lon] = cellToLatLng(a.h3_index);
                    return { ...a, lon, lat };
                });
            layers.push(new ScatterplotLayer({
                id:              'ff-anomalies',
                data:            pins,
                getPosition:     (d: any) => [d.lon, d.lat],
                getFillColor:    [220, 50, 50, 210],
                getLineColor:    [255, 200, 50, 255],
                getRadius:       20000,
                radiusMinPixels: 5,
                radiusMaxPixels: 16,
                lineWidthMinPixels: 1.5,
                stroked:         true,
                pickable:        true,
                onHover: (info: any) => {
                    anomalyTooltip = info.object
                        ? { x: info.x, y: info.y, pin: info.object }
                        : null;
                },
                onClick: (info: any) => {
                    if (!info.object) return;
                    const { lon, lat, year_month } = info.object as AnomalyPin;
                    const [y, m] = year_month.split('-').map(Number);
                    yearStart = y; yearEnd = y; monthStart = m; monthEnd = m;
                    layerActive['gfw_clean'] = true;
                    map.flyTo({ center: [lon, lat], zoom: 8, duration: 1500 });
                },
            }));
        }

        deckOverlay.setProps({ layers });
    }

    // ── Reactive effects ──────────────────────────────────────────────────────

    // Year/month filter changes: debounced at 600 ms to avoid re-rendering on
    // every slider tick.  Year changes only need a re-render (in-memory filter);
    // month changes are detected inside loadLayer, which calls clearAccum +
    // issues a full re-download for the affected layer.
    $effect(() => {
        yearStart; yearEnd; monthStart; monthEnd;
        if (!deckOverlay) return;
        if (filterDebounce) clearTimeout(filterDebounce);
        filterDebounce = setTimeout(updateDeckLayers, 600);
    });

    // Zoom changes update H3 resolution and GFW coverage immediately without
    // fetching any new data — the existing raw points are re-aggregated.
    $effect(() => {
        currentZoom;
        updateDeckLayers();
    });

    // ── Map setup ─────────────────────────────────────────────────────────────
    onMount(() => {
        // Default to performance (hex) mode on touch/mobile devices
        if (window.matchMedia('(pointer: coarse)').matches || window.innerWidth < 768) {
            performanceMode = true;
        }

        // Open IndexedDB in background — ready well before user clicks a layer
        openCache().then(db => { idb = db; }).catch(() => {});

        // Load anomaly pins once — dataset is static, no polling needed
        fetch('/api/anomalies')
            .then(r => r.json())
            .then((data: AnomalyEvent[]) => { allAnomalies = data; updateDeckLayers(); })
            .catch(() => {});

        map = new maplibregl.Map({
            container:        mapContainer,
            style:            'https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json',
            center:           [0, 20],
            zoom:             2,
            attributionControl: false,
        });
        map.addControl(new maplibregl.AttributionControl({ compact: false }), 'bottom-right');

        deckOverlay = new MapboxOverlay({ interleaved: true, layers: [] });
        map.addControl(deckOverlay as any);

        map.on('moveend', () => {
            const b = map.getBounds();
            bounds = {
                min_lon: Math.max(-180, b.getWest()),
                max_lon: Math.min( 180, b.getEast()),
                min_lat: Math.max( -90, b.getSouth()),
                max_lat: Math.min(  90, b.getNorth()),
            };
            currentZoom = map.getZoom();
            // Clearing loadedYears forces loadLayer to re-submit jobs for the
            // new viewport.  The (cell, year) dedup in accumulate() ensures
            // cells that were already downloaded don't get double-counted even
            // though the same year is submitted again for a larger bbox.
            for (const key of ALL_LAYER_KEYS) layerLoadedYears.delete(key);
        });
    });

    // ── Template helpers ──────────────────────────────────────────────────────
    const anyLoading = $derived(ALL_LAYER_KEYS.some(k => layerStatus[k] === 'loading'));
    const totalPoints = $derived(
        ALL_LAYER_KEYS.reduce((s, k) => s + (layerActive[k] ? layerCounts[k] : 0), 0)
    );
    const activeCount = $derived(ALL_LAYER_KEYS.filter(k => layerActive[k]).length);
</script>

<div class="root">
    <div class="map-wrap" bind:this={mapContainer}></div>

    <!-- ── Mobile sidebar toggle ────────────────────────────────────── -->
    <button class="sidebar-toggle" class:is-open={sidebarOpen}
        onclick={() => sidebarOpen = !sidebarOpen}
        aria-label={sidebarOpen ? 'Close menu' : 'Open menu'}>
        {#if sidebarOpen}✕{:else}☰{/if}
    </button>
    {#if sidebarOpen}
        <button class="sidebar-backdrop" onclick={() => sidebarOpen = false} aria-label="Close menu"></button>
    {/if}

    <!-- ── Active layer badges (mobile only, visible when sidebar closed) ── -->
    <div class="layer-badges">
        {#each ALL_LAYER_KEYS.filter(k => layerActive[k]) as key}
            <div class="layer-badge">
                <span class="badge-dot" style:background={toRgb(LAYER_COLORS[key as LayerKey])}></span>
                <span class="badge-info">
                    <span class="badge-name">{LAYER_DISPLAY_NAMES[key as LayerKey]}</span>
                    {#if layerStatus[key] === 'loading'}
                        <span class="badge-sub loading">loading…</span>
                    {:else if layerCounts[key] > 0}
                        <span class="badge-sub">{layerCounts[key].toLocaleString()} pts</span>
                    {/if}
                </span>
            </div>
        {/each}
    </div>

    <!-- ── Sidebar ─────────────────────────────────────────────────────── -->
    <aside class="sidebar" class:sidebar-open={sidebarOpen}>
        <div class="sidebar-inner">

            <div class="brand">
                <span class="brand-name">FinFlow</span>
                <span class="brand-sub">Explorer</span>
            </div>

            <!-- Summary -->
            <div class="summary">
                {#if anyLoading}
                    <span class="spinner-sm"></span> Loading…
                {:else if totalPoints > 0}
                    <span class="dot-cyan"></span>
                    {totalPoints.toLocaleString()} cells · {activeCount} layer{activeCount !== 1 ? 's' : ''}
                {:else}
                    Select layers below
                {/if}
            </div>

            <!-- Two-column body: layer lists left, timeline right (mobile) -->
            <div class="sidebar-body">
                <div class="sidebar-lists">

                    <!-- Marine Life -->
                    <div class="section-head">Marine Life</div>
                    <div class="layer-list">
                        {#each OBIS_LAYERS as layer}
                            {@const active = layerActive[layer]}
                            {@const status = layerStatus[layer]}
                            {@const color  = toRgb(LAYER_COLORS[layer])}
                            <button
                                class="layer-row"
                                class:layer-active={active}
                                onclick={() => toggleLayer(layer)}
                            >
                                <span class="dot"
                                    style:background={active ? color : 'transparent'}
                                    style:border-color={color}
                                ></span>
                                <span class="layer-name">{LAYER_DISPLAY_NAMES[layer as LayerKey]}</span>
                                <span class="layer-meta">
                                    {#if status === 'loading'}
                                        <span class="spinner-xs" style:border-top-color={color}></span>
                                    {:else if status === 'success'}
                                        <span class="count" style:color={color}>{layerCounts[layer].toLocaleString()}</span>
                                    {:else if status === 'error'}
                                        <span class="err-icon" title={layerErrors[layer]}>✕</span>
                                    {/if}
                                </span>
                            </button>
                        {/each}
                    </div>

                    <!-- Vessel Traffic -->
                    <div class="section-head">Vessel Traffic</div>
                    <div class="layer-list">
                        <button
                            class="layer-row"
                            class:layer-active={layerActive['gfw_clean']}
                            onclick={() => toggleLayer('gfw_clean')}
                        >
                            <span class="dot"
                                style:background={layerActive['gfw_clean'] ? toRgb(LAYER_COLORS['gfw_clean']) : 'transparent'}
                                style:border-color={toRgb(LAYER_COLORS['gfw_clean'])}
                            ></span>
                            <span class="layer-name">GFW Vessels</span>
                            <span class="layer-meta">
                                {#if layerStatus['gfw_clean'] === 'loading'}
                                    <span class="spinner-xs" style:border-top-color={toRgb(LAYER_COLORS['gfw_clean'])}></span>
                                {:else if layerStatus['gfw_clean'] === 'success'}
                                    <span class="count" style:color={toRgb(LAYER_COLORS['gfw_clean'])}>
                                        {layerCounts['gfw_clean'].toLocaleString()}
                                    </span>
                                {:else if layerStatus['gfw_clean'] === 'error'}
                                    <span class="err-icon" title={layerErrors['gfw_clean']}>✕</span>
                                {/if}
                            </span>
                        </button>
                    </div>

                    <!-- Anomaly Events -->
                    <div class="section-head">Anomaly Events</div>
                    <div class="layer-list">
                        <button
                            class="layer-row"
                            class:layer-active={anomalyActive}
                            onclick={() => { anomalyActive = !anomalyActive; updateDeckLayers(); }}
                        >
                            <span class="dot"
                                style:background={anomalyActive ? 'rgb(220,50,50)' : 'transparent'}
                                style:border-color="rgb(220,50,50)"
                            ></span>
                            <span class="layer-name">Fishing Anomalies</span>
                            <span class="layer-meta">
                                {#if allAnomalies.length === 0}
                                    <span class="spinner-xs" style:border-top-color="rgb(220,50,50)"></span>
                                {:else if anomalyActive && anomalyVisibleCount > 0}
                                    <span class="count" style:color="rgb(220,50,50)">{anomalyVisibleCount}</span>
                                {/if}
                            </span>
                        </button>
                    </div>

                    <div class="spacer"></div>
                </div><!-- /sidebar-lists -->

                <!-- Timeline right column (mobile only, hidden on desktop) -->
                <div class="mobile-tl">
                    <div class="section-head">Timeline</div>

                    <!-- Year range -->
                    <div class="vtl-group">
                        <span class="vtl-track-label">Year</span>
                        <div class="vtl-sliders">
                            <div class="vtl-col">
                                <span class="vtl-val">{yearStart}</span>
                                <div class="vtl-range-wrap">
                                    <input class="vtl-range" type="range"
                                        min={YEAR_MIN} max={YEAR_MAX} step="1"
                                        bind:value={yearStart}
                                        oninput={() => { if (yearStart > yearEnd) yearEnd = yearStart; }}
                                    />
                                </div>
                                <span class="vtl-col-label">From</span>
                            </div>
                            <div class="vtl-col">
                                <span class="vtl-val">{yearEnd}</span>
                                <div class="vtl-range-wrap">
                                    <input class="vtl-range" type="range"
                                        min={YEAR_MIN} max={YEAR_MAX} step="1"
                                        bind:value={yearEnd}
                                        oninput={() => { if (yearEnd < yearStart) yearStart = yearEnd; }}
                                    />
                                </div>
                                <span class="vtl-col-label">To</span>
                            </div>
                        </div>
                        <span class="vtl-readout">{yearStart}&thinsp;—&thinsp;{yearEnd}</span>
                    </div>

                    <!-- Month range -->
                    <div class="vtl-group">
                        <span class="vtl-track-label">Month</span>
                        <div class="vtl-sliders">
                            <div class="vtl-col">
                                <span class="vtl-val">{MONTHS[monthStart - 1]}</span>
                                <div class="vtl-range-wrap">
                                    <input class="vtl-range" type="range"
                                        min="1" max="12" step="1"
                                        bind:value={monthStart}
                                        oninput={() => { if (monthStart > monthEnd) monthEnd = monthStart; }}
                                    />
                                </div>
                                <span class="vtl-col-label">From</span>
                            </div>
                            <div class="vtl-col">
                                <span class="vtl-val">{MONTHS[monthEnd - 1]}</span>
                                <div class="vtl-range-wrap">
                                    <input class="vtl-range" type="range"
                                        min="1" max="12" step="1"
                                        bind:value={monthEnd}
                                        oninput={() => { if (monthEnd < monthStart) monthStart = monthEnd; }}
                                    />
                                </div>
                                <span class="vtl-col-label">To</span>
                            </div>
                        </div>
                        <span class="vtl-readout">{MONTHS[monthStart - 1]}&thinsp;—&thinsp;{MONTHS[monthEnd - 1]}</span>
                    </div>
                </div><!-- /mobile-tl -->
            </div><!-- /sidebar-body -->

            <!-- Scale info + performance mode -->
            <div class="scale-bar">
                <div class="scale-row">
                    <span class="scale-label">{zoomLabel(currentZoom)}</span>
                    <span class="scale-limit">zoom {currentZoom.toFixed(1)}</span>
                </div>
                <label class="perf-row">
                    <div class="toggle" class:on={performanceMode}>
                        <div class="toggle-thumb"></div>
                    </div>
                    <input type="checkbox" bind:checked={performanceMode} onchange={() => updateDeckLayers()} />
                    <span class="auto-text">Performance mode</span>
                </label>
            </div>

            <!-- Load controls -->
            <div class="load-row">
                <button class="load-btn" onclick={refreshAllActive} disabled={activeCount === 0}>
                    Load
                </button>
            </div>

        </div>
    </aside>

    <!-- ── Help box ─────────────────────────────────────────────────── -->
    <div class="info-box" class:info-open={infoOpen}>
        <button class="info-toggle" onclick={() => infoOpen = !infoOpen}>
            {#if infoOpen}
                <span class="info-icon">✕</span>
            {:else}
                <span class="info-icon">?</span>
                <span class="info-label">First time using FinFlow?</span>
            {/if}
        </button>
        {#if infoOpen}
            <div class="info-body">
                <p class="info-section-head">Getting started</p>
                <ul>
                    <li>Toggle <strong>data layers</strong> in the sidebar to show marine life or vessel traffic.</li>
                    <li>Use the <strong>timeline</strong> at the bottom to narrow the year and month range.</li>
                    <li>Press <strong>Load</strong> to fetch data for your current filters and map view. Pan or zoom first to limit the area.</li>
                    <li>The <strong>Performance mode toggle</strong> switches between individual points (default) and a more efficient density heatmap — useful when fine details are not of interest.</li>
                    <li><strong>Red pins</strong> mark detected vessel anomalies. Hover for details, click to zoom in and load vessel data for that event.</li>
                </ul>

                <p class="info-section-head info-warn-head">⚠ Performance warning</p>
                <p class="info-warn">
                    Loading multiple layers across many years simultaneously can be slow and will submit
                    many parallel jobs to the compute cluster. Start with <strong>one layer</strong>, a
                    <strong>narrow time window</strong>, and a <strong>zoomed-in region</strong> — then
                    expand from there. Loading the full global dataset for all years at once is likely
                    to time out or cause noticeable lag.
                </p>
            </div>
        {/if}
    </div>

    <!-- ── Anomaly tooltip ───────────────────────────────────────────── -->
    {#if anomalyTooltip}
        {@const p = anomalyTooltip.pin}
        {@const [yr, mo] = p.year_month.split('-').map(Number)}
        {@const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec']}
        {@const pct = Math.round((p.residual / p.predicted_hours) * 100)}
        <div class="anomaly-tooltip" style:left="{anomalyTooltip.x + 14}px" style:top="{anomalyTooltip.y - 8}px">
            <div class="tt-header">{months[mo - 1]} {yr}</div>
            <div class="tt-row"><span class="tt-label">Actual</span><span class="tt-val">{p.actual_hours.toLocaleString(undefined, {maximumFractionDigits: 0})} h</span></div>
            <div class="tt-row"><span class="tt-label">Predicted</span><span class="tt-val">{p.predicted_hours.toLocaleString(undefined, {maximumFractionDigits: 0})} h</span></div>
            <div class="tt-row tt-anomaly"><span class="tt-label">Anomaly</span><span class="tt-val">+{p.residual.toLocaleString(undefined, {maximumFractionDigits: 0})} h (+{pct}%)</span></div>
            <div class="tt-hint">Click to zoom &amp; load data</div>
        </div>
    {/if}

    <!-- ── Floating Load button (mobile only, hidden when sidebar open) ── -->
    <button class="float-load" class:float-hidden={sidebarOpen}
        onclick={refreshAllActive} disabled={activeCount === 0}>
        Load
    </button>

    <!-- ── Timeline ────────────────────────────────────────────────────── -->
    <div class="timeline-dock">
        <Timeline
            bind:yearStart
            bind:yearEnd
            bind:monthStart
            bind:monthEnd
        />
    </div>
</div>

<style>
    :global(body) { margin: 0; padding: 0; background: #000; overflow: hidden; }

    .root { width: 100vw; height: 100vh; position: relative; }
    .map-wrap { position: absolute; inset: 0; }

    /* ── Sidebar ────────────────────────────────────────────────────────── */
    .sidebar {
        position: absolute;
        top: 0; left: 0; bottom: 0;
        width: 268px;
        z-index: 100;
        display: flex;
        flex-direction: column;
        pointer-events: none;
    }

    .sidebar-inner {
        display: flex;
        flex-direction: column;
        height: 100%;
        overflow: hidden;
        pointer-events: all;
        background: rgba(10, 10, 14, 0.90);
        backdrop-filter: blur(20px);
        border-right: 1px solid rgba(255, 255, 255, 0.06);
        padding-bottom: 8px;
    }

    .brand {
        padding: 18px 16px 12px;
        border-bottom: 1px solid rgba(255,255,255,0.05);
        margin-bottom: 10px;
        flex-shrink: 0;
    }
    .brand-name {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.82rem; font-weight: 800;
        letter-spacing: 2.5px; text-transform: uppercase;
        color: #00d4ff;
    }
    .brand-sub {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.82rem; font-weight: 300;
        letter-spacing: 2.5px; text-transform: uppercase;
        color: rgba(255,255,255,0.3);
        margin-left: 6px;
    }

    .summary {
        display: flex; align-items: center; gap: 7px;
        margin: 0 12px 12px;
        padding: 7px 10px;
        background: rgba(255,255,255,0.04);
        border-radius: 10px;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.72rem; color: rgba(255,255,255,0.45);
        flex-shrink: 0;
    }
    .dot-cyan {
        width: 7px; height: 7px; border-radius: 50%;
        background: #00d4ff; flex-shrink: 0;
    }

    .section-head {
        padding: 4px 16px 3px;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.58rem; font-weight: 700;
        letter-spacing: 1.5px; text-transform: uppercase;
        color: rgba(255,255,255,0.22);
        flex-shrink: 0;
    }

    .layer-list { margin: 0 6px 10px; display: flex; flex-direction: column; gap: 1px; }

    .layer-row {
        display: flex; align-items: center; gap: 9px;
        padding: 6px 8px; border-radius: 8px;
        border: 1px solid transparent;
        background: transparent; cursor: pointer;
        transition: background 0.12s, border-color 0.12s;
        text-align: left; width: 100%;
    }
    .layer-row:hover { background: rgba(255,255,255,0.05); }
    .layer-active {
        background: rgba(255,255,255,0.07) !important;
        border-color: rgba(255,255,255,0.09) !important;
    }

    .dot {
        width: 9px; height: 9px; border-radius: 50%;
        border: 2px solid; flex-shrink: 0;
        transition: background 0.12s;
    }
    .layer-name {
        flex: 1;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.75rem; color: rgba(255,255,255,0.6);
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
    }
    .layer-active .layer-name { color: rgba(255,255,255,0.92); }

    .layer-meta { flex-shrink: 0; display: flex; align-items: center; }
    .count { font-family: 'Inter', system-ui, sans-serif; font-size: 0.65rem; font-weight: 600; }
    .err-icon { font-size: 0.68rem; color: #ff5252; cursor: help; }

    /* ── Sidebar body (two-column wrapper) ─────────────────────────────── */
    /* Desktop: transparent wrapper — children flow as normal flex col items */
    .sidebar-body {
        display: flex;
        flex-direction: column;
        flex: 1;
        overflow: hidden;
    }
    .sidebar-lists {
        display: flex;
        flex-direction: column;
        flex: 1;
        overflow-y: auto;
        scrollbar-width: thin;
        scrollbar-color: rgba(255,255,255,0.1) transparent;
    }

    /* ── Active layer badges (mobile only) ──────────────────────────────── */
    .layer-badges {
        display: none; /* enabled via media query */
        position: absolute;
        top: 58px; left: 8px;
        z-index: 100;
        flex-direction: column;
        gap: 4px;
        pointer-events: none;
    }
    .layer-badge {
        display: flex; align-items: center; gap: 6px;
        padding: 4px 8px;
        background: rgba(10, 10, 14, 0.85);
        backdrop-filter: blur(12px);
        border: 1px solid rgba(255,255,255,0.07);
        border-radius: 8px;
    }
    .badge-dot {
        width: 7px; height: 7px;
        border-radius: 50%; flex-shrink: 0;
    }
    .badge-info { display: flex; flex-direction: column; }
    .badge-name {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.65rem; font-weight: 600;
        color: rgba(255,255,255,0.75); white-space: nowrap;
    }
    .badge-sub {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.58rem; color: rgba(255,255,255,0.35);
    }
    .badge-sub.loading { color: rgba(0,212,255,0.7); }

    /* ── Spacer ─────────────────────────────────────────────────────────── */
    .spacer { flex: 1; }

    /* ── Scale bar + performance toggle ────────────────────────────────── */
    .scale-bar {
        margin: 0 12px 8px;
        padding: 7px 10px;
        background: rgba(255,255,255,0.04);
        border-radius: 10px;
        display: flex; flex-direction: column; gap: 7px;
        flex-shrink: 0;
    }
    .scale-row {
        display: flex; justify-content: space-between; align-items: center;
    }
    .scale-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.7rem; font-weight: 700; color: #00d4ff;
    }
    .scale-limit {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.62rem; color: rgba(255,255,255,0.28);
    }
    .perf-row {
        display: flex; align-items: center; gap: 7px;
        cursor: pointer;
        padding-top: 4px;
        border-top: 1px solid rgba(255,255,255,0.05);
    }
    .perf-row input { display: none; }

    /* ── Load controls ──────────────────────────────────────────────────── */
    .load-row {
        display: flex; align-items: center; gap: 8px;
        margin: 0 12px 4px;
        flex-shrink: 0;
    }

    .load-btn {
        flex: 1;
        padding: 8px 0;
        background: rgba(0, 212, 255, 0.15);
        border: 1px solid rgba(0, 212, 255, 0.4);
        border-radius: 10px;
        color: #00d4ff;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.78rem; font-weight: 700;
        letter-spacing: 0.5px;
        cursor: pointer;
        transition: background 0.15s, border-color 0.15s;
    }
    .load-btn:hover:not(:disabled) {
        background: rgba(0, 212, 255, 0.25);
        border-color: rgba(0, 212, 255, 0.7);
    }
    .load-btn:disabled {
        opacity: 0.3; cursor: default;
    }

    /* ── Toggle switch (shared) ─────────────────────────────────────────── */
    .toggle {
        width: 32px; height: 18px;
        background: rgba(255,255,255,0.1);
        border-radius: 9px;
        position: relative;
        transition: background 0.2s;
        border: 1px solid rgba(255,255,255,0.12);
    }
    .toggle.on {
        background: rgba(0, 212, 255, 0.3);
        border-color: rgba(0, 212, 255, 0.5);
    }
    .toggle-thumb {
        position: absolute;
        top: 2px; left: 2px;
        width: 12px; height: 12px;
        border-radius: 50%;
        background: rgba(255,255,255,0.4);
        transition: left 0.2s, background 0.2s;
    }
    .toggle.on .toggle-thumb {
        left: 16px;
        background: #00d4ff;
    }
    .auto-text {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.72rem; color: rgba(255,255,255,0.45);
    }
    .toggle.on ~ .auto-text { color: #00d4ff; }

    /* ── Anomaly tooltip ────────────────────────────────────────────────── */
    .anomaly-tooltip {
        position: fixed;
        z-index: 200;
        pointer-events: none;
        background: rgba(10, 10, 14, 0.92);
        border: 1px solid rgba(220, 50, 50, 0.5);
        border-radius: 10px;
        padding: 10px 12px;
        min-width: 180px;
        backdrop-filter: blur(12px);
    }
    .tt-header {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.75rem; font-weight: 700;
        color: rgb(220, 50, 50);
        margin-bottom: 7px;
        letter-spacing: 0.3px;
    }
    .tt-row {
        display: flex; justify-content: space-between; gap: 16px;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.68rem;
        color: rgba(255,255,255,0.55);
        margin-bottom: 3px;
    }
    .tt-anomaly { color: rgba(255, 200, 50, 0.9); }
    .tt-anomaly .tt-val { font-weight: 700; }
    .tt-label { flex-shrink: 0; }
    .tt-val { text-align: right; font-variant-numeric: tabular-nums; }
    .tt-hint {
        margin-top: 7px;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.6rem;
        color: rgba(255,255,255,0.2);
        text-align: center;
    }

    /* ── Timeline dock ──────────────────────────────────────────────────── */
    .timeline-dock {
        position: absolute;
        bottom: 0;
        left: 268px;
        right: 0;
        z-index: 100;
        background: rgba(10, 10, 14, 0.90);
        backdrop-filter: blur(20px);
        border-top: 1px solid rgba(255, 255, 255, 0.06);
        border-left: 1px solid rgba(255, 255, 255, 0.06);
        pointer-events: all;
    }

    /* ── Help box ───────────────────────────────────────────────────────── */
    .info-box {
        position: absolute;
        top: 12px; right: 12px;
        z-index: 200;
        max-width: 320px;
        background: rgba(10, 10, 14, 0.92);
        backdrop-filter: blur(20px);
        border: 1px solid rgba(255, 255, 255, 0.08);
        border-radius: 12px;
        overflow: hidden;
        pointer-events: all;
        transition: border-color 0.15s;
    }
    .info-box.info-open {
        border-color: rgba(0, 212, 255, 0.25);
    }

    .info-toggle {
        display: flex;
        align-items: center;
        gap: 8px;
        width: 100%;
        padding: 9px 13px;
        background: transparent;
        border: none;
        cursor: pointer;
        text-align: left;
    }
    .info-toggle:hover { background: rgba(255,255,255,0.04); }

    .info-icon {
        width: 20px; height: 20px;
        border-radius: 50%;
        border: 1.5px solid rgba(0, 212, 255, 0.5);
        background: rgba(0, 212, 255, 0.08);
        color: #00d4ff;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.7rem;
        font-weight: 700;
        display: flex; align-items: center; justify-content: center;
        flex-shrink: 0;
    }
    .info-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.72rem;
        font-weight: 600;
        color: rgba(255,255,255,0.55);
        white-space: nowrap;
    }
    .info-toggle:hover .info-label { color: rgba(255,255,255,0.8); }

    .info-body {
        padding: 0 14px 14px;
        border-top: 1px solid rgba(255,255,255,0.06);
    }
    .info-body ul {
        margin: 8px 0 0;
        padding-left: 16px;
        display: flex;
        flex-direction: column;
        gap: 6px;
    }
    .info-body li {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.7rem;
        color: rgba(255,255,255,0.5);
        line-height: 1.5;
    }
    .info-body li strong {
        color: rgba(255,255,255,0.8);
        font-weight: 600;
    }

    .info-section-head {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.58rem;
        font-weight: 700;
        letter-spacing: 1.4px;
        text-transform: uppercase;
        color: rgba(255,255,255,0.22);
        margin: 12px 0 0;
    }
    .info-warn-head { color: rgba(255, 170, 0, 0.5); margin-top: 14px; }
    .info-warn {
        margin-top: 6px;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.7rem;
        color: rgba(255, 200, 80, 0.6);
        line-height: 1.55;
    }
    .info-warn strong { color: rgba(255, 200, 80, 0.9); font-weight: 600; }

    /* ── Mobile timeline (vertical sliders) — base rules before media query ── */
    .mobile-tl { display: none; }

    .vtl-group {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 4px 12px;
    }

    .vtl-track-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.6rem; font-weight: 700;
        letter-spacing: 1.2px; text-transform: uppercase;
        color: rgba(255, 255, 255, 0.28);
        width: 38px; text-align: right; flex-shrink: 0;
    }

    .vtl-sliders { display: flex; gap: 14px; }

    .vtl-col {
        display: flex; flex-direction: column;
        align-items: center; gap: 3px;
    }

    .vtl-val {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.62rem; font-weight: 700;
        color: #00d4ff; white-space: nowrap; min-width: 28px; text-align: center;
    }

    .vtl-range-wrap {
        width: 20px; height: 130px;
        display: flex; align-items: center; justify-content: center;
        overflow: visible; flex-shrink: 0;
    }

    .vtl-range {
        -webkit-appearance: none;
        appearance: none;
        width: 130px; height: 4px;
        background: rgba(255, 255, 255, 0.10);
        border-radius: 2px; outline: none;
        transform: rotate(-90deg);
        cursor: pointer; flex-shrink: 0;
    }
    .vtl-range::-webkit-slider-thumb {
        -webkit-appearance: none;
        width: 16px; height: 16px;
        border-radius: 50%; background: #00d4ff;
        border: 2px solid rgba(0, 0, 0, 0.6);
        box-shadow: 0 0 0 3px rgba(0, 212, 255, 0.2);
        cursor: grab; transition: box-shadow 0.15s;
    }
    .vtl-range::-webkit-slider-thumb:hover {
        box-shadow: 0 0 0 5px rgba(0, 212, 255, 0.3);
    }
    .vtl-range:active::-webkit-slider-thumb { cursor: grabbing; }
    .vtl-range::-moz-range-thumb {
        width: 14px; height: 14px;
        border-radius: 50%; background: #00d4ff;
        border: 2px solid rgba(0, 0, 0, 0.6); cursor: grab;
    }
    .vtl-range::-moz-range-track { background: transparent; }

    .vtl-col-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.55rem; color: rgba(255, 255, 255, 0.2);
        text-transform: uppercase; letter-spacing: 0.8px;
    }

    .vtl-readout {
        flex: 1; text-align: right;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.68rem; font-weight: 700;
        color: #00d4ff; white-space: nowrap;
    }

    /* ── Floating Load button (mobile only) — base rules before media query ── */
    .float-load {
        display: none; /* overridden by media query on mobile */
        position: fixed;
        bottom: 20px; left: 16px;
        z-index: 350;
        padding: 11px 28px;
        background: rgba(0, 212, 255, 0.15);
        border: 1px solid rgba(0, 212, 255, 0.5);
        border-radius: 28px;
        color: #00d4ff;
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.88rem; font-weight: 700; letter-spacing: 1px;
        cursor: pointer;
        backdrop-filter: blur(16px);
        transition: background 0.15s, border-color 0.15s, opacity 0.2s;
        pointer-events: all;
    }
    .float-load:hover:not(:disabled) {
        background: rgba(0, 212, 255, 0.28);
        border-color: rgba(0, 212, 255, 0.8);
    }
    .float-load:disabled { opacity: 0.3; cursor: default; }
    .float-load.float-hidden { display: none !important; }

    /* ── Mobile sidebar toggle button ───────────────────────────────────── */
    .sidebar-toggle {
        display: none; /* shown only on mobile via media query */
        position: absolute;
        top: 12px; left: 12px;
        z-index: 400;
        width: 38px; height: 38px;
        background: rgba(10, 10, 14, 0.90);
        backdrop-filter: blur(16px);
        border: 1px solid rgba(255,255,255,0.10);
        border-radius: 10px;
        color: rgba(255,255,255,0.7);
        font-size: 1rem;
        cursor: pointer;
        align-items: center; justify-content: center;
        transition: background 0.15s, border-color 0.15s;
        pointer-events: all;
    }
    .sidebar-toggle:hover {
        background: rgba(0,212,255,0.12);
        border-color: rgba(0,212,255,0.35);
        color: #00d4ff;
    }

    /* ── MapLibre attribution — always readable, above timeline dock ─── */
    :global(.maplibregl-ctrl-bottom-right) {
        bottom: 108px; /* clear the timeline dock (~100px tall) */
    }
    :global(.maplibregl-ctrl-attrib) {
        background: rgba(10, 10, 14, 0.75) !important;
        backdrop-filter: blur(8px);
        border-radius: 6px !important;
    }
    :global(.maplibregl-ctrl-attrib a) { color: rgba(255,255,255,0.5) !important; }

    /* ── Mobile sidebar backdrop ─────────────────────────────────────────── */
    .sidebar-backdrop {
        position: absolute;
        inset: 0;
        z-index: 290;
        background: rgba(0,0,0,0.45);
        border: none;
        cursor: default;
        padding: 0;
    }

    /* ── Responsive layout ───────────────────────────────────────────────── */
    @media (max-width: 768px) {
        /* Sidebar slides in full-width */
        .sidebar {
            width: 100vw;
            transform: translateX(-100vw);
            transition: transform 0.25s ease;
            z-index: 300;
            pointer-events: none;
        }
        .sidebar.sidebar-open {
            transform: translateX(0);
            pointer-events: all;
            box-shadow: 4px 0 32px rgba(0,0,0,0.7);
        }
        .sidebar-toggle { display: flex; }
        /* Move close button to the right so it doesn't cover the brand */
        .sidebar-toggle.is-open { left: auto; right: 12px; }

        /* Attribution drops back to natural position — timeline dock is hidden */
        :global(.maplibregl-ctrl-bottom-right) { bottom: 0; }

        /* Sidebar body becomes a row: layer list left, timeline right */
        .sidebar-body {
            flex-direction: row;
        }
        .sidebar-lists {
            flex: 1;
            overflow-y: auto;
        }

        /* Timeline right column */
        .mobile-tl {
            display: flex;
            flex-direction: column;
            width: 155px;
            flex-shrink: 0;
            overflow-y: auto;
            border-left: 1px solid rgba(255,255,255,0.06);
            padding-top: 6px;
            align-items: center;
        }
        .mobile-tl .section-head { align-self: stretch; }
        .mobile-tl .vtl-group { flex-direction: column; align-items: center; gap: 6px; padding: 6px 8px; }
        .mobile-tl .vtl-track-label { width: auto; text-align: center; }
        .mobile-tl .vtl-sliders { gap: 18px; }
        .mobile-tl .vtl-readout { flex: none; text-align: center; font-size: 0.65rem; }

        /* Load row: hide in sidebar (replaced by floating button) */
        .load-row { display: none; }
        .float-load { display: flex; align-items: center; justify-content: center; }

        /* Active layer badges visible */
        .layer-badges { display: flex; }

        /* Bottom timeline dock hidden (timeline is in sidebar now) */
        .timeline-dock { display: none; }

        /* Info box: shrink, no expand label */
        .info-label { display: none; }
        .info-box { top: 12px; right: 12px; max-width: 300px; }
        .info-body { max-height: 60vh; overflow-y: auto; }
    }

    /* ── Spinners ────────────────────────────────────────────────────────── */
    @keyframes spin { to { transform: rotate(360deg); } }

    .spinner-sm {
        width: 9px; height: 9px;
        border: 2px solid rgba(0,212,255,0.2);
        border-top-color: #00d4ff;
        border-radius: 50%;
        animation: spin 0.8s linear infinite;
        flex-shrink: 0;
    }
    .spinner-xs {
        display: inline-block;
        width: 8px; height: 8px;
        border: 1.5px solid rgba(255,255,255,0.12);
        border-radius: 50%;
        animation: spin 0.8s linear infinite;
    }


</style>
