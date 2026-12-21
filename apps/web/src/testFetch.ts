import { vi } from 'vitest';

/** Installs a mocked fetch that only sees project requests; the session handshake is answered here. */
export function stubProjectFetch<T extends (...args: never[]) => unknown>(fetcher: T): T {
  const call = fetcher as unknown as typeof fetch;
  vi.stubGlobal('fetch', (input: RequestInfo | URL, options?: RequestInit) => String(input).endsWith('/api/v1/local-session')
    ? Promise.resolve(new Response(JSON.stringify({ token: 'test-session-token' }), { status: 200 }))
    : call(input, options));
  return fetcher;
}
