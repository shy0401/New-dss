import type { EChartsOption } from 'echarts';
import { CHART_DARK, DARK_TOKENS, FONT_STACK, POPOVER_SHADOW, TOKENS } from '../theme/palette';

/**
 * 차트 규칙 (DESIGN.md 5): 격자선 --line, 축 글자 12px --ink-3, 주 계열 1.5px.
 * 근거 유형은 선 모양으로: 실측·계산 실선, 추정 점선(4 3), 시나리오 짧은 점선(1 3).
 * 결측 월은 선을 끊고(connectNulls: false) 그 구간에 옅은 해치 띠 + "자료 없음".
 */
export const SERIES = { electricity: TOKENS['series-electricity'], gas: TOKENS['series-gas'], temperature: TOKENS.primary, neutral: TOKENS['ink-2'] };
export type LineStyleKind = 'solid' | 'estimated' | 'scenario';
const DASH: Record<LineStyleKind, 'solid' | number[]> = { solid: 'solid', estimated: [4, 3], scenario: [1, 3] };

export type ChartTheme = 'light' | 'dark';
const HEX = /^#[0-9a-f]{6}$/i;
const isPlain = (value: unknown): value is Record<string, unknown> => !!value && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype;

/**
 * 그림 옵션을 화면 테마에 맞춘다 (DESIGN.md 4.7). 옵션은 밝은 테마 색(TOKENS)으로 짓고, 어두운 테마에서는 Chart가 그리기 직전에
 * 이 함수로 바탕 · 글자 · 선 · 계열 색을 어두운 바탕용으로 바꾼다(theme/palette.ts의 CHART_DARK). 값 · 축 · 문구는 건드리지 않는다.
 * 결측 해치(canvas 무늬)는 그 테마의 무늬로 다시 만든다. 표에 없는 색(용도지역 등 자료의 색)은 그대로 둔다.
 */
export function themedOption<T>(option: T, theme: ChartTheme): T {
  if (theme !== 'dark') return option;
  const walk = (value: unknown): unknown => {
    if (typeof value === 'string') return HEX.test(value) ? CHART_DARK[value.toUpperCase()] ?? value : value;
    if (Array.isArray(value)) return value.map(walk);
    if (isPlain(value)) {
      if (value.repeat === 'repeat' && 'image' in value) return hatchFill('dark');
      return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, walk(item)]));
    }
    return value;   // 함수(formatter) · 숫자 · DOM 요소는 그대로
  };
  return walk(option) as T;
}

/** ECharts가 스스로 고르는 글자 · 선 색(옵션에 색을 적지 않은 곳)의 기본값. 어두운 테마에서만 넘긴다. */
export function chartDefaults(theme: ChartTheme): Record<string, unknown> | undefined {
  if (theme !== 'dark') return undefined;
  const text = { color: DARK_TOKENS['ink-2'] };
  const axis = { axisLine: { lineStyle: { color: DARK_TOKENS['line-strong'] } }, axisLabel: text, nameTextStyle: text, splitLine: { lineStyle: { color: DARK_TOKENS.line } } };
  const label = { label: text };
  return { textStyle: text, title: { textStyle: { color: DARK_TOKENS.ink } }, legend: { textStyle: text }, categoryAxis: axis, valueAxis: axis, timeAxis: axis, logAxis: axis, bar: label, line: label, pie: label, scatter: label };
}

export function baseChart(overrides: EChartsOption = {}): EChartsOption {
  return {
    textStyle: { fontFamily: FONT_STACK, color: TOKENS['ink-2'] },
    animation: false,
    grid: { left: 64, right: 20, top: 40, bottom: 30, containLabel: false },
    // 범례 표시가 보이도록 14×2 → 16×6 (사용성 검토 F7: 2px 막대는 화면에서 색을 알아볼 수 없었다)
    legend: { top: 0, right: 0, icon: 'roundRect', itemWidth: 16, itemHeight: 6, textStyle: { color: TOKENS['ink-2'], fontSize: 12 } },
    tooltip: { trigger: 'axis', axisPointer: { type: 'line', lineStyle: { color: TOKENS['line-strong'] } }, backgroundColor: TOKENS.surface, borderColor: TOKENS.line, borderWidth: 1, padding: [6, 10], textStyle: { color: TOKENS.ink, fontSize: 12 }, extraCssText: `border-radius:2px;box-shadow:${POPOVER_SHADOW};` },
    xAxis: { type: 'category', axisLine: { lineStyle: { color: TOKENS['line-strong'] } }, axisTick: { show: false }, axisLabel: { color: TOKENS['ink-3'], fontSize: 12 } },
    yAxis: { type: 'value', nameTextStyle: { color: TOKENS['ink-3'], fontSize: 12, align: 'right' }, splitLine: { lineStyle: { color: TOKENS.line } }, axisLabel: { color: TOKENS['ink-3'], fontSize: 12 } },
    ...overrides,
  };
}

