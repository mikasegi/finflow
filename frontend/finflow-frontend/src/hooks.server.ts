import type { Handle } from '@sveltejs/kit';

const BACKEND = process.env.BACKEND_URL ?? 'http://backend:8000';

export const handle: Handle = async ({ event, resolve }) => {
    if (event.url.pathname.startsWith('/api/')) {
        const target = `${BACKEND}${event.url.pathname}${event.url.search}`;
        const resp = await fetch(target, {
            method: event.request.method,
            headers: event.request.headers,
            body: ['GET', 'HEAD'].includes(event.request.method) ? undefined : event.request.body,
        });
        return new Response(resp.body, {
            status: resp.status,
            headers: resp.headers,
        });
    }
    return resolve(event);
};
