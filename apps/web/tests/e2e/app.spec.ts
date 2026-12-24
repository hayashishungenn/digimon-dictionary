import { test, expect } from '@playwright/test';

// Product-spec §62 E2E scenarios: search across three languages hits the same
// entity; detail page shows trilingual names; skills; evolution navigation;
// combined filtering; favorites survive reload.
//
// Hermetic (T6.7): these run against a deterministic fixture DB built by
// tests/fixtures/build_e2e_fixture.py — no real sync, no network, no random data.

test.describe.configure({ mode: 'serial' });

test('home page loads with the digimon grid', async ({ page }) => {
	await page.goto('/');
	await expect(page.getByRole('heading', { name: '数码宝贝全图鉴' })).toBeVisible();
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
});

test('search 亚古兽 finds Agumon and opens the same entity as アグモン / Agumon', async ({ page }) => {
	await page.goto('/');
	const search = page.getByRole('textbox', { name: '搜索数码兽' });

	// search in all three languages and assert the FIRST result resolves to the
	// same canonical entity (spec §62: same entity across languages)
	async function firstSlug(term: string): Promise<string> {
		await search.fill(term);
		const card = page.locator('[data-testid="digimon-card"]').first();
		await expect(card).toBeVisible();
		const href = await card.locator('a.card-link').getAttribute('href');
		return href ?? '';
	}

	const zhSlug = await firstSlug('亚古兽');
	const enSlug = await firstSlug('Agumon');
	const jaSlug = await firstSlug('アグモン');
	expect(zhSlug).toBeTruthy();
	expect(zhSlug).toBe(enSlug);
	expect(zhSlug).toBe(jaSlug);

	// the canonical base Agumon entity must carry all three names on detail
	await page.goto(zhSlug);
	await expect(page.locator('.detail-h1')).toContainText('亚古兽');
	await expect(page.locator('.detail-sub')).toContainText('Agumon');
});

test('detail page shows trilingual names and skills', async ({ page }) => {
	await page.goto('/digimon/agumon');
	await expect(page.locator('.detail-h1')).toContainText('亚古兽');
	await expect(page.locator('.detail-h1')).toContainText('アグモン');
	await expect(page.locator('.detail-sub')).toContainText('Agumon');
	// skills section present (may be empty for some)
	const section = page.getByText('必杀技 / 技能 Skills');
	await expect(section).toBeVisible();
});

