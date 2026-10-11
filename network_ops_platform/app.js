/**
 * Network Operations Platform - Monitor Dashboard Real Backend Integration
 * Part 2D: Anomaly Detection Engine Integration
 *
 * Connects the Dark Skeuomorphic Monitor Dashboard to the Ops Platform API
 * and SQLite Database (http://127.0.0.1:8001), including:
 * - Real persisted Anomaly Detection data (/api/anomalies)
 * - Clickable anomaly incident inspector modal with explanation, baselines & telemetry history
 * - Manual anomaly resolution (/api/anomalies/{id}/resolve)
 * - Dynamic Network Health and Router Health unified with detected anomalies
 * - Live telemetry charts, topology, event stream, and connection status
 */

const API_BASE = "http://127.0.0.1:8001";
const POLL_INTERVAL_MS = 2500;

// Application State
const state = {
  connected: false,
  lastSuccessfulPoll: null,
  lastTelemetryTimestamp: null,
  totalRecords: 0,
  uniqueRoutersCount: 0,
  routers: [],
  anomalies: [],
  anomalyStats: {
    total_active: 0,
    critical_active: 0,
    warning_active: 0,
    info_active: 0,
    total_historical: 0
  },
  selectedAnomaly: null,
  predictions: [],
  predictionStats: {
    total_evaluated: 0,
    high_risk: 0,
    medium_risk: 0,
    low_risk: 0,
    insufficient_data: 0,
    stale_data: 0
  },
  selectedPrediction: null,
  selectedMetric: "latency",
  selectedMinutes: 60,
  chartInstance: null,
  requestId: 0,
  historicalData: []
};

// Metric metadata configuration
const METRIC_CONFIG = {
  latency: { label: "Latency", unit: "ms", colorKey: 0 },
  packet_loss: { label: "Packet Loss", unit: "%", colorKey: 1 },
  jitter: { label: "Jitter", unit: "ms", colorKey: 2 },
  bandwidth_usage: { label: "Bandwidth", unit: "Mbps", colorKey: 3 },
  cpu_usage: { label: "CPU Usage", unit: "%", colorKey: 4 },
  memory_usage: { label: "Memory Usage", unit: "%", colorKey: 5 }
};

// Router Palette for Chart.js
const ROUTER_COLORS = {
  R1: { border: "#00e5ff", bg: "rgba(0, 229, 255, 0.12)" },
  R2: { border: "#a855f7", bg: "rgba(168, 85, 247, 0.10)" },
  R3: { border: "#10b981", bg: "rgba(16, 185, 129, 0.12)" },
  R4: { border: "#f59e0b", bg: "rgba(245, 158, 11, 0.12)" },
  R5: { border: "#ef4444", bg: "rgba(239, 68, 68, 0.12)" },
  R6: { border: "#3b82f6", bg: "rgba(59, 130, 246, 0.12)" },
  R7: { border: "#ec4899", bg: "rgba(236, 72, 153, 0.12)" },
  R8: { border: "#14b8a6", bg: "rgba(20, 184, 166, 0.12)" }
};

const DEFAULT_COLOR = { border: "#94a3b8", bg: "rgba(148, 163, 184, 0.1)" };

document.addEventListener("DOMContentLoaded", () => {
  setupControls();
  initUnconfiguredSections();
  initChart();
  initTopologyCanvas();

  // Initial load
  pollBackend();

  // Periodic polling
  setInterval(pollBackend, POLL_INTERVAL_MS);

  // Periodic elapsed time ticker (every second)
  setInterval(updateLastSeenTicker, 1000);
});

/* ==========================================================================
   UI Controls & Event Listeners
   ========================================================================== */

function setupControls() {
  // Chart Metric Toggles
  const metricButtons = document.querySelectorAll("#metric-toggles button");
  metricButtons.forEach(btn => {
    btn.addEventListener("click", () => {
      metricButtons.forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.selectedMetric = btn.dataset.metric;
      renderChartData();
    });
  });

  // Chart Time Range Toggles
  const timeButtons = document.querySelectorAll("#time-toggles button");
  timeButtons.forEach(btn => {
    btn.addEventListener("click", () => {
      timeButtons.forEach(b => b.classList.remove("active"));
      btn.classList.add("active");
      state.selectedMinutes = parseInt(btn.dataset.minutes, 10);
      fetchHistoricalData();
    });
  });

  // Force Refresh Button
  const refreshBtn = document.getElementById("refresh-btn");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      refreshBtn.classList.add("pulse");
      try {
        await fetch(`${API_BASE}/api/collector/trigger`, { method: "POST" });
        await fetch(`${API_BASE}/api/anomalies/evaluate`, { method: "POST" });
        await fetch(`${API_BASE}/api/predictions/evaluate`, { method: "POST" });
      } catch (e) {
        // Ignore trigger errors, pollBackend will report status
      }
      await pollBackend();
      setTimeout(() => refreshBtn.classList.remove("pulse"), 500);
    });
  }

  // Anomaly Modal Close Listeners
  const closeBtn = document.getElementById("modal-close-btn");
  const dismissBtn = document.getElementById("modal-dismiss-btn");
  const backdrop = document.getElementById("anomaly-modal-backdrop");
  const resolveBtn = document.getElementById("modal-resolve-btn");

  if (closeBtn) closeBtn.addEventListener("click", closeAnomalyModal);
  if (dismissBtn) dismissBtn.addEventListener("click", closeAnomalyModal);
  if (backdrop) {
    backdrop.addEventListener("click", (e) => {
      if (e.target === backdrop) closeAnomalyModal();
    });
  }

  // Prediction Modal Close Listeners (Part 2E)
  const predCloseBtn = document.getElementById("pred-modal-close-btn");
  const predDismissBtn = document.getElementById("pred-modal-dismiss-btn");
  const predBackdrop = document.getElementById("prediction-modal-backdrop");

  if (predCloseBtn) predCloseBtn.addEventListener("click", closePredictionModal);
  if (predDismissBtn) predDismissBtn.addEventListener("click", closePredictionModal);
  if (predBackdrop) {
    predBackdrop.addEventListener("click", (e) => {
      if (e.target === predBackdrop) closePredictionModal();
    });
  }

  // Escape key closes modals
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      closeAnomalyModal();
      closePredictionModal();
    }
  });

  // Manual Resolve Button
  if (resolveBtn) {
    resolveBtn.addEventListener("click", handleModalResolve);
  }

  // Window resizing for Topology
  window.addEventListener("resize", () => {
    renderTopology(state.routers, state.anomalies);
  });
}

