import { spawn } from "node:child_process";
import { once } from "node:events";
import { writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { resolve } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";
import { python } from "./helpers/python";

async function approve(page: Page, subject: "ResearchSpec" | "ResearchPlan") {
  await page.getByTestId(`approval-card-${subject}-v1`).getByTestId("confirm-approval-btn").click();
}

async function sealSpecified(page: Page) {
  await expect(page.getByTestId("budget-micro-input")).toHaveCount(0);
  await page.getByTestId("repo-ref-0").fill("v1");
  await page.getByTestId("repo-depth-1").selectOption("SKIM");
  await page.getByTestId("launch-submit-btn").click();
  await approve(page, "ResearchSpec");
  await approve(page, "ResearchPlan");
  await expect(page.getByTestId("report-seal-badge")).toBeVisible();
}

test("telemetry projects budgets, observed cache, attempts, offloads, resets and unknown usage", async ({ page }) => {
  await page.goto("/");
  await page.getByTestId("launch-goal-input").fill("[TELEMETRY] [UNKNOWN_USAGE] 核对每次请求");
  await page.route("**/sessions/*/runs", (route) => route.continue({
    postData: {
      ...route.request().postDataJSON(),
      soft_token_limit: 2200,
      hard_token_limit: 4800, // Include the approved objectives in the tool context.
      max_deep_turns: 30,
    },
  }), { times: 1 });
  await sealSpecified(page);
  await page.getByTestId("tab-btn-telemetry").click();
  const panel = page.getByTestId("telemetry-tab-content");
  await expect(panel.getByTestId("telemetry-limit-micro")).toContainText("250,000");
  await expect(panel.getByTestId("telemetry-reserved-micro")).toContainText("0 微元");
  await expect(panel.getByTestId("telemetry-spent-micro")).toContainText(/[1-9]/);
  await expect(panel.getByTestId("telemetry-cache-hit-rate")).toHaveText("60.0%");
  await expect(panel.getByTestId("telemetry-phase-durations")).toContainText("RESEARCH");
  await expect(panel.getByTestId("telemetry-attempts-table")).toBeVisible();
  await expect(panel.getByTestId("telemetry-offloads-list")).toContainText("工具 read");
  await expect(panel.getByTestId("telemetry-resets-list")).toContainText(/Checkpoint Reset · [1-9]/);
  await expect(panel.getByTestId("telemetry-unknown-usage-alert")).toBeVisible();
});

test("sealed follow-up opens evidence and a new ref goes directly to an incremental plan", async ({ page }) => {
  await page.goto("/");
  await sealSpecified(page);
  const runId = new URL(page.url()).searchParams.get("run");
  expect(runId).toBeTruthy();
  const before = await (await page.request.get(`/runs/${runId}`)).json();
  await page.getByTestId("followup-question-input").fill("队列边界由哪一段源码支持？");
  await page.getByTestId("followup-submit-btn").click();
  await expect(page.getByTestId("followup-cost-badge")).toContainText("独立计费");
  await page.locator("[data-testid^=followup-evidence-pill-]").first().click();
  await expect(page.getByTestId("evidence-drawer").getByTestId("evidence-blob-oid")).toBeVisible();
  await page.getByTestId("close-evidence-drawer").click();
  await page.getByTestId("claim-trace").first().click();
  const trace = page.getByTestId("trace-history");
  await expect(trace).toContainText("CLAIM_REVIEWED");
  await trace.getByRole("checkbox").check();
  await expect(trace.getByRole("checkbox")).toBeChecked();
  await page.getByTestId("tab-btn-report").click();
  const after = await (await page.request.get(`/runs/${runId}`)).json();
  expect(after.budget).toEqual(before.budget);
  expect(after.report).toEqual(before.report);
  await page.getByTestId("toggle-cross-commit-btn").click();
  await page.getByTestId("derive-repo-ref-0").fill("main");
  await page.getByTestId("derive-cross-commit-submit-btn").click();
  await expect(page.getByTestId("baseline-run-badge")).toBeVisible();
  const incremental = page.getByTestId("approval-card-ResearchPlan-v1");
  await expect(incremental.getByTestId("plan-snapshot-pallets/click")).toContainText("DIRTY_REVERIFY");
  await expect(incremental.getByTestId("plan-snapshot-tiangolo/typer")).toContainText("UNCHANGED_CLONED");
  await expect(page.getByTestId("approval-card-ResearchSpec-v1")).toHaveCount(0);
});

test("the workbench command serves the built workbench and shuts down cleanly", async ({ page }, testInfo) => {
  test.setTimeout(125_000);
  const reservation = createServer();
  reservation.listen(0, "127.0.0.1");
  await once(reservation, "listening");
  const address = reservation.address();
  if (!address || typeof address === "string") throw new Error("missing test port");
  const port = address.port;
  reservation.close();
  await once(reservation, "close");

  const root = resolve("..");
  const launch = [
    "import _thread, runpy, sys",
    "from threading import Thread",
    "Thread(target=lambda: sys.stdin.readline() and _thread.interrupt_main(), daemon=True).start()",
    'runpy.run_module("repo_research", run_name="__main__", alter_sys=True)',
  ].join("\n");
  const child = spawn(python, [
    "-c", launch, "workbench", "--port", String(port), "--data-dir", testInfo.outputPath("runtime"),
  ], { cwd: root, env: { ...process.env, PYTHONPATH: resolve(root, "src") }, windowsHide: true });
  let log = "";
  child.stdout.on("data", (chunk) => { log += chunk; });
  child.stderr.on("data", (chunk) => { log += chunk; });
  const closed = once(child, "close");
  const baseURL = `http://127.0.0.1:${port}`;
  try {
    await expect.poll(async () => {
      try {
        return (await page.request.get(baseURL, { timeout: 1000 })).status();
      } catch {
        return child.exitCode === null ? 0 : log;
      }
    }, { timeout: 90_000 }).toBe(200);
    await page.goto(baseURL);
    await page.getByTestId("launch-submit-btn").click();
    await expect(page.getByTestId("approval-card-ResearchSpec-v1")).toBeVisible();
    child.stdin.end("\n");
    const [code] = await Promise.race([closed, delay(10_000, [null])]);
    expect(code, log).toBe(0);
    expect(log).toContain("Application shutdown complete");
    expect(log).not.toContain("timeout graceful shutdown exceeded");
    await expect(page.request.get(baseURL, { timeout: 1000 })).rejects.toThrow();
  } finally {
    if (child.exitCode === null) child.kill();
    await closed;
    const logPath = testInfo.outputPath("workbench-process.log");
    await writeFile(logPath, log);
    await testInfo.attach("workbench-process", { path: logPath, contentType: "text/plain" });
  }
});

test("global cap applies only to new runs without form overrides", async ({ page }) => {
  await page.goto("/");
  const endpoint = "/settings";
  const previous = await (await page.request.get(endpoint)).json();
  try {
    const cap = page.getByLabel("单次调研费用上限（美元）");
    await page.route("**/settings", async route => {
      await expect(cap).toBeDisabled();
      await route.continue();
    }, {times: 1});
    await page.getByText("全局设置", {exact: true}).click();
    await cap.fill("0.03");
    await page.getByRole("button", {name: "保存", exact: true}).click();
    await expect(page.getByText("已保存，仅影响后续运行")).toBeVisible();
    await page.getByText("全局设置", {exact: true}).click();
    const created = page.waitForResponse(r => r.request().method() === "POST" && r.url().endsWith("/runs"));
    await page.getByTestId("launch-submit-btn").click();
    const response = await created;
    expect(response.request().postDataJSON()).not.toHaveProperty("budget_micro");
    expect(response.request().postDataJSON()).not.toHaveProperty("token_limit");
    const run = await response.json();
    expect(run.budget.budget_micro).toBe(30_000);
    await page.request.put(endpoint, {data: {budget_micro: 0}});
    expect((await (await page.request.get("/runs/" + run.run_id)).json()).budget.budget_micro).toBe(30_000);
  } finally {
    await page.request.put(endpoint, {data: previous});
  }
});


test("legacy history stays readable after reload and filters blocked tasks", async ({ page }) => {
  await page.goto("/");
  await sealSpecified(page);
  await page.reload();
  await expect(page.getByTestId("report-seal-badge")).toBeVisible();
  await page.route("**/events?after=0&limit=250", route => route.fulfill({ json: [
    { seq: 9001, type: "LEGACY_RECORDED" },
    { seq: 9002, type: "TASK_BLOCKED", status: "BLOCKED", reason_code: "MISSING_PREREQUISITE" },
  ] }));
  await page.getByTestId("tab-btn-telemetry").click();
  const trace = page.getByTestId("trace-history");
  await expect(trace).toContainText("历史轨迹不完整");
  await expect(trace).toContainText("LEGACY_RECORDED");
  await trace.getByRole("checkbox").check();
  await expect(trace).not.toContainText("LEGACY_RECORDED");
  await expect(trace).toContainText("MISSING_PREREQUISITE");
});
