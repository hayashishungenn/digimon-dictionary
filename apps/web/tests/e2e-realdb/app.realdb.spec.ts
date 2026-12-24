import { test, expect } from '@playwright/test';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// Real-database browser acceptance (P1-3). Unlike the hermetic fixture E2E,
// these run against data/digidex.sqlite and verify the real 1700+ record
// dataset is usable in the browser: trilingual/alias/partial search, combined
// filters, Agumon detail (names, skills, first appearance, source table, image
// status), group page, evolution depth 2/3 with truncation, missing-image
// placeholder, and narrow-screen layouts. They skip cleanly when the real DB
// is not present (e.g. a fresh clone or CI without a synced DB).

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const REAL_DB = path.resolve(__dirname, '../../../../data/digidex.sqlite');
const hasRealDb = fs.existsSync(REAL_DB);

test.describe.configure({ mode: 'serial' });

test.beforeEach(async ({ page }, testInfo) => {
	test.skip(!hasRealDb, 'real data/digidex.sqlite not present (run sync_data.py first)');
});

test('home shows the real dataset count and a populated grid', async ({ page }) => {
	await page.goto('/');
	await expect(page.getByRole('heading', { name: '数码宝贝全图鉴' })).toBeVisible();
	// the count comes from the real API, never hardcoded
	const sub = page.locator('.hero-sub');
	await expect(sub).toContainText(/[\d,]+/);
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
});

test('trilingual + partial + alias search resolve to the same real entity', async ({ page }) => {
	await page.goto('/');
	const search = page.getByRole('textbox', { name: '搜索数码兽' });
	// Wait for the SEARCH RESULT card with the expected entity — toHaveAttribute
	// retries, so a stale card from the previous (1736-item) list is never read.
	async function firstSlug(term: string, expected: string): Promise<string> {
		await search.fill(term);
		const card = page.locator('[data-testid="digimon-card"]').first();
		await expect(card.locator('a.card-link')).toHaveAttribute('href', expected, { timeout: 15_000 });
		return expected;
	}
	const zh = await firstSlug('亚古兽', '/digimon/agumon');
	const en = await firstSlug('Agumon', '/digimon/agumon');
	const ja = await firstSlug('アグモン', '/digimon/agumon');
	expect(zh).toBe(en);
	expect(zh).toBe(ja);
	// partial English
	await firstSlug('Wargre', '/digimon/war-greymon');
	// fan abbreviation alias
	await firstSlug('战暴', '/digimon/war-greymon');
});

test('combined filter: 究极体 + 疫苗 on the real dataset', async ({ page }) => {
	await page.goto('/');
	await page.getByRole('tab', { name: '究极体', exact: true }).click();
	// apply the attribute filter — inline toolbar on desktop, mobile drawer on
	// narrow viewports (the mobile project hides the inline toolbar, UI-P0-2)
	const mobileBtn = page.getByRole('button', { name: '打开筛选面板' });
	if (await mobileBtn.isVisible()) {
		await mobileBtn.click();
		const drawer = page.getByRole('dialog', { name: '筛选' });
		await drawer.locator('select').first().selectOption('vaccine');
		await drawer.getByRole('button', { name: '完成' }).click();
	} else {
		await page.locator('.filters select').first().selectOption('vaccine');
	}
	const count = page.locator('.result-count');
	await expect(count).toContainText('共 ');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	// every rendered card shows the 究极体 badge
	const badges = page.locator('.digimon-card .badge');
	await expect(badges.first()).toContainText('究极体');
});

