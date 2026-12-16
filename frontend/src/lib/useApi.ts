import { useCallback, useEffect, useState } from "react";

/** Load something from the API; `reload` fetches it again. A newer load wins over an older one. */
export function useApi<T>(load: () => Promise<T>, deps: unknown[]) {
  const [state, setState] = useState<{ data?: T; error?: Error; loading: boolean }>({ loading: true });
  const [version, setVersion] = useState(0);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const stableLoad = useCallback(load, deps);

  useEffect(() => {
    let current = true;
    setState((s) => ({ ...s, loading: true }));
    stableLoad().then(
      (data) => current && setState({ data, loading: false }),
      (error: Error) => current && setState((s) => ({ ...s, error, loading: false })),
    );
    return () => { current = false; };
  }, [stableLoad, version]);

  return { ...state, reload: useCallback(() => setVersion((v) => v + 1), []) };
}
