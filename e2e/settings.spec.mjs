import fs from 'node:fs';

import { test, expect } from '@playwright/test';

const API = 'http://127.0.0.1:8532/api';
const SOUNDS_DIR = '/tmp/off_e2e_sounds';

function writeWav(path, frames = 240) {
  // Minimal valid 24 kHz / mono / 16-bit PCM WAV of silence.
  const dataSize = frames * 2;
  const buf = Buffer.alloc(44 + dataSize);
  buf.write('RIFF', 0); buf.writeUInt32LE(36 + dataSize, 4); buf.write('WAVE', 8);
  buf.write('fmt ', 12); buf.writeUInt32LE(16, 16); buf.writeUInt16LE(1, 20);
  buf.writeUInt16LE(1, 22); buf.writeUInt32LE(24000, 24); buf.writeUInt32LE(48000, 28);
  buf.writeUInt16LE(2, 32); buf.writeUInt16LE(16, 34);
  buf.write('data', 36); buf.writeUInt32LE(dataSize, 40);
  fs.writeFileSync(path, buf);
}

test.beforeAll(async ({ request }) => {
  // A robot so the robots page + template picker have something to show.
  await request.post(`${API}/robots`, { data: { name: 'S1', ip: '192.168.9.9' } });
  // A library sound so the 語音 tab and per-stop selects have an entry.
  writeWav(`${SOUNDS_DIR}/e2e_ding.wav`);
  fs.writeFileSync(`${SOUNDS_DIR}/e2e_ding.json`,
    JSON.stringify({ label: 'E2E測試音', text: '測試', langs: ['zh'] }));
});

test('設定群七個分頁皆可切換且無 JS 例外', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));

  await page.goto('/');
  await page.locator('#settings-toggle').click();

  // Default sub-tab = 路線 (templates)
  await expect(page.locator('#pane-templates')).toContainText('站點順序');

  const tabs = [
    ['robots', '新增機器人'],
    ['buttons', '已配對按鈕'],
    ['sounds', '音檔庫'],
    ['notify', 'Telegram 通知'],
    ['network', '固定 IP'],
    ['system', '系統設定'],
    ['templates', '站點順序'],
  ];
  for (const [stab, text] of tabs) {
    await page.locator(`#settings-nav [data-stab="${stab}"]`).click();
    await expect(page.locator(`#pane-${stab}`)).toContainText(text);
  }

  // Back to operations restores the operator nav.
  await page.locator('#back-to-ops').click();
  await expect(page.locator('#ops-nav')).toBeVisible();

  // No uncaught JS exceptions across the settings pages (WiFi-agent 5xx are
  // caught fetch failures, not page errors, so they don't appear here).
  expect(errors).toEqual([]);
});

test('系統設定存檔 roundtrip（表單 → PUT → 持久化 → GET）', async ({ page, request }) => {
  await page.goto('/');
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="system"]').click();

  const url = 'http://10.1.2.3:8530';
  await page.fill('#s-piurl', url);
  await page.locator('#s-piurl-save').click();

  // Backend persisted it.
  await expect.poll(async () =>
    (await (await request.get(`${API}/settings/pi-url`)).json()).url).toBe(url);

  // And it survives a reload (GET on render shows the saved value).
  await page.reload();
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="system"]').click();
  await expect(page.locator('#s-piurl')).toHaveValue(url);
});

test('範本站點音檔綁定：sound roundtrip ＋ 試撥鈕存在', async ({ page, request }) => {
  const create = await request.post(`${API}/routes/templates`, {
    data: {
      name: '語音測試', route_type: 'location',
      stops: [{ name: '護理站A', sound: 'e2e_ding' }], default_timeout: 120, loop_laps: 1,
    },
  });
  expect((await create.json()).ok).toBe(true);

  // Backend persists the sound name in the stops JSON.
  const tpls = await (await request.get(`${API}/routes/templates`)).json();
  expect(tpls.find((t) => t.name === '語音測試').stops[0].sound).toBe('e2e_ding');

  // Editor loads it: the stop row exposes the sound select + a 試撥 button.
  await page.goto('/');
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="templates"]').click();
  await page.locator('#pane-templates [data-edit]', { hasText: '語音測試' }).click();
  await expect(page.locator('#t-stops .stopitem__snd')).toHaveValue('e2e_ding');
  await expect(page.locator('#t-stops [data-play]')).toBeVisible();
});

test('語音分頁：音檔庫列表＋系統語音存檔 roundtrip', async ({ page, request }) => {
  await page.goto('/');
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="sounds"]').click();

  // Library lists the deployed WAV with its sidecar label + 試撥.
  await expect(page.locator('#pane-sounds .srow__label')).toContainText('E2E測試音');
  await expect(page.locator('#pane-sounds [data-sndplay="e2e_ding"]')).toBeVisible();

  // Bind the timeout system sound and save.
  await page.locator('#pane-sounds [data-sys="timeout"]').selectOption('e2e_ding');
  await page.locator('#snd-save').click();
  await expect.poll(async () =>
    (await (await request.get(`${API}/settings/system-sounds`)).json()).timeout).toBe('e2e_ding');

  // Reload shows the persisted binding.
  await page.reload();
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="sounds"]').click();
  await expect(page.locator('#pane-sounds [data-sys="timeout"]')).toHaveValue('e2e_ding');
});

test('網路分頁：四張卡片渲染（agent 離線亦不炸）', async ({ page }) => {
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));

  await page.goto('/');
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="network"]').click();

  for (const text of ['Wi-Fi 狀態', '設定熱點', '掃描網路', '已儲存連線', '固定 IP']) {
    await expect(page.locator('#pane-network')).toContainText(text);
  }
  // Hotspot toggle + scan button are interactive elements.
  await expect(page.locator('#net-hotspot')).toBeVisible();
  await expect(page.locator('#net-scan')).toBeVisible();
  expect(errors).toEqual([]);
});

test('按鈕分頁：綁定編輯器動作全集下拉存在', async ({ page }) => {
  await page.goto('/');
  await page.locator('#settings-toggle').click();
  await page.locator('#settings-nav [data-stab="buttons"]').click();
  // No button paired in E2E — the editor shows the empty-state prompt.
  await expect(page.locator('#bind-col')).toContainText('請先選擇或配對按鈕');
});
