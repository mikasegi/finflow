const DB_NAME    = 'finflow-cache';
const DB_VERSION = 3; // bumped: added year per point
const STORE      = 'layers';
const TTL_MS     = 24 * 60 * 60 * 1000;

export type CacheKey = string;

export type CachePoint = { lon: number; lat: number; year: number; hours?: number };

export function makeCacheKey(
    layerKey: string,
    yearStart: number, yearEnd: number,
    monthStart: number, monthEnd: number,
): CacheKey {
    return `${layerKey}|${yearStart}-${yearEnd}|${monthStart}-${monthEnd}`;
}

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
