import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/app/',
  plugins: [react()],
  build: {
    rollupOptions: {
      output: {
        manualChunks: {
          react: ['react', 'react-dom/client', 'react-router-dom'],
        },
      },
    },
  },
  server: {
    proxy: {
      '/api': process.env.TRAININGOPS_API_TARGET || 'http://127.0.0.1:8765',
      '/main': process.env.TRAININGOPS_API_TARGET || 'http://127.0.0.1:8765',
    },
  },
});
