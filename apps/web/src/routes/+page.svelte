<script lang="ts">
	import { api, debounce, userMessage, type ListFilters } from '$lib/api/client';
	import type { DigimonListItem } from '$lib/api/types';
	import DigimonCard from '$lib/components/DigimonCard.svelte';
	import FilterControls from '$lib/components/FilterControls.svelte';
	import ErrorState from '$lib/components/ErrorState.svelte';
	import EmptyState from '$lib/components/EmptyState.svelte';
	import SkeletonGrid from '$lib/components/SkeletonGrid.svelte';
	import { ensureMeta, metaState } from '$lib/stores/meta.svelte';
	import { recordQuery } from '$lib/stores/personal.svelte';

	import { onMount, untrack } from 'svelte';

	let items = $state<DigimonListItem[]>([]);
	let total = $state(0);
	let loading = $state(true);
	let error = $state<string | null>(null);

	let q = $state('');
	let level = $state<string | null>(null);
	let attribute = $state<string | null>(null);
	let typeName = $state<string | null>(null);
	let field = $state<string | null>(null);
	let group = $state<string | null>(null);
	let xAb = $state<boolean | null>(null);
	let official = $state<'all' | 'official' | 'extended'>('all');
	let sort = $state('name');
	let offset = $state(0);
	const PAGE = 60;

	// A request sequence token: only the newest request may update state, so a
	// slow stale response can never overwrite a newer search/list result (T6.1).
	let reqSeq = 0;

	// level tabs come from the API meta (never hardcoded, so a new level enum
	// value shows up without a code change — UI-P0-1/UI-P0-2).
	let levelTabs = $derived([
		{ value: null as string | null, label: '全部' },
		...(metaState.meta?.levels ?? []).map((l) => ({ value: l.value, label: l.label_zh })),
	]);

	// mobile filter drawer (UI-P0-2): desktop shows the toolbar inline; on
	// narrow screens a 筛选 button opens a bottom sheet with the same controls.
	let showFilters = $state(false);

	// current active conditions as removable chips + a clear-all entry
	type ActiveFilter = { key: string; label: string };
	const SORT_LABELS: Record<string, string> = {
		name: '名称',
		id: 'ID',
		debut: '首次登场',
		recent: '最近更新',
		level: '等级'
	};
	let activeFilters = $derived.by(() => {
		const out: ActiveFilter[] = [];
		const meta = metaState.meta;
		if (level) {
			const lv = meta?.levels.find((l) => l.value === level);
			out.push({ key: 'level', label: `等级：${lv?.label_zh ?? level}` });
		}
		if (attribute) {
			const at = meta?.attributes.find((a) => a.value === attribute);
			out.push({ key: 'attribute', label: `属性：${at?.label_zh ?? attribute}` });
		}
		if (typeName) out.push({ key: 'type', label: `类型：${typeName}` });
		if (field) out.push({ key: 'field', label: `领域：${field}` });
		if (group) {
			const g = meta?.groups.find((x) => x.name === group);
			out.push({ key: 'group', label: `组织：${g?.name_zh ?? group}` });
		}
		if (xAb !== null) out.push({ key: 'xAb', label: xAb ? 'X抗体：是' : 'X抗体：否' });
		if (official !== 'all') out.push({ key: 'official', label: official === 'official' ? '官方图鉴' : '扩展图鉴' });
		if (sort !== 'name') out.push({ key: 'sort', label: `排序：${SORT_LABELS[sort] ?? sort}` });
		return out;
	});

	function clearFilter(key: string) {
		if (key === 'level') level = null;
		else if (key === 'attribute') attribute = null;
		else if (key === 'type') typeName = null;
		else if (key === 'field') field = null;
		else if (key === 'group') group = null;
		else if (key === 'xAb') xAb = null;
		else if (key === 'official') official = 'all';
		else if (key === 'sort') sort = 'name';
	}

	function clearSearch() {
		// P4: clearing the keyword keeps active filters (superposition) —
		// reload the filtered list right away (the filter effect does not
		// track q, so it cannot observe this change on its own).
		q = '';
		void load();
	}

	// P4 unified query: keyword + filters + pagination in ONE request.
	// Search mode is no longer a separate pipeline — filters are never
	// discarded when q is present, and offset/sort always ride the URL.
	async function load() {
		const my = ++reqSeq;
		loading = true;
		error = null;
		const term = q.trim();
		try {
			if (term) {
				recordQuery(term); // personal query history (S2-1)
				const res = await api.search(term, {
					level,
					attribute,
					type: typeName,
					field,
					group,
					x_antibody: xAb,
					official: official === 'all' ? undefined : official,
					limit: PAGE,
					offset
				} satisfies ListFilters);
				if (my !== reqSeq) return; // stale response — drop it
				items = res.items;
				total = res.total ?? res.count;
			} else {
				const res = await api.list({
					level,
					attribute,
					type: typeName,
					field,
					group,
					x_antibody: xAb,
					official,
					sort,
					limit: PAGE,
					offset
				} satisfies ListFilters);
				if (my !== reqSeq) return; // stale response — drop it
				items = res.items;
				total = res.total;
			}
		} catch (e) {
			if (my !== reqSeq) return;
			error = userMessage(e, term ? '搜索失败' : '加载失败');
		} finally {
			if (my === reqSeq) loading = false;
		}
		writeUrl();
	}

	// Debounced keyword entry: typing only schedules a reload; the shared
	// load() above owns the request, so filter changes while searching
	// re-run the same superposition instead of dropping the keyword.
	const scheduleSearch = debounce((term: string) => {
		void term;
		void load();
	}, 250);

	function onSearchInput(v: string) {
		q = v;
		scheduleSearch(v);
	}

	function resetFilters() {
		level = null;
		attribute = null;
		typeName = null;
		field = null;
		group = null;
		xAb = null;
		official = 'all';
		sort = 'name';
		offset = 0;
	}

	// S1-3: filter state is persisted in the URL (?level=…&attribute=…&q=…) so a
	// refresh or a shared link restores the exact list. One-way: read once on
	// mount, write on change (replaceState — no history spam, no loop).
	function filtersToParams(): URLSearchParams {
		const sp = new URLSearchParams();
		if (level) sp.set('level', level);
		if (attribute) sp.set('attribute', attribute);
		if (typeName) sp.set('type', typeName);
		if (field) sp.set('field', field);
		if (group) sp.set('group', group);
		if (xAb !== null) sp.set('x_antibody', String(xAb));
		if (official !== 'all') sp.set('official', official);
		if (sort !== 'name') sp.set('sort', sort);
		if (q) sp.set('q', q);
		if (offset > 0) sp.set('offset', String(offset));
		return sp;
	}

	function writeUrl() {
		const qs = filtersToParams().toString();
		const next = qs ? `?${qs}` : window.location.pathname;
		if (window.location.search !== (qs ? `?${qs}` : '')) {
			history.replaceState(null, '', next);
		}
	}

	function applyParams(sp: URLSearchParams) {
		level = sp.get('level');
		attribute = sp.get('attribute');
		typeName = sp.get('type');
		field = sp.get('field');
		group = sp.get('group');
		const xa = sp.get('x_antibody');
		xAb = xa === null ? null : xa === 'true';
		const off = sp.get('official');
		if (off === 'official' || off === 'extended') official = off;
		const st = sp.get('sort');
		if (st) sort = st;
		const qq = sp.get('q');
		q = qq ?? '';
		const offParsed = Number(sp.get('offset') ?? '0');
		offset = Number.isInteger(offParsed) && offParsed >= 0 ? offParsed : 0;
	}

	// Filter signature — resets pagination when filters change (not on offset).
	let searchMode = $derived(q.trim().length > 0);
	let filterKey = $derived.by(() =>
		[level, attribute, typeName, field, group, xAb, official, sort, q.trim()].join('~')
	);
	let lastKey: string | null = null;
	$effect(() => {
		if (lastKey !== null && filterKey !== lastKey) {
			offset = 0;
		}
		lastKey = filterKey;
	});

	// Reload on filter/pagination changes and keep the URL in sync (S1-3).
	// `ready` defers the first load until onMount has applied any URL params,
	// so a deep link never shows a flicker of the unfiltered list.
	//
	// The keyword is deliberately NOT tracked here: typing routes through
	// scheduleSearch (debounced at the input), so keystrokes don't fire a
	// request per character. load() is invoked via untrack() — its
	// synchronous state reads (q, filterKey, offsets) must never subscribe
	// this effect, or every completed load would re-trigger the effect and
	// loop forever (the P4 search flood: hundreds of identical requests).
	let ready = $state(false);
	let reloadPrimed = false;
	$effect(() => {
		if (!ready) return;
		void [level, attribute, typeName, field, group, xAb, official, sort].join('~');
		void offset;
		if (!reloadPrimed) {
			// First run after ready flips: onMount already issued the initial
			// load with the URL params applied — don't duplicate it.
			reloadPrimed = true;
			return;
		}
		untrack(() => void load());
		writeUrl();
	});

	onMount(() => {
		ensureMeta();
		applyParams(new URLSearchParams(window.location.search));
		ready = true; // first load runs through the unified effect (q included)
		void load();
	});

	// ----- accessibility: filter drawer focus management (UI-P1-2) -----
	// Close on Escape, trap focus inside the dialog, and restore focus to the
	// trigger button on close so keyboard users don't lose their place.
	function closeFilters() {
		showFilters = false;
	}

	function onDrawerKeydown(e: KeyboardEvent) {
		if (e.key === 'Escape') {
			e.preventDefault();
			closeFilters();
			return;
		}
		if (e.key !== 'Tab') return;
		// focus trap: wrap Tab / Shift+Tab within the drawer
		const drawer = e.currentTarget as HTMLElement;
		const focusables = drawer.querySelectorAll<HTMLElement>(
			'button, [href], select, input, textarea, [tabindex]:not([tabindex="-1"])'
		);
		if (focusables.length === 0) return;
		const first = focusables[0];
		const last = focusables[focusables.length - 1];
		const active = document.activeElement;
		if (e.shiftKey && active === first) {
			e.preventDefault();
			last.focus();
		} else if (!e.shiftKey && active === last) {
			e.preventDefault();
			first.focus();
		}
	}

	$effect(() => {
		if (showFilters) {
			// focus the first filter control inside the freshly-mounted drawer;
			// run on the next tick so the drawer's DOM is fully mounted
			const tick = requestAnimationFrame(() => {
				const first = document.querySelector('.filter-drawer select') as HTMLElement | null;
				first?.focus();
			});
			return () => cancelAnimationFrame(tick);
		} else {
			// restore focus to the trigger on close
			const trigger = document.querySelector('.btn-filter-mobile') as HTMLElement | null;
			trigger?.focus();
		}
	});
