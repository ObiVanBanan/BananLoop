const { test, expect } = require("@playwright/test");

const fullId = "c-11111111111111111111111111111111";
const legacyId = "legacy";
const now = "2026-11-03T00:00:00+00:00";

function makeSummary(campaignId, values = {}) {
  return {
    campaign_id: campaignId,
    origin: campaignId === legacyId ? "legacy" : "managed",
    active: campaignId === fullId,
    status: campaignId === legacyId ? "PAUSED_NEEDS_INPUT" : "GOAL_MET",
    schema_version: campaignId === legacyId ? 1 : 2,
    mode: campaignId === legacyId ? "LEGACY" : "EXPLORATION",
    profile: campaignId === legacyId ? null : "FULL",
    flag_hash: campaignId === legacyId ? null : "a".repeat(64),
    approved_spec_hash: "b".repeat(64),
    integrity_valid: true,
    updated_at: now,
    ...values,
  };
}

function makeSnapshot(campaignId) {
  const summary = makeSummary(campaignId);
  return {
    schema_version: summary.schema_version,
    campaign_id: campaignId,
    status: summary.status,
    graph_revision: 1,
    nodes: [], edges: [], groups: [],
    as_of: now, source: "PERSISTED",
  };
}

function makeGraph(campaignId) {
  return {
    schema_version: 2, campaign_id: campaignId, status: "GOAL_MET",
    graph_revision: 1, nodes: [], edges: [], groups: [], as_of: now,
    source: "PERSISTED",
  };
}

function makeObservability(campaignId) {
  return {
    campaign_id: campaignId,
    queue: {
      available: true, states: { READY: 0, LEASED: 0, DISPATCHED: 0, UNKNOWN: 0, COMPLETED: 0, CANCELLED: 0 },
      leases: { active: 0, expired: 0, max_fence: 0 }, transitions: {},
      transition_window: "latest 10000 campaign events", worker_event_cursor: 0,
      source: "PERSISTED", as_of: now, event_cursor: 0,
    },
    budget: { available: false, dimensions: null, source: "PERSISTED", as_of: now, event_cursor: 0 },
    scheduler: {
      available: true, reason: "ALL_NODES_COMPLETE", candidate_count: 0,
      blocked_node_count: 0, source: "PERSISTED", as_of: now, event_cursor: 0,
      worker_event_cursor: 0,
    },
    source: "PERSISTED", as_of: now, event_cursor: 0,
  };
}

function makeLifecycle(campaignId) {
  return {
    campaign_id: campaignId, available: true, proposals: [], decisions: [], children: [],
    verifier_receipts: [], integration_receipts: [], protocol_handoffs: [],
    phase_state: null, evaluator_run_receipt_count: 0,
    evaluator_state: { verifier: { APPROVE: 0, REJECT: 0 }, integration: { PASS: 0, FAIL: 0 }, run_receipts: 0 },
    truncated: {},
    source: "PERSISTED", as_of: now, event_cursor: 0,
  };
}

