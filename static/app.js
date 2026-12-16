const $ = (selector) => document.querySelector(selector);
const screens = {
  overview: ["Overview", "Your account and bot at a glance."],
  chart: ["Chart", "Live OKX candles with this dashboard's recorded fills."],
  strategy: ["Strategy", "Configure the moving average crossover."],
  risk: ["Risk", "Define backend-enforced trading limits."],
  history: ["History & logs", "Review orders, bot actions, and errors."]
};
let settings = null;
let chartCandles = [];
let chartOrders = [];
let currentScreen = "overview";
let toastTimer;

async function api(url, options = {}) {
  const response = await fetch(url, {
    credentials: "same-origin",
    ...options,
    headers: { "Content-Type": "application/json", ...(options.headers || {}) }
  });
  let data;
  try { data = await response.json(); } catch { data = {}; }
  if (response.status === 401) {
    showLogin();
    throw new Error(data.detail || "Your session has expired. Please sign in again.");
  }
  if (!response.ok) throw new Error(data.detail || `Request failed (${response.status}).`);
  return data;
}

function showLogin() {
  $("#app-shell").classList.add("hidden");
  $("#login-screen").classList.remove("hidden");
}

function showApp() {
  $("#login-screen").classList.add("hidden");
  $("#app-shell").classList.remove("hidden");
}

function showToast(message, error = false) {
  const toast = $("#toast");
  toast.textContent = message;
  toast.classList.toggle("toast-error", error);
  toast.classList.add("show");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => toast.classList.remove("show"), 4200);
}

function setMode(mode) {
  document.querySelectorAll(".mode-pill").forEach((pill) => {
    pill.textContent = mode;
    pill.classList.toggle("live", mode === "LIVE");
  });
  if (mode === "LIVE") {
    $("#mode-warning").textContent = "LIVE TRADING: orders submitted by the bot use your real OKX account. Verify settings and risk limits before starting.";
    $("#mode-warning").classList.remove("hidden");
  } else {
    $("#mode-warning").classList.add("hidden");
  }
}

function setScreen(screen) {
  if (!screens[screen]) return;
  currentScreen = screen;
  document.querySelectorAll(".screen").forEach((node) => node.classList.remove("active"));
  $(`#screen-${screen}`).classList.add("active");
  document.querySelectorAll(".nav-link").forEach((node) => {
    node.classList.toggle("active", node.dataset.screen === screen);
  });
  $("#page-title").textContent = screens[screen][0];
  $("#page-description").textContent = screens[screen][1];
  if (screen === "chart") refreshChart().catch((error) => showToast(error.message, true));
  if (screen === "history") refreshHistory().catch((error) => showToast(error.message, true));
}

function formatNumber(value, maximumFractionDigits = 2) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return new Intl.NumberFormat(undefined, { maximumFractionDigits }).format(number);
}

function formatUsd(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return "—";
  return `${number < 0 ? "-" : ""}$${formatNumber(Math.abs(number), 2)}`;
}

