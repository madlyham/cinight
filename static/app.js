(function () {
  function getCsrf() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  document.body.addEventListener("htmx:configRequest", function (evt) {
    const token = getCsrf();
    if (token) {
      evt.detail.headers["X-CSRF-Token"] = token;
    }
  });

  window.cinightApi = async function (url, method, payload, timeoutMs) {
    const ctrl = typeof AbortController !== "undefined" ? new AbortController() : null;
    const ms = timeoutMs || 30000;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), ms) : null;
    const opts = {
      method: method || "GET",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": getCsrf() },
      credentials: "same-origin",
    };
    if (ctrl) opts.signal = ctrl.signal;
    if (payload !== undefined) opts.body = JSON.stringify(payload);
    let res;
    try {
      res = await fetch(url, opts);
    } catch (err) {
      if (err && err.name === "AbortError") {
        throw new Error("Request timed out — please wait a moment or try again.");
      }
      throw err;
    } finally {
      if (timer) clearTimeout(timer);
    }
    if (res.status === 401) {
      window.location.href = "/login";
      throw new Error("Authentication required");
    }
    if (res.status === 204) return null;
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.detail || "Request failed (" + res.status + ")");
    }
    return data;
  };

  window.addEventListener("DOMContentLoaded", function () {
    const dataNode = document.getElementById("taste-chart-data");
    if (!dataNode || typeof Chart === "undefined") return;
    const payload = JSON.parse(dataNode.textContent || "{}");

    const radarEl = document.getElementById("genreRadarChart");
    if (radarEl && payload.genres && payload.genres.length >= 3) {
      new Chart(radarEl, {
        type: "radar",
        data: {
          labels: payload.genres.map((g) => g.genre),
          datasets: [
            {
              label: "Taste Affinity (0-100)",
              data: payload.genres.map((g) => g.score),
              borderColor: "#e5a93c",
              backgroundColor: "rgba(229, 169, 60, 0.22)",
              pointBackgroundColor: "#e5a93c",
            },
          ],
        },
        options: {
          scales: {
            r: {
              min: 0,
              max: 100,
              grid: { color: "#2a3245" },
              angleLines: { color: "#2a3245" },
              pointLabels: { color: "#eef1f7" },
              ticks: { display: false },
            },
          },
          plugins: { legend: { display: false } },
        },
      });
    }

    const histEl = document.getElementById("ratingHistChart");
    if (histEl && payload.histogram) {
      new Chart(histEl, {
        type: "bar",
        data: {
          labels: ["1", "2", "3", "4", "5", "6", "7", "8", "9", "10"],
          datasets: [
            {
              label: "Count",
              data: payload.histogram,
              backgroundColor: "#e5a93c",
              borderRadius: 5,
            },
          ],
        },
        options: {
          scales: {
            x: { ticks: { color: "#9aa4b8" }, grid: { display: false } },
            y: { ticks: { color: "#9aa4b8", precision: 0 }, grid: { color: "#2a3245" } },
          },
          plugins: { legend: { display: false } },
        },
      });
    }
  });
})();
