import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

export default defineConfig({
  plugins: [react()],
  server: {
    // `npm run dev`: the API runs on :8080 (Compose or mvn spring-boot:run); same-origin /api like nginx.
    proxy: { '/api': 'http://localhost:8080' },
  },
  build: {
    // No inline scripts or styles, so the nginx Content-Security-Policy can stay 'self' only.
    assetsInlineLimit: 0,
    sourcemap: false,
  },
  test: {
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    restoreMocks: true,
  },
})
