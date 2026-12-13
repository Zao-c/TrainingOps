import { useEffect, useState } from 'react';

type Result<T> = { key: string; data: T } | { key: string; error: unknown };

export function useResource<T>(key: string, load: () => Promise<T>) {
  const [attempt, setAttempt] = useState(0);
  const [result, setResult] = useState<Result<T>>();
  useEffect(() => {
    let current = true;
    load().then(
      data => { if (current) setResult({ key, data }); },
      error => { if (current) setResult({ key, error }); },
    );
    return () => { current = false; };
  }, [key, attempt, load]);
  return {
    result: result?.key === key ? result : undefined,
    retry: () => { setResult(undefined); setAttempt(value => value + 1); },
  };
}