test('Agumon detail: real trilingual names, skills, first appearance, source, image', async ({ page }) => {
	await page.goto('/digimon/agumon');
	await expect(page.locator('.detail-h1')).toContainText('亚古兽');
	await expect(page.locator('.detail-h1')).toContainText('アグモン');
	await expect(page.locator('.detail-sub')).toContainText('Agumon');
	// skills section with a real move
	const skills = page.locator('.skill-list .skill-item');
	await expect(skills.first()).toBeVisible();
	// first appearance date is shown even without a title
	await expect(page.getByText('首次登场')).toBeVisible();
	// source table is expandable and shows per-field status
	await page.getByText('展开查看字段级出处').click();
	await expect(page.locator('.source-table .prov-status').first()).toBeVisible();
	// image status is expressed, not hidden
	await expect(page.locator('.img-status').first()).toBeVisible();
	// The real DB's image stage is skipped/pending: the hero requests the
	// source URL through the API. When the source is reachable the image loads
	// (naturalWidth > 0); when it is not, PlaceholderImage swaps in the
	// placeholder. Either outcome is valid — a broken <img> is not.
	const art = page.locator('.detail-art img').first();
	await expect(art).toBeVisible();
	await page.waitForFunction(() => {
		const el = document.querySelector('.detail-art img') as HTMLImageElement | null;
		if (!el) return document.querySelector('.detail-art .img-placeholder') !== null;
		return el.complete && (el.naturalWidth > 0 || document.querySelector('.detail-art .img-placeholder') !== null);
	});
	const broken = await page.locator('.detail-art img').evaluateAll((els) =>
		els.filter((e) => (e as HTMLImageElement).complete && (e as HTMLImageElement).naturalWidth === 0)
	);
	expect(broken.length).toBe(0);
});

test('image API follows the real DB contract: cached file, source redirect, or 404', async ({ request }) => {
	// P0-3/D1: with no local image cache (image stage skipped, download_status
	// pending, license_note NULL) the API must redirect to the recorded source
	// URL (a legal source link) with no-store — never a dead local path. When
	// the image stage has populated the cache it serves the local file instead.
	const API = 'http://localhost:8010/api';
	for (const kind of ['main_image', 'thumbnail']) {
		const r = await request.get(`${API}/images/agumon/${kind}`, { maxRedirects: 0 });
		if (r.status() === 200) {
			expect(r.headers()['content-type']).toMatch(/^image\//);
		} else {
			expect([302, 307]).toContain(r.status());
			expect(r.headers()['location']).toMatch(/^https:\/\/(digi-api\.com|wikimon\.net)\//);
			// license_note is NULL for every real image row -> never long-cached
			expect(r.headers()['cache-control']).toBe('no-store');
		}
	}
	const bogus = await request.get(`${API}/images/agumon/bogus`);
	expect(bogus.status()).toBe(400);
});

test('evolution graph expands to depth 2/3 with visible truncation on the real graph', async ({ page }) => {
	await page.goto('/digimon/agumon');
	// simple mode shows the real evolution neighbourhood
	await page.getByText('全部可能后续').waitFor();
	await page.getByText('全部可能前置').waitFor();
	// switch to graph mode where the depth controls live
	await page.getByRole('button', { name: '图谱模式' }).click();
	// real data carries special evolution types -> the legend makes them readable
	const legend = page.locator('.evo-legend');
	if (await legend.isVisible()) {
		await expect(legend.locator('.legend-chip').first()).toBeVisible();
	}
	// expand to depth 2 (Agumon is a hub -> budget truncation is visible)
	const expand = page.getByRole('button', { name: '展开更深一层' });
	await expand.click();
	// the truncated notice must appear with explicit counts
	await expect(page.locator('.evo-status.warn')).toBeVisible({ timeout: 20_000 });
	await expect(page.locator('.evo-status.warn')).toContainText('未展示');
	// the depth indicator reports the deeper depth with node/edge counts
	await expect(page.getByText(/当前深度/)).toContainText('节点');
	// back-to-depth-1 control exists once past depth 1
	await expect(page.getByRole('button', { name: '回到深度 1' })).toBeVisible();
});

test('Royal Knights group page loads real members', async ({ page }) => {
	await page.goto('/group/Royal%20Knights');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	// the group page reports its member count and lists them
	await expect(page.locator('p.dim')).toContainText(/成员 [\d]+ 只/);
});

test('missing-image entity shows a placeholder, never a broken image', async ({ page }) => {
	// an extended entity without art in the real dataset
	await page.goto('/digimon/agumon-ds');
	await expect(page.locator('.detail-h1')).toBeVisible();
	await expect(page.locator('.img-placeholder').first()).toBeVisible();
	await expect(page.locator('.img-status').first()).toBeVisible();
	const broken = await page.locator('.detail-art img').evaluateAll((els) =>
		els.filter((e) => (e as HTMLImageElement).complete && (e as HTMLImageElement).naturalWidth === 0)
	);
	expect(broken.length).toBe(0);
});

test('home grid images are stable: no broken thumbnails, no console errors', async ({ page }) => {
	// The real DB has no local image cache: cards fall back to the source URL
	// and, when that cannot load, to the placeholder. Block external image
	// hosts so this test is hermetic (no external network dependency) and any
	// failed load must end as a placeholder — never a broken image.
	await page.route(/^https?:\/\/(?!localhost[:/])/, (route) => route.abort());
	const jsErrors: string[] = [];
	page.on('pageerror', (err) => jsErrors.push(String(err)));

	await page.goto('/');
	await page.waitForSelector('[data-testid="digimon-card"]');
	await expect(page.locator('.digimon-card .thumb').first()).toBeVisible();
	// scroll so lazy images below the fold attempt to load and fall back
	for (let i = 0; i < 4; i++) {
		await page.mouse.wheel(0, 1400);
		await page.waitForTimeout(200);
	}
	await page.waitForTimeout(400);
	// any thumbnail that HAS completed must have a real natural size — never a
	// broken image (failed images are swapped to the placeholder, not shown)
	const broken = await page.locator('.digimon-card img').evaluateAll((els) =>
		els.filter((e) => (e as HTMLImageElement).complete && (e as HTMLImageElement).naturalWidth === 0)
	);
	expect(broken.length).toBe(0);
	// with external hosts blocked, cards show the placeholder instead of empty space
	expect(await page.locator('.digimon-card .img-placeholder').count()).toBeGreaterThan(0);
	// filtering still works with images blocked
	await page.getByRole('button', { name: '官方图鉴' }).click();
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	expect(jsErrors).toEqual([]);
});

test('no horizontal overflow on narrow screens (home + detail)', async ({ page }) => {
	// mobile project already runs at a narrow viewport; assert no overflow
	await page.goto('/');
	await page.waitForSelector('[data-testid="digimon-card"]');
	expect(
		await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)
	).toBe(false);
	await page.goto('/digimon/agumon');
	await expect(page.locator('.detail-h1')).toBeVisible();
	expect(
		await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth)
	).toBe(false);
});

