const { test, expect } = require("@playwright/test");

const API = "http://127.0.0.1:8765";
const UI = "http://127.0.0.1:5173";
const budget = {
  max_experiments: 1, max_attempts: 1, max_agent_calls: 2,
  max_evaluator_calls: 2, deadline_seconds: 600,
};

async function enterStudioPlan(page, scenario) {
  await page.route("**/v1/studio/discuss", async route => {
    const body = route.request().postDataJSON();
    const goal = `${scenario}: ${body.message}`;
    await route.fulfill({ json: {
      reply: "Изолированный Engine сценарий подготовлен.",
      provider: "codex_cli", model_called: true,
      draft: { goal, budgets: budget, missing: [], ready_for_bootstrap: true },
    } });
  });
  const launchResponse = page.waitForResponse(response =>
    response.url().includes("/v1/studio/launch") && response.request().method() === "POST");
  await page.goto(UI);
  await page.getByRole("button", { name: /New Campaign/ }).first().click();
  await page.getByRole("textbox", { name: "Сообщение в чате" }).fill(`Run ${scenario} fixture`);
  await page.getByRole("button", { name: "Отправить" }).click();
  await expect(page.getByText("Изолированный Engine сценарий подготовлен.")).toBeVisible();
  await page.getByRole("button", { name: "Посмотреть план" }).click();
  await page.getByRole("button", { name: "Начать исследование" }).click();
  return (await launchResponse).json();
}

async function jsonGet(request, path) {
  const response = await request.get(`${API}${path}`);
  if (!response.ok()) return null;
  return response.json();
}

async function findCampaign(request, campaignId) {
  const listing = await jsonGet(request, "/v1/campaigns");
  return listing?.campaigns.find(item => item.campaign_id === campaignId) || null;
}

async function eventuallyJson(request, path) {
  await expect.poll(() => jsonGet(request, path), { timeout: 30000, intervals: [250, 500, 1000] })
    .not.toBeNull();
  return jsonGet(request, path);
}

test("real Studio launcher and Engine persist a controlled failure for the same UI request", async ({ page, request }, testInfo) => {
  const trace = testInfo.outputPath("studio-engine-failure-trace.zip");
  await page.context().tracing.start({ screenshots: true, snapshots: true, sources: true });
  const launch = await enterStudioPlan(page, "failure");
  expect(launch.phase).toBe("BOOTSTRAPPING_OR_RUNNING");
  await expect(page.getByText("Запуск завершился с ошибкой").first()).toBeVisible({ timeout: 30000 });

  await expect.poll(async () => {
    const status = await jsonGet(request, `/v1/studio/launch/status?request_id=${launch.request_id}`);
    return status?.phase || "WAITING";
  }, { timeout: 30000 }).toBe("FAILED");
  await expect.poll(
    () => findCampaign(request, launch.campaign_id), { timeout: 30000 },
  ).not.toBeNull();
  const selected = await findCampaign(request, launch.campaign_id);
  expect(selected.campaign_id).toBe(launch.campaign_id);
  const snapshot = await eventuallyJson(request, `/v1/campaigns/${launch.campaign_id}/snapshot`);
  const events = await eventuallyJson(request, `/v1/campaigns/${launch.campaign_id}/events?after=0&limit=100`);
  expect(snapshot).not.toBeNull();
  expect(events).not.toBeNull();
  expect(snapshot.status).toBe("PAUSED_INFRA");
  expect(events.events.some(event => event.type === "ACTION_FAILED")).toBeTruthy();
  expect(events.events.some(event => ["CAMPAIGN_PAUSED", "CAMPAIGN_STOPPED"].includes(event.type))).toBeTruthy();
  const harness = await jsonGet(request, `/_test/studio/evidence?request_id=${launch.request_id}`);
  expect(harness.phase).toBe("ENGINE_ERROR");
  expect(harness.action_status).toBe("FAILED");
  expect(harness.engine_status).toBe("PAUSED_INFRA");
  await page.context().tracing.stop({ path: trace });
  await testInfo.attach("studio-engine-failure-trace", { path: trace, contentType: "application/zip" });
});

