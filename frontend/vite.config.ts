import react from '@vitejs/plugin-react';
import { defineConfig } from 'vite';

const LOOPBACK = '127.0.0.1';
const target = process.env.SPECSYNC_API_ORIGIN ?? 'http://127.0.0.1:8000';

export default defineConfig(({ command, mode, isPreview }) => {
  const localPilot = command === 'serve' && !isPreview && mode === 'local-pilot';
  if (localPilot) {
    const origin = new URL(target);
    if (!['http:', 'https:'].includes(origin.protocol) ||
        ![LOOPBACK, '[::1]'].includes(origin.hostname) || target.replace(/\/$/, '') !== origin.origin) {
      throw new Error('The local pilot requires a loopback-only SPECSYNC_API_ORIGIN, such as http://127.0.0.1:8000.');
    }
  }

  const route = { target, changeOrigin: false, xfwd: false };
  const proxy = { '/api/v1': route, '/healthz': route };
  return {
    plugins: [react(), {
      name: 'specsync-local-pilot-loopback',
      configureServer(server) {
        if (localPilot && server.config.server.host !== LOOPBACK) {
          throw new Error('The SpecSync local pilot must listen on 127.0.0.1.');
        }
      },
    }],
    define: { __SPECSYNC_LOCAL_PILOT__: localPilot },
    server: { host: LOOPBACK, strictPort: true, proxy, ...(localPilot ? { cors: false } : {}) },
    preview: { host: LOOPBACK, strictPort: true, proxy },
  };
});
