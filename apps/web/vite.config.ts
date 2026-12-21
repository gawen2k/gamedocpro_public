import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

const apiPort = process.env.GDP_DEV_API_PORT ?? '8765';
if (!/^[0-9]+$/.test(apiPort) || Number(apiPort) < 1 || Number(apiPort) > 65535 || Number(apiPort) === 5173) {
  throw new Error('GDP_DEV_API_PORT must be an integer between 1 and 65535, distinct from web port 5173.');
}

// Browser tests that restart the development runner set this: without the HMR WebSocket, the page's Vite
// client cannot reload itself after the restart and race the test's own page.reload().
const testRunner = process.env.GDP_E2E_NO_HMR === '1';

export default defineConfig({
  plugins: [react()],
  server: { proxy: { '/api': `http://127.0.0.1:${Number(apiPort)}` }, ...(testRunner ? { hmr: false, ws: false as const } : {}) },
  test: { environment: 'jsdom', include: ['src/**/*.test.ts'], restoreMocks: true, setupFiles: ['src/i18n/testSetup.ts'] },
});
