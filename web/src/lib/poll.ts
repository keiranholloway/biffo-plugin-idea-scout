/** Call `tick` every `ms`, never while the previous call is still pending.
 *
 * Reading is what advances a scout (and settles a PRD draft), so a slow read
 * overlapping the next one does the same work twice — `setInterval` would do
 * exactly that. Returns the stop function; it does not abort a pending call.
 */
export function pollSequentially(
  tick: () => Promise<unknown>,
  ms: number,
): () => void {
  let stopped = false;
  let timer: ReturnType<typeof setTimeout>;
  const schedule = () => {
    timer = setTimeout(() => {
      void tick().finally(() => {
        if (!stopped) schedule();
      });
    }, ms);
  };
  schedule();
  return () => {
    stopped = true;
    clearTimeout(timer);
  };
}
