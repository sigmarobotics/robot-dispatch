import { test, expect } from '@playwright/test';

const API = 'http://127.0.0.1:8532/api';

test.beforeAll(async ({ request }) => {
  // Dispatch is refused until a report address exists —
  // seed it the way the settings page would.
  await request.put(`${API}/settings/pi-url`, { data: { url: 'http://127.0.0.1:8532' } });
  await request.post(`${API}/robots`, { data: { name: 'K1', ip: '192.168.1.120' } });
  await request.post(`${API}/routes/templates`, {
    data: {
      name: '午餐配送', route_type: 'shelf', shelf_name: 'S02',
      stops: [{ name: '廚房' }, { name: '301' }, { name: '302' }],
      default_timeout: 90, loop_laps: 2,
    },
  });
});

test('派遣範本 → WS 出卡 → report 注入更新 → 取消可用', async ({ page, request }) => {
  await page.goto('/');

  // 派遣 → 儲存路線 sub-tab → the seeded template card is present
  await page.getByRole('button', { name: '儲存路線' }).click();
  const card = page.locator('.card', { hasText: '午餐配送' });
  await expect(card).toBeVisible();

  // Dispatch it — a mock deployer makes this succeed with no SSH/robot.
  await card.getByRole('button', { name: '出發' }).click();

  // UI switches to 執行中 and the run card appears (via dispatch + WS reload).
  const runCard = page.locator('.run-card', { hasText: '午餐配送' });
  await expect(runCard).toBeVisible();
  await expect(runCard).toContainText('離線執行中');

  // Resolve the live run id.
  const runs = await (await request.get(`${API}/routes/runs`)).json();
  expect(runs.length).toBe(1);
  const runId = runs[0].id;

  const report = (body) =>
    request.post(`${API}/routes/offline/report`, { data: { run_id: runId, ...body } });

  // Inject an executor report sequence; each triggers a route:offline_report WS event.
  await report({ event: 'lap_started', lap: 1 });
  await report({ event: 'moving', stop_index: 0, lap: 1 });
  await report({ event: 'arrived', stop_index: 0, lap: 1 });
  await report({ event: 'shake_confirmed', stop_index: 0, lap: 1 });

  // WS push updates the card: 廚房 stop now shows 搖晃確認.
  await expect(runCard.locator('.stop-row', { hasText: '廚房' })).toContainText('搖晃確認');

  // Cancel works — the run leaves the active list.
  await runCard.getByRole('button', { name: '取消路線' }).click();
  await expect(page.locator('#runs-active')).toContainText('目前沒有執行中的路線');

  // Backend confirms cancellation (mock deployer.stop was invoked, run terminal).
  const detail = await (await request.get(`${API}/routes/runs/${runId}`)).json();
  expect(detail.status).toBe('cancelled');
});
