import { expect, test } from "@playwright/test";
import type { Page } from "@playwright/test";

function card(page: Page, subject: "ResearchSpec" | "ResearchPlan", version = 1) {
  return page.getByTestId(`approval-card-${subject}-v${version}`);
}

async function editGoal(page: Page, subject: "ResearchSpec" | "ResearchPlan", goal: string) {
  const approval = card(page, subject);
  await approval.getByTestId("toggle-direct-edit-btn").click();
  await approval.getByTestId("approval-edit-goal-input").fill(goal);
  await approval.getByTestId("save-draft-edit-btn").click();
  await expect(approval.getByTestId("approval-superseded-badge-v1")).toBeVisible();
}

async function clarify(page: Page, subject: "ResearchSpec" | "ResearchPlan") {
  const current = card(page, subject, 2);
  await current.getByTestId("approval-chat-input").fill("请保留当前范围并注明调度边界");
  await current.getByTestId("approval-chat-submit-btn").click();
  await expect(current.getByTestId("approval-superseded-badge-v2")).toBeVisible();
  await expect(card(page, subject, 3)).toContainText("对话更新");
}

test("specified run edits both approvals, rejects a stale decision, and resumes its event cursor", async ({ page }) => {
  await page.goto("/");
  await page.getByTestId("launch-submit-btn").click();
  await editGoal(page, "ResearchSpec", "[SLOW_RESEARCH] 对比调度边界");
  await clarify(page, "ResearchSpec");
  await card(page, "ResearchSpec", 3).getByTestId("confirm-approval-btn").click();
  await editGoal(page, "ResearchPlan", "[SLOW_RESEARCH] 开始取证");
  await clarify(page, "ResearchPlan");
  const runId = new URL(page.url()).searchParams.get("run");
  expect(runId).toBeTruthy();
  await page.route("**/decisions", async (route) => {
    const revision = await page.request.patch(`/runs/${runId}/plan`, {
      data: { subject_version: 3, draft: { goal: "[SLOW_RESEARCH] 并发改版" } },
    });
    expect(revision.ok()).toBeTruthy();
    await route.continue();
  }, { times: 1 });
  await card(page, "ResearchPlan", 3).getByTestId("confirm-approval-btn").click();
  await expect(page.getByTestId("approval-conflict-banner")).toBeVisible();
  await expect(card(page, "ResearchPlan", 4)).toBeVisible();

  const indicator = page.getByTestId("sse-connection-indicator");
  await expect.poll(async () => Number(await indicator.getAttribute("data-max-seq"))).toBeGreaterThan(2);
  const reconnect = page.waitForRequest(
    (request) => request.url().endsWith("/events/stream") && Number(request.headers()["last-event-id"]) > 0,
  );
  await page.reload();
  await reconnect;
  await card(page, "ResearchPlan", 4).getByTestId("confirm-approval-btn").click();
  await expect(page.getByTestId("research-active-controls")).toBeVisible();
  await page.getByTestId("stop-run-btn").click();
  await expect(page.getByTestId("report-seal-badge")).toContainText("PARTIAL");
  await expect(page.getByTestId("coverage-badge-pallets/click")).toContainText("预算不足");
  const events = await (await page.request.get(`/runs/${runId}/events`)).json();
  await expect(indicator).toHaveAttribute("data-max-seq", String(events.at(-1).seq));
  const counters = await page.getByTestId("event-stream-log").locator("[data-testid^=sse-event-row-]")
    .evaluateAll((nodes) => nodes.map((node) => Number(node.getAttribute("data-testid")?.split("-").at(-1))));
  expect(counters).toEqual(events.slice(-40).map((event: { seq: number }) => event.seq));
});