function formatTime(value) {
  if (!value) return "—";
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function element(tag, text, className = "") {
  const node = document.createElement(tag);
  node.textContent = text ?? "";
  if (className) node.className = className;
  return node;
}

function renderPositions(positions) {
  const body = $("#positions-body");
  body.replaceChildren();
  const open = positions.filter((position) => Number(position.pos || 0) !== 0);
  $("#position-count").textContent = String(open.length);
  if (!open.length) {
    const row = body.insertRow();
    const cell = row.insertCell();
    cell.colSpan = 5;
    cell.className = "empty-state";
    cell.textContent = "No open positions reported by OKX.";
    return;
  }
  open.forEach((position) => {
    const row = body.insertRow();
    const values = [
      position.instId || "—",
      position.posSide || (Number(position.pos) >= 0 ? "Long" : "Short"),
      formatNumber(position.pos, 8),
      position.avgPx ? formatUsd(position.avgPx) : "—",
      formatUsd(position.upl)
    ];
    values.forEach((value, index) => {
      const cell = row.insertCell();
      cell.textContent = value;
      if (index === 4) cell.className = Number(position.upl || 0) >= 0 ? "positive" : "negative";
    });
  });
}

async function refreshOverview() {
  const data = await api("/api/overview");
  setMode(data.mode);
  const errors = data.errors || {};
  const connection = $("#connection-indicator");
  connection.classList.toggle("connected", data.credentials_configured && !Object.keys(errors).length);
  connection.classList.toggle("disconnected", !data.credentials_configured || !!Object.keys(errors).length);
  connection.querySelector("span").textContent = !data.credentials_configured ? "Configure API" :
    Object.keys(errors).length ? "Connection issue" : "OKX connected";

  const accountError = $("#account-error");
  const errorMessages = Object.values(errors);
  if (!data.credentials_configured) {
    accountError.textContent = errors.account || "Add your OKX API credentials to the server environment.";
    accountError.classList.remove("hidden");
  } else if (errorMessages.length) {
    accountError.textContent = errorMessages.join(" · ");
    accountError.classList.remove("hidden");
  } else {
    accountError.classList.add("hidden");
  }

  const balance = data.balance;
  $("#account-equity").textContent = balance ? formatUsd(balance.totalEq ?? balance.adjEq) : "—";
  const pnl = data.today_pnl;
  const pnlNode = $("#today-pnl");
  pnlNode.textContent = pnl === null || pnl === undefined ? "—" : formatUsd(pnl);
  pnlNode.classList.toggle("positive", Number(pnl) > 0);
  pnlNode.classList.toggle("negative", Number(pnl) < 0);
  renderPositions(Array.isArray(data.positions) ? data.positions : []);
  updateBotStatus(data.bot_running);
}

function updateBotStatus(running) {
  const status = $("#bot-status");
  status.classList.toggle("running", !!running);
  status.classList.toggle("stopped", !running);
  status.innerHTML = `<i></i>${running ? "Running" : "Stopped"}`;
  $("#overview-bot-status").textContent = running ? "Running" : "Stopped";
  $("#bot-summary-state").textContent = running ? "Bot is running" : "Bot is stopped";
  $("#bot-summary-note").textContent = running ? "Monitoring signals and enforcing risk limits." : "The bot is not placing orders.";
  $(".pulse-icon").classList.toggle("active", !!running);
  $("#start-button").disabled = !!running;
  $("#stop-button").disabled = !running;
}

async function loadSettings() {
  settings = await api("/api/settings");
  setMode(settings.mode);
  const strategy = settings.strategy;
  const risk = settings.risk;
  $("#strategy-pair").value = strategy.inst_id;
  $("#short-period").value = strategy.short_period;
  $("#long-period").value = strategy.long_period;
  $("#strategy-timeframe").value = strategy.timeframe;
  $("#trade-size").value = strategy.trade_size_usdt;
  $("#max-position").value = risk.max_position_usdt;
  $("#daily-loss").value = risk.daily_loss_limit_usdt;
  $("#stop-loss").value = risk.stop_loss_pct;
  $("#chart-pair").value = strategy.inst_id;
  $("#chart-timeframe").value = strategy.timeframe;
}

function collectSettings() {
  return {
    strategy: {
      inst_id: $("#strategy-pair").value.trim().toUpperCase(),
      short_period: Number($("#short-period").value),
      long_period: Number($("#long-period").value),
      timeframe: $("#strategy-timeframe").value,
      trade_size_usdt: Number($("#trade-size").value)
    },
    risk: {
      max_position_usdt: Number($("#max-position").value),
      daily_loss_limit_usdt: Number($("#daily-loss").value),
      stop_loss_pct: Number($("#stop-loss").value)
    }
  };
}

async function saveSettings(event) {
  event.preventDefault();
  try {
    settings = await api("/api/settings", { method: "PUT", body: JSON.stringify(collectSettings()) });
    showToast("Settings saved.");
  } catch (error) {
    showToast(error.message, true);
  }
}

async function refreshChart() {
  const pair = $("#chart-pair").value;
  const timeframe = $("#chart-timeframe").value;
  $("#chart-status").textContent = "Loading candles…";
  const data = await api(`/api/chart?inst_id=${encodeURIComponent(pair)}&timeframe=${encodeURIComponent(timeframe)}`);
  chartCandles = data.candles || [];
  const history = await api("/api/history");
  chartOrders = (history.orders || []).filter((order) =>
    order.inst_id === pair && ["filled", "partially_filled"].includes(order.state));
  $("#chart-status").textContent = chartCandles.length ? `${pair} · ${timeframe} · Updated ${new Date().toLocaleTimeString()}` : "No candle data returned.";
  drawChart();
}

function drawChart() {
  const canvas = $("#price-chart");
  const rect = canvas.getBoundingClientRect();
  if (!rect.width || !rect.height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(rect.width * ratio);
  canvas.height = Math.round(rect.height * ratio);
  const context = canvas.getContext("2d");
  context.scale(ratio, ratio);
  const width = rect.width;
  const height = rect.height;
  context.clearRect(0, 0, width, height);
  const candles = chartCandles.slice().sort((a, b) => Number(a[0]) - Number(b[0]));
  if (!candles.length) {
    context.fillStyle = "#8e9ba9";
    context.font = "12px DM Sans, sans-serif";
    context.fillText("Candle data unavailable", 20, 28);
    return;
  }
  const left = 58, right = 18, top = 20, bottom = 31;
  const chartWidth = width - left - right;
  const chartHeight = height - top - bottom;
  const highs = candles.map((row) => Number(row[2]));
  const lows = candles.map((row) => Number(row[3]));
  const min = Math.min(...lows);
  const max = Math.max(...highs);
  const range = max - min || max * .01 || 1;
  const y = (price) => top + (max - price) / range * chartHeight;
  const grid = "#2a3542";
  context.font = "10px DM Sans, sans-serif";
  context.textAlign = "right";
  context.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const py = top + chartHeight * i / 4;
    const value = max - range * i / 4;
    context.strokeStyle = grid;
    context.beginPath(); context.moveTo(left, py); context.lineTo(width - right, py); context.stroke();
    context.fillStyle = "#82909e";
    context.fillText(value >= 1000 ? value.toLocaleString(undefined, { maximumFractionDigits: 0 }) : value.toFixed(3), left - 8, py + 3);
  }
  const step = chartWidth / candles.length;
  const bodyWidth = Math.max(2, Math.min(9, step * .62));
  candles.forEach((row, index) => {
    const x = left + index * step + step / 2;
    const open = Number(row[1]), high = Number(row[2]), low = Number(row[3]), close = Number(row[4]);
    const color = close >= open ? "#42d6a0" : "#ff6d7f";
    context.strokeStyle = color;
    context.fillStyle = color;
    context.beginPath(); context.moveTo(x, y(high)); context.lineTo(x, y(low)); context.stroke();
    const bodyTop = Math.min(y(open), y(close));
    const bodyHeight = Math.max(1, Math.abs(y(open) - y(close)));
    context.fillRect(x - bodyWidth / 2, bodyTop, bodyWidth, bodyHeight);
  });
  context.textAlign = "center";
  context.fillStyle = "#82909e";
  [0, Math.floor(candles.length / 2), candles.length - 1].forEach((index) => {
    const stamp = new Date(Number(candles[index][0]));
    const label = stamp.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    context.fillText(label, left + index * step + step / 2, height - 9);
  });
  const firstTs = Number(candles[0][0]);
  const lastTs = Number(candles[candles.length - 1][0]);
  chartOrders.forEach((order) => {
    const stamp = new Date(order.created_at).getTime();
    if (!Number.isFinite(stamp) || stamp < firstTs || stamp > lastTs) return;
    const index = Math.min(candles.length - 1, Math.max(0, Math.round((stamp - firstTs) / (lastTs - firstTs || 1) * (candles.length - 1))));
    const x = left + index * step + step / 2;
    const up = order.side === "buy";
    const markerY = up ? top + chartHeight - 8 : top + 8;
    context.fillStyle = up ? "#42d6a0" : "#ff6d7f";
    context.beginPath();
    context.moveTo(x, markerY + (up ? -6 : 6));
    context.lineTo(x - 5, markerY + (up ? 3 : -3));
    context.lineTo(x + 5, markerY + (up ? 3 : -3));
    context.closePath(); context.fill();
  });
}

async function refreshHistory() {
  const data = await api("/api/history");
  const body = $("#orders-body");
  body.replaceChildren();
  if (!data.orders.length) {
    const row = body.insertRow(); const cell = row.insertCell();
    cell.colSpan = 6; cell.className = "empty-state"; cell.textContent = "No recorded orders.";
  } else {
    data.orders.forEach((order) => {
      const row = body.insertRow();
      [formatTime(order.created_at), order.inst_id, order.side.toUpperCase(), order.size, order.state, order.detail || "—"]
        .forEach((value) => { row.insertCell().textContent = value; });
    });
  }
  const events = $("#events-list");
  events.replaceChildren();
  if (!data.events.length) {
    events.append(element("p", "No activity recorded.", "empty-state"));
  } else {
    data.events.forEach((event) => {
      const row = element("div", "", "event-row");
      row.append(
        element("span", formatTime(event.created_at), "event-time"),
        element("span", event.kind, `event-kind ${event.kind}`),
        element("span", event.message, "event-message")
      );
      events.append(row);
    });
  }
}

async function closeAllPositions() {
  const approved = window.confirm("Close all open OKX positions at market? This can realize losses and cannot be undone.");
  if (!approved) return;
  try {
    const result = await api("/api/positions/close", {
      method: "POST",
      body: JSON.stringify({ confirm: true })
    });
    showToast(`Close request sent for ${result.requested} position(s). Check OKX to confirm execution.`);
    await refreshOverview();
  } catch (error) {
    showToast(error.message, true);
  }
}

async function act(endpoint, confirmation) {
  if (confirmation && !window.confirm(confirmation)) return;
  try {
    const result = await api(endpoint, { method: "POST" });
    showToast(endpoint.endsWith("emergency")
      ? `Bot stopped. ${result.cancelled} open order(s) cancelled. Positions remain open.`
      : endpoint.endsWith("start") ? "Bot started." : "Bot stopped.");
    await refreshOverview();
  } catch (error) {
    showToast(error.message, true);
    await refreshOverview().catch(() => {});
  }
}

async function initialize() {
  try {
    const mode = await api("/api/mode");
    setMode(mode.mode);
    await api("/api/overview");
    showApp();
    await Promise.all([loadSettings(), refreshOverview()]);
  } catch (error) {
    if (error.message && !error.message.includes("log in")) {
      $("#login-error").textContent = error.message;
    }
    showLogin();
  }
}

$("#login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  $("#login-error").textContent = "";
  try {
    await api("/api/login", {
      method: "POST",
      body: JSON.stringify({ password: $("#password").value })
    });
    $("#password").value = "";
    showApp();
    await Promise.all([loadSettings(), refreshOverview()]);
  } catch (error) {
    $("#login-error").textContent = error.message;
  }
});

