<script lang="ts">
	import { levelLabel } from './Badges.svelte';
	import { api } from '$lib/api/client';
	import type { EvolutionGraph } from '$lib/api/types';

	interface Props {
		graph: EvolutionGraph;
		centerId: number;
	}
	let { graph, centerId }: Props = $props();

	// ----- layout -----
	const NODE_W = 96;
	const NODE_H = 92;

	let layout = $derived(buildLayout(graph, centerId));
	let width = $derived(layout.maxW);
	let height = $derived(layout.maxH);
	let positions = $derived(layout.positions);

	// ----- pan / zoom -----
	const MIN_SCALE = 0.1;
	const MAX_SCALE = 3;
	let scale = $state(1);
	let panX = $state(0);
	let panY = $state(0);
	let dragging = $state(false);
	let userAdjusted = $state(false);
	let lastX = 0;
	let lastY = 0;
	// nodes whose image failed to load -> fall back to the "?" placeholder
	// instead of leaving an empty box in the graph.
	let failedImages = $state<Record<string, boolean>>({});
	$effect(() => {
		void graph;
		failedImages = {};
	});

	function zoomAt(mx: number, my: number, factor: number) {
		const ns = Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale * factor));
		// keep the point under the cursor stationary
		panX = mx - (mx - panX) * (ns / scale);
		panY = my - (my - panY) * (ns / scale);
		scale = ns;
	}

	function onWheel(e: WheelEvent) {
		e.preventDefault();
		const el = e.currentTarget as HTMLElement;
		const rect = el.getBoundingClientRect();
		const factor = e.deltaY < 0 ? 1.12 : 0.89;
		userAdjusted = true;
		zoomAt(e.clientX - rect.left, e.clientY - rect.top, factor);
	}

	function onPointerDown(e: PointerEvent) {
		dragging = true;
		userAdjusted = true;
		lastX = e.clientX;
		lastY = e.clientY;
		(e.currentTarget as HTMLElement).setPointerCapture(e.pointerId);
	}

	function onPointerMove(e: PointerEvent) {
		if (!dragging) return;
		panX += e.clientX - lastX;
		panY += e.clientY - lastY;
		lastX = e.clientX;
		lastY = e.clientY;
	}

	function onPointerUp() {
		dragging = false;
	}

	function zoomBy(factor: number) {
		const el = containerEl;
		if (!el) return;
		const rect = el.getBoundingClientRect();
		userAdjusted = true;
		zoomAt(rect.width / 2, rect.height / 2, factor);
	}

	function resetView() {
		userAdjusted = false;
		fitToView();
	}

	// P4 fit-to-view / D3: scale the whole layout into the bounded graph
	// viewport (capped at 1:1 so small graphs are never upscaled blurry) and
	// center it. The viewport has a fixed max height (see CSS) — the SVG never
	// expands the page. Runs on mount and whenever the graph grows; a container
	// resize refits unless the user has panned/zoomed.
	let containerEl = $state<HTMLElement | null>(null);
	function fitToView() {
		const el = containerEl;
		if (!el || width <= 0 || height <= 0) return;
		const rect = el.getBoundingClientRect();
		if (rect.width <= 0 || rect.height <= 0) return;
		const fit = Math.min(1, rect.width / width, rect.height / height);
		scale = Math.max(MIN_SCALE, fit);
		panX = (rect.width - width * scale) / 2;
		panY = (rect.height - height * scale) / 2;
	}
	$effect(() => {
		void graph;
		void containerEl;
		const raf = requestAnimationFrame(fitToView);
		return () => cancelAnimationFrame(raf);
	});
	$effect(() => {
		const el = containerEl;
		if (!el || typeof ResizeObserver === 'undefined') return;
		const ro = new ResizeObserver(() => {
			if (!userAdjusted) fitToView();
		});
		ro.observe(el);
		return () => ro.disconnect();
	});

	// Keyboard panning (UI-P1-2): the graph is focusable and arrow keys move the
	// view — keyboard users aren't stuck with a mouse-only wheel/pan. +/- zoom.
	function onKeydown(e: KeyboardEvent) {
		const step = 40;
		if (e.key === 'ArrowLeft') { panX += step; userAdjusted = true; e.preventDefault(); }
		else if (e.key === 'ArrowRight') { panX -= step; userAdjusted = true; e.preventDefault(); }
		else if (e.key === 'ArrowUp') { panY += step; userAdjusted = true; e.preventDefault(); }
		else if (e.key === 'ArrowDown') { panY -= step; userAdjusted = true; e.preventDefault(); }
		else if (e.key === '+' || e.key === '=') { zoomBy(1.2); e.preventDefault(); }
		else if (e.key === '-' || e.key === '_') { zoomBy(0.83); e.preventDefault(); }
		else if (e.key === '0') { resetView(); e.preventDefault(); }
	}

	function imageFailed(id: number) {
		failedImages = { ...failedImages, [String(id)]: true };
	}

	// SVG <image> error events do not bubble and SVGImageElement has no
	// universal `onerror` property — attach the listener directly so a missing
	// / blocked image reliably flips the node to the "?" fallback.
	function trackImage(el: Element, id: number) {
		const img = el as SVGImageElement;
		const onError = () => imageFailed(id);
		img.addEventListener('error', onError);
		return {
			destroy() {
				img.removeEventListener('error', onError);
			}
		};
	}
