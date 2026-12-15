import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: './e2e',
  workers: 1,
  use: {
    baseURL: process.env.TRAININGOPS_BASE_URL || 'http://localhost:8765',
    channel: 'chrome',
    launchOptions: { args: ['--no-proxy-server'] },
    actionTimeout: 8000,
    viewport: { width: 1440, height: 960 },
    screenshot: 'only-on-failure',
    video: process.env.TRAININGOPS_RECORD_VIDEO === '1' ? 'on' : 'off',
  },
});
