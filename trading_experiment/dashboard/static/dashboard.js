/* Equity curve renderer. Reads a single JSON blob the server prints into
   the page (see dashboard.html), draws three Chart.js line series per
   the Design SOP §03.5. No network calls from the browser. */

(function () {
  function num(n, digits) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    const opts = { minimumFractionDigits: digits, maximumFractionDigits: digits };
    return n.toLocaleString("en-US", opts);
  }
  function signed(n, digits) {
    if (n === null || n === undefined || Number.isNaN(n)) return "—";
    const sign = n >= 0 ? "+" : "−";
    return sign + num(Math.abs(n), digits) + "%";
  }
  function shortDate(iso) {
    if (!iso) return "";
    const d = new Date(iso + "T00:00:00Z");
    if (Number.isNaN(d.getTime())) return iso;
    const month = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getUTCMonth()];
    return d.getUTCDate().toString().padStart(2, "0") + " " + month;
  }

  function colorFromStyle(name, fallback) {
    const v = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
    return v || fallback;
  }

  // Draws the final portfolio % next to the endpoint dot, per SOP §03.5.
  const endpointLabelPlugin = {
    id: "endpointLabel",
    afterDatasetsDraw(chart) {
      const ds = chart.data.datasets[0];
      if (!ds || !ds.data || !ds.data.length) return;
      const meta = chart.getDatasetMeta(0);
      const last = meta.data[meta.data.length - 1];
      if (!last) return;
      const value = ds.data[ds.data.length - 1];
      if (value === null || value === undefined) return;
      const ctx = chart.ctx;
      const txt = (value >= 0 ? "+" : "−") + Math.abs(value).toFixed(2) + "%";
      const ink = getComputedStyle(document.documentElement).getPropertyValue("--ink").trim() || "#222";
      ctx.save();
      ctx.font = '500 10px "IBM Plex Mono", ui-monospace, monospace';
      ctx.fillStyle = ink;
      ctx.textBaseline = "middle";
      const tw = ctx.measureText(txt).width;
      let x = last.x + 8;
      const y = last.y - 8;
      if (x + tw > chart.chartArea.right) x = last.x - tw - 8;
      ctx.fillText(txt, x, y);
      ctx.restore();
    },
  };

  function render() {
    const slot = document.getElementById("equity-data");
    const canvas = document.getElementById("equity-canvas");
    if (!slot || !canvas || typeof Chart === "undefined") return;
    let data;
    try {
      data = JSON.parse(slot.textContent || "{}");
    } catch (err) {
      return;
    }
    const points = data.points || [];
    if (points.length < 2) return;

    const labels = points.map(p => p.date);
    const ink   = colorFromStyle("--ink",   "#222");
    const info  = colorFromStyle("--info",  "#3a6fa0");
    const muted = colorFromStyle("--muted", "#888");
    const rule  = colorFromStyle("--rule",  "#eee");
    const faint = colorFromStyle("--faint", "#bbb");

    // Endpoint dot on portfolio: pointRadius is 0 except the last point.
    const portfolioPointRadius = points.map((_, i) => (i === points.length - 1 ? 3.5 : 0));
    const datasets = [
      {
        label: "Portfolio",
        data: points.map(p => p.portfolio_pct),
        borderColor: ink,
        backgroundColor: ink,
        borderWidth: 2,
        pointRadius: portfolioPointRadius,
        pointHoverRadius: 3.5,
        tension: 0,
        fill: false,
      },
    ];
    if (data.benchmark_available !== false && points.some(p => p.spy_pct !== null && p.spy_pct !== undefined)) {
      datasets.push({
        label: "SPY",
        data: points.map(p => p.spy_pct),
        borderColor: info,
        borderWidth: 1.4,
        borderDash: [4, 4],
        pointRadius: 0,
        pointHoverRadius: 3,
        tension: 0,
        fill: false,
      });
    }
    if (points.some(p => p.eqw_pct !== null && p.eqw_pct !== undefined)) {
      datasets.push({
        label: "Equal-weight",
        data: points.map(p => p.eqw_pct),
        borderColor: muted,
        borderWidth: 1.2,
        borderDash: [3, 3],
        pointRadius: 0,
        pointHoverRadius: 3,
        tension: 0,
        fill: false,
      });
    }

    // Symmetric Y range, snapped to 0.5%.
    let extreme = 0;
    for (const p of points) {
      [p.portfolio_pct, p.spy_pct, p.eqw_pct].forEach(v => {
        if (v !== null && v !== undefined) extreme = Math.max(extreme, Math.abs(v));
      });
    }
    const yMax = Math.max(0.5, Math.ceil(extreme * 2) / 2);

    new Chart(canvas.getContext("2d"), {
      type: "line",
      data: { labels, datasets },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        animation: false,
        interaction: { mode: "index", intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: "#fff",
            borderColor: rule,
            borderWidth: 1,
            titleColor: ink,
            bodyColor: ink,
            titleFont: { family: "IBM Plex Mono", size: 11, weight: "500" },
            bodyFont: { family: "IBM Plex Mono", size: 11 },
            padding: 10,
            displayColors: true,
            boxWidth: 10,
            boxHeight: 2,
            callbacks: {
              title: items => items.length ? shortDate(items[0].label) : "",
              label: ctx => " " + ctx.dataset.label + " " + signed(ctx.parsed.y, 2),
            },
          },
        },
        scales: {
          x: {
            ticks: {
              color: muted,
              font: { family: "IBM Plex Mono", size: 10 },
              maxRotation: 0,
              autoSkip: true,
              maxTicksLimit: Math.min(8, points.length),
              callback: function (val) {
                const lbl = this.getLabelForValue(val);
                return shortDate(lbl);
              },
            },
            grid: { display: false },
            border: { display: false },
          },
          y: {
            min: -yMax,
            max:  yMax,
            ticks: {
              color: muted,
              font: { family: "IBM Plex Mono", size: 10 },
              callback: v => {
                if (v === 0) return "0";
                return (v > 0 ? "+" : "−") + Math.abs(v).toFixed(1) + "%";
              },
              stepSize: yMax / 2,
            },
            grid: { color: rule, drawTicks: false },
            border: { display: false },
          },
        },
      },
      plugins: [endpointLabelPlugin],
    });
  }

  function softFade() {
    const root = document.getElementById("dash-root");
    if (!root) return;
    root.classList.add("is-refreshing");
    setTimeout(() => root.classList.remove("is-refreshing"), 120);
  }

  document.addEventListener("DOMContentLoaded", render);
  document.body.addEventListener("htmx:afterSwap", evt => {
    if (evt.target && evt.target.id === "dash-root") {
      softFade();
      render();
    }
  });
  document.body.addEventListener("htmx:beforeRequest", evt => {
    if (evt.target && evt.target.id === "dash-root") softFade();
  });
  document.body.addEventListener("htmx:responseError", () => {
    const fail = document.getElementById("refresh-fail");
    if (fail) fail.textContent = "last refresh failed · retrying";
  });
})();
