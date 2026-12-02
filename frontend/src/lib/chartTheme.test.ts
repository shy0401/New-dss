import { describe, expect, it } from 'vitest';
import { DARK_TOKENS, TOKENS } from '../theme/palette';
import { baseChart, chartDefaults, lineSeries, missingRuns, monthsOf, themedOption } from './chartTheme';

describe('chart rules', () => {
  it('결측 월은 0이 아니라 null로 남기고 선을 잇지 않는다', () => {
    const values = monthsOf(2025, [{ use_ym: '202501', t: 1.2 }, { use_ym: '202503', t: 9 }], 't');
    expect(values).toHaveLength(12);
    expect(values[0]).toBe(1.2);
    expect(values[1]).toBeNull();
    expect(values[11]).toBeNull();
    expect(lineSeries('x', values, TOKENS.ink).connectNulls).toBe(false);
  });
  it('모든 계열이 비는 달을 연속 구간으로 묶어 해치 띠를 만든다', () => {
    expect(missingRuns([[1, null, null, 4, null], [2, null, 3, null, null]], 5)).toEqual([[1, 1], [4, 4]]);
    expect(missingRuns([[null, null, 1]], 3)).toEqual([[0, 1]]);
  });
  it('근거 유형을 선 모양으로 구분한다', () => {
    expect(lineSeries('a', [], TOKENS.ink).lineStyle.type).toBe('solid');
    expect(lineSeries('b', [], TOKENS.ink, 'estimated').lineStyle.type).toEqual([4, 3]);
    expect(lineSeries('c', [], TOKENS.ink, 'scenario').lineStyle.type).toEqual([1, 3]);
  });
});

describe('themedOption (화면 테마에 맞춘 그림)', () => {
  it('밝은 테마에서는 옵션을 그대로 돌려준다', () => {
    const option = baseChart();
    expect(themedOption(option, 'light')).toBe(option);
    expect(chartDefaults('light')).toBeUndefined();
  });

  it('어두운 테마에서는 바탕·글자·선·계열 색만 바꾸고, 값·null·함수·자료의 색은 그대로 둔다', () => {
    const formatter = (v: number) => `${v}`;
    const option = baseChart({ series: [{ ...lineSeries('전력', [1, null, 3], TOKENS['series-electricity']), itemStyle: { color: TOKENS['zone-r2'] } }], yAxis: { axisLabel: { color: TOKENS['ink-3'], formatter } } });
    const dark = themedOption(option, 'dark') as { textStyle: { color: string }; series: Array<{ data: unknown[]; lineStyle: { color: string; width: number }; itemStyle: { color: string } }>; yAxis: { axisLabel: { color: string; formatter: unknown } } };
    expect(dark.textStyle.color).toBe(DARK_TOKENS['ink-2']);
    expect(dark.series[0].lineStyle).toMatchObject({ color: DARK_TOKENS.primary, width: 1.5 });
    expect(dark.series[0].data).toEqual([1, null, 3]);   // 결측은 0이 되지 않는다
    expect(dark.series[0].itemStyle.color).toBe(TOKENS['zone-r2']);   // 용도지역 색은 자료의 색
    expect(dark.yAxis.axisLabel).toMatchObject({ color: DARK_TOKENS['ink-3'], formatter });
    expect((option.textStyle as { color: string }).color).toBe(TOKENS['ink-2']);   // 원래 옵션은 바뀌지 않는다
    expect(chartDefaults('dark')).toMatchObject({ textStyle: { color: DARK_TOKENS['ink-2'] } });
  });
});
