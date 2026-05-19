import type { Handle } from '@sveltejs/kit';
import http from 'node:http';
import https from 'node:https';

const BACKEND = process.env.BACKEND_URL ?? 'http://backend:8000';

// Node.js fetch (undici) has a 30-second headersTimeout by default.
// Ray job submission can exceed this: on a cold cluster it zips the
// working_dir, uploads it, and installs pip packages before responding.
// We bypass fetch entirely and use node:http with an explicit socket
// timeout of 5 minutes — matching JOB_TIMEOUT in the backend.
const PROXY_TIMEOUT_MS = 300_000;

function proxyViaHttp(
    targetBase: string,
    pathname: string,
    search: string,
    method: string,
    reqHeaders: Headers,
    reqBody: ReadableStream | null,
): Promise<Response> {
    return new Promise((resolve) => {
        const url = new URL(pathname + search, targetBase);
        const lib  = url.protocol === 'https:' ? https : http;

        const outHeaders: Record<string, string> = {};
        reqHeaders.forEach((v, k) => { outHeaders[k] = v; });

        const req = lib.request(
            {
                hostname: url.hostname,
                port:     url.port || (url.protocol === 'https:' ? 443 : 80),
                path:     url.pathname + url.search,
                method,
                headers:  outHeaders,
                timeout:  PROXY_TIMEOUT_MS,
            },
            (res) => {
                const status  = res.statusCode ?? 502;
                const headers = new Headers();
                for (const [k, v] of Object.entries(res.headers)) {
                    if (v != null) headers.set(k, Array.isArray(v) ? v.join(', ') : v);
                }
                // Stream the response body back without buffering
                const body = new ReadableStream({
                    start(controller) {
                        res.on('data',  (chunk) => controller.enqueue(chunk));
                        res.on('end',   ()      => controller.close());
                        res.on('error', (err)   => controller.error(err));
                    },
                });
                resolve(new Response(body, { status, headers }));
            },
        );

        req.on('timeout', () => {
            req.destroy();
            resolve(new Response(
                JSON.stringify({ detail: 'Proxy timeout after 5 minutes' }),
                { status: 504, headers: { 'content-type': 'application/json' } },
            ));
        });

        req.on('error', (err) => {
            resolve(new Response(
                JSON.stringify({ detail: `Proxy error: ${err.message}` }),
                { status: 502, headers: { 'content-type': 'application/json' } },
            ));
        });

        // Forward request body for non-GET requests
        if (reqBody && !['GET', 'HEAD'].includes(method)) {
            const reader = reqBody.getReader();
            const pump = () => reader.read().then(({ done, value }) => {
                if (done) { req.end(); return; }
                req.write(value);
                pump();
            }).catch(() => req.end());
            pump();
        } else {
            req.end();
        }
    });
}

export const handle: Handle = async ({ event, resolve }) => {
    if (event.url.pathname.startsWith('/api/')) {
        return proxyViaHttp(
            BACKEND,
            event.url.pathname,
            event.url.search,
            event.request.method,
            event.request.headers,
            event.request.body,
        );
    }
    return resolve(event);
};
