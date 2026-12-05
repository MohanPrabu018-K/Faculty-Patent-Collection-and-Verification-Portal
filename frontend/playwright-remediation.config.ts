import { defineConfig, devices } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';

const frontendUrl = process.env.REMEDIATION_FRONTEND_URL || 'http://127.0.0.1:15173';
const msPlaywright = path.join(process.env.LOCALAPPDATA || '', 'ms-playwright');

function pickExisting(candidates: string[]): string | undefined {
  for (const p of candidates) {
    if (p && fs.existsSync(p)) return p;
  }
  return undefined;
}

function findPlaywrightExe(
  prefix: string,
  relPaths: string[],
  fallbacks: string[] = [],
): string | undefined {
  const roots = [process.env.PLAYWRIGHT_BROWSERS_PATH, msPlaywright].filter(
    (v): v is string => Boolean(v && v !== '0' && fs.existsSync(v)),
  );
  const matcher = new RegExp(`^${prefix}-(\\d+)$`);
  for (const root of roots) {
    const dirs = fs
      .readdirSync(root, { withFileTypes: true })
      .filter((d) => d.isDirectory() && matcher.test(d.name))
      .sort((a, b) => {
        const na = Number(a.name.match(matcher)?.[1] || 0);
        const nb = Number(b.name.match(matcher)?.[1] || 0);
        return nb - na;
      });
    for (const d of dirs) {
      for (const rel of relPaths) {
        const candidate = path.join(root, d.name, rel);
        if (fs.existsSync(candidate)) return candidate;
      }
    }
  }
  return pickExisting(fallbacks);
}

const chromiumExe = findPlaywrightExe(
  'chromium',
  [path.join('chrome-win64', 'chrome.exe'), path.join('chrome-win', 'chrome.exe')],
  ['C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe'],
);
const firefoxExe = findPlaywrightExe('firefox', [path.join('firefox', 'firefox.exe')]);
const webkitExe = findPlaywrightExe('webkit', ['Playwright.exe']);

export default defineConfig({
  testDir: './tests',
  testMatch: /remediation-e2e\.spec\.ts/,
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  workers: 1,
  timeout: 90_000,
  expect: { timeout: 15_000 },
  reporter: [['list']],
  use: {
    baseURL: frontendUrl,
    headless: true,
    ignoreHTTPSErrors: true,
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    video: 'off',
    actionTimeout: 15_000,
    navigationTimeout: 30_000,
  },
  projects: [
    {
      name: 'chromium',
      use: {
        ...devices['Desktop Chrome'],
        viewport: { width: 1440, height: 900 },
        launchOptions: chromiumExe ? { executablePath: chromiumExe } : {},
      },
    },
    {
      name: 'firefox',
      use: {
        ...devices['Desktop Firefox'],
        viewport: { width: 1440, height: 900 },
        launchOptions: firefoxExe ? { executablePath: firefoxExe } : {},
      },
    },
    {
      name: 'webkit',
      use: {
        ...devices['Desktop Safari'],
        viewport: { width: 1440, height: 900 },
        launchOptions: webkitExe ? { executablePath: webkitExe } : {},
      },
    },
  ],
});