test("real Studio launcher and Engine publish durable stage progression to the browser API", async ({ page, request }, testInfo) => {
  const trace = testInfo.outputPath("studio-engine-stages-trace.zip");
  await page.context().tracing.start({ screenshots: true, snapshots: true, sources: true });
  const launch = await enterStudioPlan(page, "stages");
  expect(launch.phase).toBe("BOOTSTRAPPING_OR_RUNNING");
  await expect.poll(async () => {
    const status = await jsonGet(request, `/v1/studio/launch/status?request_id=${launch.request_id}`);
    return status?.phase || "WAITING";
  }, { timeout: 30000 }).toMatch(/^(FINISHED|FAILED)$/);
  const harness = await jsonGet(request, `/_test/studio/evidence?request_id=${launch.request_id}`);
  expect(harness.phase, JSON.stringify(harness)).toBe("TERMINAL");
  const snapshot = await eventuallyJson(request, `/v1/campaigns/${launch.campaign_id}/snapshot`);
  const events = await eventuallyJson(request, `/v1/campaigns/${launch.campaign_id}/events?after=0&limit=100`);
  expect(snapshot.status, JSON.stringify(harness)).toBe("GOAL_MET");
  await page.getByRole("button", { name: "Открыть Mission Control" }).click();
  await expect(page.getByTestId("mission-status")).toHaveText("GOAL_MET");
  const terminalStageText = snapshot.display_stage || snapshot.engine_stage || "Недоступна для этого формата";
  await expect(page.getByTestId("mission-stage")).toHaveText(`Стадия: ${terminalStageText}`);
  const stages = events.events.filter(event => event.type === "STAGE_ENTERED");
  expect(stages.length).toBeGreaterThanOrEqual(5);
  expect(events.events.some(event => event.type === "CAMPAIGN_STOPPED")).toBeTruthy();
  await page.context().tracing.stop({ path: trace });
  await testInfo.attach("studio-engine-stages-trace", { path: trace, contentType: "application/zip" });
});

test("real Studio launcher and Engine stop an active action and clean its owned child", async ({ page, request }, testInfo) => {
  const trace = testInfo.outputPath("studio-engine-interruption-trace.zip");
  await page.context().tracing.start({ screenshots: true, snapshots: true, sources: true });
  const launch = await enterStudioPlan(page, "interruption");
  expect(launch.phase).toBe("BOOTSTRAPPING_OR_RUNNING");
  await expect.poll(
    () => findCampaign(request, launch.campaign_id), { timeout: 30000 },
  ).not.toBeNull();
  const campaign = await findCampaign(request, launch.campaign_id);
  expect(campaign.campaign_id).toBe(launch.campaign_id);
  await expect.poll(async () => {
    const harness = await jsonGet(request, `/_test/studio/evidence?request_id=${launch.request_id}`);
    return harness?.phase || "WAITING";
  }, { timeout: 30000 }).toBe("INTERRUPTION_BARRIER");

  await page.getByRole("button", { name: "Открыть Mission Control" }).click();
  const activeSnapshot = await eventuallyJson(request, `/v1/campaigns/${launch.campaign_id}/snapshot`);
  expect(activeSnapshot.status).toBe("RUNNING");
  const apiStageText = activeSnapshot.display_stage || activeSnapshot.engine_stage || "Недоступна для этого формата";
  await expect(page.getByTestId("mission-status")).toHaveText("RUNNING");
  await expect(page.getByTestId("mission-stage")).toHaveText(`Стадия: ${apiStageText}`);
  await expect(page.getByRole("button", { name: "Остановить кампанию" })).toBeVisible();

  const stopRequest = page.waitForRequest(req => req.url().includes("/commands/stop") && req.method() === "POST");
  await page.getByRole("button", { name: "Остановить кампанию" }).click();
  const stopReq = await stopRequest;
  const stopId = stopReq.postDataJSON().request_id;
  expect(stopReq.headers()["idempotency-key"]).toBe(stopId);
  await expect(page.getByTestId("mission-stop-receipt")).toHaveText("Запрос остановки: ACCEPTED");

  await expect.poll(async () => {
    const snapshot = await jsonGet(request, `/v1/campaigns/${launch.campaign_id}/snapshot`);
    return snapshot?.status || "WAITING";
  }, { timeout: 30000 }).toBe("STOPPED");
  await expect(page.getByTestId("mission-status")).toHaveText("STOPPED", { timeout: 30000 });
  const events = await jsonGet(request, `/v1/campaigns/${launch.campaign_id}/events?after=0&limit=100`);
  expect(events.events.some(event => event.type === "ACTION_CANCELLED")).toBeTruthy();
  expect(events.events.some(event => event.type === "CAMPAIGN_STOPPED")).toBeTruthy();
  const reconciled = await request.post(
    `${API}/v1/campaigns/${launch.campaign_id}/commands/stop`,
    { headers: { Origin: API, "Content-Type": "application/json", "X-BananLoop-CSRF": "1", "Idempotency-Key": stopId },
      data: { request_id: stopId } },
  );
  const reconciledBody = await reconciled.json();
  expect(reconciled.ok(), JSON.stringify(reconciledBody)).toBeTruthy();
  expect(reconciledBody.status, JSON.stringify(reconciledBody)).toBe("COMPLETED");
  const harness = await jsonGet(request, `/_test/studio/evidence?request_id=${launch.request_id}`);
  expect(harness.phase).toBe("TERMINAL");
  expect(harness.status).toBe("STOPPED");
  expect(harness.child_returncode).not.toBeNull();
  expect(harness.child_alive_after).toBe(false);
  await expect.poll(async () => {
    const status = await jsonGet(request, `/v1/studio/launch/status?request_id=${launch.request_id}`);
    return status?.phase || "WAITING";
  }, { timeout: 30000 }).toBe("FINISHED");
  await page.context().tracing.stop({ path: trace });
  await testInfo.attach("studio-engine-interruption-trace", { path: trace, contentType: "application/zip" });
});
