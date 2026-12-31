/**
 * The run page shows the model the run used.
 */

import { fireEvent, render, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const run = {
  run_id: "r1",
  status: "complete",
  build_type: "micro-saas",
  complexity: 3,
  complexity_label: "moderate",
  created_at: "2026-07-28T12:55:23Z",
  in_flight: false,
  failure_reason: null,
  research_model: "vendor/recorded-model",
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
            enabled: false,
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

describe("Run page — recorded model", () => {
  it("shows the model the opened run used", async () => {
    render(<App />);

    const row = await waitFor(() => {
      const button = document
        .querySelector("aside.sidebar time.run-started")
        ?.closest("button");
      expect(button).toBeTruthy();
      return button as HTMLButtonElement;
    });
    fireEvent.click(row);

    await waitFor(() =>
      expect(
        document.querySelector("main .run-header .run-model")?.textContent,
      ).toBe("vendor/recorded-model"),
    );
  });
});
