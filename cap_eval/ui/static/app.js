(() => {
  const state = {
    workspace: null,
    canEdit: false,
    configData: null,
    formBase: {},
    formValues: {},
    taskEditor: { tasks: [], issues: [], editable: false },
    taskEditorRequest: 0,
    distributedEdits: new Map(),
    editMode: "form",
    configBusy: false,
    preflightRequest: 0,
    preflightPassed: false,
    configAssistantBusy: false,
    configAssistantDraft: null,
    startingJob: false,
    profileCatalog: null,
    runs: [],
    selectedRunId: null,
    runDetail: null,
    aiReportRequest: null,
    activeJobId: null,
    liveRunId: null,
    liveJob: null,
    liveTiles: null,
    liveClock: null,
    pollTimer: null,
    pollVersion: 0,
    runDetailRequest: 0,
    drawerRequest: 0,
    drawerTrigger: null,
    filters: { task: "", candidate: "", verdict: "" },
    detailSort: { key: null, direction: "ascending" },
  };

  const MOCK_RUN_ID = "__mock_demo__";
  const VERDICT_ORDER = new Map([
    ["pass", 0], ["fail", 1], ["pending", 2], ["infra_error", 3], ["verification_error", 4],
  ]);
  const MOCK_DETAIL = {
    id: MOCK_RUN_ID,
    isMock: true,
    report: {
      task_count: 6,
      repeats: 1,
      candidates: [
        {
          id: "my-skill",
          passed_runs: 5,
          valid_runs: 6,
          planned_runs: 6,
          median_seconds: 18.4,
          cost_usd: 0.084,
          usage: { observed_total_tokens: 14280 },
        },
        {
          id: "workflow-v2",
          passed_runs: 4,
          valid_runs: 6,
          planned_runs: 6,
          median_seconds: 26.7,
          cost_usd: 0.118,
          usage: { observed_total_tokens: 19650 },
        },
        {
          id: "raw-agent",
          passed_runs: 3,
          valid_runs: 5,
          planned_runs: 6,
          median_seconds: 34.2,
          cost_usd: 0.145,
          usage: { observed_total_tokens: 24100 },
        },
      ],
      matrix: [
        {
          task_id: "api-auth-fix",
          repeat: 1,
          results: {
            "my-skill": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 14.2, verifier_seconds: 1.8 }, usage: { input_tokens: 1620, output_tokens: 530, observed_total_tokens: 2150, cost_usd: 0.0128 }, reason: "All 12 pytest cases passed" },
            "workflow-v2": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 21.8, verifier_seconds: 1.9 }, usage: { input_tokens: 2340, output_tokens: 780, observed_total_tokens: 3120, cost_usd: 0.0189 }, reason: "All 12 pytest cases passed" },
            "raw-agent": { verdict: "fail", attempts: 1, timing: { candidate_seconds: 38.5, verifier_seconds: 2.1 }, usage: { input_tokens: 3680, output_tokens: 1210, observed_total_tokens: 4890, cost_usd: 0.0294 }, reason: "AssertionError: token refresh race in test_concurrent_refresh" },
          },
        },
        {
          task_id: "sql-query-opt",
          repeat: 1,
          results: {
            "my-skill": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 19.6, verifier_seconds: 3.4 }, usage: { input_tokens: 1850, output_tokens: 630, observed_total_tokens: 2480, cost_usd: 0.0149 }, reason: "Latency reduced from 420ms to 38ms" },
            "workflow-v2": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 25.4, verifier_seconds: 3.2 }, usage: { input_tokens: 2520, output_tokens: 890, observed_total_tokens: 3410, cost_usd: 0.0205 }, reason: "Latency reduced from 420ms to 41ms" },
            "raw-agent": { verdict: "pass", attempts: 2, timing: { candidate_seconds: 29.1, verifier_seconds: 3.5 }, usage: { input_tokens: 2910, output_tokens: 1010, observed_total_tokens: 3920, cost_usd: 0.0235 }, reason: "Latency reduced from 420ms to 45ms" },
          },
        },
        {
          task_id: "async-race-bug",
          repeat: 1,
          results: {
            "my-skill": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 22.1, verifier_seconds: 2.6 }, usage: { input_tokens: 2140, output_tokens: 750, observed_total_tokens: 2890, cost_usd: 0.0173 }, reason: "No deadlock under 200 concurrent tasks" },
            "workflow-v2": { verdict: "fail", attempts: 1, timing: { candidate_seconds: 31.0, verifier_seconds: 5.0 }, usage: { input_tokens: 2890, output_tokens: 960, observed_total_tokens: 3850, cost_usd: 0.0231 }, reason: "Timeout waiting for asyncio.Lock release" },
            "raw-agent": { verdict: "fail", attempts: 1, timing: { candidate_seconds: 44.3, verifier_seconds: 2.2 }, usage: { input_tokens: 3840, output_tokens: 1280, observed_total_tokens: 5120, cost_usd: 0.0307 }, reason: "Modified test file instead of source module" },
          },
        },
        {
          task_id: "csv-streaming",
          repeat: 1,
          results: {
            "my-skill": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 15.8, verifier_seconds: 2.1 }, usage: { input_tokens: 1460, output_tokens: 480, observed_total_tokens: 1940, cost_usd: 0.0116 }, reason: "Peak RSS 18MB (< 50MB limit)" },
            "workflow-v2": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 24.9, verifier_seconds: 2.3 }, usage: { input_tokens: 2210, output_tokens: 770, observed_total_tokens: 2980, cost_usd: 0.0179 }, reason: "Peak RSS 22MB (< 50MB limit)" },
            "raw-agent": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 31.7, verifier_seconds: 2.4 }, usage: { input_tokens: 2710, output_tokens: 930, observed_total_tokens: 3640, cost_usd: 0.0218 }, reason: "Peak RSS 27MB (< 50MB limit)" },
          },
        },
        {
          task_id: "cache-eviction",
          repeat: 1,
          results: {
            "my-skill": { verdict: "fail", attempts: 1, timing: { candidate_seconds: 27.4, verifier_seconds: 1.7 }, usage: { input_tokens: 2230, output_tokens: 780, observed_total_tokens: 3010, cost_usd: 0.0181 }, reason: "TTL boundary off-by-one when clock == expires_at" },
            "workflow-v2": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 28.5, verifier_seconds: 1.8 }, usage: { input_tokens: 2490, output_tokens: 830, observed_total_tokens: 3320, cost_usd: 0.0199 }, reason: "All LRU + TTL assertions passed" },
            "raw-agent": { verdict: "infra_error", attempts: 2, timing: { candidate_seconds: 12.0, verifier_seconds: 0.0 }, usage: { input_tokens: 1420, output_tokens: 430, observed_total_tokens: 1850, cost_usd: 0.0111 }, reason: "Upstream gateway 503 during retry" },
          },
        },
        {
          task_id: "cli-flag-parser",
          repeat: 1,
          results: {
            "my-skill": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 11.3, verifier_seconds: 1.4 }, usage: { input_tokens: 1380, output_tokens: 430, observed_total_tokens: 1810, cost_usd: 0.0109 }, reason: "Help text & exit codes verified" },
            "workflow-v2": { verdict: "fail", attempts: 1, timing: { candidate_seconds: 19.2, verifier_seconds: 1.5 }, usage: { input_tokens: 2190, output_tokens: 780, observed_total_tokens: 2970, cost_usd: 0.0178 }, reason: "Missing --json flag validation" },
            "raw-agent": { verdict: "pass", attempts: 1, timing: { candidate_seconds: 25.6, verifier_seconds: 1.6 }, usage: { input_tokens: 3520, output_tokens: 1160, observed_total_tokens: 4680, cost_usd: 0.0281 }, reason: "Help text & exit codes verified" },
          },
        },
      ],
    },
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "ok") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      const error = new Error(data.error || `HTTP ${res.status}`);
      error.activeJob = data.active_job;
      throw error;
    }
    return data;
  }

  function switchTab(tabName) {
    $$(".nav-tab").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
    renderRunActions();
  }

  function verdictPill(verdict) {
    const v = String(verdict || "unknown").toLowerCase();
    if (v === "pass") return `<span class="status-pill pass">✓ PASS</span>`;
    if (v === "fail") return `<span class="status-pill fail">✕ FAIL</span>`;
    if (v === "pending") return `<span class="status-pill warn">◔ PENDING</span>`;
    if (v === "running" || v === "verifying") return `<span class="status-pill info">◌ ${esc(v.toUpperCase())}</span>`;
    if (v === "infra_error" || v === "verification_error") return `<span class="status-pill fail">! ${esc(v.toUpperCase())}</span>`;
    return `<span class="status-pill muted">${esc(v.toUpperCase())}</span>`;
  }

  // ---------- Workspace & Profiles ----------
  async function loadWorkspace(refreshDetail = false) {
    const ws = await api("/api/workspace");
    state.workspace = ws;
    state.canEdit = ws.can_edit === true;
    $("#read-only-notice").classList.toggle("hidden", state.canEdit);
    setEditActions();
    $("#ctx-workspace").textContent = ws.workspace;
    $("#ctx-config").textContent = ws.config_exists ? ws.config_path : `${ws.config_path} (未创建)`;
    state.runs = ws.runs || [];
    if (!state.selectedRunId || (state.selectedRunId !== MOCK_RUN_ID && !state.runs.some(run => run.id === state.selectedRunId))) {
      state.selectedRunId = state.runs[0]?.id ?? null;
    }
    renderRunSelector();
    if (refreshDetail || (state.runDetail?.id ?? null) !== state.selectedRunId || !state.selectedRunId) {
      await loadRunDetail(state.selectedRunId, refreshDetail);
    }
  }

  function renderRunSelector() {
    const sel = $("#run-selector");
    const realOpts = state.runs
      .map((r) => `<option value="${esc(r.id)}">${esc(r.id)} (${r.task_count ?? "?"} 题${r.report_only ? " · 仅报告" : ""})</option>`)
      .join("");
    const liveOption = state.liveRunId && state.activeJobId && !state.runs.some(r => r.id === state.liveRunId)
      ? `<option value="${esc(state.liveRunId)}">${esc(state.liveRunId)}（运行中）</option>` : "";
    const empty = !state.selectedRunId ? '<option value="">暂无评测归档</option>' : "";
    sel.innerHTML = empty + liveOption + realOpts + `<option value="${MOCK_RUN_ID}">演示数据: skill-vs-workflow (Mock 6题)</option>`;
    sel.value = state.selectedRunId ?? "";
  }

  async function loadProfiles() {
    renderProfiles(await api("/api/profiles"));
  }

  function profileOptions(profiles) {
    return Object.keys(profiles).map(name => `<option value="${esc(name)}">${esc(name)}</option>`).join("");
  }

  function renderProfiles(data) {
    state.profileCatalog = data;
    const sel = $("#profile-selector");
    sel.innerHTML = profileOptions(data.profiles);
    sel.value = data.default_profile || "local-auto";
    sel.dataset.saved = sel.value;

    $("#env-keys-strip").innerHTML = Object.entries(data.env_keys || {})
      .map(([k, ok]) => `<span class="env-pill ${ok ? "ready" : ""}">${esc(k)}: ${ok ? "已就绪" : "未设置"}</span>`)
      .join("");
    renderProjectProfile();
    renderDistributedPool();
  }

  const profileBudgetControls = {
    timeout_seconds: "#profile-timeout",
    verifier_timeout_seconds: "#profile-verifier-timeout",
    cards: "#profile-cards",
  };
  const profileCommonKeys = [
    "runtime", "credential_mode", "trusted_local_subscription", "harness", "model", "image", "machines", "defaults", "report_agent",
    "multinode", "runner_location", "resource_wait_seconds", "resources", "permissions", "cache", "preflight",
  ];
  const reportProviders = {
    codex: [
      ["openai", "OpenAI", "https://api.openai.com/v1"],
    ],
    "claude-code": [
      ["anthropic", "Anthropic", "https://api.anthropic.com"],
      ["glm", "GLM · 智谱开放平台", "https://open.bigmodel.cn/api/anthropic"],
      ["zai", "GLM · Z.AI", "https://api.z.ai/api/anthropic"],
      ["deepseek", "DeepSeek", "https://api.deepseek.com/anthropic"],
      ["minimax-cn", "MiniMax · 国内", "https://api.minimax.cn/anthropic"],
      ["minimax", "MiniMax · 国际", "https://api.minimax.io/anthropic"],
    ],
  };
  let reportCredentialRef = "";
  let originalProfileFields;
  let profileModelCatalog;
  let profileModelsLoading = false;

  function renderProfileModelPicker() {
    const visible = $("#profile-harness").value === "codex" && $("#profile-runtime").value === "local";
    $("#profile-model-catalog").classList.toggle("hidden", !visible);
    if (!visible) return;
    const choice = $("#profile-model-choice");
    const models = profileModelCatalog?.models || [];
    const entered = $("#profile-model").value.trim() || "auto";
    choice.innerHTML = '<option value="" disabled>使用手填模型</option><option value="auto">自动（Codex 默认）</option>'
      + models.map(model => `<option value="${esc(model.id)}">${esc(
        model.name && model.name !== model.id ? `${model.name} · ${model.id}` : model.id,
      )}</option>`).join("");
    choice.value = entered === "auto" || models.some(model => model.id === entered) ? entered : "";
    $("#profile-model-catalog-status").textContent = profileModelsLoading ? "正在读取本机 Codex 模型列表…"
      : profileModelCatalog?.error || (models.length ? "来自本机 Codex，可直接选择或在下方手填。"
        : "本机 Codex 未列出模型，可以手动填写。");
    const reload = $("#btn-reload-profile-models");
    reload.classList.toggle("hidden", profileModelsLoading || models.length > 0);
  }

  async function loadProfileModels() {
    if (profileModelsLoading) return;
    profileModelsLoading = true;
    renderProfileModelPicker();
    try {
      profileModelCatalog = await api("/api/model-catalog/codex", { method: "POST" });
    } catch (error) {
      profileModelCatalog = { error: error.message };
    } finally {
      profileModelsLoading = false;
      renderProfileModelPicker();
    }
  }

  function syncProfileModelPicker() {
    renderProfileModelPicker();
    if (!$("#profile-model-catalog").classList.contains("hidden") && !profileModelCatalog) {
      loadProfileModels();
    }
  }

  function showProfileMessage(message, error = false) {
    const status = $("#profile-edit-status");
    status.textContent = message;
    status.dataset.error = String(error);
  }

  function syncProfileRuntime() {
    const docker = $("#profile-runtime").value === "docker";
    const credentials = $("#profile-credentials");
    const remoteWorkers = docker && $("#profile-distributed-backend").value === "ssh-docker";
    $("#profile-runner-field").classList.toggle("hidden", !remoteWorkers);
    const localRunner = remoteWorkers && $("#profile-runner-location").value === "local";
    const hostSubscription = localRunner || state.profileCatalog?.profiles?.[$("#profile-edit-target").value]?.usage?.metering === "codex-host-subscription";
    if (localRunner) credentials.value = "subscription";
    credentials.disabled = localRunner;
    credentials.querySelector('option[value="subscription"]').disabled = docker && !hostSubscription;
    if (docker && !hostSubscription && credentials.value === "subscription") credentials.value = "api";
    $("#profile-docker-options").classList.toggle("hidden", !docker);
    $("#profile-local-options").classList.toggle("hidden", docker || credentials.value !== "auto");
    $("#profile-image").required = docker;
    const backend = docker ? $("#profile-distributed-backend").value : "";
    const ssh = backend === "ssh-docker";
    const simulation = backend === "local-docker";
    $("#profile-distributed-options").classList.toggle("hidden", !backend);
    $("#profile-simulated-workers").classList.toggle("hidden", !simulation);
    for (const selector of ["#profile-ssh-workers-field", "#profile-rendezvous-field", "#profile-ssh-worker-settings"]) {
      $(selector).classList.toggle("hidden", !ssh);
    }
    if (ssh && !$("#profile-ssh-workers").children.length) addTrainingWorker();
    for (const [selector, active] of [["#profile-worker-image", Boolean(backend)], ["#profile-workers", simulation]]) {
      $(selector).disabled = !active;
      $(selector).required = active;
    }
    for (const selector of ["#profile-rendezvous", "#profile-worker-mounts", "#profile-worker-shm", "#profile-worker-init"]) {
      $(selector).disabled = !ssh;
    }
    $("#profile-resource-wait").disabled = !docker;
  }

  function syncReportEditor() {
    const active = $("#profile-report-mode").value === "windows";
    const auth = $("#profile-report-auth");
    const codex = $("#profile-report-cli").value === "codex";
    auth.querySelector('[value="subscription"]').disabled = !codex;
    if (!codex) auth.value = "api";
    $("#profile-report-options").classList.toggle("hidden", !active);
    const apiMode = active && auth.value === "api";
    $("#profile-report-provider-options").classList.toggle("hidden", !apiMode);
    $("#profile-report-url").disabled = !apiMode;
    $("#profile-report-key").disabled = !apiMode;
    $("#profile-report-timeout").disabled = !active;
    $("#profile-report-check-status").textContent = "";
  }

  function reportProviderOptions(provider) {
    const select = $("#profile-report-provider");
    const choices = [...reportProviders[$("#profile-report-cli").value], ["custom", "自定义服务", ""]];
    if (provider && !choices.some(([id]) => id === provider.id)) choices.push([provider.id, provider.id, provider.base_url]);
    select.replaceChildren(...choices.map(([id, label]) => new Option(label, id)));
    select.value = provider?.id || choices[0][0];
    $("#profile-report-url").value = provider?.base_url || choices[0][2];
  }

  function fillReportEditor(report) {
    $("#profile-report-mode").value = report ? "windows" : "standard";
    $("#profile-report-cli").value = report?.agent || "codex";
    $("#profile-report-auth").value = report?.credential_mode || "subscription";
    $("#profile-report-model").value = report?.model || "";
    $("#profile-report-timeout").value = report?.timeout_seconds ?? "";
    $("#profile-report-key").value = "";
    reportCredentialRef = report?.provider?.credential_ref || "";
    reportProviderOptions(report?.provider);
    syncReportEditor();
  }

  function readReportFields() {
    if ($("#profile-report-mode").value !== "windows") return undefined;
    const agent = $("#profile-report-cli").value;
    const mode = $("#profile-report-auth").value;
    const model = $("#profile-report-model").value.trim();
    const result = {
      runtime: "windows", agent, credential_mode: mode,
      model: model || (mode === "subscription" ? "auto" : ""),
      timeout_seconds: Number($("#profile-report-timeout").value || 180),
    };
    if (mode === "api") {
      result.provider = {
        id: $("#profile-report-provider").value,
        protocol: agent === "codex" ? "openai_responses" : "anthropic_messages",
        base_url: $("#profile-report-url").value.trim(),
        credential_ref: reportCredentialRef || $("#profile-name").value.trim(),
      };
    }
    return result;
  }

  async function checkReportEditor() {
    const button = $("#btn-check-report-agent");
    const status = $("#profile-report-check-status");
    if ($("#profile-report-key").value) {
      status.textContent = "请先保存 Profile，再检查已保存的报告密钥。";
      return;
    }
    const profile = readReportFields();
    if (!profile) return;
    const section = $("#profile-report-editor");
    section.inert = true;
    button.disabled = true;
    status.textContent = "正在检查 Windows CLI 和报告凭证…";
    try {
      const result = await api("/api/report-agent/check", { method: "POST", body: JSON.stringify({ profile }) });
      status.textContent = result.credential_mode === "subscription"
        ? "Windows Codex 的 ChatGPT 已登录。" : "已找到 Windows CLI 和这项服务的报告密钥。";
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
      section.inert = false;
    }
  }

  function fillProfileEditor(name) {
    const data = state.profileCatalog;
    const profile = name ? data.profiles[name] : {};
    $("#profile-name").value = name;
    $("#profile-name").readOnly = Boolean(name);
    $("#profile-runtime").value = profile.runtime || (profile.image ? "docker" : "local");
    $("#profile-credentials").value = profile.credential_mode || "auto";
    $("#profile-trust-subscription").checked = profile.trusted_local_subscription === true;
    for (const field of document.querySelectorAll("[data-policy]")) {
      const [group, key] = field.dataset.policy.split(".");
      field.value = profile[group]?.[key] ?? "";
    }
    $("#btn-test-profile").disabled = !name;
    $("#profile-image").value = profile.image || "";
    $("#profile-machines").value = (Array.isArray(profile.machines) ? profile.machines : []).join("\n");
    $("#profile-distributed-backend").value = profile.multinode?.backend || "";
    $("#profile-runner-location").value = profile.runner_location || "container";
    $("#profile-worker-image").value = profile.multinode?.worker_image || "";
    const pool = profile.multinode;
    $("#profile-workers").value = pool?.backend === "local-docker" ? pool.workers.join("\n") : "";
    $("#profile-ssh-workers").replaceChildren();
    if (pool?.backend === "ssh-docker") {
      for (const worker of pool.workers) addTrainingWorker(worker);
    }
    $("#profile-rendezvous").value = pool?.rendezvous_port ?? "";
    $("#profile-worker-mounts").value = (pool?.mounts || []).map(mount => `${mount.source} → ${mount.target}`).join("\n");
    $("#profile-worker-shm").value = pool?.shm_size || "";
    $("#profile-worker-init").value = pool?.init_shell || "";
    $("#profile-resource-wait").value = profile.resource_wait_seconds ?? "";
    $("#profile-harness").value = profile.harness || "auto";
    $("#profile-model").value = profile.model || "";
    for (const [key, selector] of Object.entries(profileBudgetControls)) {
      $(selector).value = profile.defaults?.[key] ?? "";
    }
    $("#profile-extras").value = name ? data.profile_extras[name] : "";
    $("#profile-advanced").open = false;
    syncProfileRuntime();
    syncProfileModelPicker();
    fillReportEditor(profile.report_agent);
    originalProfileFields = readProfileFields();
    showProfileMessage("");
  }

  function selectProfileForEditing(name) {
    const target = $("#profile-edit-target");
    target.innerHTML = profileOptions(state.profileCatalog.profiles) + '<option value="">新建 Profile</option>';
    target.value = name;
    fillProfileEditor(name);
  }

  function readProfileFields() {
    const model = $("#profile-model").value.trim();
    const fields = {
      runtime: $("#profile-runtime").value,
      credential_mode: $("#profile-credentials").value,
      harness: $("#profile-harness").value,
      ...(model ? { model } : {}),
    };
    if (fields.runtime === "docker") {
      for (const field of document.querySelectorAll("[data-policy]")) {
        const [group, key] = field.dataset.policy.split(".");
        const value = field.value.trim();
        if (!value) continue;
        (fields[group] ??= {})[key] = field.type === "number" ? Number(value)
          : field.tagName === "SELECT" && key !== "backend" ? value === "true" : value;
      }
      fields.image = $("#profile-image").value.trim();
      const machines = $("#profile-machines").value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
      if (machines.length) fields.machines = machines;
      const pool = readTrainingPool();
      if (pool) fields.multinode = pool;
      if (pool?.backend === "ssh-docker") fields.runner_location = $("#profile-runner-location").value;
    } else if (fields.credential_mode === "auto") {
      fields.trusted_local_subscription = $("#profile-trust-subscription").checked;
    }
    const defaults = {};
    for (const [key, selector] of Object.entries(profileBudgetControls)) {
      const value = $(selector).value;
      if (value !== "") defaults[key] = Number(value);
    }
    if (Object.keys(defaults).length) fields.defaults = defaults;
    const report = readReportFields();
    if (report) fields.report_agent = report;
    const wait = $("#profile-resource-wait").value;
    if (wait !== "") fields.resource_wait_seconds = Number(wait);
    return fields;
  }

  function readTrainingPool() {
    const backend = $("#profile-distributed-backend").value;
    if (!backend) return undefined;
    const lines = selector => $(selector).value.split(/\r?\n/).map(line => line.trim()).filter(Boolean);
    const pool = { backend, worker_image: $("#profile-worker-image").value.trim() };
    if (backend === "local-docker") return { ...pool, workers: lines("#profile-workers") };
    pool.workers = trainingWorkerDrafts().map(({ worker }) => worker);
    const port = $("#profile-rendezvous").value;
    if (port !== "") pool.rendezvous_port = Number(port);
    const mounts = lines("#profile-worker-mounts");
    if (mounts.length) pool.mounts = mounts.map(line => {
      const [source, ...target] = line.split(/\s*(?:→|->)\s*/);
      return { source, target: target.join(" → "), readonly: true };
    });
    const shm = $("#profile-worker-shm").value.trim();
    const init = $("#profile-worker-init").value.trim();
    if (shm) pool.shm_size = shm;
    if (init) pool.init_shell = init;
    return pool;
  }

  function workerControl(row, name) {
    return row.querySelector(`[data-worker="${name}"]`);
  }

  function workerAddress(row) {
    const user = workerControl(row, "user").value.trim();
    const host = workerControl(row, "host").value.trim();
    const port = Number(workerControl(row, "port").value || 22);
    const endpoint = `ssh://${user ? `${user}@` : ""}${host}${port === 22 ? "" : `:${port}`}`;
    return endpoint === row.dataset.canonicalSsh ? row.dataset.originalSsh : endpoint;
  }

  function addTrainingWorker(worker) {
    const row = $("#ssh-worker-template").content.firstElementChild.cloneNode(true);
    if (worker) {
      const url = new URL(worker.ssh);
      for (const [key, value] of [["host", url.hostname], ["user", url.username], ["port", url.port], ["training", worker.train_address]]) {
        workerControl(row, key).value = value;
      }
      row.dataset.canonicalSsh = workerAddress(row);
      row.dataset.originalSsh = worker.ssh;
      row.dataset.credentialRef = worker.ssh_credential_ref || "";
      workerControl(row, "auth").value = worker.ssh_credential_ref ? "password" : "key";
    }
    function syncPassword() {
      const password = workerControl(row, "auth").value === "password";
      const input = workerControl(row, "password");
      row.querySelector("[data-worker-password-field]").classList.toggle("hidden", !password);
      input.disabled = !password;
      input.placeholder = row.dataset.credentialRef && workerAddress(row) === row.dataset.originalSsh
        ? "已保存，留空继续使用" : "填写这台机器的登录密码";
    }
    row.addEventListener("input", syncPassword);
    row.addEventListener("change", syncPassword);
    row.querySelector("[data-remove-worker]").addEventListener("click", () => row.remove());
    syncPassword();
    $("#profile-ssh-workers").append(row);
    return row;
  }

  function trainingWorkerDrafts() {
    return [...$("#profile-ssh-workers").children].map(row => {
      const ssh = workerAddress(row);
      const worker = { ssh, train_address: workerControl(row, "training").value.trim() };
      const needsPassword = workerControl(row, "auth").value === "password";
      if (needsPassword && ssh === row.dataset.originalSsh && row.dataset.credentialRef) worker.ssh_credential_ref = row.dataset.credentialRef;
      return { row, worker, needsPassword, password: needsPassword ? workerControl(row, "password").value : "" };
    });
  }

  function editedProfileFields(name) {
    const current = readProfileFields();
    if (!name) return current;
    const original = state.profileCatalog.profiles[name];
    const fields = {};
    for (const key of profileCommonKeys) {
      const unchanged = JSON.stringify(current[key]) === JSON.stringify(originalProfileFields[key]);
      if (unchanged && Object.hasOwn(original, key)) fields[key] = original[key];
      else if (!unchanged && Object.hasOwn(current, key)) fields[key] = current[key];
    }
    if (current.runtime !== originalProfileFields.runtime && current.runtime === "local") {
      delete fields.image;
      delete fields.machines;
    }
    const switchedToDocker = current.runtime === "docker" && originalProfileFields.runtime !== "docker";
    const switchedCredentials = current.credential_mode !== originalProfileFields.credential_mode;
    if (switchedToDocker || (switchedCredentials && current.credential_mode !== "auto")) {
      delete fields.trusted_local_subscription;
    }
    return fields;
  }

  async function openProfileEditor() {
    const opener = $("#btn-manage-profiles");
    opener.disabled = true;
    try {
      await loadProfiles();
      if (!state.profileCatalog.profile_extras) throw new Error("请重启 CapEval Web 服务后再编辑 Profile。");
      profileModelCatalog = undefined;
      const projectProfile = $("#cfg-project-profile").value;
      selectProfileForEditing(typeof projectProfile === "string" && Object.hasOwn(state.profileCatalog.profiles, projectProfile)
        ? projectProfile : state.profileCatalog.default_profile);
      showProfileKeyStatus(state.profileCatalog.env_keys?.OPENAI_API_KEY ? "已配置。填写新密钥可替换。" : "未配置");
      opener.disabled = false;
      $("#profile-dialog").showModal();
    } catch (error) {
      toast(error.message, "err");
    } finally {
      opener.disabled = false;
    }
  }

  async function saveProfileEditor(event) {
    event.preventDefault();
    const button = $("#btn-save-profile");
    if (button.disabled) return;
    const name = $("#profile-name").value.trim();
    const target = $("#profile-edit-target").value;
    const fields = editedProfileFields(target);
    let workerPasswords = {};
    if (fields.multinode?.backend === "local-docker") {
      const workers = fields.multinode.workers;
      if (workers.length < 2 || new Set(workers).size !== workers.length ||
          workers.some(node => !/^[a-z0-9][a-z0-9-]{0,62}$/.test(node))) {
        showProfileMessage("请填写至少两个不同的训练节点名。只允许小写字母、数字和连字符，且以字母或数字开头。", true);
        $("#profile-workers").focus();
        return;
      }
    }
    if (fields.multinode?.backend === "ssh-docker") {
      const workers = fields.multinode.workers;
      const drafts = trainingWorkerDrafts();
      if (!workers.length || drafts.some(({ row, worker }) => !workerControl(row, "host").value.trim() ||
          !/^\d{1,3}(\.\d{1,3}){3}$/.test(worker.train_address))) {
        showProfileMessage("请填写训练机器的 SSH 地址和训练网 IPv4。", true);
        return;
      }
      const missing = drafts.find(({ row, needsPassword, password, worker }) => needsPassword &&
        (!workerControl(row, "user").value.trim() || (!password && !worker.ssh_credential_ref)));
      if (missing) {
        showProfileMessage("使用密码登录的机器需要填写 SSH 用户名和密码。", true);
        workerControl(missing.row, "password").focus();
        return;
      }
      workerPasswords = Object.fromEntries(drafts.filter(draft => draft.password).map(draft => [draft.worker.ssh, draft.password]));
    }
    const editors = [$("#profile-form > .profile-fields"), $("#profile-advanced"), $("#profile-report-editor")];
    button.disabled = $("#btn-close-profiles").disabled = true;
    editors.forEach(editor => { editor.inert = true; });
    showProfileMessage("正在保存…");
    try {
      const data = await api(`/api/profiles/${encodeURIComponent(name)}`, { method: "PUT", body: JSON.stringify({
        create: !target,
        revision: state.profileCatalog.revision,
        fields,
        extras_yaml: $("#profile-extras").value,
        ...(Object.keys(workerPasswords).length ? { ssh_passwords: workerPasswords } : {}),
        ...(fields.report_agent?.credential_mode === "api" && $("#profile-report-key").value
          ? { report_key: $("#profile-report-key").value } : {}),
      }) });
      renderProfiles(data);
      selectProfileForEditing(name);
      markPreflightStale();
      showProfileMessage(`已保存 ${name}。使用该 Profile 的项目将在下次预检或运行时读取新配置。`);
    } catch (error) {
      showProfileMessage(error.message, true);
    } finally {
      editors.forEach(editor => { editor.inert = false; });
      button.disabled = $("#btn-close-profiles").disabled = false;
    }
  }

  function showProfileKeyStatus(message, error = false) {
    const status = $("#profile-api-key-status");
    status.textContent = message;
    status.dataset.error = String(error);
  }

  async function saveProfileKey(event) {
    event.preventDefault();
    const input = $("#profile-openai-key");
    const button = $("#btn-save-profile-api-key");
    const saveProfile = $("#btn-save-profile");
    const close = $("#btn-close-profiles");
    if (button.disabled || saveProfile.disabled) return;
    input.readOnly = button.disabled = saveProfile.disabled = close.disabled = true;
    showProfileKeyStatus("正在保存密钥…");
    let saved = false;
    try {
      const result = await api("/api/credentials/openai", { method: "POST", body: JSON.stringify({ key: input.value }) });
      saved = true;
      input.value = "";
      const data = state.profileCatalog;
      renderProfiles({ ...data, env_keys: { ...data.env_keys, OPENAI_API_KEY: true } });
      if (result.source === "environment") {
        showProfileKeyStatus("密钥已保存。当前服务优先使用启动时设置的 OPENAI_API_KEY。");
        return;
      }
      showProfileKeyStatus("密钥已保存，正在重新预检…");
      const check = await runPreflight();
      showProfileKeyStatus(check.ok ? "密钥已保存，预检通过。" : "密钥已保存。请查看预检结果。");
    } catch (error) {
      showProfileKeyStatus(saved ? `密钥已保存，重新预检失败：${error.message}` : error.message, true);
    } finally {
      input.readOnly = button.disabled = saveProfile.disabled = close.disabled = false;
    }
  }

  // ---------- Config Editor ----------
  const candidateSources = new WeakMap();
  const configFieldIds = ["cfg-tasks-dir", "cfg-reference", "cfg-verifier-kind", "cfg-verifier-target", "cfg-project-profile",
    "cfg-repeats", "cfg-timeout", "cfg-vtimeout", "cfg-cards", "cfg-pricing", "cfg-image"];
  const copyConfig = value => JSON.parse(JSON.stringify(value));

  async function loadConfig() {
    let data;
    try {
      data = await api("/api/project-config");
    } catch (error) {
      renderPreflight({ ok: false, issues: [{ field: "配置读取失败", severity: "error", message: error.message }] });
      throw error;
    }
    loadConfigIntoEditor(data);
    if (data.config_error) {
      showEditMode("yaml");
      renderPreflight({ ok: false, issues: [{ field: "eval.yaml", severity: "error", message: data.config_error }] });
    } else if (data.exists && state.canEdit) {
      await runPreflight();
    }
    if (!state.canEdit) {
      $("#preflight-status-pill").textContent = "只读";
      if (!data.config_error) $("#preflight-body").textContent = "实时预检可在 CapEval 启动端通过回环地址执行。";
    }
  }

  function loadConfigIntoEditor(data) {
    state.configData = data;
    $("#yaml-editor").value = data.yaml || "";
    const config = data.exists ? data.config || {} : { candidates: [], tasks: { directory: "./tasks" } };
    populateFormFromConfig(config, data.task_editor);
    renderRunActions();
  }

  function setSelectValue(selector, value) {
    const control = $(selector);
    control.querySelector("[data-loaded]")?.remove();
    if (typeof value === "string" && !Array.from(control.options).some(option => option.value === value)) {
      const extra = new Option(value, value);
      extra.dataset.loaded = "true";
      control.add(extra);
    }
    control.value = value;
  }

  function populateFormFromConfig(cfg, taskEditor) {
    state.formBase = cfg;
    const cands = Array.isArray(cfg.candidates) ? cfg.candidates : [];
    renderCandidates(cands);
    const tasks = cfg.tasks || {};
    $("#cfg-tasks-dir").value = typeof tasks === "string" ? tasks : tasks.directory || "./tasks";
    $("#cfg-tasks-dir").disabled = Array.isArray(tasks) || Boolean(tasks.file);
    $("#cfg-reference").value = cfg.reference || "";
    const ver = cfg.verifier;
    const legacy = legacyCompactConfig(cfg);
    $("#btn-add-candidate").disabled = legacy;
    if (legacy) $("#candidates-list").textContent = "请在 YAML 源码中编辑此精简配置的候选。";
    const kind = ver?.kind || (legacy && ver && typeof ver === "object" ? "agent" : "script");
    const kindControl = $("#cfg-verifier-kind");
    const targetControl = $("#cfg-verifier-target");
    setSelectValue("#cfg-verifier-kind", kind);
    kindControl.disabled = legacy;
    targetControl.value = kind === "agent" ? ver?.rubric || ""
      : typeof ver === "string" ? ver : Array.isArray(ver?.command) ? formatCommand(ver.command) : ver?.path || "";
    resetTargetOnKindChange(kindControl, targetControl, updateVerifierTargetLabel);
    updateVerifierTargetLabel();

    const defs = cfg.defaults || {};
    $("#cfg-repeats").value = cfg.repeats ?? 1;
    $("#cfg-timeout").value = defs.timeout_seconds ?? "";
    $("#cfg-vtimeout").value = defs.verifier_timeout_seconds ?? "";
    $("#cfg-cards").value = defs.cards ?? "";
    setSelectValue("#cfg-pricing", cfg.pricing || "");
    $("#cfg-image").value = cfg.image || "";
    renderProjectProfile(cfg.profile || "default");
    state.formValues = Object.fromEntries(configFieldIds.map(id => [id, $("#" + id).value]));
    state.taskEditorRequest += 1;
    state.distributedEdits.clear();
    state.taskEditor = taskEditor || { tasks: [], issues: [], editable: false };
    $("#btn-refresh-distributed-tasks").disabled = false;
    renderDistributedTasks();
    renderDistributedPool();
  }

  function renderProjectProfile(preferred) {
    const select = $("#cfg-project-profile");
    const catalog = state.profileCatalog;
    const value = preferred ?? (select.value || "default");
    const defaultLabel = catalog ? `跟随全局默认（${catalog.default_profile}）` : "跟随全局默认";
    select.innerHTML = `<option value="default">${esc(defaultLabel)}</option><option value="none">不使用 Profile</option>` +
      profileOptions(catalog?.profiles || {});
    setSelectValue("#cfg-project-profile", value);
    select.disabled = Array.isArray(state.formBase.tasks);
    renderInheritedSettings();
  }

  function renderInheritedSettings() {
    const catalog = state.profileCatalog;
    const selected = $("#cfg-project-profile").value;
    const name = selected === "default" ? catalog?.default_profile : selected;
    const profile = !$("#cfg-project-profile").disabled && catalog?.profiles[name];
    for (const [field, key] of [["#cfg-timeout", "timeout_seconds"], ["#cfg-vtimeout", "verifier_timeout_seconds"], ["#cfg-cards", "cards"]]) {
      const inherited = profile?.defaults?.[key];
      const value = inherited ?? catalog?.budget_defaults?.[key];
      $(field).placeholder = value == null ? "使用默认值" : `${value}（${inherited == null ? "内置默认" : name}）`;
    }
    $("#cfg-image").placeholder = profile?.image ? `${profile.image}（${name}）` : "本机进程";
    $("#cfg-pricing").options[0].textContent = profile?.pricing
      ? `继承 ${name}（${profile.pricing}）` : "使用内置默认（official）";
  }

  function activeDistributedPool() {
    const catalog = state.profileCatalog;
    if (!catalog) return {};
    const configured = $("#cfg-project-profile").value;
    const name = configured && configured !== "default" ? configured : catalog.default_profile;
    return { name, pool: Object.hasOwn(catalog.profiles, name) ? catalog.profiles[name].multinode : undefined };
  }

  function renderDistributedPool() {
    const { name, pool } = activeDistributedPool();
    $("#cfg-distributed-pool").textContent = pool
      ? `Profile ${name} 配置了 ${pool.workers.length} ${pool.backend === "ssh-docker" ? "台 SSH 训练机器" : "个本机模拟节点"}。`
      : "在「管理 Profile」里选择 SSH 多机 Docker 或本机模拟，再填写训练节点池。";
    renderDistributedStatus();
  }

  function distributedSetting(task, includeEdits = true) {
    const draft = state.distributedEdits.get(task.id);
    if (includeEdits && draft) return draft;
    const entry = state.formBase.tasks?.entries?.[task.id];
    const demand = entry?.distributed ?? task.inherited_distributed;
    const mode = entry && Object.hasOwn(entry, "distributed")
      ? (entry.distributed === null ? "single" : demand?.accelerator === "simulated" ? "simulated" : "ssh") : "inherit";
    return { mode, nodes: String(demand?.nodes ?? 2), devices: String(demand?.accelerator === "simulated" ? 8 : demand?.devices_per_node ?? 8),
      accelerator: ["nvidia", "cpu"].includes(demand?.accelerator) ? demand.accelerator : "ascend" };
  }

  function selectedDistributedTask() {
    return state.taskEditor.tasks.find(task => task.id === $("#cfg-distributed-task").value);
  }

  function renderDistributedTasks() {
    const select = $("#cfg-distributed-task");
    const previous = select.value;
    select.replaceChildren(...state.taskEditor.tasks.map(task => new Option(task.id, task.id)));
    if ([...select.options].some(option => option.value === previous)) select.value = previous;
    select.disabled = !select.options.length;
    showDistributedTask();
  }

  function showDistributedTask() {
    const task = selectedDistributedTask();
    const setting = task ? distributedSetting(task) : { mode: "inherit", nodes: "2", devices: "8", accelerator: "ascend" };
    const mode = $("#cfg-distributed-mode");
    mode.value = setting.mode;
    mode.disabled = !task || !state.taskEditor.editable;
    $("#cfg-distributed-nodes").value = setting.nodes;
    $("#cfg-distributed-devices").value = setting.devices;
    $("#cfg-distributed-accelerator").value = setting.accelerator;
    renderDistributedStatus();
  }

  function renderDistributedStatus() {
    const mode = $("#cfg-distributed-mode");
    const nodeInput = $("#cfg-distributed-nodes");
    const status = $("#cfg-distributed-status");
    const task = selectedDistributedTask();
    const { pool } = activeDistributedPool();
    const ssh = mode.value === "ssh";
    const customized = ssh || mode.value === "simulated";
    $("#cfg-distributed-node-field").classList.toggle("hidden", !customized);
    nodeInput.disabled = mode.disabled || !customized;
    $("#cfg-distributed-device-field").classList.toggle("hidden", !ssh);
    $("#cfg-distributed-accelerator").disabled = mode.disabled || !ssh;
    const cpu = ssh && $("#cfg-distributed-accelerator").value === "cpu";
    $("#cfg-distributed-devices").disabled = mode.disabled || !ssh || cpu;
    if (!state.taskEditor.editable && state.formBase.tasks) {
      status.textContent = "这个项目通过外部题库文件或旧版格式定义题目。请在对应的 YAML 里修改训练方式。";
    } else if (!task) {
      status.textContent = state.taskEditor.issues[0]?.message || "选择题库目录，再刷新题目。";
    } else {
      const inherited = task.inherited_distributed?.nodes;
      const nodes = customized ? Number(nodeInput.value) : mode.value === "inherit" ? inherited : null;
      const accelerator = ssh ? $("#cfg-distributed-accelerator").value : customized ? "simulated" : task.inherited_distributed?.accelerator;
      const devices = ssh ? Number($("#cfg-distributed-devices").value) : customized ? 1 : task.inherited_distributed?.devices_per_node;
      const expectedBackend = accelerator === "simulated" ? "local-docker" : "ssh-docker";
      if (customized && (!Number.isSafeInteger(nodes) || nodes < 2)) {
        status.textContent = "节点数须为至少 2 的整数。";
      } else if (ssh && !cpu && (!Number.isSafeInteger(devices) || devices < 1)) {
        status.textContent = "每节点卡数须为正整数。";
      } else if (nodes && !pool) {
        status.textContent = `这道题需要 ${nodes} 个节点，请先在 Profile 配置训练节点池。`;
      } else if (nodes && pool.backend !== expectedBackend) {
        status.textContent = `请选择启用了${expectedBackend === "ssh-docker" ? " SSH 多机 Docker" : "本机模拟"}的 Profile。`;
      } else if (nodes > pool?.workers.length) {
        status.textContent = `这道题需要 ${nodes} 个节点，当前节点池只有 ${pool.workers.length} 个。`;
      } else if (nodes) {
        const source = customized ? "" : "题目文件指定 ";
        const unit = accelerator === "simulated" ? "逻辑卡位" : accelerator === "nvidia" ? "GPU" : "NPU";
        status.textContent = `${source}${nodes} 节点${accelerator === "cpu" ? "，仅使用 CPU" : ` × 每节点 ${devices} ${unit}`}。CapEval 会等资源齐全后启动。`;
      } else {
        status.textContent = "这道题使用单节点环境。";
      }
    }
  }

  function changeDistributedTask() {
    const task = selectedDistributedTask();
    if (!task || !state.taskEditor.editable) return;
    const mode = $("#cfg-distributed-mode").value;
    const nodes = $("#cfg-distributed-nodes").value;
    const devices = $("#cfg-distributed-devices").value;
    const accelerator = $("#cfg-distributed-accelerator").value;
    const original = distributedSetting(task, false);
    const unchanged = mode === original.mode && (mode === "ssh"
      ? nodes === original.nodes && (accelerator === "cpu" || devices === original.devices) && accelerator === original.accelerator
      : mode !== "simulated" || nodes === original.nodes);
    if (unchanged) state.distributedEdits.delete(task.id);
    else state.distributedEdits.set(task.id, { mode, nodes, devices, accelerator });
    renderDistributedStatus();
  }

  async function refreshDistributedTasks() {
    const request = ++state.taskEditorRequest;
    const button = $("#btn-refresh-distributed-tasks");
    const directory = $("#cfg-tasks-dir").value.trim();
    const tasks = state.formBase.tasks;
    const config = { ...state.formBase };
    if (!$("#cfg-tasks-dir").disabled && $("#cfg-tasks-dir").value !== state.formValues["cfg-tasks-dir"]) {
      config.tasks = withTaskDirectory(config, directory);
    }
    button.disabled = true;
    try {
      const result = await api("/api/project-config/tasks", { method: "POST", body: JSON.stringify({ config }) });
      if (request !== state.taskEditorRequest) return;
      state.taskEditor = result;
      renderDistributedTasks();
    } catch (error) {
      if (request === state.taskEditorRequest) $("#cfg-distributed-status").textContent = error.message;
    } finally {
      if (request === state.taskEditorRequest) button.disabled = false;
    }
  }

  function applyDistributedEdits(config) {
    if (!state.distributedEdits.size) return;
    const tasks = config.tasks ??= { directory: $("#cfg-tasks-dir").value.trim() };
    if (tasks.file || !state.taskEditor.editable) throw new Error("请在题库 YAML 中编辑训练方式。");
    const entries = Object.assign(Object.create(null), tasks.entries);
    for (const [id, { mode, nodes, devices, accelerator }] of state.distributedEdits) {
      if (!state.taskEditor.tasks.some(task => task.id === id)) throw new Error(`题目 ${id} 已移出当前题库，请恢复原题库后撤销该修改。`);
      const entry = { ...entries[id] };
      if (mode === "inherit") delete entry.distributed;
      if (mode === "single") entry.distributed = null;
      if (mode === "simulated" || mode === "ssh") {
        const count = Number(nodes);
        const cards = mode === "ssh" ? accelerator === "cpu" ? 0 : Number(devices) : 1;
        if (!Number.isSafeInteger(count) || count < 2) throw new Error(`题目 ${id} 的节点数须为至少 2 的整数。`);
        if (accelerator !== "cpu" && (!Number.isSafeInteger(cards) || cards < 1)) throw new Error(`题目 ${id} 的每节点卡数须为正整数。`);
        entry.distributed = { ...entry.distributed, nodes: count, devices_per_node: cards,
          accelerator: mode === "ssh" ? accelerator : "simulated" };
      }
      if (Object.keys(entry).length) entries[id] = entry;
      else delete entries[id];
    }
    if (Object.keys(entries).length) tasks.entries = entries;
    else delete tasks.entries;
  }

  function updateVerifierTargetLabel() {
    const kind = $("#cfg-verifier-kind").value;
    const lbl = $("#lbl-verifier-target");
    const inp = $("#cfg-verifier-target");
    if (kind === "agent") {
      lbl.innerHTML = `验收标准 (<code class="mono">verifier.rubric</code>)`;
      inp.placeholder = "./acceptance.md";
      inp.disabled = false;
    } else if (kind === "benchflow") {
      lbl.textContent = "使用题包内的验收器";
      inp.disabled = true;
    } else {
      lbl.textContent = legacyCompactConfig(state.formBase) ? "验收脚本路径" : "验收路径或启动命令";
      inp.placeholder = legacyCompactConfig(state.formBase) ? "./verify.py" : './verify.py 或 ["bash", "verify.sh"]';
      inp.disabled = false;
    }
  }

  function legacyCompactConfig(config) {
    return !Object.hasOwn(config, "candidates") && !config.verifier?.kind &&
      (typeof config.tasks === "string" || ["skills", "workflows", "baseline"].some(key => Object.hasOwn(config, key)));
  }

  function withTaskDirectory(config, directory) {
    if (legacyCompactConfig(config)) return directory;
    const tasks = config.tasks;
    return { ...(tasks && typeof tasks === "object" ? tasks : {}), directory };
  }

  function formatCommand(args) {
    return args.map(arg => !arg || /[\s"']/.test(arg) ? JSON.stringify(arg) : arg).join(" ");
  }

  function commandArgs(target) {
    if (target.startsWith("[")) {
      let args;
      try {
        args = JSON.parse(target);
      } catch {
        throw new Error('启动命令格式无效。请使用 JSON 字符串数组，例如 ["python", "workflow.py"]。');
      }
      if (Array.isArray(args) && args.length && args.every(arg => typeof arg === "string")) return args;
      throw new Error("启动命令须为非空字符串数组。");
    }
    const args = [];
    const token = /(?:^|\s+)("(?:\\.|[^"\\])*"|'[^']*'|[^\s"']+)/gy;
    let match;
    let end = 0;
    while ((match = token.exec(target))) {
      const value = match[1];
      args.push(value.startsWith('"') ? JSON.parse(value) : value.startsWith("'") ? value.slice(1, -1) : value);
      end = token.lastIndex;
    }
    if (end !== target.length) throw new Error("启动命令引号不完整。可在此输入 JSON 字符串数组。");
    return args;
  }

  function candidateValues(row) {
    return Object.fromEntries(["id", "kind", "target"].map(key => [key, row.querySelector(".cand-" + key).value]));
  }

  const candidateFieldsByKind = {
    skill: ["path", "harness", "command", "trigger_mode", "trigger", "prompt_suffix"],
    workflow: ["path", "command", "stdin", "prompt_file", "env", "artifact"],
    agent: ["harness", "command", "artifact"],
    benchflow: ["agent"],
  };

  function updateCandidateTarget(row) {
    const kind = row.querySelector(".cand-kind").value;
    const input = row.querySelector(".cand-target");
    const [label, placeholder] = {
      skill: ["Skill 路径", "../path/to/skill"],
      workflow: ["路径或启动命令", './workflow.py 或 ["node", "workflow.js"]'],
      agent: ["启动命令（可留空）", "留空使用 Profile 和运行环境的默认命令"],
      benchflow: ["使用题包内的 Agent 配置", ""],
    }[kind] || ["路径或启动命令", ""];
    row.querySelector(".cand-target-label").textContent = label;
    input.placeholder = placeholder;
    input.disabled = kind === "benchflow";
  }

  function resetTargetOnKindChange(kind, target, updateTarget) {
    let previous = kind.value;
    const drafts = new Map();
    kind.onchange = () => {
      drafts.set(previous, target.value);
      target.value = drafts.get(kind.value) || "";
      previous = kind.value;
      updateTarget();
    };
  }

  function renderCandidates(cands) {
    const list = $("#candidates-list");
    if (!cands.length) {
      list.innerHTML = `<p class="muted-text">暂无候选，请点击右上角“+ 添加候选”。</p>`;
      return;
    }
    list.innerHTML = cands
      .map((c, idx) => {
        const kind = c.kind || "workflow";
        const target = c.path || (Array.isArray(c.command) ? formatCommand(c.command) : "");
        return `
        <div class="cand-row" data-idx="${idx}">
          <div class="cand-row-top">
            <div class="field">
              <label>ID</label>
              <input type="text" class="text-input mono cand-id" value="${esc(c.id || "")}" placeholder="my-candidate" />
            </div>
            <div class="field">
              <label>类型 (kind)</label>
              <select class="select-input cand-kind">
                <option value="skill" ${kind === "skill" ? "selected" : ""}>skill</option>
                <option value="workflow" ${kind === "workflow" ? "selected" : ""}>workflow</option>
                <option value="agent" ${kind === "agent" ? "selected" : ""}>agent</option>
                ${!["skill", "workflow", "agent"].includes(kind) ? '<option selected value="' + esc(kind) + '">' + esc(kind) + '</option>' : ""}
              </select>
            </div>
            <div class="field">
              <label class="cand-target-label" for="cand-target-${idx}"></label>
              <input id="cand-target-${idx}" type="text" class="text-input mono cand-target" value="${esc(target)}" title="复杂启动命令可输入 JSON 字符串数组" />
            </div>
            <button type="button" class="btn btn-sm btn-danger cand-del" title="删除此候选">删除</button>
          </div>
        </div>`;
      })
      .join("");

    $$(".cand-row").forEach((row, index) => {
      candidateSources.set(row, { original: cands[index], values: candidateValues(row) });
      updateCandidateTarget(row);
      resetTargetOnKindChange(row.querySelector(".cand-kind"), row.querySelector(".cand-target"), () => updateCandidateTarget(row));
      row.querySelector(".cand-del").addEventListener("click", () => {
        row.remove();
        markPreflightStale();
        if (!list.querySelector(".cand-row")) renderCandidates([]);
      });
    });
  }

  function patchValue(object, key, value) {
    if (value === "") delete object[key];
    else object[key] = value;
  }

  function collectCandidates() {
    return $$(".cand-row").map(row => {
      const { original, values } = candidateSources.get(row);
      const current = candidateValues(row);
      const updated = copyConfig(original);
      const changedKind = current.kind !== values.kind;
      for (const key of ["id", "kind"]) {
        if (current[key] !== values[key]) patchValue(updated, key, current[key].trim());
      }
      if (changedKind) {
        const compatible = candidateFieldsByKind[current.kind] || [];
        for (const fields of Object.values(candidateFieldsByKind)) {
          for (const field of fields) if (!compatible.includes(field)) delete updated[field];
        }
        delete updated.path;
        delete updated.command;
      }
      if (changedKind || current.target !== values.target) {
        const target = current.target.trim();
        if (current.kind === "skill") patchValue(updated, "path", target);
        if (["workflow", "agent"].includes(current.kind)) {
          delete updated.path;
          delete updated.command;
          if (!target) return updated;
          const args = commandArgs(target);
          if (args.length === 1 && current.kind === "workflow" && !target.startsWith("[")) updated.path = args[0];
          else updated.command = args;
        }
      }
      return updated;
    });
  }

  function collectConfigFromForm() {
    const base = copyConfig(state.formBase);
    const cands = collectCandidates();
    const changed = id => $("#" + id).value !== state.formValues[id];
    const value = id => $("#" + id).value.trim();
    const numeric = id => value(id) === "" ? "" : Number(value(id));
    if (Array.isArray(base.candidates) || cands.length) base.candidates = cands;
    if (changed("cfg-tasks-dir")) {
      if (Array.isArray(base.tasks)) throw new Error("这个题库使用逐题配置，请在 YAML 中修改。");
      base.tasks = withTaskDirectory(base, value("cfg-tasks-dir"));
    }
    if (changed("cfg-project-profile")) {
      const projectProfile = value("cfg-project-profile");
      patchValue(base, "profile", projectProfile === "default" ? "" : projectProfile);
    }
    applyDistributedEdits(base);
    for (const [id, key] of [["cfg-reference", "reference"], ["cfg-pricing", "pricing"], ["cfg-image", "image"]]) {
      if (changed(id)) patchValue(base, key, value(id));
    }
    if (changed("cfg-repeats")) patchValue(base, "repeats", numeric("cfg-repeats"));
    for (const [id, key] of [["cfg-timeout", "timeout_seconds"], ["cfg-vtimeout", "verifier_timeout_seconds"], ["cfg-cards", "cards"]]) {
      if (changed(id)) patchValue(base.defaults ??= {}, key, numeric(id));
    }
    if (changed("cfg-verifier-kind") || changed("cfg-verifier-target")) {
      const kind = value("cfg-verifier-kind");
      const target = value("cfg-verifier-target");
      if (legacyCompactConfig(state.formBase)) {
        if (kind === "agent") patchValue(base.verifier, "rubric", target);
        else patchValue(base, "verifier", target);
      } else {
        const sameKind = base.verifier?.kind === kind;
        const verifier = base.verifier = sameKind ? base.verifier : { kind };
        if (kind === "agent") patchValue(verifier, "rubric", target);
        if (kind === "script") {
          delete verifier.path;
          delete verifier.command;
          if (target) {
            const args = commandArgs(target);
            if (args.length === 1 && !target.startsWith("[")) verifier.path = args[0];
            else verifier.command = args;
          }
        }
      }
    }
    return base;
  }

  function draftPayload() {
    if (state.editMode === "form") {
      const config = collectConfigFromForm();
      if (!$("#yaml-editor").value.trim() || JSON.stringify(config) !== JSON.stringify(state.formBase)) return { config };
    }
    return { yaml: $("#yaml-editor").value };
  }

  function hasDraftEdits() {
    if (!state.canEdit || !state.configData) return false;
    if ($("#yaml-editor").value !== (state.configData.yaml || "")) return true;
    if (state.editMode !== "form") return false;
    try {
      return JSON.stringify(collectConfigFromForm()) !== JSON.stringify(state.formBase);
    } catch {
      return true;
    }
  }

  function showEditMode(mode) {
    state.editMode = mode;
    $("#mode-form-btn").classList.toggle("active", mode === "form");
    $("#mode-yaml-btn").classList.toggle("active", mode === "yaml");
    $("#config-form-view").classList.toggle("hidden", mode !== "form");
    $("#config-yaml-view").classList.toggle("hidden", mode !== "yaml");
    renderRunActions();
  }

  async function switchEditMode(mode) {
    if (state.editMode === mode) return;
    if (!state.canEdit) {
      showEditMode(mode);
      return;
    }
    const payload = draftPayload();
    if (mode === "yaml" && payload.yaml !== undefined) {
      showEditMode(mode);
      return;
    }
    const draft = await api("/api/project-config/draft", { method: "POST", body: JSON.stringify(payload) });
    $("#yaml-editor").value = draft.yaml;
    populateFormFromConfig(draft.config, draft.task_editor);
    showEditMode(mode);
  }

  async function saveConfig({ preflight = true, draft = draftPayload(), notify = true } = {}) {
    const payload = { ...draft, revision: state.configData.revision, preflight };
    const writeConfig = () => api("/api/project-config", { method: "PUT", body: JSON.stringify(payload) });
    const res = preflight ? await requestPreflight(writeConfig, result => result.check) : await writeConfig();
    if (res.saved) {
      loadConfigIntoEditor({ ...res, exists: true });
      $("#ctx-config").textContent = res.path;
      if (!preflight) {
        state.preflightRequest += 1;
        state.preflightPassed = false;
        const pill = $("#preflight-status-pill");
        const body = $("#preflight-body");
        pill.className = "status-pill muted";
        pill.textContent = "未检查";
        body.removeAttribute("aria-busy");
        body.textContent = "配置已保存。可现在预检，或在开跑时检查。";
      }
    }
    if (notify) {
      const message = res.saved ? (preflight ? "配置已保存，预检通过" : "配置已保存")
        : "预检未通过，可点「仅保存」保留当前配置";
      toast(message, res.saved ? "ok" : "err");
    }
    return res.saved;
  }

  async function configAction(action) {
    if (!state.configData) {
      toast("配置尚未就绪，请查看预检提示或刷新页面。", "err");
      return;
    }
    if (state.configBusy) return;
    state.configBusy = true;
    const status = $("#config-action-error");
    status.textContent = "";
    status.classList.add("hidden");
    const editors = [$("#config-form-view"), $("#config-yaml-view")];
    for (const editor of editors) editor.inert = true;
    try {
      await action();
    } catch (error) {
      status.textContent = error.message;
      status.classList.remove("hidden");
      toast(error.message, "err");
    } finally {
      for (const editor of editors) editor.inert = false;
      state.configBusy = false;
    }
  }

  async function runPreflight(probeDevices = false) {
    return requestPreflight(() => api("/api/project-config/check", {
      method: "POST", body: JSON.stringify({ ...(state.configData ? draftPayload() : {}), probe_devices: probeDevices }),
    }));
  }

  function markPreflightStale() {
    ++state.preflightRequest;
    state.preflightPassed = false;
    const pill = $("#preflight-status-pill");
    pill.className = "status-pill muted";
    pill.textContent = "待预检";
    const body = $("#preflight-body");
    body.removeAttribute("aria-busy");
    body.textContent = "配置已修改，请重新预检。";
    renderRunActions();
  }

  async function requestPreflight(fetchResult, getCheck = result => result) {
    const request = ++state.preflightRequest;
    state.preflightPassed = false;
    const pill = $("#preflight-status-pill");
    const body = $("#preflight-body");
    pill.className = "status-pill warn";
    pill.textContent = "正在预检…";
    body.setAttribute("aria-busy", "true");
    try {
      const result = await fetchResult();
      if (request === state.preflightRequest) renderPreflight(getCheck(result));
      return result;
    } catch (error) {
      if (request === state.preflightRequest) {
        renderPreflight({ ok: false, issues: [{ field: "预检", severity: "error", message: error.message }] });
      }
      throw error;
    } finally {
      if (request === state.preflightRequest) body.removeAttribute("aria-busy");
    }
  }

  function runtimeSummary(item) {
    const limits = item.limits;
    if (item.skipped) return `${item.host} · 容器检查已关闭`;
    const parts = [item.host, `共享内存 ${limits.shm_size}`, `文件句柄 ${limits.nofile_limit}`];
    if (item.devices_deferred) parts.push("设备检查待分配卡后执行");
    if (item.devices_tested) parts.push(`${item.devices_tested} 卡 BF16${item.devices_tested > 1 ? " 和 AllReduce" : ""} 通过`);
    if (item.uid_mapped) parts.push("已补齐用户映射");
    return parts.join(" · ");
  }

  function renderPreflight(res, pill = $("#preflight-status-pill"), body = $("#preflight-body")) {
    if (pill.id === "preflight-status-pill") state.preflightPassed = res.ok === true;
    pill.className = `status-pill ${res.ok ? "pass" : "fail"}`;
    pill.textContent = res.ok ? "预检通过" : "存在问题";

    const issues = res.issues || [];
    const cands = res.candidates || [];
    const tasks = res.tasks || [];
    const commandProbes = (res.command_probes || []).map(probe =>
      `<div class="field"><label>Codex 容器命令探测</label>
        <div class="mono">${esc(probe.host)} · ${probe.ok ? "通过" : "失败"}</div></div>`
    ).join("");

    const issuesHtml = issues.length
      ? issues.map((i) => `<div class="status-pill ${i.severity === "error" ? "fail" : "warn"}" style="width:100%;justify-content:flex-start;">${esc(i.field)}: ${esc(i.message)}</div>`).join("")
      : `<div class="status-pill pass" style="width:100%;justify-content:flex-start;">✓ 未发现配置或环境阻塞项</div>`;

    const candsHtml = cands.map((c) => `
      <div style="display:flex;justify-content:space-between;font-size:12px;padding:4px 0;border-bottom:1px solid var(--border);">
        <span class="mono">${esc(c.id)}</span>
        <span class="muted-text mono">${esc(c.kind || "command")} · ${esc(c.model || res.requested_model || "-")}</span>
      </div>`).join("");

    body.innerHTML = `
      ${issuesHtml}
      ${commandProbes}
      ${(res.runtime_probes || []).map(item => `<div class="field"><label>容器环境</label><div>${esc(runtimeSummary(item))}</div></div>`).join("")}
      <div class="field"><label>Profile</label><div class="mono">${esc(res.profile ?? (res.ok ? "none" : "—"))}</div></div>
      <div class="field"><label>候选 (${cands.length})</label><div>${candsHtml || '<span class="muted-text">无</span>'}</div></div>
      <div class="field"><label>已发现题目 (${tasks.length})</label><div class="mono" style="font-size:12px;">${tasks.map((t) =>
        t.distributed ? `${esc(t.id)} · ${esc(t.distributed.nodes)} ${t.distributed.backend === "ssh-docker"
          ? `台 SSH 训练机器 · ${t.distributed.accelerator === "cpu" ? "仅 CPU" : `${esc(t.distributed.devices_per_node)} 卡/节点`}` : "个模拟节点"}` : esc(t.id)).join(", ") || "无"}</div></div>
    `;
  }

  function openConfigAssistant() {
    if (!state.configData || state.configBusy) return;
    const dialog = $("#config-assistant-dialog");
    if (!state.configAssistantBusy) {
      state.configAssistantDraft = null;
      $("#config-assistant-status").textContent = "";
      $("#config-assistant-status").removeAttribute("data-error");
      $("#config-assistant-preview").classList.add("hidden");
      $("#btn-apply-config-draft").disabled = true;
    }
    dialog.showModal();
  }

  async function generateConfigDraft(event) {
    event.preventDefault();
    if (state.configAssistantBusy || !state.configData) return;
    const status = $("#config-assistant-status");
    const request = $("#config-assistant-request");
    const preview = $("#config-assistant-preview");
    const generate = $("#btn-generate-config-draft");
    const apply = $("#btn-apply-config-draft");
    state.configAssistantBusy = true;
    state.configAssistantDraft = null;
    generate.disabled = apply.disabled = request.readOnly = true;
    preview.classList.add("hidden");
    status.removeAttribute("data-error");
    status.textContent = "正在调用 Codex 并预检草稿…";
    try {
      const base = draftPayload();
      const original = JSON.stringify(base);
      const draft = await api("/api/project-config/assist", {
        method: "POST",
        body: JSON.stringify({ ...base, request: request.value }),
      });
      const questions = draft.questions.length ? `
        <section class="stack-xs">
          <h3>需要补充的信息</h3>
          <ul>${draft.questions.map(question => `<li>${esc(question)}</li>`).join("")}</ul>
        </section>` : "";
      const changes = draft.changes.length ? `
        <div class="table-wrap config-assistant-diff">
          <table class="matrix-table">
            <thead><tr><th>字段</th><th>修改前</th><th>修改后</th></tr></thead>
            <tbody>${draft.changes.map(change => `<tr>
              <td><code>${esc(change.field)}</code></td>
              <td><pre class="code-block">${esc(change.before ?? "—")}</pre></td>
              <td><pre class="code-block">${esc(change.after ?? "—")}</pre></td>
            </tr>`).join("")}</tbody>
          </table>
        </div>` : `<p class="muted-text">没有建议修改的字段。</p>`;
      preview.innerHTML = `
        <section class="stack-xs"><h3>字段变更</h3>${changes}</section>
        ${questions}
        <section class="stack-xs">
          <div class="toolbar-actions"><h3>草稿预检</h3><span id="config-assistant-check-pill"></span></div>
          <div id="config-assistant-check-body" class="stack-xs"></div>
        </section>`;
      renderPreflight(draft.check, $("#config-assistant-check-pill"), $("#config-assistant-check-body"));
      state.configAssistantDraft = { ...draft, original };
      preview.classList.remove("hidden");
      apply.disabled = !draft.changes.length;
      status.textContent = "";
    } catch (error) {
      status.dataset.error = "true";
      status.textContent = error.message;
    } finally {
      state.configAssistantBusy = false;
      generate.disabled = request.readOnly = false;
    }
  }

  function applyConfigDraft() {
    const draft = state.configAssistantDraft;
    const status = $("#config-assistant-status");
    if (!draft?.changes.length) return;
    try {
      if (draft.original !== JSON.stringify(draftPayload())) throw new Error("编辑器已变化，请重新生成草稿。");
      $("#yaml-editor").value = draft.yaml;
      populateFormFromConfig(draft.config, draft.task_editor);
      showEditMode("form");
      ++state.preflightRequest;
      $("#preflight-body").removeAttribute("aria-busy");
      renderPreflight(draft.check);
      $("#config-assistant-dialog").close();
      toast("已填入表单，草稿尚未保存");
    } catch (error) {
      status.dataset.error = "true";
      status.textContent = error.message;
    }
  }

  function setEditActions() {
    for (const selector of ["#profile-selector", "#btn-manage-profiles", "#btn-config-assistant", "#btn-save-config",
      "#btn-save-check", "#btn-run-check"]) {
      $(selector).disabled = !state.canEdit;
    }
    renderRunActions();
  }

  // ---------- Live Run & Polling ----------
  function renderRunActions() {
    const running = Boolean(state.activeJobId);
    const live = $("#tab-live").classList.contains("active");
    const button = $("#btn-global-run");
    const edits = hasDraftEdits();
    $("#config-draft-notice").classList.toggle("hidden", !edits);
    const text = state.startingJob ? "正在启动…" : running ? (live ? "评测运行中" : "查看运行进展")
      : edits ? "保存并开跑" : "开始评测";
    $("#global-run-label").textContent = text;
    button.title = !state.canEdit && !running ? "请通过本机回环地址启动评测"
      : running || state.startingJob ? text : edits ? "预检并保存当前草稿，再启动评测" : "使用当前配置启动一次新评测";
    button.disabled = state.startingJob || (running && live) || (!running && !state.canEdit);
    const formButton = $("#btn-save-run");
    formButton.textContent = state.startingJob ? "正在启动…" : running ? "查看运行进展" : "保存并开跑";
    formButton.disabled = state.startingJob || !state.canEdit;
  }

  async function startEvaluationRun() {
    if (state.activeJobId) {
      switchTab("live");
      return;
    }
    if (!state.canEdit) return;
    state.startingJob = true;
    renderRunActions();
    try {
      const draft = draftPayload();
      const changed = !state.configData.exists || draft.yaml !== state.configData.yaml;
      if (changed) await saveConfig({ draft, notify: false });
      else if (!state.preflightPassed) await runPreflight();
      if (!state.preflightPassed) {
        switchTab("config");
        toast("预检未通过。请在配置页查看原因，修正后再开跑。", "err");
        return;
      }
      const started = await api("/api/run", { method: "POST", body: JSON.stringify({ revision: state.configData.revision }) });
      followJob(started, true);
    } catch (error) {
      if (error.activeJob?.status !== "running") throw error;
      toast(error.message, "err");
      followJob(error.activeJob, true);
    } finally {
      state.startingJob = false;
      renderRunActions();
    }
  }

  function followJob(job, showLive = false) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    clearInterval(state.liveClock);
    state.liveClock = null;
    const version = ++state.pollVersion;
    state.activeJobId = job.status === "running" ? job.job_id : null;
    state.liveRunId = job.run_id;
    $("#live-run-id").textContent = job.run_id;
    $("#live-badge").classList.toggle("hidden", job.status !== "running");
    $("#btn-goto-results").classList.add("hidden");
    renderLiveJob(job);
    if (state.activeJobId) {
      state.liveClock = setInterval(renderLiveElapsed, 1000);
      if (state.selectedRunId !== job.run_id) {
        state.selectedRunId = job.run_id;
        state.runDetailRequest++;
        state.runDetail = null;
        populateFilterOptions(null, false);
        renderResults({ report: null });
        renderRunSelector();
      }
    }
    if (showLive) switchTab("live");
    else renderRunActions();
    let disconnected = false;
    const tick = async () => {
      let delay = 1500;
      try {
        const updated = await api(`/api/run/${encodeURIComponent(job.job_id)}`, { cache: "no-store" });
        if (version !== state.pollVersion) return;
        renderLiveJob(updated);
        disconnected = false;
        if (state.selectedRunId === job.run_id && state.runDetail?.id === job.run_id && updated.progress?.report_agent) {
          state.runDetail.progress = { ...state.runDetail.progress, report_agent: updated.progress.report_agent };
          renderAiReport(job.run_id, state.runDetail.progress.report_agent);
        }
        if (updated.status !== "running") {
          state.activeJobId = null;
          state.pollTimer = null;
          clearInterval(state.liveClock);
          state.liveClock = null;
          $("#live-badge").classList.add("hidden");
          renderRunActions();
          const hasReport = Boolean(updated.progress?.has_report);
          $("#btn-goto-results").classList.toggle("hidden", !hasReport);
          const autoOpen = job.status === "running" && hasReport && $("#tab-live").classList.contains("active");
          if (job.status === "running") {
            const refresh = autoOpen ? openFinishedRun(updated.run_id) : loadWorkspace(true);
            refresh.catch(error => toast(error.message, "err"));
            const message = updated.status === "done" ? "评测运行完成"
              : updated.exit_code === 2 ? "运行结束，未取得有效验收。请查看异常原因。" : "评测运行出错，请检查日志。";
            toast(message, updated.status === "done" ? "ok" : "err");
          }
          return;
        }
      } catch (err) {
        if (version !== state.pollVersion) return;
        $("#live-job-status").textContent = "连接中断，正在重试";
        if (!disconnected) toast("暂时无法获取运行进度，正在重试", "err");
        disconnected = true;
        delay = 2400;
      }
      state.pollTimer = setTimeout(tick, delay);
    };
    tick();
  }

  function elapsedLabel(milliseconds) {
    const seconds = Math.max(0, Math.floor(milliseconds / 1000));
    const minutes = Math.floor(seconds / 60);
    return `${minutes ? `${minutes} 分 ` : ""}${seconds % 60} 秒`;
  }

  function renderLiveElapsed() {
    const job = state.liveJob;
    const started = Date.parse(job?.started_at);
    const ended = job?.finished_at ? Date.parse(job.finished_at) : Date.now();
    if (!Number.isFinite(started) || !Number.isFinite(ended)) return;
    const running = job.status === "running";
    $("#live-elapsed").textContent = `${running ? "已运行" : "总耗时"} ${elapsedLabel(ended - started)}`;
    const lastLogUpdate = Math.max(Date.parse(job.log_updated_at) || 0, Date.parse(job.progress?.trial_logs_updated_at) || 0);
    const quiet = running && lastLogUpdate && ended - lastLogUpdate >= 15000;
    $("#live-log-update").textContent = quiet
      ? `${elapsedLabel(ended - lastLogUpdate)}前有新输出`
      : lastLogUpdate ? `日志更新于 ${new Date(lastLogUpdate).toLocaleTimeString("zh-CN", { hour12: false })}`
        : running ? "等待首条输出" : "";
  }

  function renderLiveJob(job) {
    state.liveJob = job;
    renderLiveElapsed();
    const p = job.progress || {};
    const total = p.total || 0;
    const completed = p.completed || 0;
    const counts = p.counts || {};
    const pct = total > 0 ? Math.round((completed / total) * 100) : 0;

    $("#live-kpi-progress").textContent = `${completed} / ${total}`;
    $("#live-progress-bar").style.width = `${pct}%`;
    $("#live-kpi-pass").textContent = counts.pass ?? 0;
    $("#live-kpi-fail").textContent = counts.fail ?? 0;
    $("#live-kpi-other").textContent = (counts.pending ?? 0) + (counts.infra_error ?? 0)
      + (counts.verification_error ?? 0) + (counts.interrupted ?? 0);

    const statusEl = $("#live-job-status");
    const running = job.status === "running";
    statusEl.className = `status-pill ${running ? "info live-activity" : job.status === "done" ? "pass" : "fail"}`;
    statusEl.textContent = running ? (p.report_agent?.state === "running" ? "正在生成 AI 报告" : "运行中")
      : job.status === "done" ? "已完成" : job.exit_code === 2 ? "无有效验收" : "运行出错";
    if (p.has_report) $("#btn-goto-results").classList.remove("hidden");
    const con = $("#live-console");
    const checks = (p.trials || []).flatMap(trial => {
      const outcome = trial.verdict ? {
        pass: "独立验收通过", fail: "独立验收未通过", infra_error: "评测环境故障",
        verification_error: "验收出错", pending: "待判定",
      }[trial.verdict] : ({ verifying: "正在独立验收", interrupted: "试次已中断" }[trial.status]);
      if (trial.status === "resource_timeout") {
        return [`[${trial.task_id} / ${trial.candidate_id} / #${trial.repeat}] 等待资源超时，未启动新的尝试。可用相同配置和输出目录续跑。`];
      }
      if (!outcome) return [];
      const reason = trial.reason?.split(/\r?\n/, 1)[0]?.slice(0, 260);
      return [`[${trial.task_id} / ${trial.candidate_id} / #${trial.repeat}] ${outcome}${reason ? ` · ${reason}` : ""}`];
    });
    const logs = [
      ...(job.logs || []),
      ...(p.trial_logs || []).flatMap(({ label, lines }) => {
        const visible = lines.filter(line => line.trim() !== "Authorized users only. All activities may be monitored and reported.");
        return visible.length ? [`\n[${label}]\n${visible.join("\n")}`] : [];
      }),
      ...(checks.length ? [`\n${checks.slice(-10).join("\n")}`] : []),
    ].join("\n") || "正在初始化运行环境…";
    if (con.textContent !== logs) {
      const scrollTop = con.scrollTop;
      const following = con.scrollHeight - con.scrollTop - con.clientHeight < 12;
      con.textContent = logs;
      con.scrollTop = following ? con.scrollHeight : scrollTop;
    }

    const trials = p.trials || [];
    const tiles = trials.length ? trials
        .map((t) => `
          <button type="button" class="trial-tile ${["running", "verifying"].includes(t.status) ? "running" : ""}"
            data-task="${esc(t.task_id)}" data-cand="${esc(t.candidate_id)}" data-repeat="${esc(t.repeat)}"
            ${t.status === "queued" ? "disabled" : ""}>
            <span style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
              <span class="mono" style="font-size:12px;font-weight:600;">${esc(t.task_id)}</span>
              ${t.status === "running" ? '<span class="status-pill info live-activity">执行中</span>'
                : t.status === "verifying" ? '<span class="status-pill info live-activity">验收中</span>'
                : t.status === "resource_timeout" ? '<span class="status-pill warn">等待资源超时</span>'
                : t.status === "interrupted" ? '<span class="status-pill warn">已中断</span>' : verdictPill(t.status)}
            </span>
            <span class="muted-text mono" style="font-size:11px;">${esc(t.candidate_id)} · round ${t.repeat}</span>
          </button>`).join("") : "等待执行计划…";
    if (state.liveTiles !== tiles) {
      state.liveTiles = tiles;
      $("#live-trials-grid").innerHTML = tiles;
    }
  }

  // ---------- Results Dashboard ----------
  async function openFinishedRun(runId) {
    if (!runId) return;
    state.selectedRunId = runId;
    await loadWorkspace(true);
    if (state.liveRunId === runId && state.runDetail?.id === runId && state.runDetail.report
        && $("#tab-live").classList.contains("active")) {
      switchTab("results");
    }
  }

  async function loadRunDetail(runId, keepFilters = false) {
    if (!runId) {
      ++state.runDetailRequest;
      state.runDetail = null;
      if (!$("#trial-drawer").classList.contains("hidden")) closeDrawer();
      populateFilterOptions(null, false);
      renderResults({ report: null });
      $("#results-matrix-wrap").textContent = "暂无评测归档。可启动一次评测，或在顶部选择演示数据。";
      return;
    }
    if (state.runDetail?.id !== runId) {
      state.runDetail = null;
      if (!$("#trial-drawer").classList.contains("hidden")) closeDrawer();
      if (!keepFilters) populateFilterOptions(null, false);
      renderResults({ report: null });
      $("#results-matrix-wrap").textContent = `正在读取归档 ${runId}…`;
    }
    const request = ++state.runDetailRequest;
    let detail;
    try {
      detail = runId === MOCK_RUN_ID ? MOCK_DETAIL : await api(`/api/runs/${encodeURIComponent(runId)}`);
    } catch (error) {
      if (request !== state.runDetailRequest || state.selectedRunId !== runId) return;
      state.runDetail = null;
      renderResults({ report: null });
      $("#results-matrix-wrap").textContent = `归档 ${runId} 加载失败：${error.message}。可点击刷新重试。`;
      return;
    }
    if (request !== state.runDetailRequest || state.selectedRunId !== runId) return;
    state.runDetail = detail;
    populateFilterOptions(detail.report, keepFilters);
    renderResults(detail);
  }

  function populateFilterOptions(report, keepFilters) {
    const matrix = report?.matrix || [];
    const cands = report?.candidates || [];
    const taskIds = Array.from(new Set(matrix.map((m) => m.task_id)));
    const candIds = cands.map((c) => c.id);

    const tSel = $("#filter-task");
    const cSel = $("#filter-cand");
    tSel.innerHTML = `<option value="">全部题目 (${taskIds.length})</option>` +
      taskIds.map((t) => `<option value="${esc(t)}">${esc(t)}</option>`).join("");
    cSel.innerHTML = `<option value="">全部候选 (${candIds.length})</option>` +
      candIds.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join("");

    const prior = state.filters;
    state.filters = {
      task: keepFilters && taskIds.includes(prior.task) ? prior.task : "",
      candidate: keepFilters && candIds.includes(prior.candidate) ? prior.candidate : "",
      verdict: keepFilters ? prior.verdict : "",
    };
    tSel.value = state.filters.task;
    cSel.value = state.filters.candidate;
    $("#filter-verdict").value = state.filters.verdict;
    $("#btn-reset-filters").classList.toggle("hidden", !Object.values(state.filters).some(Boolean));
  }

  function renderResults(detail) {
    const report = detail.report;
    $("#results-demo-notice").classList.toggle("hidden", detail.id !== MOCK_RUN_ID);
    renderAiReport(report ? detail.id : null, detail.progress?.report_agent);
    if (!report) {
      $("#results-kpi").innerHTML = "";
      $("#results-matrix-wrap").innerHTML = `<p class="muted-text">该运行尚未生成 report.json。</p>`;
      $("#results-chart-wrap").innerHTML = "";
      $("#detail-table-summary").innerHTML = "";
      $("#results-detail-table-wrap").innerHTML = "";
      return;
    }

    const { task: fTask, candidate: fCand, verdict: fVerdict } = state.filters;
    const scope = (report.matrix || []).filter(row => !fTask || row.task_id === fTask);
    const cands = (report.candidates || []).filter(candidate => !fCand || candidate.id === fCand).map(candidate => {
      const trials = scope.map(row => row.results?.[candidate.id]);
      const tokens = trials.map(trial => trialTokens(trial?.usage)).filter(Number.isFinite);
      return {
        id: candidate.id,
        planned: scope.length,
        passed: trials.filter(trial => trial?.verdict === "pass").length,
        failed: trials.filter(trial => trial?.verdict === "fail").length,
        tokens: fTask ? tokens.length ? tokens.reduce((sum, value) => sum + value, 0) : null : candidateTokens(candidate),
      };
    });
    const coveredTokens = cands.map(candidate => candidate.tokens).filter(Number.isFinite);
    const totalTokens = coveredTokens.length ? coveredTokens.reduce((sum, value) => sum + value, 0).toLocaleString() : "—";
    const planned = scope.length * cands.length;
    const passed = cands.reduce((sum, candidate) => sum + candidate.passed, 0);
    const failed = cands.reduce((sum, candidate) => sum + candidate.failed, 0);
    const decided = passed + failed;
    $("#results-kpi").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">通过试次 / 计划试次</div>
        <div class="kpi-value mono">${passed} / ${planned}</div>
        <div class="kpi-sub">${passed} 通过 · ${failed} 未通过</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">题库与轮次</div>
        <div class="kpi-value mono">${new Set(scope.map(row => row.task_id)).size} 题 × ${report.repeats || 1} 轮</div>
        <div class="kpi-sub">${cands.length} 个候选同场对比</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">累计实测 Token</div>
        <div class="kpi-value mono">${totalTokens}</div>
        <div class="kpi-sub">${fTask ? "所选题目各试次末次尝试的已记录用量" : "所选候选所有尝试的已记录用量"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">已判定试次 / 计划试次</div>
        <div class="kpi-value mono">${decided} / ${planned}</div>
        <div class="kpi-sub">${planned - decided} 个试次待判、故障或缺失</div>
      </div>`;

    const candIds = cands.map(candidate => candidate.id);
    const matrix = fVerdict ? scope.filter(row => candIds.some(cid => row.results?.[cid]?.verdict === fVerdict)) : scope;

    const rowsHtml = matrix.map((row) => {
      const cells = candIds.map((cid) => {
        const r = (row.results || {})[cid];
        if (!r || (fVerdict && r.verdict !== fVerdict)) return `<td><span class="muted-text">—</span></td>`;
        const sec = r.timing?.candidate_seconds != null ? `${Number(r.timing.candidate_seconds).toFixed(2)}s` : "";
        const total = trialTokens(r.usage);
        const tok = total != null ? `${total} tok` : "";
        return `
          <td>
            <button type="button" class="cell-btn" data-task="${esc(row.task_id)}" data-cand="${esc(cid)}" data-rep="${esc(row.repeat)}">
              ${verdictPill(r.verdict)}
              <span class="muted-text mono" style="font-size:11px;">${[sec, tok].filter(Boolean).join(" · ") || esc(r.reason || "")}</span>
            </button>
          </td>`;
      }).join("");
      return `<tr><td><span class="mono" style="font-weight:600;">${esc(row.task_id)}</span><div class="muted-text mono" style="font-size:11px;">round ${row.repeat}</div></td>${cells}</tr>`;
    }).join("");

    $("#results-matrix-wrap").innerHTML = matrix.length ? `
      <table class="matrix-table">
        <thead><tr><th>题目 / 轮次</th>${candIds.map((id) => `<th class="mono">${esc(id)}</th>`).join("")}</tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table>` : `<p class="muted-text">没有符合当前筛选条件的记录。</p>`;

    $$(".cell-btn").forEach((btn) => {
      btn.addEventListener("click", () => openTrialDrawer(detail.id, btn.dataset.task, btn.dataset.cand, btn.dataset.rep, btn));
    });

    renderSvgChart(cands);
    renderDetailTable(detail.id, matrix, candIds, fVerdict, report.metric_columns);
  }

  async function renderAiReport(runId, reportAgent) {
    const panel = $("#results-report");
    const actions = $("#results-report-actions");
    const status = $("#results-report-status");
    const original = $("#result-markdown");
    const article = $("#results-ai-report");
    const hasReport = runId && runId !== MOCK_RUN_ID && runId === state.selectedRunId;
    const reportState = hasReport ? reportAgent?.state : null;
    const markdown = reportState === "done" ? reportAgent.markdown : null;
    const message = reportState === "unknown" ? reportAgent.reason
      : reportState === "fallback" ? reportAgent.reason || "AI 报告生成失败。"
      : reportState === "running" ? "正在生成 AI 报告" : "";
    if (hasReport && state.aiReportRequest?.runId === runId && state.aiReportRequest.markdown === markdown &&
        state.aiReportRequest.reportState === reportState && state.aiReportRequest.message === message) return;

    const request = hasReport ? { runId, markdown, reportState, message } : null;
    state.aiReportRequest = request;
    article.replaceChildren();
    article.hidden = true;
    panel.hidden = !hasReport;
    actions.classList.toggle("hidden", !hasReport || !message);
    if (status.textContent !== message) status.textContent = message;
    original.classList.add("hidden");
    if (hasReport) original.href = `/api/runs/${encodeURIComponent(runId)}/markdown`;
    else original.removeAttribute("href");
    $("#btn-retry-report").classList.toggle("hidden", reportState !== "fallback" || !state.canEdit);
    if (!request) return;

    const reportUrl = `/api/runs/${encodeURIComponent(runId)}`;
    const isCurrent = () => state.aiReportRequest === request && state.selectedRunId === runId;
    if (reportAgent?.retrying) {
      const poll = async () => {
        if (!isCurrent()) return;
        try {
          const updated = await api(`${reportUrl}/report-status`, { cache: "no-store" });
          if (!isCurrent()) return;
          if (!updated.retrying) {
            state.runDetail.progress.report_agent = updated;
            renderAiReport(runId, updated);
            return;
          }
        } catch {
          if (!isCurrent()) return;
          status.textContent = "报告状态暂时无法读取，正在重试…";
        }
        setTimeout(poll, 1500);
      };
      setTimeout(poll, 1500);
    }
    try {
      let content;
      try {
        content = await api(`${reportUrl}/${markdown ? "ai-report" : "standard-report"}`, { cache: "no-store" });
      } catch (error) {
        if (!markdown || !isCurrent()) throw error;
        content = await api(`${reportUrl}/standard-report`, { cache: "no-store" });
        if (!isCurrent()) return;
        status.textContent = "AI 报告加载失败，已显示标准报告。";
        actions.classList.remove("hidden");
      }
      const { html } = content;
      if (!isCurrent()) return;
      article.innerHTML = html;
      for (const table of article.querySelectorAll("table")) {
        const wrapper = document.createElement("div");
        wrapper.className = "table-wrap";
        table.replaceWith(wrapper);
        wrapper.append(table);
      }
      for (const link of article.querySelectorAll('a[href^="trials/"]')) {
        const parts = link.getAttribute("href").match(/^trials\/([\w.-]+)\/([\w.-]+)\/(\d+)\/(attempt-\d{4,})\//);
        if (!parts) continue;
        const [, task, candidate, repeat, attempt] = parts;
        link.href = `/api/runs/${encodeURIComponent(runId)}/trial?${new URLSearchParams({ task, candidate, repeat, attempt })}`;
        link.addEventListener("click", (event) => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          event.preventDefault();
          openTrialDrawer(runId, task, candidate, repeat, link, attempt);
        });
      }
      article.hidden = false;
    } catch {
      if (!isCurrent()) return;
      status.textContent = "报告正文加载失败。";
      original.classList.remove("hidden");
      actions.classList.remove("hidden");
      state.aiReportRequest = null;
    }
  }

  async function retryReport() {
    const runId = state.runDetail?.id;
    const button = $("#btn-retry-report");
    if (!runId || button.disabled) return;
    button.disabled = true;
    try {
      await api(`/api/runs/${encodeURIComponent(runId)}/retry-report`, { method: "POST" });
    } catch (error) {
      toast(error.message, "err");
    } finally {
      button.disabled = false;
      if (state.selectedRunId === runId) await loadRunDetail(runId, true);
    }
  }

  function candidateTokens(candidate) {
    const usage = candidate.all_attempts?.usage || candidate.usage;
    if (!usage || usage.observed_total_tokens == null) return null;
    if (usage.coverage && !usage.coverage.complete && !Object.keys(usage.by_model || {}).length) return null;
    return usage.observed_total_tokens;
  }

  function extractTokens(usage) {
    if (!usage) return { input: null, output: null };
    const models = Object.values(usage.by_model || {}).filter(Boolean);
    const inputs = models.map(model => {
      // The reported input total already includes cached tokens.
      if (model.input_tokens != null) return model.input_tokens;
      const parts = [model.uncached_input_tokens, model.cache_read_input_tokens, model.cache_write_input_tokens]
        .filter(Number.isFinite);
      return parts.length ? parts.reduce((sum, value) => sum + value, 0) : null;
    });
    const sumObserved = values => {
      const observed = values.filter(Number.isFinite);
      return observed.length ? observed.reduce((sum, value) => sum + value, 0) : null;
    };
    return {
      input: usage.input_tokens ?? sumObserved(inputs),
      output: usage.output_tokens ?? sumObserved(models.map(model => model.output_tokens)),
    };
  }

  function trialTokens(usage) {
    const { input, output } = extractTokens(usage);
    if (input != null || output != null) return (input ?? 0) + (output ?? 0);
    return usage?.observed_total_tokens ?? (usage?.coverage === "complete" ? 0 : null);
  }

  function extractCost(trial) {
    const pricing = trial.pricing?.estimated;
    if (pricing?.total) return { amounts: pricing.total, partial: false };
    if (pricing?.observed && Object.keys(pricing.observed).length) return { amounts: pricing.observed, partial: true };
    const reference = trial.reference_pricing;
    if (reference) return {
      amounts: reference.total || reference.observed,
      partial: !reference.total,
      model: reference.model,
      basis: reference.basis,
      priceDate: reference.price_as_of,
    };
    const usage = trial.usage;
    const usd = usage?.cost_usd ?? usage?.total_cost;
    return { amounts: usd != null ? { USD: usd } : usage?.by_currency || {}, partial: false };
  }

  function formatCosts(amounts) {
    const formatted = Object.entries(amounts).filter(([, value]) => value != null && Number.isFinite(Number(value)))
      .map(([currency, value]) => (currency === "USD" ? "$" : currency + " ") + Number(value).toFixed(4));
    return formatted.join(" / ") || "—";
  }

  function renderDetailTable(runId, matrix, candIds, fVerdict = "", metricColumns = []) {
    const rows = [];
    let passCnt = 0, failCnt = 0, otherCnt = 0;
    let candSecSum = 0, candSecCnt = 0;
    let verSecSum = 0, verSecCnt = 0;
    let inTokSum = 0, inTokCnt = 0;
    let outTokSum = 0, outTokCnt = 0;
    const costs = Object.create(null);
    let costCount = 0, partialCosts = false, referenceCosts = false;

    matrix.forEach((item) => {
      candIds.forEach((cid) => {
        const r = (item.results || {})[cid];
        if (!r || (fVerdict && r.verdict !== fVerdict)) return;

        if (r.verdict === "pass") passCnt += 1;
        else if (r.verdict === "fail") failCnt += 1;
        else otherCnt += 1;

        if (r.timing?.candidate_seconds != null) {
          candSecSum += Number(r.timing.candidate_seconds);
          candSecCnt += 1;
        }
        if (r.timing?.verifier_seconds != null) {
          verSecSum += Number(r.timing.verifier_seconds);
          verSecCnt += 1;
        }
        const tok = extractTokens(r.usage);
        const cache = Object.values(r.usage?.by_model || {}).map(model => model.cache).filter(Boolean);
        const cacheInputs = cache.reduce((sum, model) => sum + (model.measured_input_tokens ?? 0), 0);
        const cacheHits = cache.reduce((sum, model) => sum + (model.read_input_tokens ?? 0), 0);
        const cachePartial = cacheInputs < (tok.input ?? cacheInputs) || r.usage?.coverage === "partial";
        const cacheRate = cacheInputs > 0 ? 100 * cacheHits / cacheInputs : null;
        const cacheLabel = cacheRate == null ? "—" : `${cacheRate.toFixed(2)}%${cachePartial ? "（部分）" : ""}`;
        const cacheHint = cacheInputs > 0 ? `${cacheHits.toLocaleString()} / ${cacheInputs.toLocaleString()} 个有缓存记录的输入 Token` : "归档中没有可用的缓存读入记录";
        if (tok.input != null) {
          inTokSum += tok.input;
          inTokCnt += 1;
        }
        if (tok.output != null) {
          outTokSum += tok.output;
          outTokCnt += 1;
        }
        const { amounts, partial, model, basis, priceDate } = extractCost(r);
        const entries = Object.entries(amounts).filter(([, value]) => value != null && Number.isFinite(Number(value)));
        if (entries.length) costCount += 1;
        partialCosts ||= partial;
        referenceCosts ||= Boolean(model) && entries.length > 0;
        for (const [currency, amount] of entries) costs[currency] = (costs[currency] || 0) + Number(amount);

        const candSec = r.timing?.candidate_seconds != null ? `${Number(r.timing.candidate_seconds).toFixed(2)}s` : "—";
        const verSec = r.timing?.verifier_seconds != null ? `${Number(r.timing.verifier_seconds).toFixed(2)}s` : "—";
        const inStr = tok.input != null ? tok.input.toLocaleString() : "—";
        const outStr = tok.output != null ? tok.output.toLocaleString() : "—";
        const gaps = r.pricing?.estimated?.gaps;
        const subscription = r.pricing?.billing_modes?.includes("subscription");
        const referenceLabel = basis === "current_profile" ? "按当前 Profile 试算" : "按配置模型估算";
        const costStr = entries.length ? formatCosts(amounts) + (model ? (partial ? "（部分估算）" : `（${referenceLabel}）`) : partial ? "（部分）" : "")
          : gaps?.unconfirmed_model ? "模型未确认"
          : gaps?.missing_breakdown ? "缺用量明细" : "—";
        const costHint = model ? `${referenceLabel}。${model} 的 API 价目表${priceDate ? `（${priceDate}）` : ""}。实际模型未经确认。`
          + (partial ? "部分用量缺少计价所需的明细。" : "") : subscription
          ? "订阅运行。此列按已确认的模型及其 API 单价估算，实际订阅费用不按试次分摊。"
          : entries.length ? "基于归档用量和价格快照的估算" : "归档中没有可显示的费用估算";
        const retries = Math.max((r.attempts || 1) - 1, 0);
        const reason = r.verdict === "pass" ? "—" : (r.reason || "—");
        rows.push({
          values: {
            verdict: VERDICT_ORDER.get(r.verdict),
            candidateSeconds: r.timing?.candidate_seconds,
            verifierSeconds: r.timing?.verifier_seconds,
            inputTokens: tok.input,
            outputTokens: tok.output,
            cacheRate,
            cost: entries.length === 1 ? entries[0][1] : null,
          },
          currency: entries.length === 1 ? entries[0][0] : null,
          html: `
          <tr class="detail-row" data-task="${esc(item.task_id)}" data-cand="${esc(cid)}" data-rep="${esc(item.repeat)}" tabindex="0" style="cursor:pointer;">
            <td class="mono" style="font-weight:600;">${esc(item.task_id)}</td>
            <td class="mono">${esc(item.repeat)}</td>
            <td class="mono">${esc(cid)}</td>
            <td>${verdictPill(r.verdict)}</td>
            <td class="mono">${candSec}</td>
            <td class="mono">${verSec}</td>
            <td class="mono"${tok.input == null ? ' title="归档中没有输入 Token 记录"' : ""}>${inStr}</td>
            <td class="mono"${tok.output == null ? ' title="归档中没有输出 Token 记录"' : ""}>${outStr}</td>
            <td class="mono" title="${esc(cacheHint)}">${cacheLabel}</td>
            <td class="mono" title="${esc(costHint)}">${esc(costStr)}</td>
            <td class="mono">${retries}</td>
            ${metricColumns.map(label => `<td class="mono">${esc(Object.hasOwn(r.metric_cells || {}, label) ? r.metric_cells[label] : "—")}</td>`).join("")}
            <td class="muted-text" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(r.reason || "")}">${esc(reason)}</td>
          </tr>`,
        });
      });
    });

    const { key, direction } = state.detailSort;
    if (key) {
      rows.sort((left, right) => {
        const a = left.values[key];
        const b = right.values[key];
        const aKnown = a != null && Number.isFinite(Number(a));
        const bKnown = b != null && Number.isFinite(Number(b));
        if (!aKnown || !bKnown) return Number(bKnown) - Number(aKnown);
        if (key === "cost" && left.currency !== right.currency) return left.currency.localeCompare(right.currency);
        return direction === "ascending" ? Number(a) - Number(b) : Number(b) - Number(a);
      });
    }

    const sortHeading = (column, label) => {
      const active = key === column;
      const indicator = !active ? "↕" : direction === "ascending" ? "↑" : "↓";
      return `<th scope="col"${active ? ` aria-sort="${direction}"` : ""}>
        <button type="button" class="detail-sort" data-sort="${column}">
          ${label} <span aria-hidden="true">${indicator}</span>
        </button>
      </th>`;
    };

    const total = rows.length;
    const valid = passCnt + failCnt;
    const passRate = valid > 0 ? `${Math.round((passCnt / valid) * 100)}%` : "—";
    const avgCandSec = candSecCnt > 0 ? `${(candSecSum / candSecCnt).toFixed(2)}s` : "—";
    const avgVerSec = verSecCnt > 0 ? `${(verSecSum / verSecCnt).toFixed(2)}s` : "—";
    const averageTokens = (sum, count) => count
      ? Math.round(sum / count).toLocaleString() + (count < total ? `（${count}/${total} 条有记录）` : "")
      : "—";
    const totalCost = formatCosts(costs) + (costCount && (partialCosts || costCount < total) ? "（已记录）" : "")
      + (referenceCosts ? "（含参考估算）" : "");

    $("#detail-table-summary").innerHTML = total ? `
      <span class="summary-chip">共 <strong>${total}</strong> 条</span>
      <span class="summary-chip pass">PASS <strong>${passCnt}</strong> (${passRate})</span>
      <span class="summary-chip fail">FAIL <strong>${failCnt}</strong></span>
      ${otherCnt ? `<span class="summary-chip warn">其他/故障 <strong>${otherCnt}</strong></span>` : ""}
      ${candIds.length === 1 ? `<span class="summary-chip">平均候选耗时 <strong>${avgCandSec}</strong></span>
      <span class="summary-chip">平均验收耗时 <strong>${avgVerSec}</strong></span>
      <span class="summary-chip">平均输入 Token <strong>${averageTokens(inTokSum, inTokCnt)}</strong></span>
      <span class="summary-chip">平均输出 Token <strong>${averageTokens(outTokSum, outTokCnt)}</strong></span>` : ""}
      <span class="summary-chip">合计费用 <strong>${esc(totalCost)}</strong></span>
    ` : `<span class="muted-text">当前筛选条件下无记录</span>`;

    $("#results-detail-table-wrap").innerHTML = rows.length ? `
      <table class="matrix-table">
        <thead>
          <tr>
            <th>任务</th>
            <th>轮次</th>
            <th>候选</th>
            ${sortHeading("verdict", "判定")}
            ${sortHeading("candidateSeconds", "候选耗时")}
            ${sortHeading("verifierSeconds", "验收耗时")}
            ${sortHeading("inputTokens", "输入 Token")}
            ${sortHeading("outputTokens", "输出 Token")}
            ${sortHeading("cacheRate", "缓存命中率")}
            ${sortHeading("cost", "费用")}
            <th>重试</th>
            ${metricColumns.map(label => `<th scope="col">${esc(label)}</th>`).join("")}
            <th>失败原因</th>
          </tr>
        </thead>
        <tbody>${rows.map(row => row.html).join("")}</tbody>
      </table>` : `<p class="muted-text">暂无明细记录。</p>`;

    $$("#results-detail-table-wrap .detail-sort").forEach(button => {
      button.addEventListener("click", () => {
        const column = button.dataset.sort;
        state.detailSort = { key: column, direction: key === column && direction === "ascending" ? "descending" : "ascending" };
        renderDetailTable(runId, matrix, candIds, fVerdict, metricColumns);
        $(`#results-detail-table-wrap [data-sort="${column}"]`).focus({ preventScroll: true });
      });
    });

    $$(".detail-row").forEach((tr) => {
      const open = () => openTrialDrawer(runId, tr.dataset.task, tr.dataset.cand, tr.dataset.rep, tr);
      tr.addEventListener("click", open);
      tr.addEventListener("keydown", event => {
        if (!["Enter", " "].includes(event.key)) return;
        event.preventDefault();
        open();
      });
    });
  }

  function renderSvgChart(cands) {
    if (!cands.length) {
      $("#results-chart-wrap").innerHTML = "";
      return;
    }
    const width = 420;
    const rowH = 70;
    const height = cands.length * rowH + 24;
    const bars = cands.map((c, i) => {
      const y = 12 + i * rowH;
      const barW = c.planned ? Math.round(c.passed / c.planned * 395) : 0;
      return `
        <g transform="translate(0, ${y})">
          <text x="0" y="16" fill="#0F172A" font-size="12" font-family="JetBrains Mono, monospace"><title>${esc(c.id)}</title>${esc(c.id.length > 48 ? c.id.slice(0, 47) + "…" : c.id)}</text>
          <text x="0" y="36" fill="#64748B" font-size="11" font-family="JetBrains Mono, monospace">通过 ${c.passed}/${c.planned} · 已判 ${c.passed + c.failed}/${c.planned} · ${c.tokens?.toLocaleString() ?? "—"} tok</text>
          <rect x="0" y="44" width="395" height="12" rx="4" fill="#E2E8F0" />
          <rect x="0" y="44" width="${barW}" height="12" rx="4" fill="#2563EB" />
        </g>`;
    }).join("");

    $("#results-chart-wrap").innerHTML = `
      <svg viewBox="0 0 ${width} ${height}" width="100%" role="img" aria-label="各候选通过数与 Token 对比图">
        ${bars}
      </svg>`;
  }

  // ---------- Trial Detail Drawer ----------
  async function openTrialDrawer(runId, taskId, candId, repeat, trigger = document.activeElement, attempt = null) {
    const request = ++state.drawerRequest;
    const params = new URLSearchParams({ task: taskId, candidate: candId, repeat });
    if (attempt) params.set("attempt", attempt);
    const trialUrl = `/api/runs/${encodeURIComponent(runId)}/trial?${params}`;
    state.drawerTrigger = trigger;
    $("#drawer-title").textContent = `${taskId} / ${candId} (round ${repeat})`;
    $("#drawer-subtitle").textContent = "";
    $("#drawer-body").textContent = "正在读取试次详情…";
    $("#drawer-backdrop").classList.remove("hidden");
    $("#trial-drawer").classList.remove("hidden");
    $("#btn-close-drawer").focus();
    let data;
    if (runId === MOCK_RUN_ID) {
      const row = MOCK_DETAIL.report.matrix.find(m => m.task_id === taskId && m.repeat === Number(repeat));
      const res = row?.results?.[candId] || {};
      data = {
        prompt: `Task: ${taskId}\n\nFix the issue cleanly, ensure all unit tests pass, and avoid modifying test fixtures.`,
        record: { verdict: res.verdict, reason: res.reason, attempt: res.attempts },
        timing: res.timing,
        usage: res.usage,
        candidate_stdout: `[mock] Executing ${candId} on ${taskId}...\nFinished in ${res.timing?.candidate_seconds ?? 0}s.`,
        candidate_stderr: res.verdict === "fail" ? `Traceback / Failure:\n${res.reason}` : "",
        verdict: { verdict: res.verdict, reason: res.reason },
      };
    } else {
      try {
        data = await api(trialUrl);
      } catch (error) {
        if (request === state.drawerRequest) $("#drawer-body").textContent = "无法读取试次详情：" + error.message;
        return;
      }
    }
    if (request !== state.drawerRequest) return;
    $("#drawer-subtitle").textContent = data.record?.reason || data.verdict?.reason || "";

    const seconds = value => Number.isFinite(value) ? `${value.toFixed(2)}s` : "—";
    const blocks = [
      data.record ? `<div class="field"><label>状态与耗时</label><div>${verdictPill(data.record.verdict)}</div>
        <div class="mono">候选 ${seconds(data.timing?.candidate_seconds)} · 验收 ${seconds(data.timing?.verifier_seconds)}${Number.isInteger(data.record.attempt) ? ` · 第 ${data.record.attempt} 次尝试` : ""}</div></div>` : "",
      data.prompt ? `<div class="field"><label>归档题目</label><pre class="code-block">${esc(data.prompt)}</pre></div>` : "",
      data.candidate_stdout ? `<div class="field"><label>候选 stdout</label><pre class="code-block">${esc(data.candidate_stdout)}</pre></div>` : "",
      data.candidate_stderr ? `<div class="field"><label>候选 stderr</label><pre class="code-block">${esc(data.candidate_stderr)}</pre></div>` : "",
      data.distributed_log ? `<div class="field"><label>分布式训练日志</label><pre class="code-block">${esc(data.distributed_log)}</pre></div>` : "",
      data.verifier_stdout ? `<div class="field"><label>验收 stdout</label><pre class="code-block">${esc(data.verifier_stdout)}</pre></div>` : "",
      data.verifier_stderr ? `<div class="field"><label>验收 stderr</label><pre class="code-block">${esc(data.verifier_stderr)}</pre></div>` : "",
      data.reviewer_stdout ? `<div class="field"><label>验收 Agent stdout</label><pre class="code-block">${esc(data.reviewer_stdout)}</pre></div>` : "",
      data.reviewer_stderr ? `<div class="field"><label>验收 Agent stderr</label><pre class="code-block">${esc(data.reviewer_stderr)}</pre></div>` : "",
      data.runner_error ? `<div class="field"><label>运行错误日志</label><pre class="code-block">${esc(data.runner_error)}</pre></div>` : "",
      data.verdict ? `<div class="field"><label>${data.judgment ? "judgment.json" : "verdict.json"}</label><pre class="code-block">${esc(JSON.stringify(data.verdict, null, 2))}</pre></div>` : "",
      data.usage ? `<div class="field"><label>usage.json</label><pre class="code-block">${esc(JSON.stringify(data.usage, null, 2))}</pre></div>` : "",
    ].filter(Boolean).join("");

    $("#drawer-body").innerHTML = blocks || `<p class="muted-text">暂无详细日志。</p>`;
    if (data.delivery_files?.length) renderDeliveryFiles(trialUrl, data.delivery_files);
  }

  function closeDrawer() {
    state.drawerRequest += 1;
    $("#drawer-backdrop").classList.add("hidden");
    $("#trial-drawer").classList.add("hidden");
    (state.drawerTrigger?.isConnected ? state.drawerTrigger : $("#run-selector")).focus();
  }

  function renderDeliveryFiles(trialUrl, files) {
    const list = document.createElement("details");
    list.innerHTML = `<summary>交付物预览（${files.length} 个文件）</summary>` + files.map(file =>
      `<details class="field"><summary class="mono">${esc(file.path)}</summary><pre class="code-block"></pre></details>`).join("");
    list.querySelectorAll("details").forEach((item, index) => {
      const preview = item.querySelector("pre");
      item.addEventListener("toggle", async () => {
        if (!item.open || item.dataset.preview) return;
        item.dataset.preview = "loading";
        preview.textContent = "正在读取文件…";
        try {
          const data = await api(trialUrl + "&file=" + encodeURIComponent(files[index].path));
          preview.textContent = data.preview || "文件为空。";
          item.dataset.preview = "loaded";
        } catch (error) {
          preview.textContent = "无法读取文件：" + error.message;
          delete item.dataset.preview;
        }
      });
    });
    $("#drawer-body").append(list);
  }

  function handleDrawerKey(event) {
    const drawer = $("#trial-drawer");
    if (drawer.classList.contains("hidden")) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeDrawer();
      return;
    }
    if (event.key !== "Tab") return;
    const controls = [...drawer.querySelectorAll("button, select, textarea, input, summary")].filter(control => !control.disabled);
    const boundary = event.shiftKey ? controls[0] : controls.at(-1);
    if (document.activeElement !== boundary) return;
    event.preventDefault();
    (event.shiftKey ? controls.at(-1) : controls[0]).focus();
  }

  // ---------- Event Wiring ----------
  function initEvents() {
    $("#config-form-view").addEventListener("input", event => {
      if (event.target.id !== "cfg-distributed-task") markPreflightStale();
    });
    $("#yaml-editor").addEventListener("input", markPreflightStale);
    $$(".nav-tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

    $("#mode-form-btn").addEventListener("click", () => configAction(() => switchEditMode("form")));
    $("#mode-yaml-btn").addEventListener("click", () => configAction(() => switchEditMode("yaml")));

    $("#cfg-tasks-dir").addEventListener("change", refreshDistributedTasks);
    $("#cfg-project-profile").addEventListener("change", renderDistributedPool);
    $("#cfg-project-profile").addEventListener("change", renderInheritedSettings);
    $("#btn-refresh-distributed-tasks").addEventListener("click", refreshDistributedTasks);
    $("#cfg-distributed-task").addEventListener("change", showDistributedTask);
    $("#cfg-distributed-mode").addEventListener("change", changeDistributedTask);
    $("#cfg-distributed-nodes").addEventListener("input", changeDistributedTask);
    $("#cfg-distributed-devices").addEventListener("input", changeDistributedTask);
    $("#cfg-distributed-accelerator").addEventListener("change", changeDistributedTask);

    $("#btn-add-candidate").addEventListener("click", () => {
      try {
        const cands = collectCandidates();
        let number = 1;
        while (cands.some(candidate => candidate.id === "cand-" + number)) number += 1;
        renderCandidates([...cands, { id: "cand-" + number, kind: "workflow", path: "./workflow.py" }]);
        markPreflightStale();
      } catch (error) {
        toast(error.message, "err");
      }
    });

    $("#btn-save-config").addEventListener("click", () => configAction(() => saveConfig({ preflight: false })));
    $("#btn-save-check").addEventListener("click", () => configAction(saveConfig));
    $("#btn-run-check").addEventListener("click", () => configAction(() => runPreflight(true)));
    $("#btn-save-run").addEventListener("click", () => configAction(startEvaluationRun));
    $("#btn-config-assistant").addEventListener("click", openConfigAssistant);
    $("#btn-close-config-assistant").addEventListener("click", () => $("#config-assistant-dialog").close());
    $("#config-assistant-form").addEventListener("submit", generateConfigDraft);
    $("#btn-apply-config-draft").addEventListener("click", applyConfigDraft);
    $("#btn-global-run").addEventListener("click", () => configAction(startEvaluationRun));
    $("#btn-goto-results").addEventListener("click", () => {
      openFinishedRun(state.liveRunId).catch(error => toast(error.message, "err"));
    });
    $("#live-trials-grid").addEventListener("click", event => {
      const button = event.target.closest("button[data-task]");
      if (!button || !state.liveRunId) return;
      const { task, cand, repeat } = button.dataset;
      openTrialDrawer(state.liveRunId, task, cand, repeat, button);
    });

    $("#run-selector").addEventListener("change", (e) => {
      state.selectedRunId = e.target.value;
      loadRunDetail(state.selectedRunId).catch((err) => toast(err.message, "err"));
    });

    const applyFilterChange = () => {
      state.filters.task = $("#filter-task").value;
      state.filters.candidate = $("#filter-cand").value;
      state.filters.verdict = $("#filter-verdict").value;
      const active = Boolean(state.filters.task || state.filters.candidate || state.filters.verdict);
      $("#btn-reset-filters").classList.toggle("hidden", !active);
      if (state.runDetail) renderResults(state.runDetail);
    };
    $("#filter-task").addEventListener("change", applyFilterChange);
    $("#filter-cand").addEventListener("change", applyFilterChange);
    $("#filter-verdict").addEventListener("change", applyFilterChange);
    $("#btn-reset-filters").addEventListener("click", () => {
      $("#filter-task").value = "";
      $("#filter-cand").value = "";
      $("#filter-verdict").value = "";
      applyFilterChange();
    });

    $("#btn-refresh-runs").addEventListener("click", () => loadWorkspace(true).catch((e) => toast(e.message, "err")));
    $("#btn-load-mock").addEventListener("click", () => {
      state.selectedRunId = MOCK_RUN_ID;
      $("#run-selector").value = MOCK_RUN_ID;
      loadRunDetail(MOCK_RUN_ID);
      toast("已切换到 6 题 × 3 候选的 Mock 演示数据");
    });

    $("#profile-selector").addEventListener("change", async (e) => {
      const selector = e.target;
      selector.disabled = true;
      try {
        const result = await api("/api/profiles", { method: "PUT", body: JSON.stringify({ default_profile: selector.value }) });
        selector.value = result.default_profile;
        selector.dataset.saved = selector.value;
        state.profileCatalog.default_profile = selector.value;
        renderProjectProfile();
        renderDistributedPool();
        toast(`默认 Profile 已切换为 ${selector.value}`);
        await runPreflight();
      } catch (err) {
        selector.value = selector.dataset.saved;
        toast(err.message, "err");
      } finally {
        selector.disabled = false;
      }
    });

    $("#btn-test-profile").addEventListener("click", async event => {
      const button = event.currentTarget;
      const name = $("#profile-edit-target").value;
      button.disabled = true;
      showProfileMessage("正在检查已保存的 " + name + "…");
      try {
        const result = await api("/api/test-profile", { method: "PUT", body: JSON.stringify({name}) });
        const details = [...result.issues.map(item => item.message),
          ...result.runtime.map(runtimeSummary)].join(" ");
        showProfileMessage(name + (result.ok ? " 预检通过 " : " 预检未通过 ") + details, !result.ok);
      } catch (error) {
        showProfileMessage(error.message, true);
      } finally {
        button.disabled = !$("#profile-edit-target").value;
      }
    });
    $("#btn-manage-profiles").addEventListener("click", openProfileEditor);
    $("#btn-close-profiles").addEventListener("click", () => $("#profile-dialog").close());
    $("#profile-api-key-form").addEventListener("submit", saveProfileKey);
    $("#profile-dialog").addEventListener("close", () => {
      $("#profile-openai-key").value = "";
      $("#profile-report-key").value = "";
      $("#profile-ssh-workers").querySelectorAll('[data-worker="password"]').forEach(input => { input.value = ""; });
    });
    $("#profile-dialog").addEventListener("cancel", event => {
      if ($("#btn-save-profile").disabled) event.preventDefault();
    });
    $("#profile-edit-target").addEventListener("change", event => fillProfileEditor(event.target.value));
    $("#profile-runtime").addEventListener("change", () => {
      syncProfileRuntime();
      syncProfileModelPicker();
    });
    $("#profile-credentials").addEventListener("change", syncProfileRuntime);
    $("#profile-runner-location").addEventListener("change", syncProfileRuntime);
    $("#profile-distributed-backend").addEventListener("change", syncProfileRuntime);
    $("#btn-add-ssh-worker").addEventListener("click", () => workerControl(addTrainingWorker(), "host").focus());
    $("#profile-harness").addEventListener("change", syncProfileModelPicker);
    $("#profile-model").addEventListener("input", renderProfileModelPicker);
    $("#profile-model-choice").addEventListener("change", event => {
      $("#profile-model").value = event.target.value;
    });
    $("#btn-reload-profile-models").addEventListener("click", loadProfileModels);
    $("#profile-form").addEventListener("submit", saveProfileEditor);
    $("#profile-report-mode").addEventListener("change", syncReportEditor);
    $("#profile-report-auth").addEventListener("change", syncReportEditor);
    $("#profile-report-cli").addEventListener("change", () => {
      reportProviderOptions();
      $("#profile-report-key").value = "";
      syncReportEditor();
    });
    $("#profile-report-provider").addEventListener("change", event => {
      const preset = reportProviders[$("#profile-report-cli").value].find(([id]) => id === event.target.value);
      $("#profile-report-url").value = preset?.[2] || "";
      $("#profile-report-key").value = "";
      syncReportEditor();
    });
    $("#btn-check-report-agent").addEventListener("click", checkReportEditor);
    $("#profile-report-url").addEventListener("input", () => {
      $("#profile-report-key").value = "";
      syncReportEditor();
    });
    $("#btn-retry-report").addEventListener("click", () => retryReport().catch(error => toast(error.message, "err")));

    $("#btn-close-drawer").addEventListener("click", closeDrawer);
    $("#drawer-backdrop").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", handleDrawerKey);
    window.addEventListener("beforeunload", event => {
      if (hasDraftEdits()) {
        event.preventDefault();
        event.returnValue = "";
      }
    });
  }

  async function boot() {
    initEvents();
    setEditActions();
    await loadWorkspace();
    const job = state.workspace.latest_job;
    if (job) followJob(job, job.status === "running");
    await Promise.all([loadProfiles(), loadConfig()]);
    if (!state.canEdit) {
      $("#yaml-editor").readOnly = true;
      for (const field of $$("#config-form-view input, #config-form-view select, #config-form-view button")) {
        field.disabled = true;
      }
    }
  }

  boot().catch((err) => toast(`初始化失败: ${err.message}`, "err"));
})();