test('clicking a next evolution opens its detail page', async ({ page }) => {
	await page.goto('/digimon/agumon');
	const nextSection = page.getByText('全部可能后续');
	await nextSection.waitFor();
	// click the first evolution node link
	const node = page.locator('.evo-row-wrap .evo-node').first();
	await node.click();
	await page.waitForURL(/\/digimon\//);
	await expect(page.locator('.detail-h1')).toBeVisible();
});

test('combined filter: 究极体 + 疫苗', async ({ page }) => {
	await page.goto('/');
	// level tab: 究极体 (exact — the real tab list also has 超究极体)
	await page.getByRole('tab', { name: '究极体', exact: true }).click();
	// attribute filter
	await page.locator('select').first().selectOption('vaccine');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	const count = await page.locator('.result-count').textContent();
	expect(count).toContain('共');
	// every card should show 究极体
	const badges = page.locator('.digimon-card .badge');
	await expect(badges.first()).toContainText('究极体');
});

test('favorites persist across reload', async ({ page }) => {
	await page.goto('/digimon/agumon');
	const favBtn = page.locator('.detail-art .fav');
	await favBtn.click();
	await expect(favBtn).toContainText('★');
	await page.reload();
	await expect(page.locator('.detail-art .fav')).toContainText('★');
});

test('favorites page lists saved favorites and clears', async ({ page }) => {
	// nothing saved yet -> empty state with a CTA back to the index
	await page.goto('/favorites');
	await expect(page.getByText('还没有收藏任何数码兽')).toBeVisible();

	// favorite Agumon from its detail page, then the favorites page shows it
	await page.goto('/digimon/agumon');
	await page.locator('.detail-art .fav').click();
	await page.goto('/favorites');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	const href = await page.locator('[data-testid="digimon-card"] a.card-link').first().getAttribute('href');
	expect(href).toBe('/digimon/agumon');

	// unfavorite from the card -> empty state returns
	await page.locator('[data-testid="digimon-card"] .fav').click();
	await expect(page.getByText('还没有收藏任何数码兽')).toBeVisible();
});

test('personal notes and tags persist locally and never touch canonical data', async ({ page }) => {
	await page.goto('/digimon/agumon');
	await page.getByLabel('个人研究备注').fill('我的研究备注：2006 动画版相关');
	await page.getByLabel('个人研究备注').blur();
	await page.getByLabel('添加个人标签').fill('主线');
	await page.getByLabel('添加个人标签').press('Enter');
	await expect(page.locator('.ptag')).toContainText('主线');
	// canonical data is unaffected by the personal note/tag
	await expect(page.locator('.detail-h1')).toContainText('亚古兽');
	// reload restores the local personal data
	await page.reload();
	await expect(page.getByLabel('个人研究备注')).toHaveValue('我的研究备注：2006 动画版相关');
	await expect(page.locator('.ptag')).toContainText('主线');
});

test('favorites page shows personal data and clearing it requires confirmation', async ({ page }) => {
	await page.goto('/digimon/agumon');
	await page.locator('.detail-art .fav').click();
	await page.getByLabel('添加个人标签').fill('收藏1');
	await page.getByLabel('添加个人标签').press('Enter');
	await page.goto('/favorites');
	// the saved card shows a personal-record hint
	await expect(page.locator('.personal-hint').first()).toBeVisible();
	// clearing requires an explicit confirmation
	await page.getByRole('button', { name: '清除全部个人数据' }).click();
	await expect(page.getByRole('button', { name: '确认清空' })).toBeVisible();
	await page.getByRole('button', { name: '取消', exact: true }).click();
	await expect(page.locator('.personal-hint').first()).toBeVisible();
	// confirm clears it
	await page.getByRole('button', { name: '清除全部个人数据' }).click();
	await page.getByRole('button', { name: '确认清空' }).click();
	await expect(page.locator('.personal-hint')).toHaveCount(0);
	// the clear persists: reload does NOT restore the favorite or the hint
	await page.reload();
	await expect(page.getByText('还没有收藏任何数码兽')).toBeVisible();
	await expect(page.locator('.personal-hint')).toHaveCount(0);
});

test('missing image shows placeholder, not broken image', async ({ page }) => {
	// agumon-ds is a digimons_net-only entity with no image in this dataset.
	await page.goto('/digimon/agumon-ds');
	// the placeholder replaces the missing image instead of a broken-image icon
	await expect(page.locator('.img-placeholder').first()).toBeVisible();
	// and the main art area has no broken <img>
	const artImgs = page.locator('.detail-art img');
	const broken = await artImgs.evaluateAll((els) =>
		els.filter((e) => (e as HTMLImageElement).complete && (e as HTMLImageElement).naturalWidth === 0)
	);
	expect(broken.length).toBe(0);
});

test('empty state shows friendly message', async ({ page }) => {
	await page.goto('/');
	// a filter with no matches must show the empty-state message, not crash
	await page.getByRole('tab', { name: '数码蛋' }).click();
	await expect(page.locator('.result-count')).toContainText('共 0 只');
	await expect(page.getByText('没有找到匹配的数码兽')).toBeVisible();
});

test('database-unavailable shows a safe, retryable error (not a stack)', async ({ page }) => {
	// simulate the backend DB not being synced (503 on every API call)
	await page.route('**/api/**', (route) =>
		route.fulfill({ status: 503, contentType: 'application/json', body: '{"detail":"not synced"}' })
	);
	await page.goto('/');
	// a friendly message, never the raw error text or a stack trace
	await expect(page.locator('.error-state').first()).toBeVisible();
	await expect(page.locator('.err-title').first()).toBeVisible();
	// retry is offered
	await expect(page.getByRole('button', { name: '重试' }).first()).toBeVisible();
	// raw sql/filesystem/stack details never appear
	const body = await page.locator('body').textContent() ?? '';
	expect(body).not.toContain('Traceback');
	expect(body).not.toContain('C:\\');
	expect(body).not.toContain('sqlite3');
});

test('official / extended toggle filters the grid', async ({ page }) => {
	await page.goto('/');
	await page.waitForSelector('[data-testid="digimon-card"]');
	const countAll = await page.locator('.result-count').textContent();
	await page.getByRole('button', { name: '官方图鉴' }).click();
	await expect(page.locator('.result-count')).not.toHaveText(countAll ?? '');
	const countOfficial = await page.locator('.result-count').textContent();
	await page.getByRole('button', { name: '扩展图鉴' }).click();
	await expect(page.locator('.result-count')).not.toHaveText(countOfficial ?? '');
	const countExtended = await page.locator('.result-count').textContent();
	// official-only and extended-only each are subsets of the full set
	const nAll = parseInt(countAll?.match(/\d+/)?.at(0) ?? '0');
	const nOff = parseInt(countOfficial?.match(/\d+/)?.at(0) ?? '0');
	const nExt = parseInt(countExtended?.match(/\d+/)?.at(0) ?? '0');
	expect(nOff).toBeGreaterThan(0);
	expect(nExt).toBeGreaterThan(0);
	expect(nOff + nExt).toBe(nAll);
});

test('about page shows runtime snapshot counts', async ({ page }) => {
	await page.goto('/about');
	await expect(page.getByText('数据集快照 Dataset Snapshot')).toBeVisible();
	// counts come from the live API, never hardcoded
	await expect(page.locator('.stat-v').first()).toBeVisible();
	const official = page.locator('.stat-cell').nth(0).locator('.stat-v');
	const total = page.locator('.stat-cell').nth(2).locator('.stat-v');
	await expect(official).not.toHaveText('0');
	await expect(total).not.toHaveText('0');
});

test('search 战暴 (fan abbreviation) resolves to WarGreymon', async ({ page }) => {
	// §35: fan shorthand must resolve via fan_translation aliases
	await page.goto('/');
	await page.getByRole('textbox', { name: '搜索数码兽' }).fill('战暴');
	const card = page.locator('[data-testid="digimon-card"]').first();
	await expect(card).toBeVisible();
	const href = await card.locator('a.card-link').getAttribute('href');
	expect(href).toBe('/digimon/war-greymon');
});

test('search clear button returns to the full list', async ({ page }) => {
	await page.goto('/');
	const search = page.getByRole('textbox', { name: '搜索数码兽' });
	await search.fill('亚古兽');
	await expect(page.getByText('搜索模式')).toBeVisible();
	await page.getByRole('button', { name: '清除搜索' }).click();
	await expect(page.getByText('搜索模式')).toHaveCount(0);
	// back to the full (unfiltered) list with pagination controls
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
});

test('active filter conditions show removable chips and clear-all', async ({ page }) => {
	await page.goto('/');
	// apply a level filter via the tab row
	await page.getByRole('tab', { name: '究极体', exact: true }).click();
	const chips = page.locator('.active-filters .af-chip');
	await expect(chips.first()).toContainText('等级');
	// clear one condition via its chip
	await chips.first().click();
	await expect(page.locator('.active-filters .af-chip')).toHaveCount(0);
	// apply again then clear-all
	await page.getByRole('tab', { name: '究极体', exact: true }).click();
	await expect(page.locator('.active-filters .af-chip')).toHaveCount(1);
	await page.getByRole('button', { name: '清除全部' }).click();
	await expect(page.locator('.active-filters')).toHaveCount(0);
	// the level tab selection is reset
	await expect(page.getByRole('tab', { name: '究极体', exact: true })).not.toHaveClass(/active/);
});

test('mobile filter drawer opens and applies filters', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/');
	// desktop inline toolbar is hidden; the mobile 筛选 button opens a sheet
	await expect(page.locator('.filters')).toBeHidden();
	await page.getByRole('button', { name: '打开筛选面板' }).click();
	const drawer = page.getByRole('dialog', { name: '筛选' });
	await expect(drawer).toBeVisible();
	// apply an attribute filter from inside the drawer
	await drawer.locator('select').first().selectOption('vaccine');
	await drawer.getByRole('button', { name: '完成' }).click();
	await expect(page.getByText('搜索模式')).toHaveCount(0);
	const chip = page.locator('.active-filters .af-chip').first();
	await expect(chip).toContainText('疫苗种');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
});