</script>

<svelte:head>
	<title>DigiDex · 数码宝贝全图鉴</title>
</svelte:head>

{#if error && !loading}
	<ErrorState message={error} retry={() => { error = null; load(); }} />
{/if}

<div class="hero fade-in hero-compact" class:shrunk={activeFilters.length > 0 || searchMode}>
	<h1 class="hero-title">数码宝贝全图鉴</h1>
	<p class="hero-sub">
		三语言 Canonical 数据库 · {metaState.meta?.counts.total ?? '—'} 只收录
		{#if metaState.meta}
			<span class="faint">（官方 {metaState.meta.counts.official} · 扩展 {metaState.meta.counts.extended}）</span>
		{/if}
	</p>

	<div class="search-wrap">
		<input
			class="input search-input"
			placeholder="搜索：亚古兽 / Agumon / アグモン / 战暴 / War Greymon…"
			value={q}
			oninput={(e) => onSearchInput((e.target as HTMLInputElement).value)}
			aria-label="搜索数码兽"
		/>
		{#if q}
			<button class="search-clear" aria-label="清除搜索" onclick={clearSearch}>×</button>
		{/if}
	</div>
	{#if searchMode}
		<span class="search-mode" role="status">搜索模式</span>
	{/if}

	<button
		class="btn btn-filter-mobile"
		aria-label="打开筛选面板"
		aria-haspopup="dialog"
		onclick={() => (showFilters = true)}
	>
		筛选{activeFilters.length > 0 ? `（${activeFilters.length}）` : ''}
	</button>

	<div class="official-toggle" role="group" aria-label="图鉴范围">
		{#each [
			{ v: 'all', l: '全部' },
			{ v: 'official', l: '官方图鉴' },
			{ v: 'extended', l: '扩展图鉴' }
		] as opt}
			<button
				class="btn {official === opt.v ? 'active' : ''}"
				onclick={() => (official = opt.v as typeof official)}>{opt.l}</button>
		{/each}
	</div>

	<div class="chips level-tabs" role="tablist" aria-label="等级筛选">
		{#each levelTabs as tab}
			<button
				class="chip {level === tab.value ? 'active' : ''}"
				role="tab"
				aria-selected={level === tab.value}
				onclick={() => (level = tab.value)}>{tab.label}</button>
		{/each}
	</div>
</div>

<div class="filters filters-sticky" aria-label="筛选器">
		<FilterControls bind:attribute bind:typeName bind:field bind:group bind:xAb bind:sort />
		<button class="btn" onclick={resetFilters}>重置筛选</button>
	</div>

{#if activeFilters.length > 0}
	<div class="active-filters" aria-label="当前筛选条件">
		<span class="af-label mono">当前筛选</span>
		{#each activeFilters as af}
			<button class="af-chip" onclick={() => clearFilter(af.key)} title={`清除 ${af.label}`}>{af.label} <span class="af-x" aria-hidden="true">×</span></button>
		{/each}
		<button class="af-clear" onclick={resetFilters}>清除全部</button>
	</div>
{/if}

{#if showFilters}
	<div class="drawer-overlay" onclick={closeFilters} aria-hidden="true"></div>
	<div class="filter-drawer" role="dialog" aria-modal="true" aria-label="筛选" tabindex="-1" onkeydown={onDrawerKeydown}>
		<div class="drawer-head">
			<span class="mono">筛选 FILTERS</span>
			<button class="btn" onclick={closeFilters}>完成</button>
		</div>
		<div class="drawer-body">
			<FilterControls bind:attribute bind:typeName bind:field bind:group bind:xAb bind:sort />
			<button class="btn" onclick={resetFilters}>重置筛选</button>
		</div>
	</div>
{/if}

{#if !error && !(loading && items.length === 0)}
	<div class="result-count mono">
		共 {total} 只
		{#if searchMode && q}<span class="faint">（搜索 “{q}”）</span>{/if}
	</div>
{/if}

{#if loading && items.length === 0}
	<SkeletonGrid count={12} />
{:else if items.length === 0 && !error}
	<EmptyState
		title="没有找到匹配的数码兽"
		message="换个搜索词或减少筛选条件试试。"
		ctaLabel="查看全部图鉴"
	/>
	{#if level || attribute || typeName || field || group || xAb !== null || official !== 'all'}
		<div class="clear-empty">
			<button class="btn" onclick={resetFilters}>清除全部筛选</button>
		</div>
	{/if}
{:else}
	<div class="grid fade-in">
		{#each items as item}
			<DigimonCard {item} />
		{/each}
	</div>

	{#if total > PAGE}
		<div class="pager">
			<button class="btn" disabled={offset === 0} onclick={() => (offset = Math.max(0, offset - PAGE))}>← 上一页</button>
			<span class="mono faint">
				{Math.floor(offset / PAGE) + 1} / {Math.ceil(total / PAGE)}
			</span>
			<button class="btn" disabled={offset + PAGE >= total} onclick={() => (offset += PAGE)}>下一页 →</button>
		</div>
	{/if}
{/if}

<style>
	.hero {
		padding: 26px 0 8px;
	}
	/* P4 compact hero: shrink vertical rhythm so the first card row is
	   visible at 1366x768 without scrolling (verified by viewport shots). */
	.hero-compact {
		padding: 14px 0 4px;
	}
	.hero-compact .hero-title {
		font-size: 22px;
	}
	.hero-compact .hero-sub {
		margin: 2px 0 10px;
	}
	/* P4 sticky filter bar: stays reachable while scrolling the grid. */
	.filters-sticky {
		position: sticky;
		top: 64px;
		z-index: 30;
	}
	/* hero shrink on filter/search: the filter bar is sticky, so the title
	   block collapsing is what actually returns first-row space at 768px */
	.hero-compact.shrunk .hero-title {
		font-size: 17px;
	}
	.hero-compact.shrunk .hero-sub {
		display: none;
	}
	.hero-title {
		font-size: 28px;
		margin: 0;
		letter-spacing: 1px;
	}
	.hero-sub {
		color: var(--text-dim);
		margin: 4px 0 18px;
		font-size: 14px;
	}
	.search-wrap {
		position: relative;
		max-width: 640px;
	}
	.search-input {
		width: 100%;
		font-size: 16px;
		padding: 12px 16px;
		padding-right: 64px;
		border-radius: var(--radius);
	}
	.search-clear {
		position: absolute;
		right: 12px;
		top: 50%;
		transform: translateY(-50%);
		width: 28px;
		height: 28px;
		display: grid;
		place-items: center;
		border: none;
		border-radius: 50%;
		background: var(--surface-2);
		color: var(--text-dim);
		font-size: 18px;
		line-height: 1;
		transition: color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease);
	}
	.search-clear:hover {
		color: var(--accent);
		background: var(--surface-3);
	}
	.search-mode {
		display: inline-block;
		margin: 6px 0 0 2px;
		font-family: var(--mono);
		font-size: 11px;
		color: var(--accent);
		background: var(--accent-soft);
		padding: 2px 8px;
		border-radius: 999px;
	}
	.official-toggle {
		display: flex;
		gap: 8px;
		margin: 14px 0;
	}
	.level-tabs {
		margin-bottom: 4px;
	}
	.filters {
		display: flex;
		flex-wrap: wrap;
		gap: 12px;
		align-items: flex-end;
		margin: 10px 0 16px;
		padding: 14px;
		background: var(--surface);
		border: 1px solid var(--border);
		border-radius: var(--radius);
	}
	.result-count {
		margin: 14px 0 10px;
		color: var(--text-dim);
		font-size: 13px;
	}
	.clear-empty {
		display: flex;
		justify-content: center;
		margin-top: 10px;
	}

	/* mobile filter entry — hidden on desktop, shown under 768px */
	.btn-filter-mobile {
		display: none;
		margin: 10px 0 6px;
	}

	/* active filter conditions as removable chips (UI-P0-2) */
	.active-filters {
		display: flex;
		flex-wrap: wrap;
		align-items: center;
		gap: 6px;
		margin: 8px 0 4px;
	}
	.af-label {
		font-size: 11px;
		letter-spacing: 1px;
		color: var(--text-faint);
		margin-right: 2px;
	}
	.af-chip {
		display: inline-flex;
		align-items: center;
		gap: 4px;
		border: 1px solid var(--border-strong);
		background: var(--surface-2);
		color: var(--text-dim);
		border-radius: 999px;
		padding: 3px 8px 3px 10px;
		font-size: 12px;
		transition: border-color var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease);
	}
	.af-chip:hover {
		border-color: var(--warning);
		color: var(--warning);
	}
	.af-x {
		font-family: var(--mono);
		font-size: 13px;
		line-height: 1;
	}
	.af-clear {
		border: none;
		background: none;
		color: var(--text-faint);
		font-size: 12px;
		text-decoration: underline;
		text-underline-offset: 3px;
		padding: 3px 6px;
	}
	.af-clear:hover {
		color: var(--danger);
	}

	/* mobile filter bottom-sheet (UI-P0-2) */
	.drawer-overlay {
		position: fixed;
		inset: 0;
		z-index: 90;
		background: rgba(5, 8, 16, 0.6);
		backdrop-filter: blur(2px);
	}
	.filter-drawer {
		position: fixed;
		left: 0;
		right: 0;
		bottom: 0;
		z-index: 95;
		max-height: 82vh;
		overflow-y: auto;
		background: var(--surface);
		border-top: 1px solid var(--border-strong);
		border-radius: var(--radius-lg) var(--radius-lg) 0 0;
		padding: 0 18px 20px;
		box-shadow: 0 -8px 32px rgba(0, 0, 0, 0.5);
	}
	.drawer-head {
		position: sticky;
		top: 0;
		display: flex;
		align-items: center;
		justify-content: space-between;
		padding: 14px 0 10px;
		background: var(--surface);
		border-bottom: 1px solid var(--border);
		margin-bottom: 12px;
		font-size: 12px;
		letter-spacing: 2px;
		color: var(--text-faint);
	}
	.drawer-body {
		display: flex;
		flex-direction: column;
		gap: 12px;
	}

	@media (max-width: 767px) {
		.filters {
			display: none;
		}
		.btn-filter-mobile {
			display: inline-flex;
		}
	}
</style>
