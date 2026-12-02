import { describe, expect, it } from 'vitest';
import css from '../styles/tokens.css?raw';
import themesCss from '../styles/themes.css?raw';
import { CHART_DARK, DARK_TOKENS, GAIN_RAMP, LOAD_RAMP, SEQ_RAMP, TOKENS, USE_GROUP_COLOR, ZONE_GROUP_COLOR, zoneToken } from './palette';

const cssTokens = Object.fromEntries([...css.matchAll(/--([a-z0-9-]+):\s*(#[0-9a-fA-F]{3,8})\b/g)].map((m) => [m[1], m[2].toUpperCase()]));

function luminance(hex: string) {
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255).map((c) => (c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
function contrast(a: string, b: string) { const [x, y] = [luminance(a), luminance(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); }

describe('palette.ts ↔ tokens.css', () => {
  it('색 토큰의 키와 값이 두 파일에서 같다', () => {
    const palette = Object.fromEntries(Object.entries(TOKENS).map(([k, v]) => [k, v.toUpperCase()]));
    expect(Object.keys(cssTokens).length).toBeGreaterThan(80);
    expect(palette).toEqual(cssTokens);
  });

  it('DESIGN.md 2.1·2.3의 핵심 값을 그대로 쓴다', () => {
    expect(TOKENS.canvas).toBe('#F3F3EE');
    expect(TOKENS['nav-bg']).toBe('#1F3A33');
    expect(TOKENS['prov-estimated']).toBe('#7A5418');
    expect(TOKENS.hatch).toBe('#CFCBBF');
    expect(LOAD_RAMP).toEqual(['#F1EAD9', '#E2C58F', '#CC9350', '#A65B2B', '#6A2E17']);
    expect(GAIN_RAMP.at(-1)).toBe('#2C6343');
  });

  it('순차 램프는 밝은 색에서 어두운 색으로 단조 감소한다', () => {
    for (const ramp of [LOAD_RAMP, GAIN_RAMP, SEQ_RAMP]) {
      const values = ramp.map(luminance);
      values.slice(1).forEach((value, i) => expect(value).toBeLessThan(values[i]));
    }
  });

  it('글자 대비 4.5:1 — 캡션(--ink-3)도 도면지·표 머리·결측 바탕 위에서 4.5:1 이상', () => {
    for (const ink of [TOKENS.ink, TOKENS['ink-2'], TOKENS['ink-3']]) expect(contrast(ink, TOKENS.surface)).toBeGreaterThanOrEqual(4.5);
    for (const bg of [TOKENS.canvas, TOKENS['surface-sunk'], TOKENS['prov-missing-bg']]) {
      expect(contrast(TOKENS['ink-2'], bg)).toBeGreaterThanOrEqual(4.5);
      // DESIGN.md 8 (2026-10-21): --ink-3 #5E6761 — 사용성 검토에서 이 바탕 위 캡션(4.04~4.34)이 걸려 어둡게 조정했다.
      expect(contrast(TOKENS['ink-3'], bg)).toBeGreaterThanOrEqual(4.5);
    }
    for (const kind of ['observed', 'computed', 'estimated', 'scenario'] as const) {
      expect(contrast(TOKENS[`prov-${kind}`], TOKENS[`prov-${kind}-bg`])).toBeGreaterThanOrEqual(4.5);
    }
    // 결측 배지 글자는 --ink-2를 쓴다(--prov-missing도 2026-10-21부터 4.5:1 이상).
    expect(contrast(TOKENS['ink-2'], TOKENS['prov-missing-bg'])).toBeGreaterThanOrEqual(4.5);
    for (const [fg, bg] of [['danger', 'danger-bg'], ['warning', 'warning-bg'], ['success', 'success-bg'], ['info', 'info-bg']] as const) {
      expect(contrast(TOKENS[fg], TOKENS[bg])).toBeGreaterThanOrEqual(4.5);
    }
    expect(contrast(TOKENS['nav-ink'], TOKENS['nav-bg'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(TOKENS['nav-ink-2'], TOKENS['nav-bg'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(TOKENS['nav-ink'], TOKENS['nav-active'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(TOKENS['on-primary'], TOKENS.primary)).toBeGreaterThanOrEqual(4.5);
    // 입력 테두리(비텍스트 3:1)는 --ink-3을 쓴다.
    expect(contrast(TOKENS['ink-3'], TOKENS.surface)).toBeGreaterThanOrEqual(3);
  });

  it('용도지역 공식 명칭을 세부 토큰으로, 모르는 이름은 해치(null)로 둔다', () => {
    expect(zoneToken('제2종일반주거지역')).toBe('zone-r2');
    expect(zoneToken('제1종전용주거지역')).toBe('zone-r1e');
    expect(zoneToken('준주거지역')).toBe('zone-rq');
    expect(zoneToken('자연녹지지역')).toBe('zone-gn');
    expect(zoneToken('보전관리지역')).toBe('zone-m');
    expect(zoneToken('')).toBeNull();
    expect(zoneToken('미지정')).toBeNull();
    expect(ZONE_GROUP_COLOR.UNKNOWN).toBeNull();
    expect(USE_GROUP_COLOR.UNKNOWN).toBeNull();
  });
});

describe('어두운 테마 (DARK_TOKENS ↔ themes.css)', () => {
  const block = themesCss.slice(themesCss.indexOf(':root[data-theme="dark"] {'), themesCss.indexOf('}', themesCss.indexOf(':root[data-theme="dark"] {')));
  const dark = Object.fromEntries([...block.matchAll(/--([a-z0-9-]+):\s*(#[0-9a-fA-F]{6})\b/g)].map((m) => [m[1], m[2].toUpperCase()]));
  const D = DARK_TOKENS;

  it('색 토큰의 키와 값이 두 파일에서 같고, 밝은 테마에 있는 키만 덮는다', () => {
    expect(Object.fromEntries(Object.entries(D).map(([k, v]) => [k, v.toUpperCase()]))).toEqual(dark);
    for (const key of Object.keys(D)) expect(TOKENS).toHaveProperty(key);
  });

  it('글자 대비 4.5:1 — 본문 · 보조 · 캡션 글자가 바탕 · 패널 · 표 머리 · 결측 바탕 위에서', () => {
    for (const ink of [D.ink, D['ink-2'], D['ink-3'], D.primary]) {
      for (const bg of [D.canvas, D.surface, D['surface-sunk'], D['prov-missing-bg']]) expect(contrast(ink, bg)).toBeGreaterThanOrEqual(4.5);
    }
    for (const kind of ['observed', 'computed', 'estimated', 'scenario', 'missing'] as const) expect(contrast(D[`prov-${kind}`], D[`prov-${kind}-bg`])).toBeGreaterThanOrEqual(4.5);
    for (const [fg, bg] of [['danger', 'danger-bg'], ['warning', 'warning-bg'], ['success', 'success-bg'], ['info', 'info-bg']] as const) expect(contrast(D[fg], D[bg])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(D['nav-ink'], D['nav-bg'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(D['nav-ink-2'], D['nav-bg'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(D['nav-ink'], D['nav-active'])).toBeGreaterThanOrEqual(4.5);
    expect(contrast(D['on-primary'], D.primary)).toBeGreaterThanOrEqual(4.5);
  });

  it('그림 색 표(CHART_DARK)는 밝은 테마 색을 어두운 패널 위에서 3:1 이상 보이는 색으로 옮긴다(바탕 · 격자선 제외)', () => {
    const ground = new Set<string>([D.surface, D.canvas, D['surface-sunk'], D.line, D['line-strong'], D.hatch, D['prov-missing-bg']]);
    for (const [light, to] of Object.entries(CHART_DARK)) {
      expect(light).toMatch(/^#[0-9A-F]{6}$/);
      if (!ground.has(to)) expect(contrast(to, D.surface)).toBeGreaterThanOrEqual(3);
    }
    expect(CHART_DARK[TOKENS.ink]).toBe(D.ink);
    expect(CHART_DARK[TOKENS.surface]).toBe(D.surface);
  });
});
