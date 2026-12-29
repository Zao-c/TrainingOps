/** Page-local retry policy. An explicit retry starts a fresh, bounded cycle. */
export const probeLimit = 7;
export type Recovery = { operation: string; attempt: number };

export function probeDelay(attempt: number, random = Math.random) {
  const ceiling = Math.min(4000, 500 * 2 ** attempt);
  return Math.round(ceiling * (0.5 + random() * 0.5));
}

export function watchReadiness(
  recovery: Recovery, resume: (next: Recovery) => void, exhausted: () => void
) {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout>;
  const schedule = (attempt: number) => {
    if (controller.signal.aborted) return;
    if (attempt >= probeLimit) return exhausted();
    timer = setTimeout(async () => {
      // An online event resumes the normal authorization path instead.
      if (!navigator.onLine || controller.signal.aborted) return;
      let ready = false;
      try {
        const r = await fetch('/api/ready', {
          cache: 'no-store', credentials: 'omit',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(2000)]),
        });
        ready = r.ok && (await r.json()).ready === true;
      } catch { /* outage or timeout consumes one attempt */ }
      if (controller.signal.aborted) return;
      if (ready) resume({ ...recovery, attempt: attempt + 1 });
      else schedule(attempt + 1);
    }, probeDelay(attempt));
  };
  schedule(recovery.attempt);
  return () => { controller.abort(); clearTimeout(timer); };
}
