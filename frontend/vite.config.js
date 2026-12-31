import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import guard, { sameOrigin } from './guard.js'

// Docker Compose sets these to the service names; otherwise everything is local
const go2rtc = process.env.GO2RTC_URL || 'http://127.0.0.1:1984'
const api = process.env.API_URL || 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react(), guard(api)],
  server: {
    host: '0.0.0.0',
    allowedHosts: true,
    proxy: {
      // go2rtc (frames and live player) is served through the same origin
      '/go2rtc': {
        target: go2rtc,
        ws: true,
        // go2rtc rejects WebSockets whose Origin differs from its own host;
        // present it with its own origin instead of disabling the check.
        changeOrigin: true,
        headers: { origin: go2rtc },
        rewrite: (path) => path.replace(/^\/go2rtc/, ''),
      },
      '/api': { target: api, changeOrigin: true, configure: sameOrigin },
    },
  },
})