</script>

<!-- The whole graph is single-focusable pan/zoom surface (role="application" +
     tabindex=0); the warnings are inherent to an applet-style control. -->
<!-- svelte-ignore a11y_no_noninteractive_tabindex, a11y_no_noninteractive_element_interactions -->
<div
	bind:this={containerEl}
	class="evo-graph"
	class:dragging
	tabindex="0"
	role="application"
	aria-label="进化图谱（滚轮缩放，拖拽平移；聚焦后用方向键平移，+/- 缩放，0 复位）"
	onwheel={onWheel}
	onpointerdown={onPointerDown}
	onpointermove={onPointerMove}
	onpointerup={onPointerUp}
	onpointerleave={onPointerUp}
	onkeydown={onKeydown}
>
	<svg
		width={width}
		height={height}
		viewBox={`0 0 ${width} ${height}`}
		style="transform: translate({panX}px, {panY}px) scale({scale}); transform-origin: 0 0;"
	>
		{#each graph.edges as e}
			{@const a = positions[String(e.from)]}
			{@const b = positions[String(e.to)]}
			{#if a && b}
				<path
					d={edgePath(a, b)}
					fill="none"
					stroke={e.is_primary_line ? 'var(--accent)' : '#2e4377'}
					stroke-width={e.is_primary_line ? 2 : 1}
					class="edge"
					marker-end="url(#arrow)"
				/>
			{/if}
		{/each}
		<defs>
			<marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="3" orient="auto">
				<path d="M0,0 L0,6 L7,3 z" fill="#35d0ff" />
			</marker>
		</defs>
		{#each Object.entries(positions) as [id, p]}
			{@const node = graph.nodes[id]}
			<g class="node" transform={`translate(${p.x}, ${p.y})`}>
				<a href={`/digimon/${node.canonical_slug}`}>
					<title>{node.name_zh_cn ?? ''}{node.name_en} · {levelLabel(node.level ?? 'unknown')} · {node.canonical_slug}</title>
					<rect x="0" y="0" width={NODE_W} height={NODE_H} rx="8" class="node-bg"
						class:center={Number(id) === centerId} />
					{#if node.main_image && !failedImages[id]}
						<image
							use:trackImage={node.id}
							href={api.thumbUrl(node.id)}
							x={NODE_W / 2 - 26}
							y="4"
							width="52"
							height="52"
							preserveAspectRatio="xMidYMid meet"
						/>
					{:else}
						<text x={NODE_W / 2} y="34" text-anchor="middle" class="node-fallback">?</text>
					{/if}
					<text x={NODE_W / 2} y={NODE_H - 8} text-anchor="middle" class="node-name">
						{node.name_zh_cn ?? node.name_en ?? node.canonical_slug}
					</text>
					<text x="6" y="10" class="node-level">{levelLabel(node.level ?? 'unknown')}</text>
				</a>
			</g>
		{/each}
	</svg>

	<div class="zoom-controls" aria-label="图谱缩放">
		<button class="btn zoom-btn" onclick={() => zoomBy(1.2)} aria-label="放大">＋</button>
		<button class="btn zoom-btn" onclick={() => zoomBy(0.83)} aria-label="缩小">−</button>
		<button class="btn zoom-btn" onclick={resetView} aria-label="重置视图">⟲</button>
	</div>
	<span class="zoom-hint mono faint">滚轮缩放 · 拖拽平移 · 方向键平移 · +/- 缩放 · 点击节点进入详情</span>
</div>

<style>
	.evo-graph {
		position: relative;
		/* D3: a bounded viewport — the SVG is panned/zoomed inside it and can
		   never stretch the page to tens of thousands of pixels tall. */
		height: clamp(340px, 60vh, 620px);
		overflow: hidden;
		cursor: grab;
		touch-action: pan-y;
		border: 1px solid var(--border);
		border-radius: var(--radius);
		background:
			radial-gradient(circle at 20% 10%, rgba(53, 208, 255, 0.05), transparent 40%),
			radial-gradient(circle at 90% 90%, rgba(255, 200, 87, 0.05), transparent 40%);
		user-select: none;
	}
	.evo-graph svg {
		position: absolute;
		left: 0;
		top: 0;
		max-width: none;
	}
	.evo-graph.dragging {
		cursor: grabbing;
	}
	.evo-graph:focus-visible {
		outline: 2px solid var(--accent);
		outline-offset: 2px;
	}
	.zoom-controls {
		position: absolute;
		top: 10px;
		right: 10px;
		display: flex;
		gap: 6px;
	}
	.zoom-btn {
		width: 30px;
		height: 30px;
		padding: 0;
		justify-content: center;
		font-size: 15px;
		background: rgba(15, 21, 38, 0.85);
		backdrop-filter: blur(4px);
	}
	.zoom-hint {
		position: absolute;
		bottom: 8px;
		left: 12px;
		font-size: 11px;
		pointer-events: none;
		background: rgba(10, 14, 26, 0.7);
		padding: 2px 6px;
		border-radius: 4px;
	}
	:global(.node-bg) {
		fill: #16203a;
		stroke: #2e4377;
	}
	:global(.node-bg.center) {
		stroke: #35d0ff;
	}
	:global(.node-name) {
		fill: #e9edf7;
		font-size: 11px;
		font-family: var(--sans);
		pointer-events: none;
	}
	:global(.node-fallback) {
		fill: #66708c;
		font-size: 20px;
	}
	:global(.node-level) {
		fill: #66708c;
		font-size: 8.5px;
		font-family: var(--mono);
		pointer-events: none;
	}
	:global(.edge) {
		transition: stroke 0.15s;
	}
</style>

<script module lang="ts">
	export function edgePath(a: { x: number; y: number; cx: number; cy: number }, b: { x: number; y: number; cx: number; cy: number }) {
		const x1 = a.cx;
		const y1 = a.cy;
		const x2 = b.cx;
		const y2 = b.cy;
		const dx = Math.abs(x2 - x1) / 2;
		return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
	}

	export function buildLayout(graph: EvolutionGraph, centerId: number) {
		const NODE_W = 96;
		const NODE_H = 92;
		const INNER_X = 18; // gap between nodes inside one layer band
		const INNER_Y = 16;
		const LAYER_GAP = 56; // gap between BFS layer bands
		const TARGET_ASPECT = 2.2; // preferred band width:height ratio

		// BFS undirected from the center to assign layers
		const layerOf = new Map<number, number>();
		layerOf.set(centerId, 0);
		const adj = new Map<number, number[]>();
		for (const e of graph.edges) {
			adj.set(e.from, [...(adj.get(e.from) ?? []), e.to]);
			adj.set(e.to, [...(adj.get(e.to) ?? []), e.from]);
		}
		const queue = [centerId];
		let qi = 0;
		while (qi < queue.length) {
			const u = queue[qi++];
			const ul = layerOf.get(u)!;
			for (const v of adj.get(u) ?? []) {
				if (!layerOf.has(v) && graph.nodes[String(v)]) {
					layerOf.set(v, ul + 1);
					queue.push(v);
				}
			}
		}
		const layers = new Map<number, number[]>();
		for (const [id, layer] of layerOf) {
			if (id === centerId) continue;
			layers.set(layer, [...(layers.get(layer) ?? []), id]);
		}
		for (const [k, v] of layers) layers.set(k, v.sort((a, b) => a - b));
		const maxLayer = Math.max(0, ...layerOf.values());

		// D3: each layer becomes a wrapped grid band instead of one huge
		// vertical column (a 108-node layer used to be ~12,000 px tall). Rows
		// target the viewport's landscape aspect so fit-to-view stays legible.
		const bands: { ids: number[]; rows: number; cols: number; w: number; h: number }[] = [];
		for (let layer = 1; layer <= maxLayer; layer++) {
			const ids = layers.get(layer) ?? [];
			if (!ids.length) continue;
			const rows = Math.max(1, Math.ceil(Math.sqrt(ids.length / TARGET_ASPECT)));
			const cols = Math.ceil(ids.length / rows);
			const w = cols * NODE_W + (cols - 1) * INNER_X;
			const h = rows * NODE_H + (rows - 1) * INNER_Y;
			bands.push({ ids, rows, cols, w, h });
		}
		const maxH = Math.max(NODE_H, ...bands.map((b) => b.h));
		const bandWidth = bands.reduce((sum, b) => sum + b.w, 0) + Math.max(0, bands.length - 1) * LAYER_GAP;
		const maxW = NODE_W + (bands.length ? LAYER_GAP + bandWidth : 0);

		const positions: Record<string, { x: number; y: number; cx: number; cy: number }> = {};
		positions[String(centerId)] = {
			x: 0,
			y: (maxH - NODE_H) / 2,
			cx: NODE_W / 2,
			cy: maxH / 2
		};
		let cursorX = NODE_W + LAYER_GAP;
		for (const band of bands) {
			const offsetY = (maxH - band.h) / 2;
			band.ids.forEach((id, i) => {
				const col = i % band.cols;
				const row = Math.floor(i / band.cols);
				const x = cursorX + col * (NODE_W + INNER_X);
				const y = offsetY + row * (NODE_H + INNER_Y);
				positions[String(id)] = { x, y, cx: x + NODE_W / 2, cy: y + NODE_H / 2 };
			});
			cursorX += band.w + LAYER_GAP;
		}
		return { positions, maxW, maxH };
	}
</script>
