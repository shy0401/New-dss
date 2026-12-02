import type { EChartsOption } from 'echarts';
import { useEffect, useRef } from 'react';
import { useUiPrefs } from '../hooks/useUiPrefs';
import { chartDefaults, themedOption, type ChartTheme } from '../lib/chartTheme';

// ECharts is loaded on first use so it is not part of the initial JavaScript bundle.
export function Chart({ option, height = 300, ariaLabel }: { option: EChartsOption; height?: number; ariaLabel: string }) {
  const ref = useRef<HTMLDivElement>(null);
  // 화면 테마에 맞춰 그린다(DESIGN.md 4.7). 인쇄할 때는 고른 테마와 상관없이 밝은 종이 기준으로 다시 그린다.
  const { theme } = useUiPrefs();
  useEffect(() => {
    let disposed = false;
    let cleanup = () => {};
    void import('echarts').then((echarts) => {
      if (disposed || !ref.current) return;
      const node = ref.current;
      let chart = echarts.init(node, chartDefaults(theme), { renderer: 'canvas' });
      chart.setOption(themedOption(option, theme));
      const redraw = (next: ChartTheme) => {
        chart.dispose();
        chart = echarts.init(node, chartDefaults(next), { renderer: 'canvas' });
        chart.setOption(themedOption(option, next));
        chart.getZr().flush();   // 인쇄 미리보기는 다음 프레임을 기다리지 않는다
      };
      const beforePrint = () => { if (theme === 'dark') redraw('light'); };
      const afterPrint = () => { if (theme === 'dark') redraw('dark'); };
      const print = typeof window.matchMedia === 'function' ? window.matchMedia('print') : null;
      const onPrintQuery = (event: MediaQueryListEvent) => (event.matches ? beforePrint() : afterPrint());
      window.addEventListener('beforeprint', beforePrint);
      window.addEventListener('afterprint', afterPrint);
      print?.addEventListener?.('change', onPrintQuery);
      const observer = new ResizeObserver(() => chart.resize());
      observer.observe(node);
      cleanup = () => {
        observer.disconnect();
        window.removeEventListener('beforeprint', beforePrint);
        window.removeEventListener('afterprint', afterPrint);
        print?.removeEventListener?.('change', onPrintQuery);
        chart.dispose();
      };
    });
    return () => { disposed = true; cleanup(); };
  }, [option, theme]);
  return <div ref={ref} className="chart-canvas" style={{ height }} role="img" aria-label={ariaLabel} />;
}
