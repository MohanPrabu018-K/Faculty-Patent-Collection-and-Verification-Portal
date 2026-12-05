import { test, expect, type Page } from '@playwright/test';
import fs from 'node:fs';

type E2EContext = {
  apiUrl: string;
  frontendUrl: string;
  password: string;
  accounts: {
    faca: { email: string; id: string };
    facb: { email: string; id: string };
    hoda: { email: string; id: string };
    admin: { email: string; id: string };
  };
  records: {
    assocRecordId: string;
    grantRecordId: string;
  };
};

function loadCtx(): E2EContext {
  const ctxPath = process.env.REMEDIATION_CTX_FILE;
  if (!ctxPath || !fs.existsSync(ctxPath)) {
    throw new Error('REMEDIATION_CTX_FILE is missing. Run via scripts/run_remediation_e2e.py');
  }
  return JSON.parse(fs.readFileSync(ctxPath, 'utf-8')) as E2EContext;
}

async function loginViaUi(page: Page, email: string, password: string) {
  await page.goto('/login');
  await page.getByLabel(/email/i).fill(email);
  await page.getByLabel(/password/i).fill(password);
  await page.getByRole('button', { name: /sign in|login/i }).click();
  await expect(page.getByRole('button', { name: /logout/i })).toBeVisible({ timeout: 25_000 });
}

async function logoutViaUi(page: Page) {
  const logoutBtn = page.getByRole('button', { name: /logout/i });
  if (await logoutBtn.count()) {
    await logoutBtn.click();
    await expect(page.getByRole('button', { name: /sign in|login/i })).toBeVisible({ timeout: 15_000 });
  } else {
    await page.goto('/login');
  }
}

test.describe('FPP Cross-Browser Remediation Acceptance (isolated test_fpp)', () => {
  test('Login loads with zero external font calls, zero console errors, and clean perf metrics', async ({ page, browserName }) => {
    const externalFontHits: string[] = [];
    const pageErrors: string[] = [];
    page.on('request', (req) => {
      if (req.url().includes('fonts.googleapis.com') || req.url().includes('fonts.gstatic.com')) {
        externalFontHits.push(req.url());
      }
    });
    page.on('pageerror', (err) => pageErrors.push(err.message));

    await page.goto('/login');
    await expect(page.getByRole('button', { name: /sign in|login/i })).toBeVisible();
    expect(externalFontHits).toEqual([]);
    expect(pageErrors).toEqual([]);

    const metrics = await page.evaluate(() => {
      const nav = performance.getEntriesByType('navigation')[0] as PerformanceNavigationTiming | undefined;
      return {
        domContentLoadedMs: nav ? Math.round(nav.domContentLoadedEventEnd) : null,
        loadMs: nav ? Math.round(nav.loadEventEnd) : null,
        scrollOverflow: document.documentElement.scrollWidth - window.innerWidth,
      };
    });
    console.log(`[perf:${browserName}] ${JSON.stringify(metrics)}`);
    expect(metrics.scrollOverflow).toBeLessThanOrEqual(2);
  });

  test('Faculty A uploads/sends association -> Faculty B accepts -> HOD stays strictly read-only -> Admin views/grants', async ({ page, browserName }) => {
    test.setTimeout(120_000);
    const ctx = loadCtx();
    const recordId = `${ctx.records.assocRecordId}`;

    // Run stateful flow on chromium; verify read-only & responsive UI views across all browsers
    if (browserName === 'chromium') {
      // 1. Faculty A logs in & opens record detail
      await loginViaUi(page, ctx.accounts.faca.email, ctx.password);
      await page.getByRole('link', { name: 'My Records', exact: true }).click();
      await page.waitForLoadState('networkidle');
      await page.locator(`a[href="/faculty/records/${recordId}"]`).first().click();
      await expect(page.getByText(/automatically accepted/i).first()).toBeVisible({ timeout: 15_000 });

      const sendBtn = page.getByRole('button', { name: 'Send Association Request' });
      if (await sendBtn.count()) {
        await sendBtn.click();
        await expect(page.getByText(/Request Sent|pending recipient decision/i).first()).toBeVisible({ timeout: 15_000 });
      }
      await logoutViaUi(page);

      // 2. Faculty B logs in & accepts pending association
      await loginViaUi(page, ctx.accounts.facb.email, ctx.password);
      await page.getByRole('link', { name: 'Associations' }).click();
      const acceptBtn = page.getByRole('button', { name: /^Accept$/i }).first();
      await expect(acceptBtn).toBeVisible({ timeout: 15_000 });
      await acceptBtn.click();
      await expect(page.getByText(/ACCEPTED/i).first()).toBeVisible({ timeout: 15_000 });
      await logoutViaUi(page);
    }

    // 3. HOD read-only audit across all 3 engines (Chromium, Firefox, WebKit)
    await loginViaUi(page, ctx.accounts.hoda.email, ctx.password);
    await page.getByRole('link', { name: 'Dashboard' }).click();
    await expect(page.getByText('Department Dashboard')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText('Requires approval')).toHaveCount(0);

    await page.getByRole('link', { name: 'Reports' }).click();
    await expect(page.getByText('Department Report')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: /Send pending-document reminders/i })).toHaveCount(0);

    await page.getByRole('link', { name: 'Documents' }).click();
    await expect(page.getByRole('heading', { level: 2 }).or(page.getByText('Department Documents')).first()).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: /Manual Verify|Confirm Verified|Accept|Reject/i })).toHaveCount(0);

    await page.locator(`a[href="/faculty/records/${ctx.records.grantRecordId}"]`).first().click();
    await expect(page.getByText('Extracted Information')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByRole('button', { name: /Confirm Faculty Identity|Mark as External/i })).toHaveCount(0);
    await logoutViaUi(page);

    // 4. Super Admin pages + responsive mobile viewport check
    await loginViaUi(page, ctx.accounts.admin.email, ctx.password);
    await page.getByRole('link', { name: 'IP Records' }).click();
    const wfSelect = page.getByLabel('Filter by workflow state');
    await expect(wfSelect).toBeVisible({ timeout: 15_000 });
    await expect(wfSelect.locator('option[value="GRANTED"]')).toHaveCount(1);
    await expect(wfSelect.locator('option[value="FACULTY_ASSOCIATION_COMPLETE"]')).toHaveCount(1);

    await page.setViewportSize({ width: 390, height: 844 });
    const overflowMobile = await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth);
    expect(overflowMobile).toBeLessThanOrEqual(4);
    await page.setViewportSize({ width: 1440, height: 900 });

    if (browserName === 'chromium') {
      await page.getByRole('link', { name: 'Granted Patents' }).click();
      await expect(page.getByText('Grant IP').first()).toBeVisible({ timeout: 15_000 });
      const grantBtn = page.getByRole('button', { name: 'Grant Patent' }).first();
      await expect(grantBtn).toBeVisible({ timeout: 15_000 });
      await grantBtn.click();
      await page.getByRole('button', { name: 'Confirm Grant' }).click();
      await expect(page.getByText(/Patent granted successfully/i).first()).toBeVisible({ timeout: 15_000 });
    }
    await logoutViaUi(page);
  });
});
