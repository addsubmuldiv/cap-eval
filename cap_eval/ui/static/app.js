(() => {
  const state = {
    workspace: null,
    configData: null,
    formBase: {},
    formValues: {},
    editMode: "form",
    configBusy: false,
    runs: [],
    selectedRunId: null,
    runDetail: null,
    activeJobId: null,
    liveRunId: null,
    pollTimer: null,
    pollVersion: 0,
    runDetailRequest: 0,
    drawerRequest: 0,
    drawerTrigger: null,
    filters: { task: "", candidate: "", verdict: "" },
  };

  const MOCK_RUN_ID = "__mock_demo__";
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
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function switchTab(tabName) {
    $$(".nav-tab").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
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
    $("#ctx-workspace").textContent = ws.workspace;
    $("#ctx-config").textContent = ws.config_exists ? ws.config_path : `${ws.config_path} (未创建)`;
    state.runs = ws.runs || [];
    if (!state.selectedRunId || (state.selectedRunId !== MOCK_RUN_ID && !state.runs.some(run => run.id === state.selectedRunId))) {
      state.selectedRunId = state.runs.length ? state.runs[0].id : MOCK_RUN_ID;
    }
    renderRunSelector();
    if (refreshDetail || state.runDetail?.id !== state.selectedRunId) await loadRunDetail(state.selectedRunId, refreshDetail);
  }

  function renderRunSelector() {
    const sel = $("#run-selector");
    const realOpts = state.runs
      .map((r) => `<option value="${esc(r.id)}">${esc(r.id)} (${r.task_count ?? "?"} 题)</option>`)
      .join("");
    sel.innerHTML = `<option value="${MOCK_RUN_ID}">演示数据: skill-vs-workflow (Mock 6题)</option>` + realOpts;
    if (state.selectedRunId) sel.value = state.selectedRunId;
  }

  async function loadProfiles() {
    const data = await api("/api/profiles");
    const sel = $("#profile-selector");
    const names = Object.keys(data.profiles || {});
    sel.innerHTML = names.map((n) => `<option value="${esc(n)}">${esc(n)}</option>`).join("");
    sel.value = data.default_profile || "local-auto";
    sel.dataset.saved = sel.value;

    $("#env-keys-strip").innerHTML = Object.entries(data.env_keys || {})
      .map(([k, ok]) => `<span class="env-pill ${ok ? "ready" : ""}">${esc(k)}: ${ok ? "已就绪" : "未设置"}</span>`)
      .join("");
  }

  // ---------- Config Editor ----------
  const candidateSources = new WeakMap();
  const configFieldIds = ["cfg-tasks-dir", "cfg-reference", "cfg-verifier-kind", "cfg-verifier-target",
    "cfg-repeats", "cfg-timeout", "cfg-vtimeout", "cfg-cards", "cfg-pricing", "cfg-image"];
  const copyConfig = value => JSON.parse(JSON.stringify(value));

  async function loadConfig() {
    const data = await api("/api/project-config");
    loadConfigIntoEditor(data);
    if (data.config_error) {
      showEditMode("yaml");
      renderPreflight({ ok: false, issues: [{ field: "eval.yaml", severity: "error", message: data.config_error }] });
    } else if (data.exists) {
      await runPreflight();
    }
  }

  function loadConfigIntoEditor(data) {
    state.configData = data;
    $("#yaml-editor").value = data.yaml || "";
    populateFormFromConfig(data.config || {});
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

  function populateFormFromConfig(cfg) {
    state.formBase = cfg;
    const cands = Array.isArray(cfg.candidates) ? cfg.candidates : [];
    renderCandidates(cands);
    const tasks = cfg.tasks || {};
    $("#cfg-tasks-dir").value = tasks.directory || "./tasks";
    $("#cfg-reference").value = cfg.reference || "";
    const ver = cfg.verifier || {};
    setSelectValue("#cfg-verifier-kind", ver.kind || "script");
    $("#cfg-verifier-target").value = ver.kind === "agent" ? (ver.rubric || "") : (ver.path || "");
    updateVerifierTargetLabel();

    const defs = cfg.defaults || {};
    $("#cfg-repeats").value = cfg.repeats ?? 1;
    $("#cfg-timeout").value = defs.timeout_seconds ?? 600;
    $("#cfg-vtimeout").value = defs.verifier_timeout_seconds ?? 60;
    $("#cfg-cards").value = defs.cards ?? 0;
    setSelectValue("#cfg-pricing", cfg.pricing || "official");
    $("#cfg-image").value = cfg.image || "";
    state.formValues = Object.fromEntries(configFieldIds.map(id => [id, $("#" + id).value]));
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
      lbl.innerHTML = `验收路径 (<code class="mono">verifier.path</code>)`;
      inp.placeholder = "./verify.py";
      inp.disabled = false;
    }
  }

  function formatCommand(args) {
    return args.map(arg => !arg || /[\s"']/.test(arg) ? JSON.stringify(arg) : arg).join(" ");
  }

  function commandArgs(target) {
    if (target.startsWith("[")) {
      const args = JSON.parse(target);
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
    return Object.fromEntries(["id", "kind", "target", "model"].map(key => [key, row.querySelector(".cand-" + key).value]));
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
        const target = Array.isArray(c.command)
          ? formatCommand(c.command)
          : (c.path || "");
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
              <label>${kind === "workflow" ? "路径或启动命令" : "Skill 路径 (agent 可留空)"}</label>
              <input type="text" class="text-input mono cand-target" value="${esc(target)}" placeholder="${kind === "agent" ? "(裸 Agent 无需路径)" : "../path/to/skill_or_script"}" title="复杂启动命令可输入 JSON 字符串数组" />
            </div>
            <div class="field">
              <label>模型 (可选)</label>
              <input type="text" class="text-input mono cand-model" value="${esc(c.model || "")}" placeholder="auto" />
            </div>
            <button type="button" class="btn btn-sm btn-danger cand-del" title="删除此候选">删除</button>
          </div>
        </div>`;
      })
      .join("");

    $$(".cand-row").forEach((row, index) => {
      candidateSources.set(row, { original: cands[index], values: candidateValues(row) });
      row.querySelector(".cand-del").addEventListener("click", () => row.remove());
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
      for (const key of ["id", "kind", "model"]) {
        if (current[key] !== values[key]) patchValue(updated, key, current[key].trim());
      }
      if (current.target !== values.target) {
        const target = current.target.trim();
        delete updated.path;
        delete updated.command;
        if (!target) return updated;
        if (current.kind === "skill" && !target.startsWith("[")) updated.path = target;
        else {
          const args = commandArgs(target);
          if (args.length === 1 && current.kind === "workflow" && !original.command && !target.startsWith("[")) updated.path = args[0];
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
      base.tasks = { ...base.tasks, directory: value("cfg-tasks-dir") };
    }
    for (const [id, key] of [["cfg-reference", "reference"], ["cfg-pricing", "pricing"], ["cfg-image", "image"]]) {
      if (changed(id)) patchValue(base, key, value(id));
    }
    if (changed("cfg-repeats")) patchValue(base, "repeats", numeric("cfg-repeats"));
    for (const [id, key] of [["cfg-timeout", "timeout_seconds"], ["cfg-vtimeout", "verifier_timeout_seconds"], ["cfg-cards", "cards"]]) {
      if (changed(id)) patchValue(base.defaults ??= {}, key, numeric(id));
    }
    if (changed("cfg-verifier-kind") || changed("cfg-verifier-target")) {
      const verifier = base.verifier ??= {};
      const kind = value("cfg-verifier-kind");
      if (changed("cfg-verifier-kind")) {
        const oldKey = verifier.kind === "agent" ? "rubric" : verifier.kind === "script" ? "path" : null;
        if (oldKey) delete verifier[oldKey];
        verifier.kind = kind;
      }
      if (kind === "agent") patchValue(verifier, "rubric", value("cfg-verifier-target"));
      if (kind === "script") patchValue(verifier, "path", value("cfg-verifier-target"));
    }
    return base;
  }

  function draftPayload() {
    if (state.editMode === "form") {
      const config = collectConfigFromForm();
      if (JSON.stringify(config) !== JSON.stringify(state.formBase)) return { config };
    }
    return { yaml: $("#yaml-editor").value };
  }

  function showEditMode(mode) {
    state.editMode = mode;
    $("#mode-form-btn").classList.toggle("active", mode === "form");
    $("#mode-yaml-btn").classList.toggle("active", mode === "yaml");
    $("#config-form-view").classList.toggle("hidden", mode !== "form");
    $("#config-yaml-view").classList.toggle("hidden", mode !== "yaml");
  }

  async function switchEditMode(mode) {
    if (state.editMode === mode) return;
    const payload = draftPayload();
    if (mode === "yaml" && payload.yaml !== undefined) {
      showEditMode(mode);
      return;
    }
    const draft = await api("/api/project-config/draft", { method: "POST", body: JSON.stringify(payload) });
    $("#yaml-editor").value = draft.yaml;
    populateFormFromConfig(draft.config);
    showEditMode(mode);
  }

  async function saveConfig() {
    const payload = { ...draftPayload(), revision: state.configData.revision };
    const res = await api("/api/project-config", { method: "PUT", body: JSON.stringify(payload) });
    if (res.saved) loadConfigIntoEditor({ ...res, exists: true });
    renderPreflight(res.check);
    toast(res.saved ? "配置已保存，预检通过" : "预检未通过，草稿尚未写入文件", res.saved ? "ok" : "err");
    return res.check;
  }

  async function configAction(action) {
    if (state.configBusy || !state.configData) return;
    state.configBusy = true;
    const editors = [$("#config-form-view"), $("#config-yaml-view")];
    for (const editor of editors) editor.inert = true;
    try {
      await action();
    } catch (error) {
      toast(error.message, "err");
    } finally {
      for (const editor of editors) editor.inert = false;
      state.configBusy = false;
    }
  }

  async function runPreflight() {
    const res = await api("/api/project-config/check", { method: "POST", body: JSON.stringify({}) });
    renderPreflight(res);
    return res;
  }

  function renderPreflight(res) {
    const pill = $("#preflight-status-pill");
    pill.className = `status-pill ${res.ok ? "pass" : "fail"}`;
    pill.textContent = res.ok ? "预检通过" : "存在问题";

    const issues = res.issues || [];
    const cands = res.candidates || [];
    const tasks = res.tasks || [];

    const issuesHtml = issues.length
      ? issues.map((i) => `<div class="status-pill ${i.severity === "error" ? "fail" : "warn"}" style="width:100%;justify-content:flex-start;">${esc(i.field)}: ${esc(i.message)}</div>`).join("")
      : `<div class="status-pill pass" style="width:100%;justify-content:flex-start;">✓ 未发现配置或环境阻塞项</div>`;

    const candsHtml = cands.map((c) => `
      <div style="display:flex;justify-content:space-between;font-size:12px;padding:4px 0;border-bottom:1px solid var(--border);">
        <span class="mono">${esc(c.id)}</span>
        <span class="muted-text mono">${esc(c.kind || "command")} · ${esc(c.model || res.requested_model || "-")}</span>
      </div>`).join("");

    $("#preflight-body").innerHTML = `
      ${issuesHtml}
      <div class="field"><label>Profile</label><div class="mono">${esc(res.profile ?? (res.ok ? "none" : "—"))}</div></div>
      <div class="field"><label>候选 (${cands.length})</label><div>${candsHtml || '<span class="muted-text">无</span>'}</div></div>
      <div class="field"><label>已发现题目 (${tasks.length})</label><div class="mono" style="font-size:12px;">${tasks.map((t) => esc(t.id)).join(", ") || "无"}</div></div>
    `;
  }

  // ---------- Live Run & Polling ----------
  async function startEvaluationRun() {
    if (state.activeJobId) {
      switchTab("live");
      return;
    }
    const check = await saveConfig();
    if (!check.ok) {
      toast("预检未通过，请先修复右侧标红问题", "err");
      return;
    }
    const started = await api("/api/run", { method: "POST", body: JSON.stringify({ revision: state.configData.revision }) });
    followJob(started, true);
  }

  function followJob(job, showLive = false) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    const version = ++state.pollVersion;
    state.activeJobId = job.status === "running" ? job.job_id : null;
    state.liveRunId = job.run_id;
    $("#live-run-id").textContent = job.run_id;
    $("#live-badge").classList.toggle("hidden", job.status !== "running");
    $("#btn-goto-results").classList.add("hidden");
    renderLiveJob(job);
    if (showLive) switchTab("live");
    let disconnected = false;
    const tick = async () => {
      let delay = 1200;
      try {
        const updated = await api(`/api/run/${encodeURIComponent(job.job_id)}`);
        if (version !== state.pollVersion) return;
        renderLiveJob(updated);
        disconnected = false;
        if (updated.status !== "running") {
          state.activeJobId = null;
          state.pollTimer = null;
          $("#live-badge").classList.add("hidden");
          $("#btn-goto-results").classList.toggle("hidden", !updated.progress?.has_report);
          loadWorkspace(true).catch(error => toast(error.message, "err"));
          if (job.status === "running") {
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

  function renderLiveJob(job) {
    const p = job.progress || {};
    const total = p.total || 0;
    const completed = p.completed || 0;
    const counts = p.counts || {};
    const pct = total > 0 ? Math.round((completed / total) * 100) : 0;

    $("#live-kpi-progress").textContent = `${completed} / ${total}`;
    $("#live-progress-bar").style.width = `${pct}%`;
    $("#live-kpi-pass").textContent = counts.pass ?? 0;
    $("#live-kpi-fail").textContent = counts.fail ?? 0;
    $("#live-kpi-other").textContent = (counts.pending ?? 0) + (counts.infra_error ?? 0) + (counts.verification_error ?? 0);

    const statusEl = $("#live-job-status");
    statusEl.className = `status-pill ${job.status === "running" ? "info" : job.status === "done" ? "pass" : "fail"}`;
    statusEl.textContent = job.exit_code === 2 ? "无有效验收" : job.status.toUpperCase();

    const con = $("#live-console");
    const logs = job.logs?.length ? job.logs.join("\n") : "正在初始化运行环境...";
    if (con.textContent !== logs) {
      const scrollTop = con.scrollTop;
      const following = con.scrollHeight - con.scrollTop - con.clientHeight < 12;
      con.textContent = logs;
      con.scrollTop = following ? con.scrollHeight : scrollTop;
    }

    const trials = p.trials || [];
    if (trials.length) {
      $("#live-trials-grid").innerHTML = trials
        .map((t) => `
          <div class="trial-tile ${t.status === "running" ? "running" : ""}">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;">
              <span class="mono" style="font-size:12px;font-weight:600;">${esc(t.task_id)}</span>
              ${verdictPill(t.status)}
            </div>
            <div class="muted-text mono" style="font-size:11px;">${esc(t.candidate_id)} · round ${t.repeat}</div>
          </div>`)
        .join("");
    } else {
      $("#live-trials-grid").textContent = "等待执行计划…";
    }
  }

  // ---------- Results Dashboard ----------
  async function loadRunDetail(runId, keepFilters = false) {
    if (!runId) return;
    const request = ++state.runDetailRequest;
    const detail = runId === MOCK_RUN_ID ? MOCK_DETAIL : await api(`/api/runs/${encodeURIComponent(runId)}`);
    if (request !== state.runDetailRequest) return;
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
    if (!report) {
      $("#results-kpi").innerHTML = "";
      $("#results-matrix-wrap").innerHTML = `<p class="muted-text">该运行尚未生成 report.json。</p>`;
      $("#results-chart-wrap").innerHTML = "";
      $("#detail-table-summary").innerHTML = "";
      $("#results-detail-table-wrap").innerHTML = "";
      return;
    }

    const cands = report.candidates || [];
    const coveredTokens = cands.map(candidateTokens).filter(value => value != null);
    const totalTokens = coveredTokens.length ? coveredTokens.reduce((sum, value) => sum + value, 0).toLocaleString() : "—";
    const planned = report.task_count * report.repeats;
    const comparable = planned > 0 && cands.length > 0 && report.single_run_decision?.grade !== "incompatible"
      && cands.every(c => c.valid_runs === planned && (c.planned_runs ?? planned) === planned);
    const bestCount = comparable ? cands.reduce((max, c) => Math.max(max, c.passed_runs), 0) : null;
    const highest = comparable ? cands.filter(c => c.passed_runs === bestCount) : [];
    const best = highest.length === 1 && bestCount > 0 ? highest[0] : null;
    const candidateMedian = best ? medianPassedTime(report.matrix, best) : null;
    const bestLatency = candidateMedian != null ? candidateMedian.toFixed(2) + "s" : "—";
    const costPerPass = best?.all_attempts?.cost_per_pass ??
      (best?.cost_usd != null && best.passed_runs ? { USD: best.cost_usd / best.passed_runs } : {});

    const bestRate = comparable ? `${bestCount}/${planned} (${Math.round(bestCount / planned * 100)}%)` : "";
    $("#results-kpi").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">最高通过率候选</div>
        <div class="kpi-value mono text-pass">${highest.length === 1 ? esc(highest[0].id) : highest.length > 1 ? `${highest.length} 个候选并列` : "—"}</div>
        <div class="kpi-sub">${highest.length > 1 ? highest.map(c => esc(c.id)).join("、") + " · " : ""}${bestRate || "当前结果不足以比较通过率"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">题库与轮次</div>
        <div class="kpi-value mono">${report.task_count || 0} 题 × ${report.repeats || 1} 轮</div>
        <div class="kpi-sub">${cands.length} 个候选同场对比</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">累计实测 Token</div>
        <div class="kpi-value mono">${totalTokens}</div>
        <div class="kpi-sub">${coveredTokens.length === cands.length ? "跨全部候选尝试总和" : "已记录 " + coveredTokens.length + "/" + cands.length + " 个候选"}</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">耗时 / 单题成本</div>
        <div class="kpi-value mono">${bestLatency}</div>
        <div class="kpi-sub">${best ? `每次通过成本: ${esc(formatCosts(costPerPass))}` : "各候选的耗时与费用见明细"}</div>
      </div>`;

    const fullMatrix = report.matrix || [];
    const allCandIds = cands.map((c) => c.id);
    const { task: fTask, candidate: fCand, verdict: fVerdict } = state.filters;

    const candIds = fCand ? allCandIds.filter((id) => id === fCand) : allCandIds;
    const matrix = fullMatrix.filter((row) => {
      if (fTask && row.task_id !== fTask) return false;
      if (fVerdict) {
        return candIds.some((cid) => (row.results || {})[cid]?.verdict === fVerdict);
      }
      return true;
    });

    const rowsHtml = matrix.map((row) => {
      const cells = candIds.map((cid) => {
        const r = (row.results || {})[cid];
        if (!r || (fVerdict && r.verdict !== fVerdict)) return `<td><span class="muted-text">—</span></td>`;
        const sec = r.timing?.candidate_seconds != null ? `${Number(r.timing.candidate_seconds).toFixed(2)}s` : "";
        const tok = r.usage?.observed_total_tokens != null ? `${r.usage.observed_total_tokens} tok` : "";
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

    const filteredCands = fCand ? cands.filter((c) => c.id === fCand) : cands;
    renderSvgChart(filteredCands);
    renderDetailTable(detail.id, matrix, candIds, fVerdict);
  }

  function candidateTokens(candidate) {
    const usage = candidate.all_attempts?.usage || candidate.usage;
    if (!usage || usage.observed_total_tokens == null) return null;
    if (usage.coverage && !usage.coverage.complete && !Object.keys(usage.by_model || {}).length) return null;
    return usage.observed_total_tokens;
  }

  function medianPassedTime(matrix, candidate) {
    const seconds = (matrix || []).map(row => row.results?.[candidate.id])
      .filter(trial => trial?.verdict === "pass" && (trial.timing?.candidate_status === "completed"
        || (trial.timing?.candidate_status === "exited" && trial.timing.candidate_returncode === 0)))
      .map(trial => trial.timing?.candidate_seconds).filter(Number.isFinite).sort((a, b) => a - b);
    if (!seconds.length) return candidate.median_seconds ?? null;
    const middle = Math.floor(seconds.length / 2);
    return seconds.length % 2 ? seconds[middle] : (seconds[middle - 1] + seconds[middle]) / 2;
  }

  function extractTokens(usage) {
    if (!usage) return { input: null, output: null };
    if (usage.input_tokens != null || usage.output_tokens != null) {
      return { input: usage.input_tokens ?? null, output: usage.output_tokens ?? null };
    }
    const byModel = usage.by_model;
    if (!byModel || typeof byModel !== "object" || !Object.keys(byModel).length) {
      return { input: null, output: null };
    }
    let inp = 0;
    let out = 0;
    let hasIn = false;
    let hasOut = false;
    Object.values(byModel).forEach((m) => {
      if (!m || typeof m !== "object") return;
      const iVal = (m.uncached_input_tokens ?? 0) + (m.cache_read_input_tokens ?? 0) + (m.cache_write_input_tokens ?? 0);
      if (m.uncached_input_tokens != null || m.cache_read_input_tokens != null || m.cache_write_input_tokens != null) {
        inp += iVal;
        hasIn = true;
      }
      if (m.output_tokens != null) {
        out += m.output_tokens;
        hasOut = true;
      }
    });
    return { input: hasIn ? inp : null, output: hasOut ? out : null };
  }

  function extractCost(trial) {
    const pricing = trial.pricing?.estimated;
    if (pricing?.total) return { amounts: pricing.total, partial: false };
    if (pricing?.observed && Object.keys(pricing.observed).length) return { amounts: pricing.observed, partial: true };
    const usage = trial.usage;
    const usd = usage?.cost_usd ?? usage?.total_cost;
    return { amounts: usd != null ? { USD: usd } : usage?.by_currency || {}, partial: false };
  }

  function formatCosts(amounts) {
    const formatted = Object.entries(amounts).filter(([, value]) => value != null && Number.isFinite(Number(value)))
      .map(([currency, value]) => (currency === "USD" ? "$" : currency + " ") + Number(value).toFixed(4));
    return formatted.join(" / ") || "—";
  }

  function renderDetailTable(runId, matrix, candIds, fVerdict = "") {
    const rows = [];
    let passCnt = 0, failCnt = 0, otherCnt = 0;
    let candSecSum = 0, candSecCnt = 0;
    let verSecSum = 0, verSecCnt = 0;
    let inTokSum = 0, inTokCnt = 0;
    let outTokSum = 0, outTokCnt = 0;
    const costs = Object.create(null);
    let costCount = 0, partialCosts = false;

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
        if (tok.input != null) {
          inTokSum += tok.input;
          inTokCnt += 1;
        }
        if (tok.output != null) {
          outTokSum += tok.output;
          outTokCnt += 1;
        }
        const { amounts, partial } = extractCost(r);
        const entries = Object.entries(amounts).filter(([, value]) => value != null && Number.isFinite(Number(value)));
        if (entries.length) costCount += 1;
        partialCosts ||= partial;
        for (const [currency, amount] of entries) costs[currency] = (costs[currency] || 0) + Number(amount);

        const candSec = r.timing?.candidate_seconds != null ? `${Number(r.timing.candidate_seconds).toFixed(2)}s` : "—";
        const verSec = r.timing?.verifier_seconds != null ? `${Number(r.timing.verifier_seconds).toFixed(2)}s` : "—";
        const inStr = tok.input != null ? tok.input.toLocaleString() : "—";
        const outStr = tok.output != null ? tok.output.toLocaleString() : "—";
        const costStr = formatCosts(amounts) + (partial ? "（部分）" : "");
        const retries = Math.max((r.attempts || 1) - 1, 0);
        const reason = r.verdict === "pass" ? "—" : (r.reason || "—");
        rows.push(`
          <tr class="detail-row" data-task="${esc(item.task_id)}" data-cand="${esc(cid)}" data-rep="${esc(item.repeat)}" tabindex="0" style="cursor:pointer;">
            <td class="mono" style="font-weight:600;">${esc(item.task_id)}</td>
            <td class="mono">${esc(item.repeat)}</td>
            <td class="mono">${esc(cid)}</td>
            <td>${verdictPill(r.verdict)}</td>
            <td class="mono">${candSec}</td>
            <td class="mono">${verSec}</td>
            <td class="mono">${inStr}</td>
            <td class="mono">${outStr}</td>
            <td class="mono">${esc(costStr)}</td>
            <td class="mono">${retries}</td>
            <td class="muted-text" style="max-width:260px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(r.reason || "")}">${esc(reason)}</td>
          </tr>`);
      });
    });

    const total = rows.length;
    const valid = passCnt + failCnt;
    const passRate = valid > 0 ? `${Math.round((passCnt / valid) * 100)}%` : "—";
    const avgCandSec = candSecCnt > 0 ? `${(candSecSum / candSecCnt).toFixed(2)}s` : "—";
    const avgVerSec = verSecCnt > 0 ? `${(verSecSum / verSecCnt).toFixed(2)}s` : "—";
    const avgInTok = inTokCnt > 0 ? Math.round(inTokSum / inTokCnt).toLocaleString() : "—";
    const avgOutTok = outTokCnt > 0 ? Math.round(outTokSum / outTokCnt).toLocaleString() : "—";
    const totalCost = formatCosts(costs) + (costCount && (partialCosts || costCount < total) ? "（已记录）" : "");

    $("#detail-table-summary").innerHTML = total ? `
      <span class="summary-chip">共 <strong>${total}</strong> 条</span>
      <span class="summary-chip pass">PASS <strong>${passCnt}</strong> (${passRate})</span>
      <span class="summary-chip fail">FAIL <strong>${failCnt}</strong></span>
      ${otherCnt ? `<span class="summary-chip warn">其他/故障 <strong>${otherCnt}</strong></span>` : ""}
      <span class="summary-chip">平均候选耗时 <strong>${avgCandSec}</strong></span>
      <span class="summary-chip">平均验收耗时 <strong>${avgVerSec}</strong></span>
      <span class="summary-chip">平均输入 Token <strong>${avgInTok}</strong></span>
      <span class="summary-chip">平均输出 Token <strong>${avgOutTok}</strong></span>
      <span class="summary-chip">合计费用 <strong>${esc(totalCost)}</strong></span>
    ` : `<span class="muted-text">当前筛选条件下无记录</span>`;

    $("#results-detail-table-wrap").innerHTML = rows.length ? `
      <table class="matrix-table">
        <thead>
          <tr>
            <th>任务</th>
            <th>轮次</th>
            <th>候选</th>
            <th>判定</th>
            <th>候选耗时</th>
            <th>验收耗时</th>
            <th>输入 Token</th>
            <th>输出 Token</th>
            <th>费用</th>
            <th>重试</th>
            <th>失败原因</th>
          </tr>
        </thead>
        <tbody>${rows.join("")}</tbody>
      </table>` : `<p class="muted-text">暂无明细记录。</p>`;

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
    const rowH = 54;
    const height = cands.length * rowH + 24;
    const bars = cands.map((c, i) => {
      const y = 12 + i * rowH;
      const valid = c.valid_runs || 0;
      const passed = c.passed_runs || 0;
      const pct = valid > 0 ? Math.round((passed / valid) * 100) + "%" : "—";
      const barW = valid > 0 ? Math.round((passed / valid) * 240) : 0;
      const tok = candidateTokens(c);
      return `
        <g transform="translate(0, ${y})">
          <text x="0" y="16" fill="#0F172A" font-size="12" font-family="JetBrains Mono, monospace">${esc(c.id)}</text>
          <text x="395" y="16" fill="#64748B" font-size="11" text-anchor="end" font-family="JetBrains Mono, monospace">${passed}/${valid} (${pct}) · ${tok ?? "—"} tok</text>
          <rect x="0" y="24" width="240" height="12" rx="4" fill="#E2E8F0" />
          <rect x="0" y="24" width="${barW}" height="12" rx="4" fill="#2563EB" />
        </g>`;
    }).join("");

    $("#results-chart-wrap").innerHTML = `
      <svg viewBox="0 0 ${width} ${height}" width="100%" role="img" aria-label="各候选通过数与 Token 对比图">
        ${bars}
      </svg>`;
  }

  // ---------- Trial Detail Drawer ----------
  async function openTrialDrawer(runId, taskId, candId, repeat, trigger = document.activeElement) {
    const request = ++state.drawerRequest;
    const trialUrl = `/api/runs/${encodeURIComponent(runId)}/trial?${new URLSearchParams({task: taskId, candidate: candId, repeat})}`;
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
        record: { verdict: res.verdict, reason: res.reason, timing: res.timing },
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

    const blocks = [
      data.record ? `<div class="field"><label>状态与耗时</label><div>${verdictPill(data.record.verdict)}</div></div>` : "",
      data.prompt ? `<div class="field"><label>归档题目</label><pre class="code-block">${esc(data.prompt)}</pre></div>` : "",
      data.candidate_stdout ? `<div class="field"><label>候选 stdout</label><pre class="code-block">${esc(data.candidate_stdout)}</pre></div>` : "",
      data.candidate_stderr ? `<div class="field"><label>候选 stderr</label><pre class="code-block">${esc(data.candidate_stderr)}</pre></div>` : "",
      data.verifier_stderr ? `<div class="field"><label>验收 stderr</label><pre class="code-block">${esc(data.verifier_stderr)}</pre></div>` : "",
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
    $$(".nav-tab").forEach((btn) => btn.addEventListener("click", () => switchTab(btn.dataset.tab)));

    $("#mode-form-btn").addEventListener("click", () => configAction(() => switchEditMode("form")));
    $("#mode-yaml-btn").addEventListener("click", () => configAction(() => switchEditMode("yaml")));

    $("#cfg-verifier-kind").addEventListener("change", updateVerifierTargetLabel);

    $("#btn-add-candidate").addEventListener("click", () => {
      try {
        const cands = collectCandidates();
        let number = 1;
        while (cands.some(candidate => candidate.id === "cand-" + number)) number += 1;
        renderCandidates([...cands, { id: "cand-" + number, kind: "workflow", path: "./workflow.py" }]);
      } catch (error) {
        toast(error.message, "err");
      }
    });

    $("#btn-save-check").addEventListener("click", () => configAction(saveConfig));
    $("#btn-save-run").addEventListener("click", () => configAction(startEvaluationRun));
    $("#btn-global-run").addEventListener("click", () => configAction(startEvaluationRun));
    $("#btn-goto-results").addEventListener("click", async () => {
      const runId = state.liveRunId;
      if (!runId) return;
      try {
        await loadWorkspace();
        state.selectedRunId = runId;
        $("#run-selector").value = runId;
        await loadRunDetail(runId);
        switchTab("results");
      } catch (error) {
        toast(error.message, "err");
      }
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
        toast(`默认 Profile 已切换为 ${selector.value}`);
        await runPreflight();
      } catch (err) {
        selector.value = selector.dataset.saved;
        toast(err.message, "err");
      } finally {
        selector.disabled = false;
      }
    });

    $("#btn-close-drawer").addEventListener("click", closeDrawer);
    $("#drawer-backdrop").addEventListener("click", closeDrawer);
    document.addEventListener("keydown", handleDrawerKey);
  }

  async function boot() {
    initEvents();
    const loadAndResume = async () => {
      await loadWorkspace();
      const job = state.workspace.latest_job;
      if (job) followJob(job, job.status === "running");
    };
    await Promise.all([loadAndResume(), loadProfiles(), loadConfig()]);
  }

  boot().catch((err) => toast(`初始化失败: ${err.message}`, "err"));
})();