/* ==========================================================================
   Data Fetching & API Communication
   ========================================================================== */

async function pollBackend() {
  const currentReqId = ++state.requestId;

  try {
    // Parallel fetch of system status, router states, latest events, anomalies, and predictions
    const [statusRes, routersRes, latestRes, anomaliesRes, anomalyStatsRes, predictionsRes, predStatsRes] = await Promise.all([
      fetch(`${API_BASE}/api/status`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/telemetry/routers`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/telemetry/latest?limit=20`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/anomalies?status=ACTIVE&limit=20`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/anomalies/stats`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/predictions?limit=50`, { cache: "no-store" }),
      fetch(`${API_BASE}/api/predictions/stats`, { cache: "no-store" })
    ]);

    if (!statusRes.ok || !routersRes.ok || !latestRes.ok) {
      throw new Error(`API responded with HTTP error status`);
    }

    const [statusData, routersData, latestEvents, anomaliesData, anomalyStatsData, predictionsData, predStatsData] = await Promise.all([
      statusRes.json(),
      routersRes.json(),
      latestRes.json(),
      anomaliesRes.ok ? anomaliesRes.json() : { anomalies: [] },
      anomalyStatsRes.ok ? anomalyStatsRes.json() : { total_active: 0 },
      predictionsRes.ok ? predictionsRes.json() : { predictions: [] },
      predStatsRes.ok ? predStatsRes.json() : { total_evaluated: 0, high_risk: 0, medium_risk: 0, low_risk: 0 }
    ]);

    // Prevent older out-of-order responses from overwriting newer state
    if (currentReqId < state.requestId) {
      return;
    }

    state.connected = true;
    state.lastSuccessfulPoll = new Date();
    state.lastTelemetryTimestamp = statusData.database.last_imported_timestamp;
    state.totalRecords = statusData.database.total_records || 0;
    state.uniqueRoutersCount = statusData.database.unique_routers || 0;
    state.routers = routersData || [];
    state.anomalies = (anomaliesData && anomaliesData.anomalies) ? anomaliesData.anomalies : [];
    state.anomalyStats = anomalyStatsData || { total_active: 0 };
    state.predictions = Array.isArray(predictionsData)
      ? predictionsData
      : ((predictionsData && predictionsData.predictions) ? predictionsData.predictions : []);
    state.predictionStats = predStatsData || { total_evaluated: 0, high_risk: 0, medium_risk: 0, low_risk: 0 };

    // Update connection status
    updateConnectionStatus(true);

    // Update Metrics Cards
    updateNetworkStatusCards(state.routers, statusData, state.anomalyStats, state.anomalies, state.predictionStats);

    // Update Active Anomalies Module UI
    updateAnomaliesUI(state.anomalies, state.anomalyStats);

    // Update Failure Risk Module UI (Part 2E)
    updatePredictionsUI(state.predictions, state.predictionStats);

    // Update Router Health List (unified with active anomalies)
    updateRouterHealthList(state.routers, state.anomalies);

    // Update Network Topology Canvas
    renderTopology(state.routers, state.anomalies);

    // Update Live Event Stream
    updateLiveEventStream(latestEvents);

    // Fetch historical chart data if needed
    fetchHistoricalData();

  } catch (err) {
    if (currentReqId >= state.requestId) {
      console.warn("Operations Platform backend unreachable:", err.message);
      state.connected = false;
      updateConnectionStatus(false);
    }
  }
}

async function fetchHistoricalData() {
  try {
    const minutesParam = state.selectedMinutes ? `&minutes=${state.selectedMinutes}` : "";
    const res = await fetch(`${API_BASE}/api/telemetry/recent?limit=500${minutesParam}`, { cache: "no-store" });
    if (!res.ok) return;

    const data = await res.json();
    state.historicalData = Array.isArray(data) ? data : [];
    renderChartData();
  } catch (err) {
    console.error("Failed to load historical telemetry:", err);
  }
}

/* ==========================================================================
   Connection & Stale Data Status Indicators
   ========================================================================== */

function updateConnectionStatus(isConnected) {
  const banner = document.getElementById("connection-banner");
  const led = document.getElementById("system-status-led");
  const label = document.getElementById("system-status-text");
  const chartLed = document.getElementById("chart-pulse-led");
  const chartLiveLabel = document.getElementById("chart-live-label");

  if (!isConnected) {
    if (banner) banner.classList.add("visible");
    if (led) led.className = "led led-red pulse";
    if (label) {
      label.textContent = "BACKEND DISCONNECTED";
      label.style.color = "var(--red)";
    }
    if (chartLed) chartLed.className = "led led-red";
    if (chartLiveLabel) chartLiveLabel.textContent = "OFFLINE";
    return;
  }

  // Connected
  if (banner) banner.classList.remove("visible");

  let isStale = false;
  let elapsedSec = null;

  if (state.lastTelemetryTimestamp) {
    const lastTime = new Date(state.lastTelemetryTimestamp).getTime();
    elapsedSec = Math.floor((Date.now() - lastTime) / 1000);
    if (elapsedSec > 30) {
      isStale = true;
    }
  } else {
    isStale = true;
  }

  if (isStale) {
    if (led) led.className = "led led-amber pulse";
    if (label) {
      label.textContent = state.totalRecords === 0 ? "AWAITING TELEMETRY" : "TELEMETRY STALE / IDLE";
      label.style.color = "var(--amber)";
    }
    if (chartLed) chartLed.className = "led led-amber";
    if (chartLiveLabel) chartLiveLabel.textContent = "IDLE";
  } else {
    if (led) led.className = "led led-green glow";
    if (label) {
      label.textContent = `SYSTEM ONLINE (${state.totalRecords} RECS)`;
      label.style.color = "var(--green)";
    }
    if (chartLed) chartLed.className = "led led-cyan pulse";
    if (chartLiveLabel) chartLiveLabel.textContent = "LIVE";
  }
}

function updateLastSeenTicker() {
  const lastUpdateElem = document.getElementById("last-update-text");
  if (!lastUpdateElem) return;

  if (!state.connected) {
    lastUpdateElem.textContent = "Last update: DISCONNECTED";
    return;
  }

  if (!state.lastTelemetryTimestamp) {
    lastUpdateElem.textContent = "Last telemetry: NONE";
    return;
  }

  const elapsedSec = Math.max(0, Math.floor((Date.now() - new Date(state.lastTelemetryTimestamp).getTime()) / 1000));
  if (elapsedSec < 60) {
    lastUpdateElem.textContent = `Last telemetry: ${elapsedSec}s ago`;
  } else if (elapsedSec < 3600) {
    const mins = Math.floor(elapsedSec / 60);
    lastUpdateElem.textContent = `Last telemetry: ${mins}m ago`;
  } else {
    const hours = Math.floor(elapsedSec / 3600);
    lastUpdateElem.textContent = `Last telemetry: ${hours}h ago`;
  }
}

/* ==========================================================================
   Section 1: Network Health & Summary Metrics
   ========================================================================== */

function calculateRouterScore(r, routerAnomalies = []) {
  if (r.status === "DOWN" || r.status === "CRITICAL" || r.status === "FAILED") {
    return 0;
  }

  let score = 100;

  // Deduct for active anomalies detected by backend engine
  routerAnomalies.forEach(anom => {
    if (anom.severity === "CRITICAL") score -= 35;
    else if (anom.severity === "WARNING") score -= 15;
    else score -= 5;
  });

  // Deduct for active faults
  if (r.active_fault) score -= 35;

  // Deduct for packet loss
  const loss = Number(r.packet_loss) || 0;
  if (loss >= 5.0) score -= 40;
  else if (loss >= 2.0) score -= 25;
  else if (loss >= 0.5) score -= 10;

  // Deduct for latency
  const lat = Number(r.latency) || 0;
  if (lat >= 100) score -= 30;
  else if (lat >= 50) score -= 15;
  else if (lat >= 25) score -= 5;

  // Deduct for CPU saturation
  const cpu = Number(r.cpu_usage) || 0;
  if (cpu >= 90) score -= 25;
  else if (cpu >= 75) score -= 12;

  // Deduct for memory saturation
  const mem = Number(r.memory_usage) || 0;
  if (mem >= 90) score -= 20;
  else if (mem >= 80) score -= 10;

  return Math.max(0, Math.min(100, Math.round(score)));
}

function deriveRouterStatus(r, routerAnomalies = []) {
  const hasCritAnomaly = routerAnomalies.some(a => a.severity === "CRITICAL");
  const hasWarnAnomaly = routerAnomalies.some(a => a.severity === "WARNING");

  if (r.status === "DOWN" || r.status === "CRITICAL" || r.active_fault || hasCritAnomaly) {
    return "CRITICAL";
  }
  const loss = Number(r.packet_loss) || 0;
  const lat = Number(r.latency) || 0;
  const cpu = Number(r.cpu_usage) || 0;
  const mem = Number(r.memory_usage) || 0;

  if (loss >= 5.0 || lat >= 100 || cpu >= 90) {
    return "CRITICAL";
  }
  if (loss >= 1.0 || lat >= 40 || cpu >= 75 || mem >= 80 || r.status === "WARNING" || r.status === "DEGRADED" || hasWarnAnomaly) {
    return "WARNING";
  }
  return "HEALTHY";
}

function updateNetworkStatusCards(routers, statusData, anomalyStats, anomalies, predictionStats = state.predictionStats) {
  const healthVal = document.getElementById("network-health-val");
  const healthSub = document.getElementById("network-health-sub");
  const activeRoutersVal = document.getElementById("active-routers-val");
  const activeRoutersSub = document.getElementById("active-routers-sub");
  const activeAnomaliesVal = document.getElementById("active-anomalies-val");
  const activeAnomaliesSub = document.getElementById("card-active-anomalies")?.querySelector(".telemetry-sub");
  const availabilityVal = document.getElementById("availability-val");
  const availabilitySub = document.getElementById("availability-sub");

  if (!routers || routers.length === 0) {
    if (healthVal) {
      healthVal.textContent = "--%";
      healthVal.className = "telemetry-value text-screened";
    }
    if (healthSub) healthSub.textContent = "NO ROUTERS DETECTED";
    if (activeRoutersVal) activeRoutersVal.textContent = "0 / 0";
    if (activeRoutersSub) activeRoutersSub.textContent = "0 DETECTED";
    if (availabilityVal) availabilityVal.textContent = "--%";
    if (availabilitySub) availabilitySub.textContent = "AWAITING TELEMETRY";
    return;
  }

  // Group active anomalies by router
  const anomByRouter = {};
  anomalies.forEach(a => {
    if (!anomByRouter[a.router_id]) anomByRouter[a.router_id] = [];
    anomByRouter[a.router_id].push(a);
  });

  // Calculate real average health percentage
  let totalScore = 0;
  let healthyRoutersCount = 0;
  routers.forEach(r => {
    const rAnoms = anomByRouter[r.router_id] || [];
    const score = calculateRouterScore(r, rAnoms);
    totalScore += score;
    const derived = deriveRouterStatus(r, rAnoms);
    if (derived === "HEALTHY") {
      healthyRoutersCount++;
    }
  });

  const avgHealth = Math.round(totalScore / routers.length);

  if (healthVal) {
    healthVal.textContent = `${avgHealth}%`;
    if (avgHealth >= 90) {
      healthVal.className = "telemetry-value text-green";
      if (healthSub) healthSub.textContent = "OPTIMAL";
    } else if (avgHealth >= 70) {
      healthVal.className = "telemetry-value text-amber";
      if (healthSub) healthSub.textContent = "DEGRADED";
    } else {
      healthVal.className = "telemetry-value text-red";
      if (healthSub) healthSub.textContent = "CRITICAL DEGRADATION";
    }
  }

  // Active Routers
  const totalRouters = routers.length;
  if (activeRoutersVal) {
    activeRoutersVal.textContent = `${healthyRoutersCount} / ${totalRouters}`;
  }
  if (activeRoutersSub) {
    activeRoutersSub.textContent = `${totalRouters} DETECTED IN DB`;
  }

  // Active Anomalies Card (Part 2D - Connected to backend anomaly stats!)
  const totalActiveAnoms = anomalyStats.total_active || 0;
  if (activeAnomaliesVal) {
    activeAnomaliesVal.textContent = totalActiveAnoms;
    if (totalActiveAnoms === 0) {
      activeAnomaliesVal.className = "telemetry-value text-green";
      if (activeAnomaliesSub) activeAnomaliesSub.textContent = "0 DETECTED (OPTIMAL)";
    } else if (anomalyStats.critical_active > 0) {
      activeAnomaliesVal.className = "telemetry-value text-red";
      if (activeAnomaliesSub) activeAnomaliesSub.textContent = `${anomalyStats.critical_active} CRIT | ${anomalyStats.warning_active} WARN`;
    } else {
      activeAnomaliesVal.className = "telemetry-value text-amber";
      if (activeAnomaliesSub) activeAnomaliesSub.textContent = `${anomalyStats.warning_active} WARNING INCIDENT${anomalyStats.warning_active > 1 ? 'S' : ''}`;
    }
  }

  // Predicted Risks Card (Part 2E - Connected to Failure Prediction Engine!)
  const predVal = document.getElementById("predicted-risks-val");
  const predSub = document.getElementById("predicted-risks-sub");
  if (predVal && predictionStats) {
    const highCount = predictionStats.high_risk || 0;
    const medCount = predictionStats.medium_risk || 0;
    const elevated = highCount + medCount;
    predVal.textContent = elevated;

    if (highCount > 0) {
      predVal.className = "telemetry-value text-red";
      if (predSub) predSub.textContent = `${highCount} HIGH | ${medCount} MED`;
    } else if (medCount > 0) {
      predVal.className = "telemetry-value text-amber";
      if (predSub) predSub.textContent = `${medCount} ELEVATED RISK`;
    } else if (predictionStats.total_evaluated > 0) {
      predVal.className = "telemetry-value text-green";
      if (predSub) predSub.textContent = "0 ELEVATED (STABLE)";
    } else {
      predVal.className = "telemetry-value text-screened";
      if (predSub) predSub.textContent = "AWAITING TELEMETRY";
    }
  }

  // Availability calculation (ratio of active/healthy routers)
  const availPct = ((healthyRoutersCount / totalRouters) * 100).toFixed(1);
  if (availabilityVal) {
    availabilityVal.textContent = `${availPct}%`;
  }
  if (availabilitySub) {
    availabilitySub.textContent = healthyRoutersCount === totalRouters ? "100% OPERATIONAL" : "DEGRADED OPERATIONAL";
  }
}

/* ==========================================================================
   Section 5: Active Anomalies Module UI & Clickable Inspector (Part 2D)
   ========================================================================== */

function timeAgo(dateString) {
  try {
    const then = new Date(dateString).getTime();
    const now = Date.now();
    const sec = Math.max(0, Math.floor((now - then) / 1000));
    if (sec < 60) return `${sec}s ago`;
    const min = Math.floor(sec / 60);
    if (min < 60) return `${min}m ago`;
    const hr = Math.floor(min / 60);
    return `${hr}h ago`;
  } catch (e) {
    return dateString || "";
  }
}

function updateAnomaliesUI(anomalies, stats) {
  const container = document.getElementById("anomalies-list");
  if (!container) return;

  if (!anomalies || anomalies.length === 0) {
    container.innerHTML = `
      <div class="empty-state">
        <div class="led led-green glow"></div>
        <span class="empty-state-badge">DETECTION ENGINE ACTIVE</span>
        <div class="empty-state-title">NO ACTIVE ANOMALIES</div>
        <div class="empty-state-desc">All routers are operating within baseline thresholds. Telemetry signals are stable.</div>
      </div>
    `;
    return;
  }

  let html = "";
  anomalies.forEach(a => {
    const sev = a.severity || "WARNING";
    const sevClass = sev.toLowerCase();
    const unit = METRIC_CONFIG[a.metric]?.unit || "";
    const typeLabel = (a.anomaly_type || "").replace(/_/g, " ");

    html += `
      <div class="anomaly-item clickable" data-anomaly-id="${a.id}" title="Click to inspect explanation & baseline history">
        <div class="anomaly-header">
          <div style="display:flex; align-items:center; gap:6px;">
            <span class="anomaly-badge ${sevClass}">${sev}</span>
            <span style="font-weight:700; color:var(--text-specular);">${a.router_id}</span>
          </div>
          <span class="anomaly-time">${timeAgo(a.detected_at)}</span>
        </div>
        <div class="anomaly-desc">
          ${typeLabel}
          <span class="anomaly-val ${sevClass === 'critical' ? 'text-red' : 'text-amber'}">${a.observed_value} ${unit}</span>
        </div>
        <div style="font-size:9px; color:var(--text-screened); margin-top:2px;">
          Range: ${a.expected_range} &bull; ${a.occurrence_count} samples confirmed
        </div>
      </div>
    `;
  });

  container.innerHTML = html;

  // Attach click listeners to open inspection modal
  container.querySelectorAll(".anomaly-item.clickable").forEach(item => {
    item.addEventListener("click", () => {
      const anomalyId = item.dataset.anomalyId;
      const target = anomalies.find(a => a.id === anomalyId);
      if (target) {
        openAnomalyModal(target);
      }
    });
  });
}

async function openAnomalyModal(anomaly) {
  state.selectedAnomaly = anomaly;
  const backdrop = document.getElementById("anomaly-modal-backdrop");
  if (!backdrop) return;

  const sevLed = document.getElementById("modal-severity-led");
  const modalTitle = document.getElementById("modal-title");
  const modalId = document.getElementById("modal-id");
  const modalRouter = document.getElementById("modal-router");
  const modalType = document.getElementById("modal-type");
  const modalSeverity = document.getElementById("modal-severity");
  const modalMetric = document.getElementById("modal-metric");
  const modalObserved = document.getElementById("modal-observed");
  const modalExpected = document.getElementById("modal-expected");
  const modalDetectedAt = document.getElementById("modal-detected-at");
  const modalLastSeenAt = document.getElementById("modal-last-seen-at");
  const modalCount = document.getElementById("modal-count");
  const modalStatus = document.getElementById("modal-status");
  const modalExplanation = document.getElementById("modal-explanation");
  const telemetryList = document.getElementById("modal-recent-telemetry");

  const unit = METRIC_CONFIG[anomaly.metric]?.unit || "";

  if (sevLed) {
    sevLed.className = `led ${anomaly.severity === 'CRITICAL' ? 'led-red pulse' : 'led-amber pulse'}`;
  }
  if (modalTitle) modalTitle.textContent = `INCIDENT: ${(anomaly.anomaly_type || '').replace(/_/g, ' ')}`;
  if (modalId) modalId.textContent = anomaly.id;
  if (modalRouter) modalRouter.textContent = anomaly.router_id;
  if (modalType) modalType.textContent = anomaly.anomaly_type;
  if (modalSeverity) {
    modalSeverity.textContent = anomaly.severity;
    modalSeverity.style.color = anomaly.severity === "CRITICAL" ? "var(--red)" : "var(--amber)";
  }
  if (modalMetric) modalMetric.textContent = `${anomaly.metric} (${unit})`;
  if (modalObserved) modalObserved.textContent = `${anomaly.observed_value} ${unit}`;
  if (modalExpected) modalExpected.textContent = anomaly.expected_range;
  if (modalDetectedAt) modalDetectedAt.textContent = new Date(anomaly.detected_at).toLocaleString();
  if (modalLastSeenAt) modalLastSeenAt.textContent = new Date(anomaly.last_seen_at).toLocaleString();
  if (modalCount) modalCount.textContent = `${anomaly.occurrence_count} confirmed telemetry records`;
  if (modalStatus) modalStatus.textContent = anomaly.status;
  if (modalExplanation) modalExplanation.textContent = anomaly.explanation;

  // Fetch recent telemetry for this router to show historical context
  if (telemetryList) {
    telemetryList.innerHTML = `<span style="color:var(--text-screened);">Loading recent router samples...</span>`;
    try {
      const res = await fetch(`${API_BASE}/api/telemetry/routers/${anomaly.router_id}?limit=6`);
      if (res.ok) {
        const samples = await res.json();
        let rowsHtml = "";
        samples.forEach(s => {
          const t = new Date(s.timestamp).toLocaleTimeString();
          rowsHtml += `
            <div class="modal-telemetry-item">
              <span>[${t}]</span>
              <span>LAT: ${s.latency}ms</span>
              <span>LOSS: ${s.packet_loss}%</span>
              <span>CPU: ${s.cpu_usage}%</span>
              <span>MEM: ${s.memory_usage}%</span>
              <span>${s.status}</span>
            </div>
          `;
        });
        telemetryList.innerHTML = rowsHtml || `<span style="color:var(--text-screened);">No telemetry found.</span>`;
      }
    } catch (e) {
      telemetryList.innerHTML = `<span style="color:var(--red);">Failed to load telemetry history.</span>`;
    }
  }

  backdrop.style.display = "flex";
}

function closeAnomalyModal() {
  const backdrop = document.getElementById("anomaly-modal-backdrop");
  if (backdrop) backdrop.style.display = "none";
  state.selectedAnomaly = null;
}

async function handleModalResolve() {
  if (!state.selectedAnomaly) return;

  const btn = document.getElementById("modal-resolve-btn");
  if (btn) btn.textContent = "RESOLVING...";

  try {
    const res = await fetch(`${API_BASE}/api/anomalies/${state.selectedAnomaly.id}/resolve`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reason: "Manually acknowledged and cleared by operator" })
    });

    if (res.ok) {
      closeAnomalyModal();
      await pollBackend();
    } else {
      alert("Failed to resolve incident. Server returned error.");
    }
  } catch (err) {
    alert(`Error resolving anomaly: ${err.message}`);
  } finally {
    if (btn) btn.textContent = "ACKNOWLEDGE & RESOLVE";
  }
}

/* ==========================================================================
   Section 3: Router Health Module
   ========================================================================== */

function getStatusLedClass(status) {
  if (status === "HEALTHY") return "led-green";
  if (status === "WARNING") return "led-amber pulse";
  return "led-red pulse";
}

function updateRouterHealthList(routers, anomalies = []) {
  const container = document.getElementById("router-list");
  if (!container) return;

  if (!routers || routers.length === 0) {
    container.innerHTML = `
      <div class="empty-state">
        <span class="empty-state-badge">DATABASE EMPTY</span>
        <div class="empty-state-title">NO ROUTERS DETECTED</div>
        <div class="empty-state-desc">Waiting for MPLS Simulator telemetry ingestion.</div>
      </div>
    `;
    return;
  }

  // Group active anomalies by router
  const anomByRouter = {};
  anomalies.forEach(a => {
    if (!anomByRouter[a.router_id]) anomByRouter[a.router_id] = [];
    anomByRouter[a.router_id].push(a);
  });

  let html = "";
  routers.forEach(r => {
    const rAnoms = anomByRouter[r.router_id] || [];
    const derivedStatus = deriveRouterStatus(r, rAnoms);
    const ledCls = getStatusLedClass(derivedStatus);
    const role = (r.router_id === "R1" || r.router_id === "R3" || r.router_id === "R5" || r.router_id === "R7") ? "CORE" : "EDGE";

    const anomBadge = rAnoms.length > 0
      ? `<span title="${rAnoms.length} Active Anomaly: ${rAnoms[0].anomaly_type}" style="color:${rAnoms[0].severity === 'CRITICAL' ? 'var(--red)' : 'var(--amber)'}; font-weight:700;">[!]</span>`
      : "";

    const cpu = Number(r.cpu_usage || 0).toFixed(0);
    const mem = Number(r.memory_usage || 0).toFixed(0);
    const lat = Number(r.latency || 0).toFixed(1);
    const loss = Number(r.packet_loss || 0).toFixed(2);

    html += `
      <div class="router-row" title="Last update: ${r.last_timestamp || 'N/A'}">
        <div class="r-id">${r.router_id} ${anomBadge}</div>
        <div class="r-role">${role}</div>
        <div class="led ${ledCls}" title="Derived Status: ${derivedStatus} (${rAnoms.length} active anomalies)"></div>
        <div class="r-metrics">
          <span title="CPU Usage">C:${cpu}%</span>
          <span title="Memory Usage">M:${mem}%</span>
          <span title="Latency">L:${lat}ms</span>
          <span title="Packet Loss">P:${loss}%</span>
        </div>
      </div>
    `;
  });

  container.innerHTML = html;
}

/* ==========================================================================
   Section 2: Live Network Performance Chart (Chart.js)
   ========================================================================== */

function initChart() {
  const canvas = document.getElementById("liveChart");
  if (!canvas) return;

  const ctx = canvas.getContext("2d");

  Chart.defaults.color = "#64748b";
  Chart.defaults.font.family = "'JetBrains Mono', monospace";
  Chart.defaults.font.size = 10;

  state.chartInstance = new Chart(ctx, {
    type: "line",
    data: {
      labels: [],
      datasets: []
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      animation: {
        duration: 350
      },
      interaction: {
        mode: "index",
        intersect: false
      },
      plugins: {
        legend: {
          display: true,
          position: "top",
          align: "end",
          labels: {
            boxWidth: 10,
            usePointStyle: true,
            color: "#e2e8f0"
          }
        },
        tooltip: {
          backgroundColor: "#181d27",
          titleColor: "#e2e8f0",
          bodyColor: "#00e5ff",
          borderColor: "#3c4453",
          borderWidth: 1,
          padding: 8,
          callbacks: {
            label: function(context) {
              const cfg = METRIC_CONFIG[state.selectedMetric] || { unit: "" };
              return ` ${context.dataset.label}: ${context.parsed.y} ${cfg.unit}`;
            }
          }
        }
      },
      scales: {
        x: {
          grid: { color: "rgba(100, 116, 139, 0.1)", drawBorder: false },
          ticks: {
            maxTicksLimit: 8,
            color: "#64748b"
          }
        },
        y: {
          grid: { color: "rgba(100, 116, 139, 0.1)", drawBorder: false },
          beginAtZero: true,
          ticks: {
            color: "#64748b",
            callback: function(val) {
              const cfg = METRIC_CONFIG[state.selectedMetric] || { unit: "" };
              return `${val} ${cfg.unit}`;
            }
          }
        }
      }
    }
  });
}

function renderChartData() {
  if (!state.chartInstance) return;

  const records = state.historicalData;
  if (!records || records.length === 0) {
    state.chartInstance.data.labels = ["No Data"];
    state.chartInstance.data.datasets = [];
    state.chartInstance.update();
    return;
  }

  const sorted = [...records].sort((a, b) => new Date(a.timestamp) - new Date(b.timestamp));

  const routerSet = new Set();
  sorted.forEach(r => routerSet.add(r.router_id));
  const routerList = Array.from(routerSet).sort();

  const timestamps = Array.from(new Set(sorted.map(r => r.timestamp)));
  const step = Math.max(1, Math.floor(timestamps.length / 40));
  const sampledTimestamps = timestamps.filter((_, idx) => idx % step === 0 || idx === timestamps.length - 1);

  const labels = sampledTimestamps.map(ts => {
    try {
      const d = new Date(ts);
      return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
    } catch (e) {
      return ts;
    }
  });

  const lookup = {};
  routerList.forEach(id => { lookup[id] = {}; });
  sorted.forEach(r => {
    if (lookup[r.router_id]) {
      lookup[r.router_id][r.timestamp] = r[state.selectedMetric];
    }
  });

  const metricKey = state.selectedMetric;
  const cfg = METRIC_CONFIG[metricKey] || { label: metricKey, unit: "" };

  const datasets = routerList.map(routerId => {
    const color = ROUTER_COLORS[routerId] || DEFAULT_COLOR;
    const dataPoints = sampledTimestamps.map(ts => {
      const val = lookup[routerId][ts];
      return val !== undefined ? Number(val) : null;
    });

    return {
      label: `${routerId} (${cfg.unit})`,
      data: dataPoints,
      borderColor: color.border,
      backgroundColor: color.bg,
      borderWidth: 2,
      pointRadius: 1,
      pointHoverRadius: 4,
      tension: 0.35,
      spanGaps: true,
      fill: true
    };
  });

  state.chartInstance.data.labels = labels;
  state.chartInstance.data.datasets = datasets;
  state.chartInstance.update();
}

/* ==========================================================================
   Section 4: Network Topology Canvas (Real Router Identities, No Fake Links)
   ========================================================================== */

function initTopologyCanvas() {
  const canvas = document.getElementById("topologyCanvas");
  if (!canvas) return;

  const container = canvas.parentElement;
  if (!container.querySelector(".topology-info-overlay")) {
    const overlay = document.createElement("div");
    overlay.className = "topology-info-overlay";
    overlay.textContent = "DETECTED NODES (LINKS UNCONFIGURED)";
    container.appendChild(overlay);
  }
}

function renderTopology(routers, anomalies = []) {
  const canvas = document.getElementById("topologyCanvas");
  if (!canvas) return;

  const ctx = canvas.getContext("2d");
  const rect = canvas.parentElement.getBoundingClientRect();
  canvas.width = rect.width;
  canvas.height = rect.height;

  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);

  if (!routers || routers.length === 0) {
    ctx.fillStyle = "#64748b";
    ctx.font = "11px 'JetBrains Mono'";
    ctx.textAlign = "center";
    ctx.fillText("No active routers detected in database", w / 2, h / 2);
    return;
  }

  const count = routers.length;
  const centerX = w / 2;
  const centerY = h / 2;
  const radius = Math.min(w, h) * 0.32;

  const anomByRouter = {};
  anomalies.forEach(a => {
    if (!anomByRouter[a.router_id]) anomByRouter[a.router_id] = [];
    anomByRouter[a.router_id].push(a);
  });

  function getColor(derivedStatus) {
    if (derivedStatus === "HEALTHY") return "#10b981";
    if (derivedStatus === "WARNING") return "#f59e0b";
    return "#ef4444";
  }

  routers.forEach((r, idx) => {
    const angle = (idx / count) * (2 * Math.PI) - (Math.PI / 2);
    const nx = centerX + radius * Math.cos(angle);
    const ny = centerY + radius * Math.sin(angle);

    const rAnoms = anomByRouter[r.router_id] || [];
    const derivedStatus = deriveRouterStatus(r, rAnoms);
    const color = getColor(derivedStatus);

    // Subtle radial glow
    const grad = ctx.createRadialGradient(nx, ny, 2, nx, ny, 20);
    grad.addColorStop(0, color);
    grad.addColorStop(1, "transparent");
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.arc(nx, ny, 24, 0, Math.PI * 2);
    ctx.fill();

    // Node milling chassis
    ctx.beginPath();
    ctx.fillStyle = "#181d27";
    ctx.arc(nx, ny, 16, 0, Math.PI * 2);
    ctx.fill();

    // Metallic Rim / Border
    ctx.beginPath();
    ctx.strokeStyle = "#3c4453";
    ctx.lineWidth = 1.5;
    ctx.arc(nx, ny, 16, 0, Math.PI * 2);
    ctx.stroke();

    // Inner Health Indicator Ring
    ctx.beginPath();
    ctx.strokeStyle = color;
    ctx.lineWidth = 2;
    ctx.arc(nx, ny, 11, 0, Math.PI * 2);
    ctx.stroke();

    // Central Core Dot
    ctx.beginPath();
    ctx.fillStyle = color;
    ctx.arc(nx, ny, 3.5, 0, Math.PI * 2);
    ctx.fill();

    // Router Label
    ctx.fillStyle = "#e2e8f0";
    ctx.font = "bold 11px 'JetBrains Mono'";
    ctx.textAlign = "center";
    ctx.fillText(r.router_id, nx, ny + 28);

    // Subtext (Latency / State)
    ctx.fillStyle = "#64748b";
    ctx.font = "9px 'JetBrains Mono'";
    const lat = Number(r.latency || 0).toFixed(0);
    ctx.fillText(`${lat}ms`, nx, ny + 39);
  });
}

/* ==========================================================================
   Section 6: Failure Risk (Part 2E - Predictive Failure Assessment Engine)
   ========================================================================== */

function initUnconfiguredSections() {
  const riskList = document.getElementById("risk-list");
  if (riskList) {
    riskList.innerHTML = `
      <div class="empty-state">
        <div class="led led-cyan pulse"></div>
        <span class="empty-state-badge">PREDICTIVE ENGINE INITIALIZING</span>
        <div class="empty-state-title">AWAITING ENGINE EVALUATION</div>
        <div class="empty-state-desc">Synchronizing with Failure Prediction Engine. Telemetry history is analyzed to estimate failure degradation risk.</div>
      </div>
    `;
  }
}

function updatePredictionsUI(predictions, stats) {
  const container = document.getElementById("risk-list");
  if (!container) return;

  if (!predictions || predictions.length === 0) {
    container.innerHTML = `
      <div class="empty-state">
        <div class="led led-cyan pulse"></div>
        <span class="empty-state-badge">PREDICTION ENGINE ACTIVE</span>
        <div class="empty-state-title">AWAITING SUFFICIENT TELEMETRY</div>
        <div class="empty-state-desc">The baseline engine requires at least 10 historical telemetry samples per router to evaluate trends safely without false alarms.</div>
      </div>
    `;
    return;
  }

  let html = "";
  predictions.forEach(p => {
    const riskLevel = p.risk_level || "LOW";
    let badgeClass = "low";
    if (riskLevel === "HIGH") badgeClass = "high";
    else if (riskLevel === "MEDIUM") badgeClass = "medium";
    else if (riskLevel === "INSUFFICIENT_DATA" || riskLevel === "STALE_DATA") badgeClass = "insufficient";

    let scoreLabel = "--";
    if (riskLevel !== "INSUFFICIENT_DATA" && riskLevel !== "STALE_DATA") {
      scoreLabel = `${Number(p.risk_score).toFixed(0)}/100`;
    } else {
      scoreLabel = riskLevel === "INSUFFICIENT_DATA" ? "INSUF" : "STALE";
    }

    // Indicators preview
    const indicators = Array.isArray(p.main_indicators) && p.main_indicators.length > 0
      ? p.main_indicators
      : (Array.isArray(p.contributing_indicators) ? p.contributing_indicators : []);
    let indicatorHtml = "";
    if (indicators.length > 0) {
      indicatorHtml = indicators.slice(0, 2).map(ind => `<span class="risk-indicator-pill">${ind}</span>`).join("");
      if (indicators.length > 2) {
        indicatorHtml += `<span class="risk-indicator-pill">+${indicators.length - 2} more</span>`;
      }
    } else {
      indicatorHtml = `<span style="color:var(--text-screened); font-size:9px;">No elevated degradation indicators</span>`;
    }

    html += `
      <div class="risk-item clickable" data-router-id="${p.router_id}" title="Click to view detailed trend evidence, metrics & horizon">
        <div class="risk-left">
          <span class="risk-badge ${badgeClass}">${riskLevel.replace(/_/g, " ")}</span>
          <div>
            <span class="risk-id">${p.router_id}</span>
            <div style="margin-top:2px;">${indicatorHtml}</div>
          </div>
        </div>
        <div style="text-align:right;">
          <span class="risk-val ${badgeClass === 'high' ? 'text-red' : (badgeClass === 'medium' ? 'text-amber' : 'text-green')}">${scoreLabel}</span>
          <span class="risk-sub">${timeAgo(p.assessed_at)}</span>
        </div>
      </div>
    `;
  });

  container.innerHTML = html;

  // Click listeners to open Prediction Modal
  container.querySelectorAll(".risk-item.clickable").forEach(item => {
    item.addEventListener("click", () => {
      const routerId = item.dataset.routerId;
      const target = predictions.find(p => p.router_id === routerId);
      if (target) {
        openPredictionModal(target);
      }
    });
  });
}

async function openPredictionModal(prediction) {
  state.selectedPrediction = prediction;
  const backdrop = document.getElementById("prediction-modal-backdrop");
  if (!backdrop) return;

  const led = document.getElementById("pred-modal-led");
  const modalRouter = document.getElementById("pred-modal-router");
  const modalLevel = document.getElementById("pred-modal-level");
  const modalScore = document.getElementById("pred-modal-score");
  const modalHorizon = document.getElementById("pred-modal-horizon");
  const modalMethod = document.getElementById("pred-modal-method");
  const modalTimestamp = document.getElementById("pred-modal-timestamp");
  const modalConfidence = document.getElementById("pred-modal-confidence");
  const indicatorsContainer = document.getElementById("pred-modal-indicators");
  const evidenceContainer = document.getElementById("pred-modal-evidence");

  const level = prediction.risk_level || "LOW";
  if (led) {
    if (level === "HIGH") led.className = "led led-red pulse";
    else if (level === "MEDIUM") led.className = "led led-amber pulse";
    else if (level === "LOW") led.className = "led led-green glow";
    else led.className = "led led-amber";
  }

  if (modalRouter) modalRouter.textContent = prediction.router_id;
  if (modalLevel) {
    modalLevel.textContent = level.replace(/_/g, " ");
    modalLevel.style.color = level === "HIGH" ? "var(--red)" : (level === "MEDIUM" ? "var(--amber)" : "var(--green)");
  }
  if (modalScore) {
    modalScore.textContent = `${Number(prediction.risk_score).toFixed(1)} / 100 (Heuristic metric, NOT calibrated probability)`;
  }
  if (modalHorizon) {
    modalHorizon.textContent = prediction.prediction_horizon || "None (Operational baseline)";
  }
  if (modalMethod) {
    modalMethod.textContent = prediction.assessment_method || prediction.model_version || "Heuristic Multi-Factor Trend & Anomaly Analysis";
  }
  if (modalTimestamp) {
    modalTimestamp.textContent = new Date(prediction.assessed_at).toLocaleString();
  }
  if (modalConfidence) {
    const conf = Number((prediction.confidence_score || 0) * 100).toFixed(0);
    modalConfidence.textContent = `Confidence: ${conf}% | Telemetry Quality: ${level === 'STALE_DATA' ? 'STALE' : (level === 'INSUFFICIENT_DATA' ? 'INSUFFICIENT' : 'FRESH')} | Explicit Handling of Stale/Missing Samples`;
  }

  // Contributing Indicators
  if (indicatorsContainer) {
    const indicators = Array.isArray(prediction.main_indicators) && prediction.main_indicators.length > 0
      ? prediction.main_indicators
      : (Array.isArray(prediction.contributing_indicators) ? prediction.contributing_indicators : []);
    if (indicators.length === 0) {
      indicatorsContainer.innerHTML = `<span style="color:var(--text-screened);">No significant degradation indicators observed. Operational metrics within nominal bands.</span>`;
    } else {
      indicatorsContainer.innerHTML = indicators.map(ind => `
        <div class="modal-telemetry-item">
          <span style="color:var(--amber); font-weight:700;">⚠ ${ind}</span>
          <span style="color:var(--text-screened);">Active contributing risk factor</span>
        </div>
      `).join("");
    }
  }

  // Supporting Evidence Dictionary rendering
  if (evidenceContainer) {
    const evidence = prediction.evidence || {};
    let evHtml = "";
    for (const [key, val] of Object.entries(evidence)) {
      const displayKey = key.replace(/_/g, " ").toUpperCase();
      let displayVal = typeof val === "object" ? JSON.stringify(val) : String(val);
      evHtml += `
        <div class="modal-telemetry-item">
          <span style="color:var(--text-screened);">${displayKey}:</span>
          <span style="color:var(--cyan); font-weight:600;">${displayVal}</span>
        </div>
      `;
    }
    evidenceContainer.innerHTML = evHtml || `<span style="color:var(--text-screened);">No evidence metrics recorded.</span>`;
  }

  backdrop.style.display = "flex";
}

function closePredictionModal() {
  const backdrop = document.getElementById("prediction-modal-backdrop");
  if (backdrop) backdrop.style.display = "none";
  state.selectedPrediction = null;
}


/* ==========================================================================
   Section 7: Live Event Stream (Real Telemetry Ingest Records)
   ========================================================================== */

function updateLiveEventStream(records) {
  const container = document.getElementById("event-stream");
  if (!container) return;

  if (!records || records.length === 0) {
    container.innerHTML = `
      <div class="term-line">
        <span class="time">[--:--:--]</span>
        <span class="node">SYS</span>
        <span class="event">AWAITING_TELEMETRY</span>
        <span class="val">No ingestion events recorded yet</span>
      </div>
    `;
    return;
  }

  let html = "";
  records.forEach(rec => {
    let timeStr = "--:--:--";
    try {
      const d = new Date(rec.timestamp);
      timeStr = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
    } catch (e) {
      timeStr = rec.timestamp || "--:--:--";
    }

    let eventType = "TELEMETRY_INGEST";
    let eventCls = "";

    if (rec.active_fault) {
      eventType = `FAULT_ACTIVE (${rec.active_fault})`;
      eventCls = "critical";
    } else if (Number(rec.packet_loss) >= 1.0 || Number(rec.cpu_usage) >= 80 || Number(rec.latency) >= 50) {
      eventType = "METRIC_THRESHOLD_WARN";
      eventCls = "warning";
    }

    const cpu = Number(rec.cpu_usage || 0).toFixed(0);
    const mem = Number(rec.memory_usage || 0).toFixed(0);
    const lat = Number(rec.latency || 0).toFixed(1);
    const loss = Number(rec.packet_loss || 0).toFixed(2);

    const valStr = `CPU: ${cpu}% | MEM: ${mem}% | LAT: ${lat}ms | LOSS: ${loss}%`;

    html += `
      <div class="term-line ${eventCls}">
        <span class="time">${timeStr}</span>
        <span class="node">${rec.router_id}</span>
        <span class="event">${eventType}</span>
        <span class="val">${valStr}</span>
      </div>
    `;
  });

  container.innerHTML = html;
}