async function installApiMocks(page) {
  const calls = new Map();
  let blockedSnapshot = null;
  let releaseBlockedSnapshot = null;
  let blockedSnapshotEntered = null;
  let resolveSnapshotEntered = null;
  let blockCampaignIndex = false;
  let releaseBlockedCampaignIndex = null;
  let resolveCampaignIndexEntered = null;
  const gatePromise = () => new Promise((resolve) => { releaseBlockedSnapshot = resolve; });

  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    const method = request.method();
    if (path === "/v1/campaigns" && method === "GET") {
      if (blockCampaignIndex) {
        blockCampaignIndex = false;
        resolveCampaignIndexEntered();
        await new Promise((resolve) => { releaseBlockedCampaignIndex = resolve; });
      }
      return route.fulfill({ json: {
        campaigns: [makeSummary(fullId), makeSummary(legacyId)],
        next_cursor: null, as_of: now, source: "PERSISTED",
      } });
    }
    const match = path.match(/^\/v1\/campaigns\/([^/]+)(?:\/(.*))?$/);
    if (!match) return route.fulfill({ status: 404, json: { error: "not_found" } });
    const [, campaignId, endpoint = "snapshot"] = match;
    if (endpoint === "snapshot" && method === "GET") {
      if (blockedSnapshot === campaignId) {
        blockedSnapshot = null;
        resolveSnapshotEntered();
        await gatePromise();
      }
      return route.fulfill({ json: makeSnapshot(campaignId) });
    }
    if (endpoint === "graph" && method === "GET") {
      if (campaignId === legacyId) return route.fulfill({ status: 404, json: { error: "legacy_graph_unavailable" } });
      return route.fulfill({ json: makeGraph(campaignId) });
    }
    if (endpoint === "observability" && method === "GET") {
      return route.fulfill({ json: makeObservability(campaignId) });
    }
    if (endpoint === "lifecycle" && method === "GET") {
      return route.fulfill({ json: makeLifecycle(campaignId) });
    }
    if (endpoint === "research" && method === "GET") {
      return route.fulfill({ json: {
        campaign_id: campaignId, scopes: [], next_cursor: null, as_of: now, source: "PERSISTED",
      } });
    }
    if (endpoint === "events" && method === "GET") {
      const key = `${campaignId}:${url.searchParams.get("after") || "0"}`;
      calls.set(key, (calls.get(key) || 0) + 1);
      if (campaignId === fullId && key.endsWith(":0") && calls.get(key) === 1) {
        return route.fulfill({ status: 410, json: { error: "cursor_expired", cursor_floor: 5, current_cursor: 8 } });
      }
      const after = Number(url.searchParams.get("after") || 0);
      return route.fulfill({ json: {
        events: after === 5 ? [{ seq: 6, type: "GRAPH_MUTATED", created_at: now, payload: { graph_revision: 3 } }] : [],
        cursor: 8, cursor_floor: 5, source: "PERSISTED", as_of: now,
      } });
    }
    if (endpoint.startsWith("commands/") && method === "POST") {
      return route.fulfill({ json: {
        command_id: "command-browser-test", request_id: "request-browser-test", status: "ACCEPTED",
      } });
    }
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });
  return {
    delayCampaignIndex() {
      blockCampaignIndex = true;
      return new Promise((resolve) => { resolveCampaignIndexEntered = resolve; });
    },
    releaseCampaignIndex() {
      if (releaseBlockedCampaignIndex) releaseBlockedCampaignIndex();
    },
    delayNextSnapshot(campaignId) {
      blockedSnapshot = campaignId;
      blockedSnapshotEntered = new Promise((resolve) => { resolveSnapshotEntered = resolve; });
    },
    waitForBlockedSnapshot() { return blockedSnapshotEntered; },
    release() { if (releaseBlockedSnapshot) releaseBlockedSnapshot(); },
  };
}

async function expectAxeClean(page) {
  const fs = require("node:fs");
  const axeSource = fs.readFileSync(require.resolve("axe-core"), "utf8");
  await page.route("**/__axe.js", (route) => route.fulfill({
    status: 200, contentType: "text/javascript", body: axeSource,
  }));
  await page.addScriptTag({ url: "/__axe.js" });
  const axe = await page.evaluate(async () => window.axe.run(document, {
    runOnly: { type: "tag", values: ["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"] },
  }));
  expect(axe.violations, JSON.stringify(axe.violations, null, 2)).toEqual([]);
}

test("keyboard, campaign switch, event recovery, controls, axe, and narrow viewport", async ({ page }) => {
  const mocks = await installApiMocks(page);
  await page.goto("/");
  await page.keyboard.press("Tab");
  await expect(page.locator("#token-input")).toBeFocused();
  await page.keyboard.press("Tab");
  await expect(page.getByRole("button", { name: "Connect" })).toBeFocused();
  expect(await page.evaluate(() => getComputedStyle(document.activeElement).outlineWidth)).toBe("3px");

  await page.getByLabel("Bearer token").fill("browser-test-token");
  const campaignIndexEntered = mocks.delayCampaignIndex();
  await page.keyboard.press("Tab");
  await page.keyboard.press("Enter");
  await campaignIndexEntered;
  await expect(page.locator("#overview-title")).toBeFocused();
  mocks.releaseCampaignIndex();
  await expect(page.locator("#connection")).toHaveText("Connected");
  await expect(page.locator("#campaign-select")).toBeFocused();
  await expect(page.locator("#notice")).toContainText("Some older events are outside retention");
  await expect(page.locator("#event-list")).toContainText("#6");
  await expect(page.locator("#summary-grid")).toContainText("FULL");
  await expect(page.locator("#lifecycle-items")).toContainText("Evaluator lifecycle totals");
  await expect(page.locator("#lifecycle-items")).toContainText("run receipts 0");
  expect(await page.evaluate(() => location.href)).not.toContain("browser-test-token");
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage]))).not.toContain("browser-test-token");

  await expectAxeClean(page);
  await page.setViewportSize({ width: 320, height: 800 });
  const viewport = await page.evaluate(() => ({
    width: document.documentElement.clientWidth,
    scrollWidth: document.documentElement.scrollWidth,
    overflowing: [...document.querySelectorAll("body *")]
      .map((element) => ({
        tag: element.tagName, id: element.id, className: String(element.className || ""),
        right: Math.round(element.getBoundingClientRect().right),
        text: (element.textContent || "").trim().slice(0, 80),
      }))
      .filter((element) => element.right > document.documentElement.clientWidth + 1)
      .slice(0, 20),
  }));
  expect(viewport.scrollWidth, JSON.stringify(viewport, null, 2)).toBeLessThanOrEqual(320);
  await page.setViewportSize({ width: 1280, height: 900 });

  mocks.delayNextSnapshot(fullId);
  const delayedSnapshot = page.waitForRequest((request) =>
    request.url().includes(`/v1/campaigns/${fullId}/snapshot`));
  await page.locator("#campaign-select").selectOption(fullId);
  await delayedSnapshot;
  await mocks.waitForBlockedSnapshot();
  await page.locator("#campaign-select").selectOption(legacyId);
  mocks.release();
  await expect(page.locator("#summary-grid")).toContainText("PAUSED_NEEDS_INPUT");
  await expect(page.locator("#summary-grid")).not.toContainText("GOAL_MET");
  await expect(page.locator("#notice")).not.toContainText("Some older events are outside retention");
  await page.getByRole("button", { name: "Request pause" }).click();
  await expect(page.locator("#control-result")).toContainText("Intent ACCEPTED");

  await expect(page.locator("#controls")).toBeVisible();
  await page.getByRole("button", { name: "Clear token" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.locator("#token-input")).toBeFocused();
});

