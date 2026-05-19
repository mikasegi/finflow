/**
 * IndexedDB persistence layer for accumulated layer data.
 *
 * Stores accumulated CachePoint arrays as parallel TypedArray buffers rather
 * than as serialised object arrays.  TypedArrays transfer to/from IndexedDB as
 * raw ArrayBuffers (structured-clone fast path), which is significantly faster
 * than JSON serialisation for large numeric datasets.
 *
 * Cache entries expire after 24 hours (TTL_MS).  The database version is
 * bumped (DB_VERSION) whenever the stored schema changes; the upgrade handler
 * drops and recreates the object store, so old entries are automatically
 * cleared on schema changes.
 */

const DB_NAME    = 'finflow-cache';
const DB_VERSION = 4; // bumped: invalidate stale data from pre-limit/resolution fixes
const STORE      = 'layers';
const TTL_MS     = 24 * 60 * 60 * 1000;

export type CacheKey = string;

/** A single accumulated data point: a geographic coordinate, the year it was
 *  observed/reported, and an optional fishing-hours value (GFW only). */
export type CachePoint = { lon: number; lat: number; year: number; hours?: number };

/**
 * Builds a stable cache key that uniquely identifies a (layer, time-filter)
 * combination.  Month filter is included because month changes require a full
 * re-download — the server aggregates month server-side, so different month
 * ranges always produce different data for the same year.
 */
export function makeCacheKey(
    layerKey: string,
    yearStart: number, yearEnd: number,
    monthStart: number, monthEnd: number,
): CacheKey {
    return `${layerKey}|${yearStart}-${yearEnd}|${monthStart}-${monthEnd}`;
}

/**
 * Opens (or creates) the IndexedDB database.
 *
 * The upgrade handler drops the entire object store on version mismatch so
 * stale entries from old schemas are never read.  Called once on page mount;
 * the returned handle is passed to cacheLoad and cacheSave.
 */
export function openCache(): Promise<IDBDatabase> {
    return new Promise((resolve, reject) => {
        const req = indexedDB.open(DB_NAME, DB_VERSION);
        req.onupgradeneeded = e => {
            const db = (e.target as IDBOpenDBRequest).result;
            if (db.objectStoreNames.contains(STORE)) db.deleteObjectStore(STORE);
            db.createObjectStore(STORE, { keyPath: 'cacheKey' });
        };
        req.onsuccess = e => resolve((e.target as IDBOpenDBRequest).result);
        req.onerror   = e => reject((e.target as IDBOpenDBRequest).error);
    });
}

/**
 * Loads a cached point array for the given cache key.
 *
 * Returns null if no entry exists, if the entry has expired (> 24 h old),
 * or if the read fails.  The caller should treat null as a cache miss and
 * proceed with a live Ray job.
 *
 * Reconstructs CachePoint objects from the stored TypedArray buffers.
 */
export function cacheLoad(
    db: IDBDatabase,
    cacheKey: CacheKey,
): Promise<CachePoint[] | null> {
    return new Promise((resolve, reject) => {
        const tx  = db.transaction(STORE, 'readonly');
        const req = tx.objectStore(STORE).get(cacheKey);
        req.onsuccess = () => {
            const entry = req.result;
            if (!entry) return resolve(null);
            if (Date.now() - entry.savedAt > TTL_MS) return resolve(null);
            // Deserialise parallel TypedArrays back into CachePoint objects.
            const lons  = new Float64Array(entry.lonsBuffer as ArrayBuffer);
            const lats  = new Float64Array(entry.latsBuffer as ArrayBuffer);
            const years = new Int32Array(entry.yearsBuffer as ArrayBuffer);
            const hours = entry.hoursBuffer ? new Float64Array(entry.hoursBuffer as ArrayBuffer) : null;
            const pts: CachePoint[] = new Array(lons.length);
            for (let i = 0; i < lons.length; i++) {
                pts[i] = { lon: lons[i], lat: lats[i], year: years[i] };
                if (hours) pts[i].hours = hours[i];
            }
            resolve(pts);
        };
        req.onerror = () => reject(req.error);
    });
}

/**
 * Persists a point array to IndexedDB under the given cache key.
 *
 * Converts CachePoint objects into parallel TypedArrays before storage.
 * hoursBuffer is omitted entirely for OBIS layers (which have no hours field)
 * to avoid storing a zero-filled array.
 *
 * Uses `.slice(0)` on each buffer to detach it from the TypedArray's view
 * before handing ownership to the structured-clone algorithm — without this,
 * IndexedDB would share the same backing buffer, causing corruption if the
 * TypedArray is modified after the put() call.
 */
export function cacheSave(
    db: IDBDatabase,
    cacheKey: CacheKey,
    pts: CachePoint[],
): Promise<void> {
    const n     = pts.length;
    const lons  = new Float64Array(n);
    const lats  = new Float64Array(n);
    const years = new Int32Array(n);
    const hasH  = n > 0 && pts[0].hours !== undefined;
    const hours = hasH ? new Float64Array(n) : null;
    for (let i = 0; i < n; i++) {
        lons[i]  = pts[i].lon;
        lats[i]  = pts[i].lat;
        years[i] = pts[i].year;
        if (hours) hours[i] = pts[i].hours ?? 0;
    }
    const entry: Record<string, unknown> = {
        cacheKey,
        lonsBuffer:  lons.buffer.slice(0),
        latsBuffer:  lats.buffer.slice(0),
        yearsBuffer: years.buffer.slice(0),
        savedAt:     Date.now(),
    };
    if (hours) entry.hoursBuffer = hours.buffer.slice(0);
    return new Promise((resolve, reject) => {
        const tx = db.transaction(STORE, 'readwrite');
        tx.objectStore(STORE).put(entry);
        tx.oncomplete = () => resolve();
        tx.onerror    = () => reject(tx.error);
    });
}
