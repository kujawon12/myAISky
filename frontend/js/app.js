const $ = id => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";

function el(tag, attrs, text) {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  if (text !== undefined) node.textContent = text;
  return node;
}

function drawChart(points) {
  const svg = $("chart"), table = $("table");
  svg.replaceChildren();
  table.replaceChildren();
  if (points.length < 2) {
    svg.append(el("text", { x: 300, y: 110, "text-anchor": "middle" }, "트렌드 데이터가 없습니다."));
    return;
  }
  const temps = points.map(p => p.temperature);
  const lo = Math.floor(Math.min(...temps)) - 1, hi = Math.ceil(Math.max(...temps)) + 1;
  const x = i => 40 + i * 545 / (points.length - 1);
  const y = t => 185 - (t - lo) * 170 / (hi - lo);

  for (const t of [lo, (lo + hi) / 2, hi]) {
    svg.append(el("line", { x1: 40, x2: 585, y1: y(t), y2: y(t), stroke: "#e7e5df" }));
    svg.append(el("text", { x: 32, y: y(t) + 4, "text-anchor": "end" }, +t.toFixed(1) + "°"));
  }
  for (let i = points.length - 1; i >= 0; i -= 6) {
    svg.append(el("text", { x: x(i), y: 208, "text-anchor": "middle" }, points[i].time.slice(11, 16)));
  }
  svg.append(el("polyline", {
    points: points.map((p, i) => x(i) + "," + y(p.temperature)).join(" "),
    fill: "none", stroke: "#2a5db0", "stroke-width": 2, "stroke-linejoin": "round"
  }));
  const width = 545 / (points.length - 1);
  points.forEach((p, i) => {
    const label = p.time.slice(5).replace("T", " ") + " · " + p.temperature + "°C";
    const dot = el("circle", { cx: x(i), cy: y(p.temperature), r: 4, fill: "#2a5db0", opacity: 0 });
    const hit = el("rect", { x: x(i) - width / 2, y: 0, width: width, height: 190, fill: "transparent" });
    hit.append(el("title", {}, label));
    hit.onmouseenter = () => dot.setAttribute("opacity", 1);
    hit.onmouseleave = () => dot.setAttribute("opacity", 0);
    svg.append(dot, hit);

    const row = table.insertRow();
    row.insertCell().textContent = p.time.replace("T", " ");
    row.insertCell().textContent = p.temperature + "°C";
  });
}

// 위에서부터 먼저 맞는 항목을 사용한다.
const ICONS = [
  ["뇌우", "⛈️"], ["눈", "❄️"], ["비", "🌧️"], ["빗방울", "🌦️"], ["소나기", "🌦️"],
  ["안개", "🌫️"], ["흐림", "☁️"], ["구름", "⛅"], ["맑음", "☀️"], ["강수 없음", "🌤️"]
];

function render(w) {
  $("icon").textContent = (ICONS.find(([word]) => w.condition.includes(word)) || ["", "🌡️"])[1];
  $("source").hidden = false;
  $("source").textContent = w.source;
  $("temp").textContent = w.temperature + "°C";
  $("cond").textContent = w.condition;
  $("hum").textContent = w.humidity === null ? "-" : w.humidity + "%";
  $("wind").textContent = w.wind_speed === null ? "-" : w.wind_speed + " m/s";
  const saved = w.saved_at ? w.saved_at.slice(0, 16).replace("T", " ") : "-";
  $("meta").textContent = w.location + " · " +
    (w.observed_at ? w.observed_at + " 관측" : "관측 시각 알 수 없음") +
    " · " + saved + " 저장 · 출처 " + w.source;
  $("stale").hidden = !w.stale;
  $("stale").textContent = w.stale
    ? "이전 데이터입니다. 최신 값을 가져오지 못했습니다. (" + w.stale_reason + ")"
    : "";
  const t = w.trend.map(p => p.temperature);
  $("summary").textContent = t.length
    ? "최근 24시간 최저 " + Math.min(...t) + "°C / 최고 " + Math.max(...t) + "°C"
    : "";
  drawChart(w.trend);
}

async function loadLogs() {
  try {
    const logs = await (await fetch("/api/logs")).json();
    $("logs").replaceChildren(...logs.reverse().map(l => {
      const li = document.createElement("li");
      li.className = l.level;
      li.textContent = `[${l.time}] ${l.agent}: ${l.message}`;
      return li;
    }));
  } catch { $("status").textContent = "서버에 연결할 수 없습니다."; }
}

async function loadWeather(url = "/api/weather", method = "GET") {
  try {
    const res = await fetch(url, { method });
    if (!res.ok) throw new Error();
    const w = await res.json();
    render(w);
    $("status").textContent = w.stale
      ? "동기화 실패 · 이전 데이터 표시 중"
      : "업데이트 " + new Date().toLocaleTimeString("ko-KR");
  } catch {
    $("status").textContent = "날씨 데이터를 가져오지 못했습니다.";
    // 화면에 값이 남아 있으면 이전 데이터임을 알린다.
    const shown = $("temp").textContent !== "--";
    $("stale").hidden = !shown;
    $("stale").textContent = shown ? "이전 데이터입니다. 서버에서 새 값을 받지 못했습니다." : "";
    if (!shown) $("meta").textContent = "데이터 없음";
  }
  await loadLogs();
}

$("sync").onclick = async () => {
  $("sync").disabled = true;
  await loadWeather("/api/sync", "POST");
  $("sync").disabled = false;
};
$("report").onclick = () => {
  location.href = "/api/report";
  setTimeout(loadLogs, 1500);
};

loadWeather();
setInterval(loadLogs, 5000);
setInterval(loadWeather, 300000);
