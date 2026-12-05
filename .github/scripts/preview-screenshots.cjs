const { mkdir, readFile } = require('node:fs/promises');
const { join } = require('node:path');
const { chromium } = require('@playwright/test');

async function main() {
  const [metadata, output] = process.argv.slice(2);
  const { affected_runs: runs } = JSON.parse(await readFile(metadata, 'utf8'));
  const before = 'http://127.0.0.1:4175';
  const after = 'http://127.0.0.1:4176';
  await mkdir(output, { recursive: true });
  const browser = await chromium.launch({ executablePath: process.env.PREVIEW_CHROMIUM });
  try {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 1000 }, colorScheme: 'light', serviceWorkers: 'block'
    });
    await context.route('**/*', route =>
      [before, after].includes(new URL(route.request().url()).origin) ? route.continue() : route.abort());
    const page = await context.newPage();
    async function capture(origin, path, name) {
      const url = `${origin}${path}`;
      const response = await page.goto(url, { waitUntil: 'load' });
      if (!response?.ok() || page.url() !== url) throw new Error(`Cannot capture ${url}`);
      await page.screenshot({
        path: join(output, `${name}.png`), animations: 'disabled',
        style: '[data-aicsbench-preview] { visibility: hidden !important; }'
      });
    }
    await capture(before, '/leaderboard/', 'leaderboard-before');
    await capture(after, '/leaderboard/', 'leaderboard-after');
    for (const [index, run] of runs.entries()) {
      if (run.reasons.includes('new bundle')) {
        await capture(after, run.path, `run-${index + 1}`);
      }
    }
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