test("discovery launches a specification in the shared workbench", async ({ page }) => {
  await page.goto("/");
  await page.getByTestId("mode-tab-DISCOVERY").click();
  await page.getByTestId("launch-submit-btn").click();
  await expect(card(page, "ResearchSpec")).toBeVisible();
  await card(page, "ResearchSpec").getByTestId("confirm-approval-btn").click();
  await expect(card(page, "ResearchPlan").getByTestId("plan-snapshot-pallets/click")).toBeVisible();
});

test("benchmark renders the anchor first and opens exact source safely on desktop and mobile", async ({
  page, context,
}) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.goto("/");
  await page.getByTestId("mode-tab-BENCHMARK").click();
  await page.getByTestId("launch-submit-btn").click();
  await card(page, "ResearchSpec").getByTestId("confirm-approval-btn").click();
  const plan = card(page, "ResearchPlan");
  await plan.getByTestId("toggle-direct-edit-btn").click();
  const typer = plan.getByTestId("plan-snapshot-tiangolo/typer");
  await typer.locator("select").selectOption("SKIM");
  await plan.getByTestId("save-draft-edit-btn").click();
  await card(page, "ResearchPlan", 2).getByTestId("confirm-approval-btn").click();
  const matrix = page.getByTestId("section-matrix-coverage");
  await expect(matrix).toBeVisible();
  await expect(matrix.getByTestId("coverage-badge-encode/httpx")).toContainText("仅速览");
  // The fixture supplies one verified claim but leaves required dimensions unanswered.
  await expect(matrix.getByTestId("coverage-badge-pallets/click")).toContainText("待补证");
  const runId = new URL(page.url()).searchParams.get("run");
  const { report } = await (await page.request.get(`/runs/${runId}`)).json();
  const click = report.matrix.find((row: { snapshot: { repo_identity: string } }) =>
    row.snapshot.repo_identity === "pallets/click");
  const states = report.tasks.filter((task: { snapshot_id: string; required: boolean }) =>
    task.required && task.snapshot_id === click.snapshot.snapshot_id).map((task: { status: string }) => task.status);
  expect(states).toContain("SATISFIED");
  expect(states).toContain("UNANSWERED");
  await expect(matrix.getByTestId("import-failures-list")).toContainText("获取失败");
  expect(await matrix.locator("th").nth(1).textContent()).toContain("encode/httpx");
  await expect(page.locator("[data-testid=section-matrix-coverage] + [data-testid=section-verdicts]")).toBeVisible();
  await expect(matrix.getByTestId("claim-origin-SKIM").first()).toBeVisible();

  const claim = matrix.locator("[data-testid^=matrix-claim-]").filter({ hasText: "L25-L26" });
  await claim.locator("[data-testid^=evidence-pill-]").click();
  const drawer = page.getByTestId("evidence-drawer");
  await expect(drawer.getByTestId("target-highlight-line-25")).toContainText("<script>");
  await expect(drawer.getByTestId("line-truncated-tag-26")).toBeVisible();
  await drawer.getByTestId("toggle-before-context-btn").click();
  await drawer.getByTestId("toggle-after-context-btn").click();
  await expect(drawer.getByTestId("context-before-line-5")).toBeVisible();
  await expect(drawer.getByTestId("context-after-line-46")).toBeVisible();
  const target = await drawer.getByTestId("evidence-repo-sha").textContent();
  await drawer.getByTestId("copy-repo-sha-btn").click();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(target);
  expect(await page.evaluate(() => Reflect.get(window, "__xss"))).toBeUndefined();
  await drawer.getByTestId("close-evidence-drawer").click();
  await page.getByTestId("theme-btn-dark").click();
  await expect(page.locator("html")).toHaveClass(/dark/);
  await page.getByTestId("theme-btn-light").click();
  await expect(page.locator("html")).not.toHaveClass(/dark/);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByTestId("mobile-tab-right").click();
  await expect(page.getByTestId("right-report-column")).toBeVisible();
  await expect(page.getByTestId("left-session-column")).toBeHidden();
  await page.getByTestId("mobile-tab-left").click();
  await expect(page.getByTestId("left-session-column")).toBeVisible();
});