test("Studio launch refusal surfaces the API reason without hiding the campaign outcome", async ({ page }) => {
  const campaignId = "c-studio-refusal-0000000000000000000000000000";
  let launchBody;
  const requests = [];
  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api/, "");
    requests.push({ method: request.method(), path, body: request.postDataJSON?.() });
    if (path === "/v1/campaigns") return route.fulfill({ json: { campaigns: [], next_cursor: null, as_of: now, source: "PERSISTED" } });
    if (path === "/v1/providers/codex/status") return route.fulfill({ json: {
      provider: "codex_cli", installed: true, authenticated: true, auth_mode: "chatgpt",
      chatgpt_subscription: true, login_command: "codex login",
    } });
    if (path === "/v1/studio/info") return route.fulfill({ json: { enabled: true, workspace_kind: "managed", planning_provider: "codex_cli", modes: ["full_auto", "supervised"] } });
    if (path === "/v1/studio/discuss") return route.fulfill({ json: {
      reply: "План готов.", provider: "codex_cli", model_called: true,
      draft: { goal: "Improve retrieval precision with a measured DEV evaluation", ready_for_bootstrap: true,
        missing: [], budgets: { max_experiments: 4, max_attempts: 7, max_agent_calls: 18, max_evaluator_calls: 16, deadline_seconds: 14400 } },
    } });
    if (path === "/v1/studio/launch") {
      launchBody = request.postDataJSON();
      return route.fulfill({ status: 409, json: { error: "campaign_already_running" } });
    }
    if (path.startsWith("/v1/studio/launch/status")) return route.fulfill({ json: { phase: "UNKNOWN", request_id: "missing" } });
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });

  await page.goto("http://127.0.0.1:5173/");
  await expect(page.getByText("Пока нет кампаний.").first()).toBeVisible();
  await page.getByRole("button", { name: /New Campaign/ }).first().click();
  await page.getByRole("textbox", { name: "Сообщение в чате" }).fill("Улучшим точность поиска и проверим на DEV");
  await page.getByRole("button", { name: "Отправить" }).click();
  await expect(page.getByText("План готов.")).toBeVisible();
  await page.getByRole("button", { name: "Посмотреть план" }).click();
  await page.getByRole("button", { name: "Начать исследование" }).click();
  await expect(page.getByRole("dialog").getByRole("alert")).toContainText("Другая кампания уже запускается или выполняется");
  expect(launchBody).toMatchObject({ goal: "Improve retrieval precision with a measured DEV evaluation", mode: "full_auto" });
  expect(launchBody.request_id).toMatch(/^ui-[a-z0-9-]+$/);
  expect(requests.filter(({ path }) => path === "/v1/studio/launch")).toHaveLength(1);
  expect(requests.filter(({ path }) => path.startsWith("/v1/studio/launch/status"))).toHaveLength(0);
});