export function lineSeries(name: string, data: Array<number | null>, color: string, kind: LineStyleKind = 'solid') {
  return { name, type: 'line' as const, data, smooth: false, symbol: 'circle', symbolSize: 6, showSymbol: true, connectNulls: false, lineStyle: { width: 1.5, color, type: DASH[kind] }, itemStyle: { color, borderColor: TOKENS.surface, borderWidth: 1 } };
}

/** ECharts pattern fill for missing bands (browser canvas); falls back to the flat missing background. */
export function hatchFill(theme: ChartTheme = 'light'): string | { image: HTMLCanvasElement; repeat: 'repeat' } {
  const bg = theme === 'dark' ? DARK_TOKENS['prov-missing-bg'] : TOKENS['prov-missing-bg'];
  if (typeof document === 'undefined') return bg;
  const canvas = document.createElement('canvas');
  const size = 8; canvas.width = size; canvas.height = size;
  const ctx = canvas.getContext?.('2d');
  if (!ctx) return bg;
  ctx.fillStyle = bg; ctx.fillRect(0, 0, size, size);
  ctx.strokeStyle = theme === 'dark' ? DARK_TOKENS.hatch : TOKENS.hatch; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, size); ctx.lineTo(size, 0); ctx.moveTo(-2, 2); ctx.lineTo(2, -2); ctx.moveTo(size - 2, size + 2); ctx.lineTo(size + 2, size - 2); ctx.stroke();
  return { image: canvas, repeat: 'repeat' };
}

/** Category indices where every series is missing, merged into runs (for the hatch band). */
export function missingRuns(series: Array<Array<number | null | undefined>>, length: number): Array<[number, number]> {
  const runs: Array<[number, number]> = [];
  for (let i = 0; i < length; i++) {
    const missing = series.every((values) => values[i] === null || values[i] === undefined);
    if (!missing) continue;
    const last = runs[runs.length - 1];
    if (last && last[1] === i - 1) last[1] = i; else runs.push([i, i]);
  }
  return runs;
}

/** markArea for missing months: pale hatch band labelled "자료 없음" (not drawn as zero). */
export function missingBands(categories: string[], series: Array<Array<number | null | undefined>>) {
  const runs = missingRuns(series, categories.length);
  if (!runs.length) return undefined;
  return hatchBands(runs.map(([a, b]) => [categories[a], categories[b], '자료 없음']));
}

/** Hatch bands over category ranges, each with its own label ([from, to, label]). */
export function hatchBands(ranges: Array<[string, string, string]>) {
  if (!ranges.length) return undefined;
  return {
    silent: true,
    itemStyle: { color: hatchFill() as never, opacity: 1 },
    label: { show: true, position: 'insideTop' as const, color: TOKENS['ink-2'], fontSize: 12, backgroundColor: TOKENS['prov-missing-bg'], padding: [1, 3], formatter: (p: { name?: string }) => p.name ?? '' },
    data: ranges.map(([a, b, name]) => [{ xAxis: a, name }, { xAxis: b }]) as never,
  };
}

export const compactAxis = (value: number) => (Math.abs(value) >= 1e8 ? `${value / 1e8}억` : Math.abs(value) >= 1e4 ? `${value / 1e4}만` : String(value));

/** Twelve calendar months of a year, with values looked up by use_ym (YYYYMM); absent months stay null. */
export function monthsOf(year: number, rows: Array<Record<string, unknown>>, key: string): Array<number | null> {
  const byMonth = new Map(rows.map((row) => [String(row.use_ym ?? '').replace('-', ''), row[key]]));
  return Array.from({ length: 12 }, (_, i) => { const value = byMonth.get(`${year}${String(i + 1).padStart(2, '0')}`); return typeof value === 'number' && Number.isFinite(value) ? value : null; });
}
export const MONTH_LABELS = Array.from({ length: 12 }, (_, i) => `${i + 1}월`);
