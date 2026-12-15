"use strict";

const API_BASE = window.location.port === "3000" || window.location.protocol === "file:"
  ? `http://${window.location.hostname || "127.0.0.1"}:8000`
  : window.location.origin;

const AGENTS = [
  { name: "orchestrator_triage_agent", title: "Orchestrator & triage", framework: "Google ADK", outputKey: "triage_output", copy: "Validates identifiers and scopes the disruption." },
  { name: "supplier_intelligence_agent", title: "Supplier intelligence", framework: "Google ADK", outputKey: "investigation_supplier", copy: "Retrieves supplier commitments, capacity, quality, and reliability." },
  { name: "logistics_intelligence_agent", title: "Logistics intelligence", framework: "Google ADK", outputKey: "investigation_logistics", copy: "Checks shipment state, revised ETA, and deterministic delay." },
  { name: "demand_inventory_agent", title: "Demand & inventory", framework: "Google ADK", outputKey: "investigation_inventory", copy: "Projects stock, demand, safety-stock breach, and shortage." },
  { name: "production_impact_agent", title: "Production impact", framework: "Google ADK", outputKey: "investigation_production", copy: "Connects component shortages to downtime and financial exposure." },
  { name: "adk_state_supervisor", title: "Shared-state supervisor", framework: "Google ADK", outputKey: "adk_state_supervision", copy: "Validates ADK session-state handoffs before deterministic risk processing." },
  { name: "risk_analyst_agent", title: "Risk analyst", framework: "Google ADK", outputKey: "risk_interpretation", copy: "Explains the deterministic risk score without modifying it." },
  { name: "alternative_supplier_agent", title: "Alternative supplier bridge", framework: "Google ADK + A2A", outputKey: "alternative_supplier_research", copy: "Routes authorized supplier research to the CrewAI service." },
  { name: "crewai_supplier_researcher", title: "Supplier researcher", framework: "CrewAI", outputKey: "crewai_supplier_researcher", copy: "Retrieves authorized synthetic supplier records." },
  { name: "crewai_supplier_analyst", title: "Supplier analyst", framework: "CrewAI", outputKey: "crewai_supplier_analyst", copy: "Compares capacity, cost, quality, reliability, and lead time." },
  { name: "crewai_supplier_reviewer", title: "Supplier reviewer", framework: "CrewAI", outputKey: "crewai_supplier_reviewer", copy: "Applies eligibility gates and validates the structured result." },
  { name: "recovery_planning_agent", title: "Recovery planner", framework: "Google ADK", outputKey: "recovery_proposals", copy: "Builds evidence-grounded allocation proposals." },
  { name: "reflection_quality_agent", title: "Reflection & quality", framework: "Google ADK", outputKey: "reflection_review", copy: "Checks plan quality and drives bounded revisions." },
];

const ENDPOINTS = [
  ["GET", "/health", "API health and launcher readiness"],
  ["GET", "/dashboard/summary", "Operational KPIs and modeled exposure"],
  ["GET", "/incidents", "Persisted incident queue"],
  ["POST", "/integrations/email/ingest", "Guarded email-to-incident ingestion with source evidence"],
  ["POST", "/incidents/{id}/run", "Background Google ADK + CrewAI investigation"],
  ["GET", "/incidents/{id}/audit", "Complete evidence and reasoning trail"],
  ["GET", "/incidents/{id}/simulation", "Deterministic daily supply projection"],
  ["POST", "/auth/login", "Authenticated session (role enforced by the API)"],
  ["POST", "/incidents/{id}/approve", "Approval bound to revision + content hash (approver role)"],
  ["POST", "/incidents/{id}/sensitivity", "Deterministic what-if analysis (analyst role)"],
  ["PUT", "/incidents/{id}/assumptions", "Versioned assumptions; invalidates stale approvals"],
  ["POST", "/workflow-runs/{id}/resume", "Resume an interrupted run from its checkpoints"],
  ["POST", "/incidents/{id}/reject", "Human rejection with recorded reason"],
  ["GET", "/suppliers", "Authorized synthetic supplier records"],
  ["GET", "/evaluations", "Stored quality evaluation runs"],
  ["POST", "/evaluations/run", "Execute deterministic evaluation suite"],
  ["GET", "/system/compliance", "Live evidence for all 11 project criteria"],
  ["GET", "/a2a/.well-known/agent-card.json", "CrewAI A2A agent capability card"],
];

const state = {
  summary: null,
  incidents: [],
  suppliers: [],
  evaluations: [],
  compliance: null,
  selectedIncidentId: null,
  audit: null,
  simulation: null,
  loading: false,
  running: false,
  token: sessionStorage.getItem("bottleneck-token"),
  user: null,
  selectedStrategyId: null,
};

function can(permission) {
  return Boolean(state.user?.permissions?.includes(permission));
}

function applyPermissions() {
  $$("[data-requires]").forEach((element) => {
    if (!can(element.dataset.requires)) {
      element.disabled = true;
      element.dataset.permissionLocked = "1";
      element.title = `Requires the '${element.dataset.requires}' permission`;
    } else if (element.dataset.permissionLocked) {
      delete element.dataset.permissionLocked;
      element.disabled = false;
      element.title = "";
    }
  });
  $("#user-chip").hidden = !state.user;
  $("#logout-button").hidden = !state.user;
  if (state.user) {
    $("#user-name").textContent = state.user.display_name;
    $("#user-role").textContent = state.user.role;
    $("#decision-owner").textContent = can("decide_strategy")
      ? `${state.user.display_name} (approver)`
      : `${state.user.display_name} cannot decide (role: ${state.user.role})`;
  }
}

function showLogin(message = "") {
  $("#login-overlay").hidden = false;
  $("#login-error").textContent = message;
  $("#login-username").focus();
}

async function startSession() {
  if (!state.token) return showLogin();
  try {
    state.user = await request("/auth/me");
    $("#login-overlay").hidden = true;
    applyPermissions();
    await loadAll({ quiet: true });
  } catch (error) {
    if (error.status !== 401) notice(error.message, "error", 0);
  }
}

async function login(event) {
  event.preventDefault();
  $("#login-submit").disabled = true;
  try {
    const result = await fetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("#login-username").value.trim(), password: $("#login-password").value }),
    });
    const payload = await result.json().catch(() => null);
    if (!result.ok) throw new Error(payload?.detail || "Sign-in failed");
    state.token = payload.access_token;
    sessionStorage.setItem("bottleneck-token", state.token);
    $("#login-password").value = "";
    await startSession();
  } catch (error) {
    $("#login-error").textContent = error.message;
  } finally {
    $("#login-submit").disabled = false;
  }
}

async function logout() {
  try { await request("/auth/logout", { method: "POST" }); } catch (_) { /* session may already be gone */ }
  state.token = null;
  state.user = null;
  sessionStorage.removeItem("bottleneck-token");
  applyPermissions();
  showLogin("Signed out.");
}

const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => Array.from(document.querySelectorAll(selector));

function escapeHTML(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");
}