test("Studio launch stages reach the same request's Engine failure and expose Mission Control", async ({ page }) => {
  const campaignId = "c-studio-failed-0000000000000000000000000000";
  let launchRequestId = null;
  const statusReads = [];
  await page.addInitScript(() => {
    const nativeSetInterval = window.setInterval.bind(window);
    window.setInterval = (callback, delay, ...args) => nativeSetInterval(
      callback, delay === 2500 ? 20 : delay, ...args,
    );
  });
  await page.route("**/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api/, "");
    if (path === "/v1/campaigns") return route.fulfill({ json: { campaigns: [], next_cursor: null, as_of: now, source: "PERSISTED" } });
    if (path === "/v1/providers/codex/status") return route.fulfill({ json: {
      provider: "codex_cli", installed: true, authenticated: true, auth_mode: "chatgpt",
      chatgpt_subscription: true, login_command: "codex login",
    } });
    if (path === "/v1/studio/info") return route.fulfill({ json: { enabled: true, workspace_kind: "managed", planning_provider: "codex_cli", modes: ["full_auto", "supervised"] } });
    if (path === "/v1/studio/discuss") return route.fulfill({ json: {
      reply: "План готов.", provider: "codex_cli", model_called: true,
      draft: { goal: "Improve retrieval precision with a measured DEV evaluation", ready_for_bootstrap: true,
        missing: [], budgets: { max_experiments: 4, max_attempts: 7, max_agent_calls: 18, max_evaluator_calls: 16, deadline_seconds: 14400 } },
    } });
    if (path === "/v1/studio/launch") {
      launchRequestId = request.postDataJSON().request_id;
      return route.fulfill({ json: {
        request_id: launchRequestId, campaign_id: campaignId, phase: "BOOTSTRAPPING_OR_RUNNING",
        mode: "full_auto", exit_code: null, note: null,
      } });
    }
    if (path === "/v1/studio/launch/status") {
      const readId = url.searchParams.get("request_id");
      statusReads.push(readId);
      return route.fulfill({ json: {
        request_id: readId, campaign_id: campaignId, phase: "FAILED", mode: "full_auto",
        exit_code: 2, note: "Engine exited with code 2; check Mission Control for the persisted campaign outcome.",
      } });
    }
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });
  await page.goto("http://127.0.0.1:5173/");
  await page.getByRole("button", { name: /New Campaign/ }).first().click();
  await page.getByRole("textbox", { name: "Сообщение в чате" }).fill("Улучшим точность поиска и проверим на DEV");
  await page.getByRole("button", { name: "Отправить" }).click();
  await expect(page.getByText("План готов.")).toBeVisible();
  await page.getByRole("button", { name: "Посмотреть план" }).click();
  await page.getByRole("button", { name: "Начать исследование" }).click();
  await expect(page.getByText("Запуск завершился с ошибкой").first()).toBeVisible();
  await expect(page.getByRole("button", { name: "Подробнее" })).toBeVisible();
  await page.getByRole("button", { name: "Подробнее" }).click();
  await expect(page.getByRole("dialog")).toContainText("Engine exited with code 2");
  await expect(page.getByRole("dialog").getByRole("button", { name: "Открыть Mission Control" })).toBeVisible();
  expect(statusReads.length).toBeGreaterThan(0);
  expect(typeof launchRequestId).toBe("string");
  expect(new Set(statusReads)).toEqual(new Set([launchRequestId]));
});