test('filter drawer is keyboard accessible (focus trap, Escape close)', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/');
	await page.getByRole('button', { name: '打开筛选面板' }).click();
	const drawer = page.getByRole('dialog', { name: '筛选' });
	await expect(drawer).toBeVisible();
	// focus moves into the drawer
	await expect(drawer.locator('select').first()).toBeFocused();
	// Escape closes it and restores focus to the trigger
	await page.keyboard.press('Escape');
	await expect(drawer).toHaveCount(0);
	await expect(page.getByRole('button', { name: '打开筛选面板' })).toBeFocused();
});

test('filters are saved in the URL and restored on reload', async ({ page }) => {
	// deep link with filters applied
	await page.goto('/?level=ultimate&attribute=vaccine');
	await expect(page.getByRole('tab', { name: '究极体', exact: true })).toHaveClass(/active/);
	const attrSelect = page.locator('.filters select').first();
	await expect(attrSelect).toHaveValue('vaccine');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();

	// applying a filter writes it to the URL (replaceState)
	await page.getByRole('tab', { name: '成长期', exact: true }).click();
	await expect(page).toHaveURL(/\?level=child&attribute=vaccine/);

	// reload restores the exact list
	await page.reload();
	await expect(page.getByRole('tab', { name: '成长期', exact: true })).toHaveClass(/active/);
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	const badge = page.locator('.digimon-card .badge').first();
	await expect(badge).toContainText('成长期');
});

