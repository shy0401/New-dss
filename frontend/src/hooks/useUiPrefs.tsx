import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react';
import { applyUiPrefs, DEFAULT_UI_PREFS, normalizeUiPrefs, readUiPrefs, resolveTheme, saveUiPrefs, systemPrefersDark, type ResolvedTheme, type UiPrefs } from '../lib/uiPrefs';

/** theme: 화면에 실제로 쓰이는 테마('기기 설정'을 풀어낸 값). 그림(ECharts)처럼 CSS 변수를 읽지 못하는 곳이 쓴다. */
interface UiPrefsValue { prefs: UiPrefs; theme: ResolvedTheme; setPrefs: (patch: Partial<UiPrefs>) => void; resetPrefs: () => void }

/** 공급자 없이 쓰이면(부품 시험 등) 기본 화면 그대로 동작한다. */
const UiPrefsContext = createContext<UiPrefsValue>({ prefs: DEFAULT_UI_PREFS, theme: resolveTheme(DEFAULT_UI_PREFS.theme, true), setPrefs: () => undefined, resetPrefs: () => undefined });

/** 화면 설정을 앱 전체에 나눠 준다. 바뀌면 바로 <html> 속성에 적용하고 이 브라우저에 저장한다. */
export function UiPrefsProvider({ children, initial }: { children: ReactNode; initial?: UiPrefs }) {
  const [prefs, setState] = useState<UiPrefs>(() => initial ?? readUiPrefs());
  const [systemDark, setSystemDark] = useState<boolean>(systemPrefersDark);
  // '기기 설정'을 골랐을 때만 기기의 밝게 · 어둡게 전환을 따라간다
  useEffect(() => {
    if (prefs.theme !== 'system' || typeof window.matchMedia !== 'function') return undefined;
    const query = window.matchMedia('(prefers-color-scheme: dark)');
    const onChange = () => setSystemDark(query.matches);
    onChange();
    query.addEventListener?.('change', onChange);
    return () => query.removeEventListener?.('change', onChange);
  }, [prefs.theme]);
  useEffect(() => { applyUiPrefs(prefs, undefined, systemDark); saveUiPrefs(prefs); }, [prefs, systemDark]);
  const setPrefs = useCallback((patch: Partial<UiPrefs>) => setState((current) => normalizeUiPrefs({ ...current, ...patch }, current)), []);
  const resetPrefs = useCallback(() => setState(DEFAULT_UI_PREFS), []);
  const theme = resolveTheme(prefs.theme, systemDark);
  const value = useMemo(() => ({ prefs, theme, setPrefs, resetPrefs }), [prefs, theme, setPrefs, resetPrefs]);
  return <UiPrefsContext.Provider value={value}>{children}</UiPrefsContext.Provider>;
}

export function useUiPrefs(): UiPrefsValue {
  return useContext(UiPrefsContext);
}