test("desktop and mobile Studio keep empty and sign-in failure states readable", async ({ page }) => {
  await page.route("**/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    if (path === "/v1/campaigns") return route.fulfill({ json: { campaigns: [], next_cursor: null, as_of: now, source: "PERSISTED" } });
    if (path === "/v1/providers/codex/status") return route.fulfill({ json: {
      provider: "codex_cli", installed: true, authenticated: false, auth_mode: "none",
      chatgpt_subscription: false, login_command: "codex login",
    } });
    if (path === "/v1/studio/info") return route.fulfill({ json: { enabled: true, workspace_kind: "managed", planning_provider: "codex_cli", modes: ["full_auto", "supervised"] } });
    if (path === "/v1/providers/codex/login/status") return route.fulfill({ json: { phase: "idle", verification_url: null, user_code: null } });
    if (path === "/v1/providers/codex/login/start") return route.fulfill({ status: 409, json: { error: "login_unavailable" } });
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });
  for (const viewportSize of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewportSize);
    await page.goto("http://127.0.0.1:5173/");
    await expect(page.getByText("Пока нет кампаний.").first()).toBeVisible();
    await page.getByRole("button", { name: "Settings" }).click();
    await page.getByRole("button", { name: "Подключить ChatGPT" }).click();
    await expect(page.getByRole("alert")).toContainText("Codex app-server недоступен или вход запрещён настройками");
    const viewport = await page.evaluate(() => ({ client: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
    expect(viewport.scroll).toBeLessThanOrEqual(viewport.client);
  }
});

test("Studio device-login error can be retried through confirmation to connected status", async ({ page }) => {
  let startCalls = 0;
  let pendingPolls = 0;
  let loginPhase = "idle";
  let authenticated = false;
  await page.route("**/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    if (path === "/v1/campaigns") return route.fulfill({ json: { campaigns: [], next_cursor: null, as_of: now, source: "PERSISTED" } });
    if (path === "/v1/providers/codex/status") return route.fulfill({ json: {
      provider: "codex_cli", installed: true, authenticated,
      auth_mode: authenticated ? "chatgpt" : "none", chatgpt_subscription: authenticated,
      login_command: "codex login",
    } });
    if (path === "/v1/studio/info") return route.fulfill({ json: { enabled: true, workspace_kind: "managed", planning_provider: "codex_cli", modes: ["full_auto", "supervised"] } });
    if (path === "/v1/providers/codex/login/status") {
      if (loginPhase === "pending") {
        pendingPolls += 1;
        if (startCalls === 2 && pendingPolls === 1) loginPhase = "failed";
        if (startCalls >= 3 && pendingPolls >= 1) { loginPhase = "completed"; authenticated = true; }
      }
      return route.fulfill({ json: { phase: loginPhase, verification_url: loginPhase === "pending" ? "https://auth.openai.com/codex/device" : null, user_code: loginPhase === "pending" ? "FAKE-CODE" : null } });
    }
    if (path === "/v1/providers/codex/login/start") {
      startCalls += 1;
      if (startCalls === 1) return route.fulfill({ status: 409, json: { error: "login_unavailable" } });
      loginPhase = "pending";
      pendingPolls = 0;
      return route.fulfill({ json: { phase: "pending", verification_url: "https://auth.openai.com/codex/device", user_code: "FAKE-CODE" } });
    }
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });

  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("http://127.0.0.1:5173/");
  await page.getByRole("button", { name: "Settings" }).click();
  const start = page.getByRole("button", { name: "Подключить ChatGPT" });
  await start.click();
  await expect(page.getByRole("alert")).toContainText("Codex app-server недоступен");

  await start.click();
  await expect(page.getByRole("link", { name: "Открыть страницу подтверждения" })).toHaveAttribute("href", "https://auth.openai.com/codex/device");
  await expect(page.locator(".device-code")).toHaveText("FAKE-CODE");
  await expect(page.getByRole("alert")).toContainText("Не удалось завершить авторизацию");
  await expect(start).toBeEnabled();

  await start.click();
  await expect(page.getByText("Codex подтвердил авторизацию. Проверяю статус подписки…")).toBeVisible({ timeout: 5000 });
  await expect(page.getByText("CONNECTED")).toBeVisible({ timeout: 5000 });
  expect(startCalls).toBe(3);
  const viewport = await page.evaluate(() => ({ client: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
  expect(viewport.scroll).toBeLessThanOrEqual(viewport.client);
});

test("desktop and mobile home do not report an empty project when API authentication fails", async ({ page }) => {
  await page.route("**/v1/**", async (route) => {
    const url = new URL(route.request().url());
    const path = url.pathname.replace(/^\/api/, "");
    if (path === "/v1/campaigns") return route.fulfill({ status: 401, json: { error: "unauthorized" } });
    if (path === "/v1/providers/codex/status") return route.fulfill({ json: {
      provider: "codex_cli", installed: true, authenticated: false, auth_mode: "none",
      chatgpt_subscription: false, login_command: "codex login",
    } });
    if (path === "/v1/studio/info") return route.fulfill({ json: { enabled: true, workspace_kind: "managed", planning_provider: "codex_cli", modes: ["full_auto", "supervised"] } });
    return route.fulfill({ status: 404, json: { error: "not_found" } });
  });
  for (const viewportSize of [{ width: 1280, height: 900 }, { width: 390, height: 844 }]) {
    await page.setViewportSize(viewportSize);
    await page.goto("http://127.0.0.1:5173/");
    await expect(page.getByRole("alert")).toContainText("Требуется токен локального BananLoop API");
    await expect(page.getByText("Не удалось загрузить список кампаний.")).toBeVisible();
    await expect(page.getByText("Пока нет кампаний.")).toHaveCount(0);
    const viewport = await page.evaluate(() => ({ client: document.documentElement.clientWidth, scroll: document.documentElement.scrollWidth }));
    expect(viewport.scroll).toBeLessThanOrEqual(viewport.client);
  }
});
