import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { pollSequentially } from "./poll";

describe("pollSequentially", () => {
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("waits for a slow call before starting the next", async () => {
    let finish = () => {};
    const tick = vi.fn(
      () => new Promise<void>((resolve) => (finish = resolve)),
    );
    const stop = pollSequentially(tick, 5000);

    await vi.advanceTimersByTimeAsync(20_000);
    expect(tick).toHaveBeenCalledTimes(1);

    finish();
    await vi.advanceTimersByTimeAsync(5000);
    expect(tick).toHaveBeenCalledTimes(2);
    stop();
  });

  it("does not schedule again once stopped mid-call", async () => {
    let finish = () => {};
    const tick = vi.fn(
      () => new Promise<void>((resolve) => (finish = resolve)),
    );
    const stop = pollSequentially(tick, 5000);
    await vi.advanceTimersByTimeAsync(5000);

    stop();
    finish();
    await vi.advanceTimersByTimeAsync(20_000);

    expect(tick).toHaveBeenCalledTimes(1);
  });
});
