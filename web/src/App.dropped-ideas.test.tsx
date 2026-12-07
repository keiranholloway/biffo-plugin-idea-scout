/**
 * A scout can complete with some write-ups failed. It is stored `complete` with
 * a `failure_reason` naming the dropped ideas, and the founder must see it.
 */

import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

const NOTE =
  "Some ideas could not be written up and were left out: Idea 3 (the write-up failed or timed out)";

const run = {
  run_id: "r1",
  status: "complete",
  build_type: "micro-saas",
  complexity: 3,
  complexity_label: "moderate",
  created_at: "2026-12-07T09:00:00Z",
  in_flight: false,
  failure_reason: NOTE,
};

vi.mock("./lib/auth", () => ({
  getCurrentSession: () =>
    Promise.resolve({
      getIdToken: () => ({ getJwtToken: () => "test-token" }),
    }),
  getFreshIdToken: () => Promise.resolve("test-token"),
}));

vi.mock("./lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("./lib/api")>();
  return {
    ...actual,
    createApi: () => ({
      listRuns: () => Promise.resolve([run]),
      getFormOptions: () =>
        Promise.resolve({
          build_types: [
            { key: "micro-saas", label: "MicroSaaS", description: null },
          ],
          business_models: [],
          preferences: [],
          complexity_levels: [{ value: 3, label: "moderate" }],
          cadence: {
            enabled: true,
            cadence_days: 7,
            min_cadence_days: 1,
            max_cadence_days: 90,
            next_due_at: null,
            is_due: false,
          },
        }),
      getCandidates: () => Promise.resolve({ ...run, candidates: [] }),
    }),
  };
});

const { default: App } = await import("./App");

describe("A complete scout with failed write-ups", () => {
  it("tells the founder which ideas were left out", async () => {
    render(<App />);

    await userEvent.click(
      await screen.findByRole("button", { name: /^MicroSaaS/ }),
    );

    expect(await screen.findByText(NOTE)).toBeTruthy();
  });
});
