import { defineConfig } from '@playwright/test';

const PORT = 8532;

export default defineConfig({
  testDir: './e2e',
  timeout: 30000,
  expect: { timeout: 8000 },
  fullyParallel: false,
  workers: 1,
  reporter: 'list',
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    headless: true,
    trace: 'off',
  },
  webServer: {
    command:
      'rm -rf /tmp/off_e2e.db /tmp/off_e2e.db-wal /tmp/off_e2e.db-shm /tmp/off_e2e_sounds; ' +
      'mkdir -p /tmp/off_e2e_sounds; ' +
      `OFFLINE_MOCK_DEPLOYER=1 DB_PATH=/tmp/off_e2e.db SOUNDS_DIR=/tmp/off_e2e_sounds PYTHONPATH=src/backend ` +
      `.venv/bin/uvicorn main:app --port ${PORT}`,
    url: `http://127.0.0.1:${PORT}/api/health`,
    reuseExistingServer: false,
    timeout: 30000,
  },
});
