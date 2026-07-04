/* Tool pills (ExifTool / FFmpeg) — shared by the main page and /help.
   States from /api/tools/status: checking, found, installed, downloading
   (with %), failed, missing. A missing/failed pill is clickable to retry
   the download when auto-install is available (Windows). While a download
   runs, the main page's poll loop calls renderToolPills() live. */
(function () {
  const LABEL = { exiftool: "ExifTool", ffmpeg: "FFmpeg" };
  let canInstall = false;

  function pill(name) { return document.getElementById("pill-" + name); }

  window.renderToolPills = function (st) {
    if (!st) return;
    canInstall = !!st.can_install;
    for (const name of ["exiftool", "ffmpeg"]) {
      const el = pill(name), info = st[name];
      if (!el || !info) continue;
      el.classList.remove("loading", "ok", "missing", "dl");
      el.onclick = null;
      el.style.cursor = "default";
      const dot = el.querySelector(".pill-dot");
      let text = LABEL[name];
      switch (info.state) {
        case "found":
        case "installed":
          el.classList.add("ok");
          el.title = LABEL[name] + " ready — " + (info.path || "on PATH");
          break;
        case "downloading":
          el.classList.add("dl");
          text += info.pct != null ? " " + info.pct + "%" : " …";
          el.title = "Downloading — " + (info.detail || "in progress") +
                     " (details in the console)";
          break;
        case "failed":
        case "missing": {
          el.classList.add("missing");
          const why = info.state === "failed"
            ? "Download failed: " + (info.detail || "see console")
            : "Not found on PATH";
          el.title = why + (canInstall
            ? " — click to download into tools\\"
            : " — see Help → Installing ExifTool & FFmpeg");
          if (canInstall) {
            el.style.cursor = "pointer";
            el.onclick = () => installTools();
          }
          break;
        }
        default:  // checking
          el.classList.add("loading");
          el.title = "Checking…";
      }
      // Rewrite the label text without touching the dot span.
      if (dot) {
        el.textContent = text + " ";
        el.appendChild(dot);
      }
    }
  };

  window.installTools = async function () {
    try {
      const res = await fetch("/api/tools/install", { method: "POST",
        headers: { "Content-Type": "application/json" }, body: "{}" });
      const data = await res.json();
      if (data.error) { alert(data.error); return; }
    } catch (e) { alert("Couldn't reach the app."); return; }
    // Watch it happen: open the console and start polling if this page has them.
    if (typeof showConsoleAndPoll === "function") showConsoleAndPoll();
    else refreshToolPills();
  };

  let helpTimer = null;
  window.refreshToolPills = async function () {
    try {
      const st = await (await fetch("/api/tools/status")).json();
      renderToolPills(st);
      // Pages without the main poll loop (e.g. /help) keep their own light
      // refresh going while a download is active.
      if (st.active && typeof pollStatus !== "function" && !helpTimer) {
        helpTimer = setInterval(async () => {
          const s = await (await fetch("/api/tools/status")).json();
          renderToolPills(s);
          if (!s.active) { clearInterval(helpTimer); helpTimer = null; }
        }, 1000);
      }
    } catch (e) {
      document.querySelectorAll(".tool-pill").forEach(el => {
        el.classList.remove("loading", "ok", "dl");
        el.classList.add("missing");
        el.title = "Could not check tool status";
      });
    }
  };

  document.addEventListener("DOMContentLoaded", refreshToolPills);
})();