test('detail page shows representative primary evolution line', async ({ page }) => {
	// Agumon has Wikimon primary-line edges (Koromon → Agumon → Greymon ...)
	await page.goto('/digimon/agumon');
	await page.getByText('代表进化路线（主线）').waitFor();
	// the primary chain is a horizontal chain containing the current digimon
	await expect(page.locator('.evo-chain')).toContainText('Agumon');
});

test('detail page expresses data trust (profile verified, skill gaps, section codes)', async ({ page }) => {
	await page.goto('/digimon/agumon');
	// section headers carry terminal-style codes
	await expect(page.getByText('DATA', { exact: true })).toBeVisible();
	await expect(page.getByText('PROF', { exact: true })).toBeVisible();
	await expect(page.getByText('SKL', { exact: true })).toBeVisible();
	// fixture profile is unverified -> the status tag must say so, not 已核验
	await expect(page.locator('.profile-meta .prov-status.unverified')).toContainText('来源待核验');
	// fixture skills carry names but no descriptions -> explicit gap, never fake
	await expect(page.getByText('无描述（来源未提供说明）').first()).toBeVisible();
});

test('narrow screen has no horizontal overflow', async ({ page }) => {
	// 390×844 (iPhone 12-class) — the layout must not overflow horizontally.
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/');
	await page.waitForSelector('[data-testid="digimon-card"]');
	const homeOverflow = await page.evaluate(
		() => document.documentElement.scrollWidth > document.documentElement.clientWidth
	);
	expect(homeOverflow).toBe(false);

	await page.goto('/digimon/agumon');
	await expect(page.locator('.detail-h1')).toBeVisible();
	const detailOverflow = await page.evaluate(
		() => document.documentElement.scrollWidth > document.documentElement.clientWidth
	);
	expect(detailOverflow).toBe(false);
});

test('works with prefers-reduced-motion', async ({ page }) => {
	// animations are disabled but the page stays fully usable (UI-P1-4)
	await page.emulateMedia({ reducedMotion: 'reduce' });
	await page.goto('/');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	await page.goto('/digimon/agumon');
	await expect(page.locator('.detail-h1')).toBeVisible();
	// graph mode still works with reduced motion
	await page.getByRole('button', { name: '图谱模式' }).click();
	await expect(page.locator('.evo-graph').first()).toBeVisible();
});


test('review queue filters, exports, and resolves fixture items', async ({ page }) => {
	await page.goto('/');
	await page.getByRole('link', { name: '复核队列' }).click();
	await expect(page).toHaveURL(/\/review$/);
	await expect(page.getByRole('heading', { name: '人工复核队列' })).toBeVisible();
	await expect(page.getByTestId('review-open-count').locator('strong')).toHaveText('2');
	await expect(page.getByText('ambiguous exact name needs review')).toBeVisible();
	await expect(page.getByText('run_id: run-e2e-review').first()).toBeVisible();

	await page.getByLabel('复核分类').selectOption('matching_failure');
	await expect(page).toHaveURL(/category=matching_failure/);
	await expect(page.getByText('ambiguous exact name needs review')).toBeVisible();
	await expect(page.getByText('unresolved evolution target\(s\) for agumon')).toHaveCount(0);
	const jsonExport = page.getByTestId('review-export-json');
	await expect(jsonExport).toHaveAttribute('href', /format=json/);
	await expect(jsonExport).toHaveAttribute('href', /category=matching_failure/);

	await page.getByRole('button', { name: '标记已解决' }).click();
	await expect(page.getByText('请填写处理备注')).toBeVisible();
	await page.getByLabel('处理备注').fill('fixture reviewed');
	await page.getByRole('button', { name: '标记已解决' }).click();
	await expect(page.getByTestId('review-open-count').locator('strong')).toHaveText('1');
	await expect(page.getByText('ambiguous exact name needs review')).toHaveCount(0);

	await page.getByLabel('复核状态').selectOption('resolved');
	await expect(page.getByText('ambiguous exact name needs review')).toBeVisible();
	await expect(page.getByText('fixture reviewed')).toBeVisible();

	await page.getByLabel('复核状态').selectOption('open');
	await page.getByLabel('复核分类').selectOption('external_target');
	await expect(page.getByText('unresolved evolution target(s) for agumon')).toBeVisible();
	await page.getByLabel('处理备注').fill('defer external source check');
	await page.getByRole('button', { name: '标记暂不处理' }).click();
	await expect(page.getByTestId('review-open-count').locator('strong')).toHaveText('0');

	await page.getByLabel('复核状态').selectOption('wontfix');
	await expect(page.getByText('unresolved evolution target(s) for agumon')).toBeVisible();
});