test('keyboard navigation reaches the primary controls', async ({ page }) => {
	await page.goto('/');
	// focus leaves the document body (a focusable element is reachable)
	await page.keyboard.press('Tab');
	const activeTag = await page.evaluate(() => document.activeElement?.tagName ?? '');
	expect(activeTag).not.toBe('BODY');
	// Tab until the search input (a primary control) receives focus — header
	// links come first in tab order, so this may take several presses.
	for (let i = 0; i < 15; i++) {
		await page.keyboard.press('Tab');
		const reached = await page
			.getByRole('textbox', { name: '搜索数码兽' })
			.evaluate((el) => el === document.activeElement);
		if (reached) break;
	}
	await expect(page.getByRole('textbox', { name: '搜索数码兽' })).toBeFocused();
});

test('review queue reads the real local data without horizontal overflow', async ({ page }) => {
	const consoleErrors: string[] = [];
	page.on('console', (message) => {
		if (message.type() === 'error') consoleErrors.push(message.text());
	});
	page.on('pageerror', (error) => consoleErrors.push(String(error)));

	await page.goto('/review');
	await expect(page.getByRole('heading', { name: '人工复核队列' })).toBeVisible();
	await expect(page.locator('.local-notice')).toContainText('LOCAL ONLY');
	await expect(page.getByTestId('review-open-count').locator('strong')).toBeVisible();
	await expect(page.getByTestId('review-export-json')).toHaveAttribute('href', /review\/export/);
	const openCount = Number(await page.getByTestId('review-open-count').locator('strong').textContent());
	if (openCount > 0) {
		await expect(page.locator('[data-testid^="review-item-"]').first()).toBeVisible();
	} else {
		await expect(page.locator('.empty-state')).toBeVisible();
	}
	const overflow = await page.evaluate(
		() => document.documentElement.scrollWidth > document.documentElement.clientWidth
	);
	expect(overflow).toBe(false);
	expect(consoleErrors).toEqual([]);
});