function className(value) {
  return String(value || "neutral").toLowerCase().replaceAll("_", "-").replaceAll(" ", "-");
}

function humanize(value) {
  return String(value || "—").replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

function money(value) {
  return new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 }).format(Number(value || 0));
}

function number(value, digits = 0) {
  return new Intl.NumberFormat("en-IN", { maximumFractionDigits: digits }).format(Number(value || 0));
}

function dateTime(value) {
  if (!value) return "—";
  const parsed = new Date(value);
  return Number.isNaN(parsed.valueOf())
    ? escapeHTML(value)
    : new Intl.DateTimeFormat("en-IN", { dateStyle: "medium", timeStyle: "short" }).format(parsed);
}

function safeValue(value) {
  if (value === null || value === undefined) return "—";
  if (typeof value === "object") return escapeHTML(JSON.stringify(value));
  return escapeHTML(value);
}

function statusBadge(value) {
  return `<span class="status ${className(value)}">${escapeHTML(humanize(value))}</span>`;
}

async function request(path, options = {}) {
  const auth = state.token ? { Authorization: `Bearer ${state.token}` } : {};
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: { "Content-Type": "application/json", ...auth, ...(options.headers || {}) },
    cache: "no-store",
  });
  const payload = await response.json().catch(() => null);
  if (response.status === 401) {
    state.token = null;
    state.user = null;
    sessionStorage.removeItem("bottleneck-token");
    showLogin(payload?.detail === "session expired" ? "Your session expired. Sign in again." : "");
  }
  if (!response.ok) {
    const detail = Array.isArray(payload?.detail) ? payload.detail.map((item) => item.msg).join("; ") : payload?.detail;
    const error = new Error(detail || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return payload;
}

async function optional(path) {
  try { return await request(path); }
  catch (error) {
    if ([404, 422].includes(error.status)) return null;
    throw error;
  }
}

function notice(message, type = "info", timeout = 6500) {
  if (type === "error") clearNotices("error");
  const item = document.createElement("div");
  item.className = `notice ${type}`;
  item.innerHTML = `<strong>${type === "error" ? "Needs attention" : type === "success" ? "Complete" : "Update"}</strong><span>${escapeHTML(message)}</span>`;
  $("#notice-stack").prepend(item);
  if (timeout) window.setTimeout(() => item.remove(), timeout);
}

function clearNotices(type) {
  $$(`#notice-stack .notice${type ? `.${type}` : ""}`).forEach((item) => item.remove());
}

function setApiOnline(online) {
  $("#api-status").classList.toggle("is-online", online);
  $("#api-status").innerHTML = `<span></span>${online ? "Live API" : "API offline"}`;
  const localFrontend = window.location.port === "3000" || window.location.protocol === "file:";
  $("#system-state").textContent = online
    ? `${localFrontend ? "Local" : "Cloud"} service online`
    : "API unavailable";
}

const apiDocsLink = $("#api-docs-link");
if (apiDocsLink) apiDocsLink.href = `${API_BASE}/docs`;

function selectTab(name, updateHash = true) {
  const valid = $(`[data-panel="${name}"]`) ? name : "overview";
  $$("[data-panel]").forEach((panel) => panel.classList.toggle("is-active", panel.dataset.panel === valid));
  $$("[data-tab]").forEach((button) => button.classList.toggle("is-active", button.dataset.tab === valid));
  const labels = {
    overview: "Operations overview", incidents: "Incident command", evidence: "Evidence & impact",
    agents: "Agent workflow", strategies: "Recovery & approval", suppliers: "Supplier network", evaluation: "Evaluation evidence",
  };
  $("#page-title").textContent = labels[valid];
  if (updateHash) history.replaceState(null, "", `#${valid}`);
  closeMenu();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function closeMenu() {
  $("#sidebar").classList.remove("is-open");
  $("#sidebar-scrim").classList.remove("is-open");
}

async function loadAll({ quiet = false } = {}) {
  if (state.loading) return;
  state.loading = true;
  $("#refresh-button").disabled = true;
  try {
    const [summary, incidents, suppliers, evaluations, compliance] = await Promise.all([
      request("/dashboard/summary"), request("/incidents"), request("/suppliers"), request("/evaluations"), request("/system/compliance"),
    ]);
    state.summary = summary;
    state.incidents = incidents;
    state.suppliers = suppliers;
    state.evaluations = evaluations;
    state.compliance = compliance;
    const remembered = localStorage.getItem("bottleneck-selected-incident");
    const preferred = incidents.find((item) => item.incident_id === state.selectedIncidentId)
      || incidents.find((item) => item.incident_id === remembered)
      || incidents.find((item) => !["CLOSED", "FAILED"].includes(item.status))
      || incidents[0];
    state.selectedIncidentId = preferred?.incident_id || null;
    if (state.selectedIncidentId) localStorage.setItem("bottleneck-selected-incident", state.selectedIncidentId);
    setApiOnline(true);
    clearNotices("error");
    await loadSelectedIncident();
    renderAll();
    $("#last-refreshed").textContent = dateTime(new Date().toISOString());
    if (!quiet) notice("Dashboard refreshed from FastAPI and SQLite.", "success", 2500);
  } catch (error) {
    setApiOnline(false);
    notice(error.message, "error", 0);
    renderOffline();
  } finally {
    state.loading = false;
    $("#refresh-button").disabled = false;
  }
}

async function loadSelectedIncident() {
  if (!state.selectedIncidentId) {
    state.audit = null;
    state.simulation = null;
    return;
  }
  const loadDetails = async (incidentId) => {
    const encoded = encodeURIComponent(incidentId);
    return Promise.all([
      request(`/incidents/${encoded}/audit`), optional(`/incidents/${encoded}/simulation`),
    ]);
  };
  try {
    [state.audit, state.simulation] = await loadDetails(state.selectedIncidentId);
  } catch (error) {
    if (error.status !== 404) throw error;
    localStorage.removeItem("bottleneck-selected-incident");
    state.incidents = await request("/incidents");
    state.selectedIncidentId = state.incidents.find((item) => !["CLOSED", "FAILED"].includes(item.status))?.incident_id
      || state.incidents[0]?.incident_id
      || null;
    if (!state.selectedIncidentId) {
      state.audit = null;
      state.simulation = null;
      return;
    }
    localStorage.setItem("bottleneck-selected-incident", state.selectedIncidentId);
    [state.audit, state.simulation] = await loadDetails(state.selectedIncidentId);
    notice("The previous cloud session expired. Switched to the current deployed incident.", "info", 5000);
  }
}

function selectedIncident() {
  return state.incidents.find((item) => item.incident_id === state.selectedIncidentId) || state.audit?.incident || null;
}

function latestWorkflow() { return state.audit?.workflow_runs?.at(-1) || null; }
function latestRisk() { return state.audit?.risk_assessments?.at(-1) || null; }
function latestReflection() { return state.audit?.reflections?.at(-1) || null; }

function renderAll() {
  renderMetrics();
  renderOverviewIncidents();
  renderReadiness();
  renderCapabilities();
  renderIncidents();
  renderProgress();
  renderEvidence();
  renderAgents();
  renderStrategies();
  renderSuppliers();
  renderEvaluations();
  renderCompliance();
  renderEndpoints();
  applyPermissions();
}

function renderOffline() {
  $("#metric-grid").innerHTML = `<div class="card empty-state">Start the FastAPI service on port 8000, then refresh.</div>`;
}

function renderMetrics() {
  const summary = state.summary || {};
  const metrics = [
    ["Active incidents", summary.active_incidents, "Open operational records", "AI"],
    ["Pending approvals", summary.pending_approvals, "Human decision required", "HA"],
    ["Modeled exposure", money(summary.estimated_financial_exposure), "Synthetic scenario estimate", "₹"],
    ["Estimated downtime", `${number(summary.estimated_downtime_days, 1)} d`, `${summary.completed_investigations || 0} completed investigations`, "DT"],
  ];
  $("#metric-grid").innerHTML = metrics.map(([label, value, note, icon]) => `
    <article class="metric-card"><div class="metric-top"><span class="metric-label">${escapeHTML(label)}</span><span class="metric-icon">${escapeHTML(icon)}</span></div><div class="metric-value">${escapeHTML(value)}</div><div class="metric-note">${escapeHTML(note)}</div></article>
  `).join("");
}

function renderOverviewIncidents() {
  $("#overview-incidents").classList.remove("skeleton-block");
  $("#overview-incidents").innerHTML = state.incidents.slice(0, 5).map((incident) => `
    <button class="list-row" data-incident-id="${escapeHTML(incident.incident_id)}" data-go-tab="incidents">
      <span class="row-dot"></span><span class="row-main"><strong>${escapeHTML(incident.title)}</strong><span>${escapeHTML(incident.component_id || "No component")} · ${dateTime(incident.updated_at)}</span></span>${statusBadge(incident.status)}
    </button>`).join("") || `<div class="empty-state">No incidents are stored.</div>`;
}

function renderReadiness() {
  const audit = state.audit || {};
  const checks = [
    ["Evidence records", audit.evidence?.length || 0], ["Agent events", audit.agent_runs?.length || 0],
    ["Risk assessments", audit.risk_assessments?.length || 0], ["Strategies scored", audit.strategy_evaluations?.length || 0],
    ["Reflections", audit.reflections?.length || 0], ["Human decisions", audit.human_decisions?.length || 0],
  ];
  $("#readiness-panel").innerHTML = checks.map(([label, value]) => `<div class="readiness-item"><span>${escapeHTML(label)}</span><strong>${escapeHTML(value)}</strong></div>`).join("");
}

function renderCapabilities() {
  const audit = state.audit || {};
  const capabilities = [
    ["Incident ingestion", state.incidents.length, "Events become persisted incidents"],
    ["Deterministic simulation", state.simulation ? 1 : 0, "Daily stock and shortage projection"],
    ["Evidence aggregation", audit.evidence?.length || 0, "Source-linked verified facts"],
    ["Risk scoring", audit.risk_assessments?.length || 0, "Delivery, inventory, finance, production"],
    ["Visible agent stages", uniqueTopLevelAgents().size, "Google ADK and CrewAI"],
    ["Supplier research", audit.supplier_candidates?.length || 0, "Eligibility and rejection reasons"],
    ["Strategy validation", audit.strategy_evaluations?.length || 0, "Constraints and weighted scoring"],
    ["Human approval", audit.human_decisions?.length || 0, "Audited approve/reject decision"],
  ];
  $("#capability-grid").innerHTML = capabilities.map(([title, count, copy]) => `<div class="capability"><strong>${escapeHTML(title)}</strong><span>${escapeHTML(copy)} · ${escapeHTML(count)} record${count === 1 ? "" : "s"}</span></div>`).join("");
}

function renderIncidents() {
  $("#incident-count").textContent = `${state.incidents.length} records`;
  $("#incident-list").innerHTML = state.incidents.map((incident) => `
    <button class="incident-row ${incident.incident_id === state.selectedIncidentId ? "is-selected" : ""}" data-incident-id="${escapeHTML(incident.incident_id)}">
      <span class="row-dot"></span><span class="row-main"><strong>${escapeHTML(incident.title)}</strong><span>${escapeHTML(incident.event_type)} · ${escapeHTML(incident.component_id || "No component")}</span></span>${statusBadge(incident.status)}
    </button>`).join("") || `<div class="empty-state">No incident records.</div>`;

  const incident = selectedIncident();
  const risk = latestRisk();
  $("#incident-detail").innerHTML = incident ? `
    <div class="card-header"><div><p class="eyebrow">${escapeHTML(incident.event_type)}</p><h2 class="detail-title">${escapeHTML(incident.title)}</h2></div>${statusBadge(incident.status)}</div>
    <p class="detail-copy">${escapeHTML(incident.description)}</p>
    <div class="chip-row"><span class="chip">${escapeHTML(incident.component_id || "No component")}</span><span class="chip">${escapeHTML(incident.supplier_id || "No supplier")}</span><span class="chip">${escapeHTML(incident.order_id || "No order")}</span></div>
    <div class="detail-metrics">
      <div class="mini-metric"><span>Modeled exposure</span><strong>${state.simulation ? money(state.simulation.financial_exposure) : "—"}</strong></div>
      <div class="mini-metric"><span>Downtime</span><strong>${state.simulation ? `${number(state.simulation.estimated_downtime_days, 1)} days` : "—"}</strong></div>
      <div class="mini-metric"><span>First shortage</span><strong>${escapeHTML(state.simulation?.first_actual_shortage_date || "None")}</strong></div>
      <div class="mini-metric"><span>Risk</span><strong>${risk ? `${escapeHTML(risk.severity)} · ${number(risk.overall_score)}/100` : "Not assessed"}</strong></div>
    </div>` : `<div class="empty-state">Select an incident.</div>`;
  $("#run-investigation").disabled = !incident || state.running || !can("run_workflow");
  $("#run-investigation").textContent = state.running ? "Agents working…" : "Run investigation";
}

function renderProgress() {
  const workflow = latestWorkflow();
  const progress = workflow?.state?.progress_percent ?? (workflow?.status === "COMPLETED" ? 100 : 0);
  $("#workflow-phase").textContent = workflow?.state?.phase_label || "Not started";
  $("#workflow-status").outerHTML = statusBadge(workflow?.status || "Idle").replace("<span", `<span id="workflow-status"`);
  $("#workflow-progress").style.width = `${Math.max(0, Math.min(100, progress))}%`;
  $("#progress-percent").textContent = `${progress}%`;
  $("#progress-copy").textContent = workflow?.state?.error || (workflow ? `Run ${workflow.workflow_run_id.slice(0, 8)} · ${humanize(workflow.state?.phase || workflow.status)}` : "Choose an incident and start the investigation.");
}

function renderEvidence() {
  const evidence = state.audit?.evidence || [];
  const risk = latestRisk();
  const simulation = state.simulation;
  $("#evidence-count").textContent = `${evidence.length} evidence items`;
  $("#risk-card").innerHTML = risk ? `
    <div class="card-header"><div><p class="eyebrow">Deterministic formula</p><h3>Risk assessment</h3></div>${statusBadge(risk.severity)}</div>
    <div class="risk-score"><strong>${number(risk.overall_score, 1)}</strong><span>/ 100 overall</span></div>
    <div class="score-bars">${[["Delivery", risk.delivery_score], ["Inventory", risk.inventory_score], ["Financial", risk.financial_score], ["Production", risk.production_score]].map(([label, value]) => `<div class="score-row"><span>${label}</span><div class="score-bar"><i style="width:${Math.min(100, value)}%"></i></div><strong>${number(value)}</strong></div>`).join("")}</div>
    <p class="muted">Formula ${escapeHTML(risk.formula_version)} · assessed ${dateTime(risk.assessed_at)}</p>`
    : `<div class="empty-state">Run an investigation to create a risk assessment.</div>`;
  $("#simulation-card").innerHTML = simulation ? `
    <div class="card-header"><div><p class="eyebrow">Python supply simulator</p><h3>Impact projection</h3></div><span class="soft-badge">${simulation.daily_projection?.length || 0} days</span></div>
    <div class="simulation-summary">
      <div class="mini-metric"><span>Available horizon</span><strong>${escapeHTML(simulation.start_date)} → ${escapeHTML(simulation.end_date)}</strong></div>
      <div class="mini-metric"><span>Total shortage</span><strong>${number(simulation.total_shortage_quantity)} units</strong></div>
      <div class="mini-metric"><span>Safety breach</span><strong>${escapeHTML(simulation.first_safety_stock_breach_date || "None")}</strong></div>
      <div class="mini-metric"><span>Exposure</span><strong>${money(simulation.financial_exposure)}</strong></div>
    </div><p class="muted">These are modeled estimates calculated from inventory, dated demand, inbound shipments, and production requirements.</p>`
    : `<div class="empty-state">Simulation is unavailable for this incident.</div>`;
  $("#evidence-table").innerHTML = evidence.slice().reverse().map((item) => `
    <tr><td>${statusBadge(item.evidence_type)}</td><td><strong>${escapeHTML(item.field)}</strong></td><td>${safeValue(item.value)}${item.unit ? ` <small>${escapeHTML(item.unit)}</small>` : ""}</td><td><code>${escapeHTML(item.source_system)} / ${escapeHTML(item.source_record_id)}</code></td><td>${dateTime(item.observed_at)}</td></tr>`).join("") || `<tr><td colspan="5"><div class="empty-state">No aggregated evidence yet.</div></td></tr>`;
}

function uniqueTopLevelAgents() {
  const latest = new Map();
  const workflowRunId = latestWorkflow()?.workflow_run_id;
  (state.audit?.agent_runs || [])
    .filter((run) => !run.tool_name && (!workflowRunId || run.workflow_run_id === workflowRunId))
    .forEach((run) => latest.set(run.agent_name, run));
  return latest;
}

function agentOutputMarkup(output, placeholder = "Output will appear here while the workflow runs.") {
  if (output === null || output === undefined) {
    return `<div class="agent-output-empty">${escapeHTML(placeholder)}</div>`;
  }
  const text = typeof output === "string" ? output : JSON.stringify(output, null, 2);
  const summary = typeof output === "object"
    ? output.summary || output.narrative || output.rationale || output.output || output.reason
    : output;
  return `<div class="agent-output-preview">${escapeHTML(String(summary || "Structured output ready").slice(0, 220))}</div>
    <details class="agent-output"><summary>View complete output</summary><pre>${escapeHTML(text)}</pre></details>`;
}

function agentEvidenceMarkup(agent, output, outputs) {
  const supplierStage = agent.name.includes("supplier") || agent.name === "recovery_planning_agent";
  const evidenceOutput = supplierStage ? (outputs.alternative_supplier_research || output) : output;
  const serialized = JSON.stringify(evidenceOutput || {});
  const evidence = (state.audit?.evidence || []).filter((item) =>
    serialized.includes(item.evidence_id)
      || serialized.includes(item.source_record_id)
      || (agent.name === "orchestrator_triage_agent" && item.source_system === "EMAIL")
  );
  const suppliers = state.suppliers.filter((item) =>
    serialized.includes(item.supplier_id)
      || (supplierStage && (state.audit?.supplier_candidates || []).some((candidate) => candidate.supplier_id === item.supplier_id))
  );
  const sources = evidence.map((item) => `${item.source_system} · ${item.source_record_id}`);
  const supplierProof = suppliers.map((item) =>
    `${item.supplier_id} · ${item.component_id} · Q${number(item.quality_score)} · ${number(item.available_capacity)} units`
  );
  const proof = [...new Set([...sources, ...supplierProof])];
  return `<details class="agent-evidence" ${proof.length ? "" : "disabled"}>
    <summary>Evidence & provenance <span>${proof.length}</span></summary>
    ${proof.length ? `<ul>${proof.map((item) => `<li>${escapeHTML(item)}</li>`).join("")}</ul>` : `<p>No direct source references published yet.</p>`}
  </details>`;
}

function renderAgents() {
  const latest = uniqueTopLevelAgents();
  const outputs = latestWorkflow()?.state?.agent_outputs || {};
  const complete = AGENTS.filter((agent) => latest.get(agent.name)?.status === "COMPLETED").length;
  $("#agent-completion").textContent = `${complete} / ${AGENTS.length} complete`;
  $("#agent-grid").innerHTML = AGENTS.map((agent, index) => {
    const run = latest.get(agent.name);
    const output = outputs[agent.outputKey];
    const displayStatus = run?.status || (output?.skipped ? "SKIPPED" : output ? "COMPLETED" : "PENDING");
    const pendingCopy = (() => {
      if (displayStatus === "RUNNING") return "Working now. This card updates as soon as the stage publishes evidence.";
      if (agent.name === "adk_state_supervisor") return "Waiting for all four investigation agents to join. The ADK state validator normally completes in milliseconds.";
      if (agent.name === "crewai_supplier_researcher") return "Queued behind the A2A bridge. It will retrieve authorized supplier records first.";
      if (agent.name === "crewai_supplier_analyst") return "Waiting for the Researcher output, then it will compare cost, capacity, quality, and lead time.";
      if (agent.name === "crewai_supplier_reviewer") return "Waiting for Researcher and Analyst outputs, then it will apply the final eligibility gate.";
      return "Waiting for the required upstream stage.";
    })();
    return `<article class="agent-card" data-framework="${className(agent.framework)}">
      <div class="agent-card-top"><span class="agent-number">STAGE ${String(index + 1).padStart(2, "0")}</span><span class="framework-badge">${escapeHTML(agent.framework)}</span></div>
      ${statusBadge(displayStatus)}<h3>${escapeHTML(agent.title)}</h3><p>${escapeHTML(agent.copy)}</p>
      ${agentOutputMarkup(output, pendingCopy)}
      ${agentEvidenceMarkup(agent, output, outputs)}
      <div class="agent-meta"><span>${escapeHTML(run?.model_identifier || agent.framework)}</span><span>${run?.duration_ms == null ? "—" : `${number(run.duration_ms)} ms`}</span></div>
    </article>`;
  }).join("");
  const workflowRunId = latestWorkflow()?.workflow_run_id;
  const runs = (state.audit?.agent_runs || [])
    .filter((run) => !workflowRunId || run.workflow_run_id === workflowRunId)
    .slice().reverse().slice(0, 60);
  $("#agent-log").innerHTML = runs.map((run) => `<div class="timeline-item"><strong>${escapeHTML(humanize(run.agent_name))}</strong><span>${run.tool_name ? `Tool · ${escapeHTML(run.tool_name)}` : escapeHTML(run.model_identifier || "Agent stage")}</span><small>${statusBadge(run.status)} · ${dateTime(run.start_time)}</small></div>`).join("") || `<div class="empty-state">No agent events yet.</div>`;
}

const OPEN_STATUSES = ["PENDING_APPROVAL", "APPROVED"];

function selectedStrategy() {
  const strategies = state.audit?.strategies || [];
  return strategies.find((row) => row.strategy_id === state.selectedStrategyId) || null;
}

function defaultStrategyId() {
  const strategies = state.audit?.strategies || [];
  const open = strategies.filter((row) => OPEN_STATUSES.includes(row.approval_status));
  const recommended = open.filter((row) => row.explanation?.is_recommended).at(-1);
  return (recommended || open.at(-1) || strategies.at(-1))?.strategy_id || null;
}

function feasibilityClass(status) {
  if (status === "FEASIBLE") return "ok";
  if (status === "FEASIBLE_WITH_UNVERIFIED_ASSUMPTIONS") return "warn";
  return "flag";
}

function renderStrategies() {
  const all = state.audit?.strategies || [];
  if (!all.some((row) => row.strategy_id === state.selectedStrategyId)) state.selectedStrategyId = defaultStrategyId();
  const visible = all.filter((row) => !["SUPERSEDED", "INVALIDATED"].includes(row.approval_status));
  const hidden = all.length - visible.length;
  $("#strategy-grid").innerHTML = visible.map((row) => {
    const strategy = row.strategy_data || {};
    const metrics = row.feasibility?.metrics || {};
    const allocations = strategy.supplier_allocations || [];
    const recommended = row.explanation?.is_recommended && OPEN_STATUSES.includes(row.approval_status);
    return `<article class="strategy-card ${recommended ? "is-recommended" : ""} ${row.strategy_id === state.selectedStrategyId ? "is-selected" : ""}" data-strategy-id="${escapeHTML(row.strategy_id)}" tabindex="0">
      <div class="strategy-title"><div><p class="eyebrow">Revision ${escapeHTML(row.revision ?? "—")} · ${escapeHTML(humanize(row.provenance?.output_kind || "legacy"))}</p><h3>${escapeHTML(humanize(row.strategy_type))}</h3></div>${recommended ? '<span class="soft-badge">Recommended</span>' : statusBadge(row.approval_status || "LEGACY")}</div>
      <p class="meta-line ${feasibilityClass(row.feasibility_status)}">${escapeHTML(humanize(row.feasibility_status || "not validated"))}</p>
      <p class="meta-line">hash ${escapeHTML((row.content_hash || "").slice(7, 19))}… · ${escapeHTML(humanize(row.approval_status || ""))}</p>
      <div class="allocation-list">${allocations.map((item) => `<div class="allocation"><span>${escapeHTML(item.supplier_id)}</span><strong>${number(item.quantity)} units · ${escapeHTML(item.expected_arrival_date)}</strong></div>`).join("") || '<div class="allocation"><span>No supplier allocation</span><strong>Wait strategy</strong></div>'}</div>
      <div class="detail-metrics"><div class="mini-metric"><span>Added cost</span><strong>${money(strategy.estimated_additional_cost)}</strong></div><div class="mini-metric"><span>Disruption shortage</span><strong>${metrics.disruption_shortage_units != null ? `${number(metrics.disruption_shortage_units)} units` : "—"}</strong></div></div>
    </article>`;
  }).join("") + (hidden ? `<div class="empty-state">${hidden} superseded or invalidated revision(s) hidden; see the audit trail.</div>` : "")
    || `<div class="empty-state">No recovery strategies have been evaluated.</div>`;

  const reflection = latestReflection();
  $("#reflection-card").innerHTML = `<div class="card-header"><div><p class="eyebrow">Quality gate</p><h3>Reflection review</h3></div>${statusBadge(reflection ? (reflection.passed ? "PASS" : "FAIL") : "PENDING")}</div>${reflection ? `<div class="reflection-result ${reflection.passed ? "" : "fail"}"><strong>${reflection.passed ? "Recommendation supported" : "Revision required"}</strong><p>${escapeHTML((reflection.result_data?.issues || []).join(" · ") || "Evidence, constraints, and reasoning are consistent.")}</p></div><p class="muted">Planning round ${reflection.revision_number} · ${dateTime(reflection.created_at)}</p>` : '<div class="empty-state">Reflection has not run.</div>'}`;
  const incident = selectedIncident();
  $("#decision-state").outerHTML = statusBadge(incident?.status || "No decision").replace("<span", `<span id="decision-state"`);

  const target = selectedStrategy();
  const must = target?.explanation?.approval_requirements?.must_acknowledge || [];
  $("#decision-target").innerHTML = target
    ? `<span><strong>${escapeHTML(humanize(target.strategy_type))}</strong> · revision ${escapeHTML(target.revision)} · ${escapeHTML(humanize(target.approval_status))}</span><code>${escapeHTML(target.content_hash || "")}</code><span>${escapeHTML(target.feasibility?.summary || "")}</span>`
    : "Select a strategy card.";
  const unverified = target?.explanation?.uncertainty?.unverified_constraints || [];
  $("#acknowledgements").innerHTML = must.map((name) => {
    const detail = unverified.find((item) => item.name === name);
    return `<label><input type="checkbox" data-ack="${escapeHTML(name)}" /> <span>I acknowledge <strong>${escapeHTML(humanize(name))}</strong> is unverified: ${escapeHTML(detail?.explanation || "")}</span></label>`;
  }).join("");
  const decidable = Boolean(target && target.approval_status === "PENDING_APPROVAL" && incident?.status === "WAITING_FOR_APPROVAL");
  $("#approve-button").disabled = !decidable || !can("decide_strategy");
  $("#reject-button").disabled = !(target && OPEN_STATUSES.includes(target.approval_status)) || !can("decide_strategy");
  const decisions = state.audit?.human_decisions || [];
  $("#decision-history").innerHTML = decisions.slice().reverse().map((row) => `<div class="allocation"><span>${escapeHTML(row.decision)} · rev ${escapeHTML(row.strategy_revision ?? "—")} · ${escapeHTML(row.decided_by)} (${escapeHTML(row.decided_by_role || "legacy")})</span><strong>${dateTime(row.decided_at)}</strong></div>`).join("");
  renderExplanation(target);
}

function renderExplanation(row) {
  const node = $("#explanation-body");
  const e = row?.explanation;
  if (!e) { node.innerHTML = "Select a strategy card to see its constraints, evidence, uncertainty, and alternatives."; return; }
  const outcome = e.expected_outcome || {};
  const checks = (e.constraints || []).map((c) => `<tr><td>${escapeHTML(c.name)}</td><td>${escapeHTML(c.entity)}</td><td class="${c.passed === false ? "flag" : c.passed === null ? "warn" : "ok"}">${c.passed === false ? "FAIL" : c.passed === null ? "UNVERIFIED" : "PASS"}${c.hard ? "" : " (advisory)"}</td><td>${escapeHTML(c.basis)}</td><td>${(safeValue(c.expected))}</td><td>${(safeValue(c.actual))}</td></tr>`).join("");
  const statements = (e.agent_statement_checks || []).map((f) => `<li class="flag">${escapeHTML(f.status)}: “${escapeHTML(f.statement)}” — ${escapeHTML(f.detail)}</li>`).join("");
  node.innerHTML = `
    <div><h4>Disruption</h4><p>${escapeHTML(e.disruption?.event_type)} · ${escapeHTML(e.disruption?.supplier_id)} · ${escapeHTML(e.disruption?.order_id)} · delay ${escapeHTML(e.disruption?.delay_days ?? "—")} days. Affects ${escapeHTML(e.affected_dependencies?.component_id)} (${number(e.affected_dependencies?.outstanding_quantity)} units outstanding) on ${escapeHTML((e.affected_dependencies?.production_lines || []).join(", "))}.</p></div>
    <div><h4>Proposed actions</h4><ul>${(e.proposed_actions || []).map((a) => `<li>${escapeHTML(humanize(a.action))}: ${escapeHTML(a.supplier_id)} · ${number(a.quantity)} units · arrives ${escapeHTML(a.expected_arrival)} <span class="muted">(${escapeHTML(a.source)})</span></li>`).join("")}</ul></div>
    <div><h4>Simulated outcome (estimate, not a realized result)</h4><p>Disruption shortage ${number(outcome.disruption_shortage_units)} units through ${escapeHTML(outcome.disruption_window_end)}; structural shortage in horizon ${number(outcome.structural_shortage_units)} units (not caused by this disruption). Additional cost ${money(e.estimated_cost?.additional_procurement_cost)}, total modeled recovery cost ${money(e.estimated_cost?.total_recovery_cost)}; supply restored by ${escapeHTML(outcome.supply_restored_by || "—")}.</p></div>
    <div><h4>Constraints</h4><table><thead><tr><th>Check</th><th>Entity</th><th>Result</th><th>Basis</th><th>Expected</th><th>Actual</th></tr></thead><tbody>${checks}</tbody></table></div>
    <div><h4>Supporting evidence</h4><ul>${(e.supporting_evidence || []).map((ev) => `<li>${escapeHTML(ev.field)} = ${(safeValue(ev.value))} ${escapeHTML(ev.unit || "")} <span class="muted">(${escapeHTML(ev.type)}, ${escapeHTML(ev.source)})</span></li>`).join("") || "<li>No linked evidence records.</li>"}</ul></div>
    <div><h4>Uncertainty</h4><ul>${(e.uncertainty?.unverified_constraints || []).map((c) => `<li class="warn">${escapeHTML(c.name)} (${escapeHTML(c.basis)}): ${escapeHTML(c.explanation)}</li>`).join("")}${(e.uncertainty?.input_conflicts || []).map((c) => `<li class="flag">Conflict on ${escapeHTML(c.entity)} ${escapeHTML(c.field)}: ${escapeHTML(c.source_value)} vs ${escapeHTML(c.reported_value)} — ${escapeHTML(c.resolution)}</li>`).join("")}${(e.uncertainty?.modeling_assumptions || []).map((a) => `<li class="muted">${escapeHTML(a)}</li>`).join("")}</ul></div>
    ${statements ? `<div><h4>Agent statements not supported by deterministic results</h4><ul>${statements}</ul></div>` : ""}
    <div><h4>Alternatives</h4><ul>${(e.alternatives || []).map((a) => `<li>${escapeHTML(humanize(a.strategy_type))} · ${escapeHTML(humanize(a.feasibility_status))} · ${money(a.additional_cost)} · ${escapeHTML(a.note || "")}</li>`).join("") || "<li>None.</li>"}</ul></div>
    <div><h4>Approval requirements</h4><p>${escapeHTML(e.approval_requirements?.execution || "")} Role: ${escapeHTML(e.approval_requirements?.role)}. ${escapeHTML(e.approval_requirements?.separation_of_duties || "")}.</p></div>`;
}

function renderSuppliers() {
  const current = $("#sens-supplier").value;
  $("#sens-supplier").innerHTML = '<option value="">(none)</option>' + state.suppliers.map((supplier) => `<option value="${escapeHTML(supplier.supplier_id)}">${escapeHTML(supplier.supplier_id)} · cap ${number(supplier.available_capacity)}</option>`).join("");
  $("#sens-supplier").value = current;
  $("#supplier-count").textContent = `${state.suppliers.length} suppliers`;
  $("#supplier-grid").innerHTML = state.suppliers.map((supplier) => `<article class="supplier-card">
    <div class="card-header"><div><p class="eyebrow">${escapeHTML(supplier.supplier_id)}</p><h3>${escapeHTML(supplier.supplier_name)}</h3></div>${statusBadge(supplier.status)}</div>
    <p class="supplier-location">${escapeHTML(supplier.location)} · ${escapeHTML(supplier.component_id)}</p>
    <div class="supplier-stats"><div class="supplier-stat"><span>Reliability</span><strong>${number(supplier.reliability_score)} / 100</strong></div><div class="supplier-stat"><span>Quality</span><strong>${number(supplier.quality_score)} / 100</strong></div><div class="supplier-stat"><span>Capacity</span><strong>${number(supplier.available_capacity)}</strong></div><div class="supplier-stat"><span>Lead time</span><strong>${number(supplier.lead_time_days)} days</strong></div><div class="supplier-stat"><span>Unit price</span><strong>${money(supplier.unit_price)}</strong></div><div class="supplier-stat"><span>On time</span><strong>${number(supplier.on_time_delivery_rate * 100)}%</strong></div></div>
  </article>`).join("") || `<div class="empty-state">No supplier records.</div>`;
}

function renderEvaluations() {
  const latest = state.evaluations[0];
  const featured = ["workflow_completion_rate", "correct_tool_invocation_rate", "evidence_grounding_rate", "structured_output_validity_rate"];
  $("#evaluation-grid").innerHTML = latest ? featured.map((key) => {
    const metric = latest.metrics?.[key] || {};
    return `<article class="evaluation-card"><span>${escapeHTML(humanize(key))}</span><strong>${metric.value_percent == null ? "Not measured" : `${number(metric.value_percent)}%`}</strong><span>${escapeHTML(metric.method || metric.reason || "Stored deterministic measurement")}</span></article>`;
  }).join("") : `<div class="empty-state">Run the evaluation suite to create measured results.</div>`;
}

function renderCompliance() {
  const compliance = state.compliance;
  $("#compliance-summary").textContent = compliance
    ? `${compliance.passed} / ${compliance.total} passed`
    : "Checking requirements";
  $("#compliance-grid").innerHTML = (compliance?.criteria || []).map((item) => `
    <article class="compliance-card">
      <div class="compliance-title"><span>CRITERION ${number(item.criterion)}</span>${statusBadge(item.status)}</div>
      <h3>${escapeHTML(item.title)}</h3>
      <p>${escapeHTML(item.implementation)}</p>
      <ul>${item.evidence.map((evidence) => `<li>${escapeHTML(evidence)}</li>`).join("")}</ul>
    </article>`).join("") || `<div class="empty-state">Compliance evidence is unavailable.</div>`;
}

function renderEndpoints() {
  $("#endpoint-list").innerHTML = ENDPOINTS.map(([method, path, copy]) => `<div class="endpoint-item"><strong class="method">${method}</strong><code>${escapeHTML(path)}</code><span>${escapeHTML(copy)}</span><span class="status active">Connected</span></div>`).join("");
}

async function selectIncident(incidentId, goToIncidents = false) {
  state.selectedIncidentId = incidentId;
  localStorage.setItem("bottleneck-selected-incident", incidentId);
  try {
    await loadSelectedIncident();
    renderAll();
    if (goToIncidents) selectTab("incidents");
  } catch (error) { notice(error.message, "error", 0); }
}

async function runInvestigation() {
  if (!state.selectedIncidentId || state.running) return;
  state.running = true;
  renderIncidents();
  notice("Investigation accepted. The dashboard will follow every stage live.");
  try {
    const runRequest = request(`/incidents/${encodeURIComponent(state.selectedIncidentId)}/run`, {
      method: "POST",
      headers: { "Idempotency-Key": `ui-run-${Date.now()}-${Math.random().toString(36).slice(2, 10)}` },
      body: JSON.stringify({ mode: $("#run-mode").value }),
    });
    let result = null;
    for (let attempt = 0; attempt < 240; attempt += 1) {
      await loadSelectedIncident();
      renderAll();
      const workflow = result
        ? state.audit?.workflow_runs?.find((item) => item.workflow_run_id === result.workflow_run_id)
        : latestWorkflow();
      if (workflow && !["RUNNING", "QUEUED"].includes(workflow.status)) {
        result = await runRequest;
        await loadAll({ quiet: true });
        if (["WAITING_FOR_REVIEW", "COMPLETED"].includes(workflow.status)) {
          const outcome = workflow.state?.outcome;
          notice(outcome === "RECOMMENDATION_READY"
            ? "Workflow finished. A recommendation is waiting for an authorized approver."
            : `Workflow finished without an approvable recommendation (${humanize(outcome || "review required")}).`, outcome === "RECOMMENDATION_READY" ? "success" : "info", 9000);
        }
        else throw new Error(workflow.state?.error || "The investigation failed.");
        return;
      }
      if (!result) {
        const settled = await Promise.race([
          runRequest.then((value) => ({ value })),
          new Promise((resolve) => window.setTimeout(() => resolve(null), 50)),
        ]);
        if (settled) result = settled.value;
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1200));
    }
    throw new Error("The workflow is still running. Refresh to continue following it.");
  } catch (error) { notice(error.message, "error", 0); }
  finally { state.running = false; renderIncidents(); }
}

async function ingestEmail() {
  const button = $("#ingest-email");
  const resultNode = $("#email-ingestion-result");
  const messageId = `bottleneck-ui-${Date.now()}-${Math.random().toString(36).slice(2, 9)}`;
  const payload = {
    message_id: messageId,
    sender: $("#email-sender").value.trim(),
    subject: $("#email-subject").value.trim(),
    body: $("#email-body").value.trim(),
    received_at: new Date().toISOString(),
  };
  button.disabled = true;
  resultNode.textContent = "Sending and validating supplier references…";
  try {
    const result = await request("/integrations/email/ingest", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    await loadAll({ quiet: true });
    await selectIncident(result.incident_id, true);
    resultNode.textContent = `${humanize(result.event_type)} · ${result.supplier_id || "supplier inferred later"} · new evidence ${result.evidence_id?.slice(0, 8) || "saved"}`;
    notice("Email received. A new message ID, incident record, and verified evidence are visible.", "success", 8000);
    if ($("#auto-run-email").checked && result.incident_id && !state.running) {
      await runInvestigation();
    }
  } catch (error) {
    resultNode.textContent = error.message;
    notice(error.message, "error", 0);
  } finally { button.disabled = false; }
}

function loadSupplierEmailScenario(supplierId) {
  const isSupplierB = supplierId === "SUP-B";
  $("#email-sender").value = isSupplierB ? "operations@supplier-b.example" : "operations@supplier-a.example";
  $("#email-subject").value = isSupplierB
    ? "SUP-B cannot cover MOTOR-X7 replacement for PO-X7-1001"
    : "Urgent: SUP-A cannot deliver PO-X7-1001";
  $("#email-body").value = isSupplierB
    ? "Supplier B cannot provide the replacement after Supplier A failed. MOTOR-X7 for PO-X7-1001 remains at risk. Find the next qualified supplier."
    : "Supplier A reports a factory capacity failure affecting MOTOR-X7. PO-X7-1001 will be delayed. Compare Supplier B, Supplier C, and capacity-aware split options for human approval.";
  $("#email-ingestion-result").textContent = `${supplierId} scenario loaded · click Process email`;
}

async function recordDecision(decision) {
  const target = selectedStrategy();
  const reason = $("#decision-reason").value.trim();
  if (!target) return notice("Select a strategy revision first.", "error");
  if (decision === "reject" && !reason) return notice("A rejection reason is required.", "error");
  const acknowledged = $$("#acknowledgements [data-ack]").filter((box) => box.checked).map((box) => box.dataset.ack);
  const button = decision === "approve" ? $("#approve-button") : $("#reject-button");
  button.disabled = true;
  try {
    const result = await request(`/incidents/${encodeURIComponent(state.selectedIncidentId)}/${decision}`, {
      method: "POST",
      headers: { "Idempotency-Key": `ui-${decision}-${target.strategy_id}-${Date.now()}` },
      body: JSON.stringify({
        strategy_id: target.strategy_id,
        revision: target.revision,
        content_hash: target.content_hash,
        reason: reason || null,
        acknowledged_uncertainties: acknowledged,
      }),
    });
    await loadAll({ quiet: true });
    notice(`${humanize(decision)} recorded for revision ${result.revision}. Incident status is ${humanize(result.incident_status)}.`, "success", 8000);
  } catch (error) {
    await loadAll({ quiet: true });  // refresh first: a reload clears earlier error notices
    notice(error.message, "error", 0);
  } finally { renderStrategies(); }
}

function sensitivityOverrides() {
  const overrides = {};
  const num = (id) => { const value = $(id).value.trim(); return value === "" ? null : Number(value); };
  if (num("#sens-demand") !== null) overrides.demand_multiplier = num("#sens-demand");
  if (num("#sens-inventory") !== null) overrides.inventory_delta_units = num("#sens-inventory");
  if (num("#sens-lead") !== null) overrides.lead_time_delta_days = num("#sens-lead");
  if (num("#sens-capacity") !== null && $("#sens-supplier").value) overrides.supplier_capacity = { [$("#sens-supplier").value]: num("#sens-capacity") };
  if (num("#sens-transport") !== null) overrides.transport_capacity_units = num("#sens-transport");
  if (num("#sens-transport-delay") !== null) overrides.transport_delay_days = num("#sens-transport-delay");
  if (num("#sens-budget") !== null) overrides.budget = num("#sens-budget");
  return overrides;
}

function renderSensitivity(result) {
  const changed = (pair) => pair.original !== pair.modified ? `<span class="warn">${(safeValue(pair.original))} → ${(safeValue(pair.modified))}</span>` : (safeValue(pair.original));
  const rec = result.recommended;
  const describe = (item) => item ? `${humanize(item.strategy_type)} (${item.suppliers.join(", ")})` : "none feasible";
  const rows = result.strategies.map((row) => `<tr>
    <td>${escapeHTML(humanize(row.strategy_type))}<br /><span class="muted">${escapeHTML(row.allocations.map((a) => `${a.supplier_id} ${a.quantity}`).join(", "))}</span></td>
    <td class="${row.became_infeasible ? "flag" : row.became_feasible ? "ok" : ""}">${changed(row.feasibility)}</td>
    <td>${changed(row.disruption_shortage_units)}</td>
    <td>${changed(row.total_recovery_cost)}</td>
    <td>${row.why.map((w) => `<div class="flag">${escapeHTML(w.constraint)} · ${escapeHTML(w.entity)}: expected ${(safeValue(w.expected))}, got ${(safeValue(w.actual))}</div>`).join("")}${row.resolved_violations.map((w) => `<div class="ok">resolved ${escapeHTML(w.constraint)} · ${escapeHTML(w.entity)}</div>`).join("")}</td>
  </tr>`).join("");
  $("#sensitivity-result").innerHTML = `
    <p><strong>Recommendation:</strong> ${escapeHTML(describe(rec.original))} → ${escapeHTML(describe(rec.modified))}${rec.changed ? ' <span class="warn">(changed)</span>' : ""}</p>
    ${result.no_feasible_strategy.modified ? `<p class="flag">No feasible strategy under the modified assumptions: ${escapeHTML(result.no_feasible_strategy.modified_reason || "")}</p>` : ""}
    <p class="muted">Do-nothing disruption shortage: ${(safeValue(result.baseline.original?.do_nothing_disruption_shortage_units))} → ${(safeValue(result.baseline.modified?.do_nothing_disruption_shortage_units))} units. Approvals that would be invalidated if applied: ${result.approvals_that_would_be_invalidated.length}.</p>
    <table><thead><tr><th>Strategy</th><th>Feasibility</th><th>Disruption shortage</th><th>Total recovery cost</th><th>Why it changed</th></tr></thead><tbody>${rows}</tbody></table>
    ${result.applied ? `<p class="success">Applied as assumption version ${result.applied.version}; ${result.applied.invalidated_strategy_ids.length} revision(s) invalidated and re-evaluated. Renewed approval is required.</p>` : ""}`;
}

async function runSensitivity(apply) {
  if (!state.selectedIncidentId) return notice("Select an incident first.", "error");
  const reason = $("#sens-reason").value.trim();
  if (apply && !reason) return notice("A reason is required to apply assumptions.", "error");
  try {
    const result = await request(`/incidents/${encodeURIComponent(state.selectedIncidentId)}/sensitivity`, {
      method: "POST",
      body: JSON.stringify({ overrides: sensitivityOverrides(), apply, reason: reason || null }),
    });
    renderSensitivity(result);
    if (apply) { await loadAll({ quiet: true }); renderSensitivity(result); notice("New assumptions applied; affected approvals were invalidated.", "success", 8000); }
  } catch (error) { notice(error.message, "error", 0); }
}

async function runEvaluation() {
  const button = $("#run-evaluation");
  button.disabled = true;
  button.textContent = "Running suite…";
  try {
    await request("/evaluations/run", { method: "POST" });
    state.evaluations = await request("/evaluations");
    state.compliance = await request("/system/compliance");
    renderEvaluations();
    renderCompliance();
    notice("Deterministic evaluation suite completed.", "success");
  } catch (error) { notice(error.message, "error", 0); }
  finally { button.disabled = false; button.textContent = "Run evaluation suite"; }
}

document.addEventListener("click", (event) => {
  const tabButton = event.target.closest("[data-tab]");
  if (tabButton) selectTab(tabButton.dataset.tab);
  const incidentButton = event.target.closest("[data-incident-id]");
  if (incidentButton) void selectIncident(incidentButton.dataset.incidentId, Boolean(incidentButton.dataset.goTab));
  const strategyCard = event.target.closest("[data-strategy-id]");
  if (strategyCard) { state.selectedStrategyId = strategyCard.dataset.strategyId; renderStrategies(); }
});

$("#menu-button").addEventListener("click", () => {
  $("#sidebar").classList.toggle("is-open");
  $("#sidebar-scrim").classList.toggle("is-open");
});
$("#sidebar-scrim").addEventListener("click", closeMenu);
$("#refresh-button").addEventListener("click", () => void loadAll());
$("#run-investigation").addEventListener("click", () => void runInvestigation());
$("#ingest-email").addEventListener("click", () => void ingestEmail());
$("#load-supplier-a-email").addEventListener("click", () => loadSupplierEmailScenario("SUP-A"));
$("#load-supplier-b-email").addEventListener("click", () => loadSupplierEmailScenario("SUP-B"));
$("#approve-button").addEventListener("click", () => void recordDecision("approve"));
$("#reject-button").addEventListener("click", () => void recordDecision("reject"));
$("#run-evaluation").addEventListener("click", () => void runEvaluation());
$("#sens-run").addEventListener("click", () => void runSensitivity(false));
$("#sens-apply").addEventListener("click", () => void runSensitivity(true));
$("#login-form").addEventListener("submit", (event) => void login(event));
$("#logout-button").addEventListener("click", () => void logout());
window.addEventListener("hashchange", () => selectTab(location.hash.slice(1) || "overview", false));

selectTab(location.hash.slice(1) || "overview", false);
void startSession();