document.querySelectorAll(".nav-link").forEach((button) => {
  button.addEventListener("click", () => setScreen(button.dataset.screen));
});
$("#strategy-form").addEventListener("submit", saveSettings);
$("#risk-form").addEventListener("submit", saveSettings);
$("#refresh-button").addEventListener("click", () => refreshOverview().catch((error) => showToast(error.message, true)));
$("#chart-refresh").addEventListener("click", () => refreshChart().catch((error) => showToast(error.message, true)));
$("#chart-pair").addEventListener("change", () => refreshChart().catch((error) => showToast(error.message, true)));
$("#chart-timeframe").addEventListener("change", () => refreshChart().catch((error) => showToast(error.message, true)));
$("#history-refresh").addEventListener("click", () => refreshHistory().catch((error) => showToast(error.message, true)));
$("#start-button").addEventListener("click", () => act("/api/bot/start",
  document.querySelector(".mode-pill").textContent === "LIVE" ? "Start the bot on your LIVE OKX account? Real orders may be placed." : null));
$("#stop-button").addEventListener("click", () => act("/api/bot/stop"));
$("#emergency-button").addEventListener("click", () => act("/api/emergency",
  "Stop the bot and attempt to cancel all open orders? Existing positions will remain open."));
$("#close-positions-button").addEventListener("click", closeAllPositions);
$("#risk-close-positions").addEventListener("click", closeAllPositions);
$("#logout-button").addEventListener("click", async () => {
  try {
    await api("/api/logout", { method: "POST" });
  } catch (error) {
    showToast(error.message, true);
    return;
  }
  showLogin();
});
window.addEventListener("resize", () => { if (currentScreen === "chart") drawChart(); });

initialize();
setInterval(() => {
  if (!$("#app-shell").classList.contains("hidden")) refreshOverview().catch(() => {});
}, 20000);
setInterval(() => {
  if (!$("#app-shell").classList.contains("hidden") && currentScreen === "chart") {
    refreshChart().catch((error) => { $("#chart-status").textContent = error.message; });
  }
}, 20000);