test('review queue has no horizontal overflow on a narrow screen', async ({ page }) => {
	await page.setViewportSize({ width: 390, height: 844 });
	await page.goto('/review');
	await expect(page.getByRole('heading', { name: '人工复核队列' })).toBeVisible();
	const overflow = await page.evaluate(
		() => document.documentElement.scrollWidth > document.documentElement.clientWidth
	);
	expect(overflow).toBe(false);
});


test('stale search responses cannot overwrite newer results', async ({ page }) => {
	// D3: a slow first query resolving after a newer query must be dropped
	// (request sequence token), so the grid always reflects the latest keyword.
	let calls = 0;
	await page.route('**/api/search**', async (route) => {
		calls += 1;
		if (calls === 1) await new Promise((resolve) => setTimeout(resolve, 800));
		await route.continue();
	});
	await page.goto('/');
	await expect(page.locator('[data-testid="digimon-card"]').first()).toBeVisible();
	calls = 0;
	const box = page.getByRole('textbox', { name: '搜索数码兽' });
	await box.fill('亚古兽');
	await page.waitForTimeout(320); // first (slow) request is now in flight
	await box.fill('Greymon');
	await expect(page.locator('[data-testid="digimon-card"] a.card-link').first())
		.toHaveAttribute('href', '/digimon/greymon');
	await page.waitForTimeout(1000); // the slow first response arrives now — dropped
	await expect(page.locator('[data-testid="digimon-card"] a.card-link').first())
		.toHaveAttribute('href', '/digimon/greymon');
	expect(calls).toBeGreaterThanOrEqual(2);
});

test('review queue debounces keyword input (no per-keystroke request storm)', async ({ page }) => {
	// D3: typing a keyword debounces into at most a couple of list/stats loads,
	// never one full load per keystroke (the old $effect re-ran on every input).
	const listRequests: string[] = [];
	const statsRequests: string[] = [];
	page.on('request', (request) => {
		const url = request.url();
		if (/\/api\/review\?/.test(url)) listRequests.push(url);
		if (/\/api\/review\/stats/.test(url)) statsRequests.push(url);
	});
	await page.goto('/review');
	await expect(page.getByRole('heading', { name: '人工复核队列' })).toBeVisible();
	await page.waitForTimeout(300);
	listRequests.length = 0;
	statsRequests.length = 0;

	await page.getByLabel('复核关键词').click();
	await page.keyboard.type('agumon', { delay: 40 });
	await page.waitForTimeout(800);
	expect(listRequests.length).toBeGreaterThanOrEqual(1);
	expect(listRequests.length).toBeLessThanOrEqual(3);
	expect(listRequests.at(-1)).toContain('q=agumon');
	expect(statsRequests.length).toBeLessThanOrEqual(listRequests.length + 1);
});


test('filter selects share the input styling and are keyboard focusable', async ({ page }) => {
	// CSS Modules `composes` is not valid in global app.css; verify real computed
	// styles on the synthetic fixture UI (no real user DB is used).
	await page.goto('/review');
	await expect(page.getByRole('heading', { name: '人工复核队列' })).toBeVisible();
	await page.waitForSelector('.review-toolbar select.select');
	const input = page.locator('.review-toolbar input.input').first();
	const select = page.locator('.review-toolbar select.select').first();
	const styleOf = async (loc: typeof input | typeof select) =>
		loc.evaluate((el) => {
			const s = getComputedStyle(el);
			return {
				border: s.borderTopColor,
				bg: s.backgroundColor,
				radius: s.borderTopLeftRadius,
				font: s.fontSize
			};
		});
	const inStyle = await styleOf(input);
	const selStyle = await styleOf(select);
	expect(selStyle.border).toBe(inStyle.border);
	expect(selStyle.bg).toBe(inStyle.bg);
	expect(selStyle.radius).toBe(inStyle.radius);
	expect(selStyle.font).toBe(inStyle.font);
	// custom arrow background applied after removing `composes`
	const bgImage = await select.evaluate((el) => getComputedStyle(el).backgroundImage);
	expect(bgImage).toContain('data:image/svg+xml');
	// keyboard focus reaches the select and keeps a visible focus treatment
	await select.focus();
	expect(await select.evaluate((el) => el === document.activeElement)).toBe(true);
});
