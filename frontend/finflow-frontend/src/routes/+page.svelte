<script lang="ts">
    import { onMount } from 'svelte';
    import maplibregl from 'maplibre-gl';
    import { MapboxOverlay } from '@deck.gl/mapbox';
    import { ScatterplotLayer } from '@deck.gl/layers';
    import { tableFromIPC } from 'apache-arrow';
    import {
        OBIS_LAYERS, ALL_LAYER_KEYS, LAYER_COLORS,
        toRgb, opacityForZoom, radiusMinPixelsForZoom, zoomLabel,
        type LayerKey,
    } from '$lib/mapState.svelte';
    import { openCache, cacheLoad, cacheSave, makeCacheKey, type CachePoint } from '$lib/cache';
    import Timeline from '$lib/Timeline.svelte';
    import 'maplibre-gl/dist/maplibre-gl.css';
    // CachePoint = { lon, lat, year, hours? }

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
    let yearStart  = $state(2012);
    let yearEnd    = $state(2024);
    let monthStart = $state(1);
    let monthEnd   = $state(12);

    // ── Auto-load toggle ──────────────────────────────────────────────────────
    let autoLoad = $state(true);

    // ── Viewport ──────────────────────────────────────────────────────────────
    let bounds = { min_lon: -180, max_lon: 180, min_lat: -90, max_lat: 90 };
    let currentZoom = $state(2);

    // ── Point data (accumulated, not reactive) ────────────────────────────────
    // Dedup key = "cellX,cellY,year" — one entry per (0.1° cell, year).
    // This lets multi-year data accumulate correctly while preventing
    // geographic reloads (same year, bigger bbox) from double-counting.
    const layerPoints = new Map<string, CachePoint[]>();
    const layerCells  = new Map<string, Map<string, number>>(); // cellKey → pts index

    // Per-layer metadata
    const layerLoadedYears  = new Map<string, Set<number>>(); // years already fetched
    const layerMonthFilter  = new Map<string, { start: number; end: number }>();

    // GFW render cache — recomputed only when raw data or year filter changes
    let gfwDirty = true;
    let gfwCache: { pts: { lon: number; lat: number; hours: number }[]; maxH: number } | null = null;
    let gfwCacheYears = { start: -1, end: -1 };

    function accumulate(key: string, incoming: CachePoint[]) {
        if (!layerPoints.has(key)) {
            layerPoints.set(key, []);
            layerCells.set(key, new Map());
        }
        const pts   = layerPoints.get(key)!;
        const cells = layerCells.get(key)!;

        for (const p of incoming) {
            // Year-keyed cell: same (location, year) pair is idempotent
            const cellKey = `${Math.floor(p.lon * 10)},${Math.floor(p.lat * 10)},${p.year}`;
            if (!cells.has(cellKey)) {
                cells.set(cellKey, pts.length);
                pts.push({ lon: p.lon, lat: p.lat, year: p.year, hours: p.hours });
            }
            // Collision = same (cell, year) already stored → skip, never double-count
        }

        if (key === 'gfw_clean') gfwDirty = true;
        layerCounts[key] = pts.length;
    }

    function clearAccum(key: string) {
        layerPoints.delete(key);
        layerCells.delete(key);
        layerLoadedYears.delete(key);
        if (key === 'gfw_clean') { gfwDirty = true; gfwCache = null; }
        layerCounts[key] = 0;
    }

    // GFW: aggregate hours across visible years, one rendered point per geo-cell
    function gfwRenderPoints(ys: number, ye: number) {
        if (!gfwDirty && gfwCache && gfwCacheYears.start === ys && gfwCacheYears.end === ye) {
            return gfwCache;
        }
        const raw     = layerPoints.get('gfw_clean') ?? [];
        const totals  = new Map<string, { lon: number; lat: number; hours: number }>();
        for (const p of raw) {
            if (p.year < ys || p.year > ye) continue;
            const gk = `${Math.floor(p.lon * 10)},${Math.floor(p.lat * 10)}`;
            const ex = totals.get(gk);
            if (ex) { ex.hours += p.hours ?? 0; }
            else    { totals.set(gk, { lon: p.lon, lat: p.lat, hours: p.hours ?? 0 }); }
        }
        const pts  = Array.from(totals.values());
        const maxH = pts.reduce((m, p) => Math.max(m, p.hours), 0.001);
        gfwCache       = { pts, maxH };
        gfwCacheYears  = { start: ys, end: ye };
        gfwDirty       = false;
        return gfwCache;
    }

    // Log-scaled color ramp: invisible → dark orange → orange → gold → white-yellow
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
    const layerTokens = new Map<string, number>();
    const pendingJobs = new Map<string, number>(); // `${key}:${token}` → remaining count
    let tokenCounter = 0;

    function freshToken(key: string): number {
        const t = ++tokenCounter;
        // Clean up pending-job counter for any previous load of this key
        for (const k of pendingJobs.keys()) {
            if (k.startsWith(`${key}:`)) pendingJobs.delete(k);
        }
        layerTokens.set(key, t);
        return t;
    }
    function isStale(key: string, token: number): boolean {
        return layerTokens.get(key) !== token;
    }

    // ── Debounce timers ───────────────────────────────────────────────────────
    let filterDebounce:   ReturnType<typeof setTimeout> | null = null;
    let viewportDebounce: ReturnType<typeof setTimeout> | null = null;

    // ── Toggle a layer on/off ─────────────────────────────────────────────────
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
            loadLayer(key);
        }
    }

    // ── Load one layer (year-partitioned parallel Ray jobs) ───────────────────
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
    function updateDeckLayers() {
        if (!deckOverlay) return;
        const opacity         = opacityForZoom(currentZoom);
        const radiusMinPixels = radiusMinPixelsForZoom(currentZoom);
        const layers = [];
        // gfw_clean first (bottom), OBIS layers on top
        const ordered = ['gfw_clean', ...OBIS_LAYERS] as string[];
        for (const key of ordered) {
            if (!layerActive[key]) continue;

            if (key === 'gfw_clean') {
                // Aggregate hours across visible years → one point per geo-cell
                const { pts, maxH } = gfwRenderPoints(yearStart, yearEnd);
                layerCounts['gfw_clean'] = pts.length;
                layers.push(new ScatterplotLayer({
                    id:              'ff-gfw_clean',
                    data:            pts,
                    dataComparator:  () => false,
                    getPosition:     (d: any) => [d.lon, d.lat],
                    getFillColor:    (d: any) => vesselColor(d.hours, maxH),
                    getRadius:       3000,
                    radiusMinPixels: 1,
                    radiusMaxPixels: 3,
                    opacity:         1,
                    pickable:        true,
                    updateTriggers:  { getFillColor: [maxH, yearStart, yearEnd] },
                }));
            } else {
                // Filter OBIS points to active year range — instant, no re-download
                const all        = layerPoints.get(key) ?? [];
                const renderPts  = all.filter(p => p.year >= yearStart && p.year <= yearEnd);
                layerCounts[key] = renderPts.length;
                layers.push(new ScatterplotLayer({
                    id:              `ff-${key}`,
                    data:            renderPts,
                    dataComparator:  () => false,
                    getPosition:     (d: any) => [d.lon, d.lat],
                    getFillColor:    LAYER_COLORS[key as LayerKey],
                    getRadius:       3000,
                    radiusMinPixels,
                    radiusMaxPixels: 6,
                    opacity,
                    pickable:        true,
                }));
            }
        }
        deckOverlay.setProps({ layers });
    }

    // ── Reactive: filter changes ───────────────────────────────────────────────
    // Year changes: re-render immediately (in-memory filter), then fetch missing years.
    // Month changes: detected inside loadLayer — triggers clearAccum + full re-download.
    $effect(() => {
        yearStart; yearEnd; monthStart; monthEnd;
        if (!deckOverlay || !autoLoad) return;
        if (filterDebounce) clearTimeout(filterDebounce);
        filterDebounce = setTimeout(() => {
            updateDeckLayers();   // instant in-memory year filter
            refreshAllActive();   // downloads missing years; clears+reloads if month changed
        }, 600);
    });

    // ── Reactive: zoom changes → update dot appearance without data reload ───
    $effect(() => {
        currentZoom;
        updateDeckLayers();
    });

    // ── Map setup ─────────────────────────────────────────────────────────────
    onMount(() => {
        // Open IndexedDB in background — ready well before user clicks a layer
        openCache().then(db => { idb = db; }).catch(() => {});

        map = new maplibregl.Map({
            container: mapContainer,
            style:     'https://basemaps.cartocdn.com/gl/dark-matter-gl-style/style.json',
            center:    [0, 20],
            zoom:      2,
        });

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
            // Clear year-loaded tracking so the new viewport triggers real downloads.
            // The year-keyed dedup ensures already-loaded cells are skipped server-side.
            for (const key of ALL_LAYER_KEYS) layerLoadedYears.delete(key);
            if (!autoLoad) return;
            if (viewportDebounce) clearTimeout(viewportDebounce);
            viewportDebounce = setTimeout(refreshAllActive, 600);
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

    <!-- ── Sidebar ─────────────────────────────────────────────────────── -->
    <aside class="sidebar">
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
                    {totalPoints.toLocaleString()} pts · {activeCount} layer{activeCount !== 1 ? 's' : ''}
                {:else}
                    Select layers below
                {/if}
            </div>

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
                        <span class="layer-name">{layer}</span>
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

            <!-- Spacer pushes controls to bottom -->
            <div class="spacer"></div>

            <!-- Scale info -->
            <div class="scale-bar">
                <span class="scale-label">{zoomLabel(currentZoom)}</span>
                <span class="scale-limit">zoom {currentZoom.toFixed(1)}</span>
            </div>

            <!-- Load controls -->
            <div class="load-row">
                <button class="load-btn" onclick={refreshAllActive} disabled={activeCount === 0}>
                    Load
                </button>
                <label class="auto-label">
                    <div class="toggle" class:on={autoLoad}>
                        <div class="toggle-thumb"></div>
                    </div>
                    <input type="checkbox" bind:checked={autoLoad} />
                    <span class="auto-text">Auto</span>
                </label>
            </div>

        </div>
    </aside>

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
        overflow-y: auto;
        pointer-events: all;
        background: rgba(10, 10, 14, 0.90);
        backdrop-filter: blur(20px);
        border-right: 1px solid rgba(255, 255, 255, 0.06);
        scrollbar-width: thin;
        scrollbar-color: rgba(255,255,255,0.1) transparent;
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

    /* ── Spacer ─────────────────────────────────────────────────────────── */
    .spacer { flex: 1; }

    /* ── Scale bar ──────────────────────────────────────────────────────── */
    .scale-bar {
        margin: 0 12px 8px;
        padding: 7px 10px;
        background: rgba(255,255,255,0.04);
        border-radius: 10px;
        display: flex; justify-content: space-between; align-items: center;
        flex-shrink: 0;
    }
    .scale-label {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.7rem; font-weight: 700; color: #00d4ff;
    }
    .scale-limit {
        font-family: 'Inter', system-ui, sans-serif;
        font-size: 0.62rem; color: rgba(255,255,255,0.28);
    }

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

    /* Toggle switch */
    .auto-label {
        display: flex; align-items: center; gap: 6px;
        cursor: pointer;
    }
    .auto-label input { display: none; }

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
