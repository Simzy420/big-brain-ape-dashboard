import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import http from 'node:http';
import path from 'node:path';
import { test } from 'node:test';
import puppeteer from 'puppeteer-core';

const versionFile = JSON.parse(readFileSync(new URL('../corrigo-version.json', import.meta.url), 'utf8'));
const ROOT = new URL('..', import.meta.url).pathname;

function chromePath() {
  if (process.env.CHROME_PATH && existsSync(process.env.CHROME_PATH)) return process.env.CHROME_PATH;
  for (const candidate of ['/usr/bin/google-chrome-stable', '/usr/bin/google-chrome', '/usr/local/bin/google-chrome', '/usr/bin/chromium']) {
    if (existsSync(candidate)) return candidate;
  }
  throw new Error('No Chrome found. Set CHROME_PATH.');
}

/**
 * The notify panel picks between "Turn on notifications" (desktop / installed
 * iPhone) and the Add-to-Home-Screen help (iPhone in Safari) after an async
 * service-worker + push subscription lookup. The app raises
 * notifyBox.dataset.ready only once that lookup has finished in every branch,
 * so this test waits for the flag instead of racing the DOM.
 */
async function withServer(run) {
  const server = http.createServer((req, res) => {
    const name = (req.url || '/').split('?')[0];
    const file = name === '/' ? '/corrigo-app.html' : name;
    const target = path.join(ROOT, file);
    if (!existsSync(target) || !target.startsWith(ROOT)) {
      res.writeHead(404);
      res.end('missing');
      return;
    }
    const type = file.endsWith('.js') ? 'text/javascript'
      : file.endsWith('.json') ? 'application/json'
        : file.endsWith('.png') ? 'image/png'
          : 'text/html';
    res.writeHead(200, { 'content-type': type, 'cache-control': 'no-store' });
    res.end(readFileSync(target));
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const origin = 'http://127.0.0.1:' + server.address().port;
  try {
    return await run(origin);
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
}

async function openPanel(browser, origin, userAgent) {
  const page = await browser.newPage();
  if (userAgent) await page.setUserAgent(userAgent);
  await page.setViewport({ width: 390, height: 844, isMobile: true, hasTouch: true });
  await page.setRequestInterception(true);
  page.on('request', req => {
    const url = req.url();
    if (url.startsWith(origin)) { req.continue(); return; }
    if (/corrigo-version\.json/.test(url)) {
      req.respond({ status: 200, contentType: 'application/json', body: JSON.stringify({ version: versionFile.version }) });
      return;
    }
    if (/work-orders\.json|corrigo-overrides|corrigo-actions|corrigo-proof|corrigo-prewritten/.test(url)) {
      req.respond({ status: 200, contentType: 'application/json', body: url.includes('work-orders') ? '[]' : '{}' });
      return;
    }
    req.abort();
  });
  const errors = [];
  page.on('pageerror', err => errors.push(String(err)));
  await page.goto(origin + '/corrigo-app.html', { waitUntil: 'domcontentloaded', timeout: 20000 });
  await page.waitForFunction(() => {
    const box = document.getElementById('notifyBox');
    return box && box.style.display === 'block' && box.dataset.ready === '1';
  }, { timeout: 20000 });
  const state = await page.evaluate(() => ({
    help: document.getElementById('notifyIosHelp').style.display,
    button: document.getElementById('notifyOnBtn').style.display,
    testBtn: document.getElementById('notifyTestBtn').style.display,
    helpText: document.getElementById('notifyIosHelp').innerText,
    version: document.getElementById('appVersion').textContent
  }));
  await page.close();
  return { state, errors };
}

test('the notification button follows whether the phone is on the Home Screen', async () => {
  await withServer(async origin => {
    const browser = await puppeteer.launch({
      executablePath: chromePath(),
      headless: 'new',
      args: ['--no-sandbox', '--disable-dev-shm-usage']
    });
    try {
      const desktop = await openPanel(browser, origin, '');
      assert.deepEqual(desktop.errors, []);
      assert.equal(desktop.state.button, 'block');
      assert.equal(desktop.state.help, 'none');
      assert.equal(desktop.state.testBtn, 'none');
      assert.equal(desktop.state.version, versionFile.version);

      const iphone = await openPanel(
        browser,
        origin,
        'Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1'
      );
      assert.deepEqual(iphone.errors, []);
      assert.equal(iphone.state.button, 'none');
      assert.equal(iphone.state.help, 'block');
      assert.match(iphone.state.helpText, /Share button/);
      assert.match(iphone.state.helpText, /Add to Home Screen/);
    } finally {
      await browser.close();
    }
  });
});
