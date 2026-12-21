import { bench, test, expect } from "./fixtures";

test("Live Hive: lanes fill from SSE, agents light up, counters move", async ({ page }) => {
  await page.goto("/");
  for (const lane of ["login", "device", "txn", "support"]) await expect(page.getByTestId(`lane-${lane}`)).toBeVisible();
  await expect(page.getByTestId("counter-events")).toHaveText("—");
  await page.getByRole("button", { name: "Start run" }).click();
  await expect(page.getByTestId("lane-login")).toContainText("u_4821");
  await expect(page.getByTestId("lane-support")).toContainText("u_2001");
  await expect(page.getByTestId("lane-login")).toContainText("0.82");
  await expect(page.getByTestId("agent-login_sentinel")).not.toHaveAttribute("data-fired", "0");
  await expect(page.getByTestId("agent-case_analyst")).not.toHaveAttribute("data-fired", "0");
  await expect(page.getByTestId("counter-events")).toHaveText("12");
  await expect(page.getByTestId("counter-events")).toHaveText("24");
  await expect(page.getByTestId("counter-meko_calls")).toHaveText("7");
  await expect(page.getByTestId("day-counter")).toHaveText("Day 1");
  await expect(page.getByRole("link", { name: /case_1/ })).toContainText("STEP_UP");
});

test("Live Hive: pause / resume / stop follow run state", async ({ page }) => {
  await page.goto("/");
  const btn = (name: string) => page.getByRole("button", { name, exact: true });
  for (const n of ["Pause", "Resume", "Stop"]) await expect(btn(n)).toBeDisabled();
  await btn("Start run").click();
  await expect(btn("Pause")).toBeEnabled();
  await expect(btn("Resume")).toBeDisabled();
  await btn("Pause").click();
  await expect(page.getByText(/· paused ·/)).toBeVisible();
  await expect(btn("Pause")).toBeDisabled();
  await expect(btn("Start run")).toBeDisabled();
  await btn("Resume").click();
  await expect(btn("Pause")).toBeEnabled();
  await btn("Stop").click();
  await expect(page.getByText(/· stopped ·/)).toBeVisible();
  for (const n of ["Pause", "Resume", "Stop"]) await expect(btn(n)).toBeDisabled();
  await expect(btn("Start run")).toBeEnabled();
});

test("Case screen: verdict, 3 evidence bullets, Why panel, lead", async ({ page }) => {
  await page.goto("/cases/case_1");
  await expect(page.getByTestId("verdict-card")).toContainText("STEP_UP");
  await expect(page.getByTestId("lead")).toHaveText("Caught 4 steps before takeover");
  await expect(page.getByTestId("action-meaning")).toContainText("extra verification");
  await expect(page.getByTestId("terms")).toContainText("ASN = the network");
  await expect(page.getByTestId("verdict-sentence")).toContainText("same attacker as 3 confirmed takeovers");
  await expect(page.getByTestId("evidence").locator("li")).toHaveCount(3);
  await expect(page.getByTestId("cost-line")).toContainText("2,020 tokens · 2 Meko searches · 2100 ms latency");
  await expect(page.getByText("A login from a known device")).toBeVisible();
  await expect(page.getByText("deadbeef")).toBeHidden(); // technical details collapsed
  await page.getByRole("button", { name: "Confirm" }).click();
});

test("Cases list links to case", async ({ page }) => {
  await page.goto("/cases");
  await page.getByRole("link", { name: "case_1" }).click();
  await expect(page).toHaveURL(/\/cases\/case_1$/);
});

test("Approvals: approve moves draft to promoted; self-learning shows before → after", async ({ page }) => {
  await page.goto("/patterns");
  await expect(page.getByTestId("draft-pat_2")).toBeVisible();
  await expect(page.getByTestId("promoted-pat_1")).toContainText("3 agents used this");
  await expect(page.getByText("0.31")).toBeVisible();
  await expect(page.getByText("0.82")).toBeVisible();
  await page.getByTestId("draft-pat_2").getByRole("button", { name: "Approve" }).click();
  await expect(page.getByTestId("promoted-pat_2")).toBeVisible();
  await expect(page.getByTestId("draft-pat_2")).toHaveCount(0);
});

test("Memory map renders graph and flags returning attacker", async ({ page }) => {
  await page.goto("/memory");
  await expect(page.getByTestId("memory-graph")).toBeVisible();
  await expect(page.getByText("1 returning attacker")).toBeVisible();
  await expect(page.getByText(/pat_1 · promoted · RETURNING/)).toBeVisible();
});

test("Results table renders numbers from fixture", async ({ page }) => {
  await page.goto("/results");
  const table = page.getByTestId("bench-table");
  for (const r of bench.rows) await expect(table).toContainText(r.metric);
  await expect(table).toContainText("0.87 ± 0.04");
  await expect(table).toContainText("9120 ± 410");
  await expect(page.getByText(bench.reproduce)).toBeVisible();
  await expect(page.getByTestId("lead-chart").locator(".recharts-line")).toHaveCount(2);
});

test("Reveal toggle persists and shows campaign badges", async ({ page }) => {
  await page.goto("/cases/case_1");
  await page.getByLabel("Reveal ground truth").check();
  await expect(page.getByText("camp_1")).toBeVisible();
  await page.reload();
  await expect(page.getByLabel("Reveal ground truth")).toBeChecked();
});

test("Results: seed count and the benign check, reported as it came out", async ({ page }) => {
  await page.goto("/results");
  await expect(page.getByText("Mean ± std over 10 seeded runs each.")).toBeVisible();
  await expect(page.getByTestId("benign-check")).toContainText("FAIL");
  await expect(page.getByTestId("benign-check")).toContainText("Meko stepped up 27.8 benign accounts a seed, the baseline 23.8");
});

test.describe("read-only demo (built without a demo token)", () => {
  test.use({ readOnly: true });

  test("Live Hive shows the recorded-run banner instead of run controls", async ({ page }) => {
    await page.goto("/");
    await expect(page.getByTestId("read-only-banner")).toContainText("e2e_8a826c26");
    await expect(page.getByRole("button", { name: "Start run" })).toHaveCount(0);
    await expect(page.getByTestId("lane-login").getByRole("link", { name: "cases" })).toHaveAttribute("href", "/cases");
    await page.getByRole("link", { name: "Open the cases" }).click();
    await expect(page).toHaveURL(/\/cases$/);
  });

  test("Case page: Confirm and Dismiss are off, with a note", async ({ page }) => {
    await page.goto("/cases/case_1");
    await expect(page.getByRole("button", { name: "Confirm" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "Dismiss" })).toBeDisabled();
    await expect(page.getByTestId("read-only-note")).toBeVisible();
  });

  test("Approvals: Approve and Reject are off, with a note", async ({ page }) => {
    await page.goto("/patterns");
    const draft = page.getByTestId("draft-pat_2");
    await expect(draft.getByRole("button", { name: "Approve" })).toBeDisabled();
    await expect(draft.getByRole("button", { name: "Reject" })).toBeDisabled();
    await expect(page.getByTestId("read-only-note")).toBeVisible();
  });
});

for (const width of [1280, 1920])
  for (const path of ["/", "/cases", "/cases/case_1", "/patterns", "/memory", "/results"])
    test(`no horizontal overflow at ${width}px on ${path}`, async ({ page }) => {
      await page.setViewportSize({ width, height: 1080 });
      await page.goto(path);
      await expect(page.locator("main")).not.toContainText("Loading…");
      await expect(page.locator("main")).not.toContainText("waking up");
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
      expect(overflow).toBeLessThanOrEqual(0);
    });
