(() => {
  "use strict";

  const state = {
    csrf: null,
    tab: "overview",
    hostname: "",
    overview: null,
    dests: null,
    runs: null,
    logs: { source: "file", lines: 250, filter: "" },
    config: null,
    configDraft: null,
    schedule: null,
    projects: null,
    diag: null,
    pollTimer: null,
    isRunning: false,
  };

  const TAB_META = {
    overview: ["Panoramica", "Stato del sistema di backup, timer e alert attivi"],
    destinations: ["Destinazioni & Snapshot", "Ispezione spazio, retention reale e pulizia manuale"],
    runs: ["Esecuzioni & Log", "Storico completo dei run e consultazione log live"],
    config: ["Configurazione", "Modifica config.env, timer systemd, esclusioni e notifiche"],
    diagnostics: ["Diagnostica", "Controlli approfonditi su filesystem, retention, spazio e reboot"],
    system: ["Sistema & UI", "Risorse hardware, sicurezza e sessione"],
  };

  const RECOMMENDED_RSYNC = ["--exclude", "__pycache__", "--exclude", ".git", "--exclude", "venv", "--exclude", ".venv", "--exclude", "node_modules", "--exclude", "*.pyc"];
  const RECOMMENDED_ZIP = ["-x", "*/__pycache__/*", "-x", "*/.git/*", "-x", "*/venv/*", "-x", "*/.venv/*", "-x", "*/node_modules/*", "-x", "*.pyc"];
  const RECOMMENDED_RCLONE = ["--exclude", "__pycache__/**", "--exclude", ".git/**", "--exclude", "venv/**", "--exclude", ".venv/**", "--exclude", "node_modules/**"];

  // ---------------------------------------------------------------------------
  // Helper DOM & API
  // ---------------------------------------------------------------------------
  const $ = (sel) => document.querySelector(sel);
  const esc = (v) =>
    String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  function toast(msg, kind = "info") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), 4200);
  }

  function fmtDur(sec) {
    if (sec === null || sec === undefined) return "—";
    const s = Number(sec);
    if (s < 60) return `${s}s`;
    const m = Math.floor(s / 60);
    const r = s % 60;
    if (m < 60) return `${m}m ${r}s`;
    return `${Math.floor(m / 60)}h ${m % 60}m`;
  }

  function fmtUptime(sec) {
    if (!sec) return "—";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (d > 0) return `${d}g ${h}h ${m}m`;
    if (h > 0) return `${h}h ${m}m`;
    return `${m}m`;
  }

  function pctNum(str) {
    const m = String(str || "").match(/(\d+)/);
    return m ? Math.min(100, Number(m[1])) : 0;
  }

  function barClass(pct) {
    if (pct >= 90) return "err";
    if (pct >= 75) return "warn";
    return "ok";
  }

  function fmtDate(val) {
    if (!val) return "—";
    const s = String(val).trim();
    const m = s.match(/^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2})(?::(\d{2}))?/);
    if (!m) return s;
    return `${m[1]} ${m[2]}${m[3] ? ":" + m[3] : ""}`;
  }

  function statusPill(status) {
    const st = String(status || "").toLowerCase();
    if (st === "ok" || st === "active" || st === "enabled") return `<span class="pill pill-ok">OK</span>`;
    if (st === "warn" || st === "warning") return `<span class="pill pill-warn">Avviso</span>`;
    if (st === "error" || st === "err" || st === "critical") return `<span class="pill pill-err">Errore</span>`;
    if (st === "skipped") return `<span class="pill pill-muted">Saltato</span>`;
    if (st === "running") return `<span class="pill pill-info">In corso</span>`;
    return `<span class="pill pill-muted">${esc(status || "—")}</span>`;
  }

  function sevPill(sev) {
    if (sev === "critical") return `<span class="pill pill-err">Critico</span>`;
    if (sev === "warning") return `<span class="pill pill-warn">Avviso</span>`;
    return `<span class="pill pill-info">Info</span>`;
  }

  async function api(path, opts = {}) {
    const method = opts.method || "GET";
    const headers = Object.assign({}, opts.headers || {});
    if (opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (method !== "GET" && method !== "HEAD" && state.csrf) {
      headers["X-CSRF-Token"] = state.csrf;
    }
    const resp = await fetch(`api/${path.replace(/^\/+/, "")}`, {
      method,
      headers,
      credentials: "same-origin",
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    let data = {};
    try {
      data = await resp.json();
    } catch {
      data = {};
    }
    if (resp.status === 401 && !path.startsWith("auth/")) {
      showAuthScreen(true);
      throw new Error(data.error || "Sessione scaduta");
    }
    if (!resp.ok) {
      throw new Error(data.error || `Errore HTTP ${resp.status}`);
    }
    return data;
  }

  function showModal(title, bodyHtml, buttons = []) {
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = bodyHtml;
    const footer = $("#modal-footer");
    footer.innerHTML = "";
    buttons.forEach((b) => {
      const btn = document.createElement("button");
      btn.className = `btn ${b.cls || ""}`;
      btn.textContent = b.label;
      btn.addEventListener("click", () => b.onClick && b.onClick(closeModal));
      footer.appendChild(btn);
    });
    $("#modal-backdrop").classList.remove("hidden");
  }

  function closeModal() {
    $("#modal-backdrop").classList.add("hidden");
  }

  function confirmModal(title, html, confirmLabel = "Conferma", danger = false) {
    return new Promise((resolve) => {
      let done = false;
      const finish = (val) => {
        if (!done) {
          done = true;
          closeModal();
          resolve(val);
        }
      };
      showModal(title, html, [
        { label: "Annulla", cls: "btn-ghost", onClick: () => finish(false) },
        { label: confirmLabel, cls: danger ? "btn-danger" : "btn-primary", onClick: () => finish(true) },
      ]);
      $("#modal-close").onclick = () => finish(false);
    });
  }

  // ---------------------------------------------------------------------------
  // Autenticazione
  // ---------------------------------------------------------------------------
  function showAuthScreen(initialized) {
    $("#app").classList.add("hidden");
    $("#auth-screen").classList.remove("hidden");
    $("#auth-error").classList.add("hidden");
    $("#auth-password").value = "";
    $("#auth-password-confirm").value = "";
    $("#auth-host").textContent = state.hostname ? `Host: ${state.hostname}` : "Console di gestione";
    if (initialized) {
      $("#auth-title").textContent = "Accedi";
      $("#auth-subtitle").textContent = "Inserisci la password amministratore per accedere a autobackup.";
      $("#auth-confirm-wrap").classList.add("hidden");
      $("#auth-submit").textContent = "Entra";
      $("#auth-form").dataset.mode = "login";
    } else {
      $("#auth-title").textContent = "Configura password";
      $("#auth-subtitle").textContent = "Primo avvio: imposta una password amministratore (minimo 8 caratteri).";
      $("#auth-confirm-wrap").classList.remove("hidden");
      $("#auth-submit").textContent = "Crea password ed entra";
      $("#auth-form").dataset.mode = "setup";
    }
    setTimeout(() => $("#auth-password").focus(), 40);
  }

  async function initAuth() {
    try {
      const st = await api("auth/status");
      state.hostname = st.hostname || "";
      $("#sidebar-host").textContent = state.hostname || "localhost";
      if (st.authenticated) {
        state.csrf = st.csrf_token;
        $("#auth-screen").classList.add("hidden");
        $("#app").classList.remove("hidden");
        await loadTab(state.tab, false);
      } else {
        showAuthScreen(st.initialized);
      }
    } catch (e) {
      toast(`Errore inizializzazione: ${e.message}`, "err");
    }
  }

  $("#auth-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const mode = ev.currentTarget.dataset.mode;
    const pwd = $("#auth-password").value;
    const errBox = $("#auth-error");
    errBox.classList.add("hidden");
    if (mode === "setup") {
      const pwd2 = $("#auth-password-confirm").value;
      if (pwd !== pwd2) {
        errBox.textContent = "Le password non coincidono.";
        errBox.classList.remove("hidden");
        return;
      }
    }
    try {
      const res = await api(mode === "setup" ? "auth/setup" : "auth/login", {
        method: "POST",
        body: { password: pwd },
      });
      state.csrf = res.csrf_token;
      $("#auth-screen").classList.add("hidden");
      $("#app").classList.remove("hidden");
      toast(mode === "setup" ? "Password configurata!" : "Accesso effettuato.", "ok");
      await loadTab("overview", false);
    } catch (e) {
      errBox.textContent = e.message;
      errBox.classList.remove("hidden");
    }
  });

  $("#btn-logout").addEventListener("click", async () => {
    try {
      await api("auth/logout", { method: "POST" });
    } catch {}
    state.csrf = null;
    stopPolling();
    showAuthScreen(true);
  });

  // ---------------------------------------------------------------------------
  // Navigazione e polling live
  // ---------------------------------------------------------------------------
  function setTab(tab) {
    state.tab = tab;
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    const meta = TAB_META[tab] || ["autobackup", ""];
    $("#page-title").textContent = meta[0];
    $("#page-subtitle").textContent = meta[1];
    loadTab(tab, false);
  }

  document.querySelectorAll(".nav-item").forEach((btn) =>
    btn.addEventListener("click", () => setTab(btn.dataset.tab))
  );

  function updateBadges(diagCounts, dests) {
    const crit = (diagCounts?.critical || 0);
    const warn = (diagCounts?.warning || 0);
    const total = crit + warn;
    const bDiag = $("#badge-diag");
    if (total > 0) {
      bDiag.textContent = total;
      bDiag.className = `nav-badge ${crit > 0 ? "" : "warn"}`;
    } else {
      bDiag.classList.add("hidden");
    }
    const exp = (dests || []).reduce((acc, d) => acc + (d.expired_count || 0), 0);
    const bDest = $("#badge-dests");
    if (exp > 0) {
      bDest.textContent = exp;
      bDest.className = "nav-badge warn";
    } else {
      bDest.classList.add("hidden");
    }
  }

  function startPolling() {
    if (state.pollTimer) return;
    $("#live-pill").classList.remove("hidden");
    state.pollTimer = setInterval(async () => {
      try {
        const st = await api("run/status");
        state.isRunning = st.running;
        $("#btn-run-now").disabled = st.running;
        const box = $("#live-run-box");
        if (box) {
          box.classList.toggle("hidden", !st.running && !(st.manual_meta && st.manual_meta.finished_at));
          const logEl = $("#live-run-log");
          if (logEl) {
            logEl.innerHTML = renderLogLines(st.tail || []);
            logEl.scrollTop = logEl.scrollHeight;
          }
        }
        if (!st.running) {
          stopPolling();
          toast("Esecuzione terminata!", "ok");
          loadTab(state.tab, true);
        }
      } catch {
        stopPolling();
      }
    }, 2500);
  }

  function stopPolling() {
    if (state.pollTimer) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
    $("#live-pill").classList.add("hidden");
    $("#btn-run-now").disabled = false;
  }

  async function triggerRun(force = false, pruneOnly = false) {
    const label = pruneOnly ? "pulizia retention" : force ? "backup forzato" : "backup";
    if (force) {
      const ok = await confirmModal(
        "Forza esecuzione backup",
        "<p>Il backup verrà eseguito subito ignorando <code>MIN_INTERVAL_HOURS</code> e <code>MIN_UPTIME_MINUTES</code>.</p>",
        "Forza avvio"
      );
      if (!ok) return;
    }
    try {
      await api("run", { method: "POST", body: { force, prune_only: pruneOnly } });
      toast(`Avvio ${label} richiesto…`, "ok");
      state.isRunning = true;
      startPolling();
      if (state.tab === "overview") loadOverview(true);
    } catch (e) {
      toast(e.message, "err");
    }
  }

  $("#btn-run-now").addEventListener("click", () => triggerRun(false, false));
  $("#btn-refresh").addEventListener("click", () => loadTab(state.tab, true));
  $("#modal-close").addEventListener("click", closeModal);
  $("#modal-backdrop").addEventListener("click", (e) => {
    if (e.target === $("#modal-backdrop")) closeModal();
  });

  async function loadTab(tab, refresh = false) {
    if (tab === "overview") return loadOverview(refresh);
    if (tab === "destinations") return loadDestinations(refresh, false);
    if (tab === "runs") return loadRunsAndLogs();
    if (tab === "config") return loadConfigTab(refresh);
    if (tab === "diagnostics") return loadDiagnostics(refresh);
    if (tab === "system") return loadSystem();
  }

  // ---------------------------------------------------------------------------
  // Formatting log lines
  // ---------------------------------------------------------------------------
  function renderLogLines(lines) {
    if (!lines || !lines.length) return `<span class="muted">Nessuna riga di log.</span>`;
    return lines
      .map((ln) => {
        let cls = "";
        const l = ln.toLowerCase();
        if (l.includes("errore") || l.includes("invalid argument") || l.startsWith("rsync:") || l.includes("failed")) cls = "log-line-err";
        else if (l.includes("attenzione") || ln.includes("⚠") || l.includes("skipping")) cls = "log-line-warn";
        else if (ln.includes("✅")) cls = "log-line-ok";
        else if (ln.includes("===")) cls = "log-line-head";
        return `<div class="${cls}">${esc(ln)}</div>`;
      })
      .join("");
  }

  // ---------------------------------------------------------------------------
  // TAB 1: Panoramica
  // ---------------------------------------------------------------------------
  async function loadOverview(refresh = false) {
    const panel = $("#tab-overview");
    if (!state.overview) panel.innerHTML = `<div class="card muted">Caricamento stato…</div>`;
    try {
      const ov = await api(`overview${refresh ? "?refresh=1" : ""}`);
      state.overview = ov;
      $("#sidebar-ram").textContent = `UI RAM: ${ov.system.ui_rss_human}`;
      updateBadges(ov.diagnostics_counts, ov.destinations);
      state.isRunning = ov.run_status.running;
      if (state.isRunning) startPolling();

      const lr = ov.latest_run;
      const lastRealRun = (ov.recent_runs || []).find((r) => r.status !== "skipped") || lr;
      let heroCls = "ok";
      let heroText = "Sistema operativo e in salute";
      if (ov.run_status.running) {
        heroCls = "warn";
        heroText = "Backup attualmente in esecuzione…";
      } else if (ov.diagnostics_counts.critical > 0) {
        heroCls = "err";
        heroText = `${ov.diagnostics_counts.critical} criticità rilevate — verifica la diagnostica`;
      } else if (lastRealRun && lastRealRun.status === "error") {
        heroCls = "err";
        heroText = `Ultimo backup (${lastRealRun.timestamp}) terminato con errori`;
      } else if (ov.diagnostics_counts.warning > 0) {
        heroCls = "warn";
        heroText = `${ov.diagnostics_counts.warning} avvisi da controllare`;
      }

      const sched = ov.schedule;
      const nextRun = sched.next_elapse || (sched.next_iterations && sched.next_iterations[0]) || "—";
      const destOkCount = ov.destinations.filter((d) => d.reachable && !d.error).length;
      const totalExpired = ov.destinations.reduce((a, d) => a + (d.expired_count || 0), 0);

      const destCards = ov.destinations
        .map((d) => {
          const pct = d.disk ? pctNum(d.disk.use_pct) : 0;
          const rule = d.type === "ssh" ? `ultimi ${d.keep}` : d.type === "local" ? `${d.keep_days} giorni` : "nessuna rotazione";
          const stBadge = d.error
            ? `<span class="pill pill-err">Errore</span>`
            : d.expired_count > 0
            ? `<span class="pill pill-warn">${d.expired_count} oltre retention</span>`
            : `<span class="pill pill-ok">OK</span>`;
          return `
            <div class="card">
              <div class="row-between">
                <strong>${esc(d.name)}</strong>
                ${stBadge}
              </div>
              <div class="muted tiny mono mt-1">${esc(d.type.toUpperCase())} · ${esc(d.target || "")}</div>
              <div class="mt-2 small">
                Snapshot: <strong>${d.snapshot_count ?? "—"}</strong> <span class="muted">(policy: ${esc(rule)})</span>
                ${d.fstype ? `<span class="muted"> · FS: ${esc(d.fstype)}</span>` : ""}
              </div>
              ${
                d.disk
                  ? `<div class="mt-2">
                      <div class="row-between tiny muted">
                        <span>Usato ${esc(d.disk.used_human)} / ${esc(d.disk.total_human)}</span>
                        <span>${esc(d.disk.use_pct)}</span>
                      </div>
                      <div class="bar mt-1"><span class="${barClass(pct)}" style="width:${pct}%"></span></div>
                    </div>`
                  : ""
              }
              ${d.error ? `<div class="tiny text-err mt-2">${esc(d.error)}</div>` : ""}
            </div>`;
        })
        .join("");

      const runRows = (ov.recent_runs || [])
        .map(
          (r) => `
          <tr>
            <td class="mono">${esc(fmtDate(r.started_at || r.timestamp))}</td>
            <td>${esc(r.mode === "prune" ? "Retention" : "Backup")}</td>
            <td>${statusPill(r.status)}</td>
            <td class="mono">${fmtDur(r.duration_sec)}</td>
            <td class="small muted">${esc(r.message || "")}</td>
          </tr>`
        )
        .join("");

      const findingsHtml = (ov.top_findings || [])
        .map(
          (f) => `
          <div class="finding ${esc(f.severity)}">
            <div class="finding-title">${sevPill(f.severity)} <span>${esc(f.title)}</span></div>
            <div class="finding-detail">${esc(f.detail)}</div>
          </div>`
        )
        .join("");

      panel.innerHTML = `
        <div class="hero ${heroCls}">
          <div>
            <div class="hero-title">${esc(heroText)}</div>
            <div class="muted small mt-1">
              Ultimo successo completo (.last_run): <span class="mono">${esc(ov.last_success_file ? ov.last_success_file.replace("T", " ") : "mai")}</span>
              · Progetti scoperti: <strong>${ov.projects_count}</strong>
            </div>
          </div>
          <div class="row">
            <button class="btn btn-sm btn-warn" id="ov-force-btn">Forza backup</button>
            <button class="btn btn-sm btn-ghost" id="ov-prune-btn">Esegui retention</button>
          </div>
        </div>

        <div id="live-run-box" class="card mt-3 ${ov.run_status.running ? "" : "hidden"}">
          <div class="card-title">
            <span>Esecuzione live</span>
            <span class="pill pill-info">● Aggiornamento ogni 2.5s</span>
          </div>
          <div id="live-run-log" class="log-box" style="max-height:220px;">In attesa di output…</div>
        </div>

        <div class="grid grid-4 mt-3">
          <div class="card">
            <div class="kpi-label">Prossimo avvio timer</div>
            <div class="kpi-value" style="font-size:15px;">${esc(nextRun)}</div>
            <div class="kpi-sub mono">${esc(sched.on_calendar || "non impostato")} · ${sched.enabled === "enabled" ? "attivo" : "disattivato"}</div>
          </div>
          <div class="card">
            <div class="kpi-label">Destinazioni sane</div>
            <div class="kpi-value">${destOkCount} / ${ov.destinations.length}</div>
            <div class="kpi-sub">${totalExpired > 0 ? `<span class="text-warn">${totalExpired} snapshot oltre retention</span>` : "Tutte in linea"}</div>
          </div>
          <div class="card">
            <div class="kpi-label">RAM / Swap</div>
            <div class="kpi-value">${ov.system.mem_use_pct}%</div>
            <div class="kpi-sub">${esc(ov.system.mem_used_human)} / ${esc(ov.system.mem_total_human)} · Swap ${esc(ov.system.swap_used_human)}</div>
          </div>
          <div class="card">
            <div class="kpi-label">Disco / · Uptime</div>
            <div class="kpi-value">${ov.system.root_disk ? ov.system.root_disk.use_pct : "—"}%</div>
            <div class="kpi-sub">Libero ${esc(ov.system.root_disk ? ov.system.root_disk.avail_human : "—")} · Up ${fmtUptime(ov.system.uptime_sec)}</div>
          </div>
        </div>

        <div class="card mt-3">
          <div class="card-title">
            <span>Destinazioni attive</span>
            <button class="btn btn-sm btn-ghost" id="ov-go-dests">Apri snapshot →</button>
          </div>
          <div class="grid grid-3">${destCards || `<div class="muted">Nessuna destinazione configurata.</div>`}</div>
        </div>

        ${
          findingsHtml
            ? `<div class="card mt-3">
                <div class="card-title">
                  <span>Segnalazioni principali</span>
                  <button class="btn btn-sm btn-ghost" id="ov-go-diag">Tutta la diagnostica →</button>
                </div>
                ${findingsHtml}
              </div>`
            : ""
        }

        <div class="card mt-3">
          <div class="card-title">
            <span>Ultime esecuzioni reali${ov.skipped_total ? ` <span class="pill pill-muted">${ov.skipped_total} skip aggregati</span>` : ""}</span>
            <button class="btn btn-sm btn-ghost" id="ov-go-runs">Storico &amp; log →</button>
          </div>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Data</th><th>Tipo</th><th>Esito</th><th>Durata</th><th>Dettaglio</th></tr></thead>
              <tbody>${runRows || `<tr><td colspan="5" class="muted">Nessuna esecuzione trovata.</td></tr>`}</tbody>
            </table>
          </div>
        </div>
      `;

      $("#ov-force-btn")?.addEventListener("click", () => triggerRun(true, false));
      $("#ov-prune-btn")?.addEventListener("click", () => triggerRun(false, true));
      $("#ov-go-dests")?.addEventListener("click", () => setTab("destinations"));
      $("#ov-go-diag")?.addEventListener("click", () => setTab("diagnostics"));
      $("#ov-go-runs")?.addEventListener("click", () => setTab("runs"));
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore caricamento panoramica: ${esc(e.message)}</div>`;
    }
  }

  // ---------------------------------------------------------------------------
  // TAB 2: Destinazioni & Snapshot
  // ---------------------------------------------------------------------------
  async function loadDestinations(refresh = false, withSizes = false) {
    const panel = $("#tab-destinations");
    panel.innerHTML = `<div class="card muted">${withSizes ? "Calcolo dimensioni remote e locali…" : "Ispezione destinazioni in corso…"}</div>`;
    try {
      const data = await api(`destinations/status?refresh=${refresh || withSizes ? "1" : "0"}&sizes=${withSizes ? "1" : "0"}`);
      state.dests = data.destinations;
      updateBadges(state.overview?.diagnostics_counts, state.dests);

      const blocks = state.dests
        .map((d) => {
          const pct = d.disk ? pctNum(d.disk.use_pct) : 0;
          const policy =
            d.type === "ssh"
              ? `Mantieni ultimi <strong>${d.keep}</strong> snapshot (ordinati per nome)`
              : d.type === "local"
              ? `Mantieni fino a <strong>${d.keep_days}</strong> giorni (calcolati dal nome)`
              : "Nessuna rotazione automatica";

          const rows = (d.snapshots || [])
            .map((s) => {
              const badges = [];
              if (s.expired) badges.push(`<span class="pill pill-warn">${esc(s.expired_reason || "Scaduto")}</span>`);
              if (s.incomplete) badges.push(`<span class="pill pill-err">Incompleto</span>`);
              if (s.mtime_drift) badges.push(`<span class="pill pill-info" title="mtime diverso dalla data nel nome">mtime drift</span>`);
              if (s.would_survive_by_mtime) badges.push(`<span class="pill pill-warn" title="Sarebbe rimasto vivo con il vecchio ls -1dt">bug mtime</span>`);
              if (!badges.length) badges.push(`<span class="pill pill-ok">OK</span>`);

              return `
                <tr>
                  <td class="mono">${esc(s.name)}</td>
                  <td class="mono small">${esc(s.date_from_name || "—")}</td>
                  <td class="mono small ${s.mtime_drift ? "text-warn" : "muted"}">${esc(s.mtime || "—")}</td>
                  <td class="mono">${s.age_days}g</td>
                  <td class="mono">${esc(s.size_human || "—")}</td>
                  <td><div class="row">${badges.join("")}</div></td>
                  <td>
                    <button class="btn btn-sm btn-danger" data-del-dest="${esc(d.id)}" data-del-snap="${esc(s.name)}">Elimina</button>
                  </td>
                </tr>`;
            })
            .join("");

          return `
            <div class="card">
              <div class="row-between">
                <div>
                  <h3 style="margin:0; font-size:15.5px;">${esc(d.name)} <span class="pill pill-muted">${esc(d.type.toUpperCase())}</span></h3>
                  <div class="muted tiny mono mt-1">${esc(d.target || "")}${d.fstype ? ` · FS: ${esc(d.fstype)}` : ""}</div>
                </div>
                <div class="row">
                  <button class="btn btn-sm btn-ghost" data-test-dest="${esc(d.id)}">Test connessione</button>
                  ${d.type !== "rclone" ? `<button class="btn btn-sm btn-ghost" data-sizes-dest="1">Calcola dimensioni</button>` : ""}
                  ${
                    d.type !== "rclone"
                      ? `<button class="btn btn-sm ${d.expired_count > 0 ? "btn-warn" : "btn-ghost"}" data-prune-dest="${esc(d.id)}">
                          Pulizia retention${d.expired_count > 0 ? ` (${d.expired_count})` : ""}
                        </button>`
                      : ""
                  }
                </div>
              </div>

              <div class="small mt-2">Policy: ${policy} · Snapshot presenti: <strong>${d.snapshot_count ?? 0}</strong></div>
              ${
                d.disk
                  ? `<div class="mt-2">
                      <div class="row-between tiny muted">
                        <span>Usato ${esc(d.disk.used_human)} / ${esc(d.disk.total_human)} (libero ${esc(d.disk.avail_human)})</span>
                        <span>${esc(d.disk.use_pct)}</span>
                      </div>
                      <div class="bar mt-1"><span class="${barClass(pct)}" style="width:${pct}%"></span></div>
                    </div>`
                  : ""
              }
              ${d.error ? `<div class="inline-error mt-2">${esc(d.error)}</div>` : ""}
              ${
                d.prefix_mismatch && d.prefix_mismatch.length
                  ? `<div class="inline-error mt-2" style="color:var(--warn);border-color:rgba(245,158,11,0.35);background:var(--warn-dim);">
                      Cartelle con prefisso diverso da BACKUP_PREFIX (mai ruotate): <span class="mono">${esc(d.prefix_mismatch.join(", "))}</span>
                    </div>`
                  : ""
              }
              ${
                d.type !== "rclone"
                  ? `<div class="table-wrap mt-2">
                      <table>
                        <thead><tr><th>Snapshot</th><th>Data nel nome</th><th>mtime disco</th><th>Età</th><th>Dimensione</th><th>Stato</th><th></th></tr></thead>
                        <tbody>${rows || `<tr><td colspan="7" class="muted">Nessuno snapshot presente.</td></tr>`}</tbody>
                      </table>
                    </div>`
                  : ""
              }
            </div>`;
        })
        .join("");

      panel.innerHTML = blocks || `<div class="card muted">Nessuna destinazione configurata.</div>`;

      panel.querySelectorAll("[data-test-dest]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          try {
            const res = await api("destinations/test", { method: "POST", body: { id: btn.dataset.testDest } });
            toast(res.ok ? `[${btn.dataset.testDest}] raggiungibile e pronta!` : `Errore: ${res.result?.error || "non raggiungibile"}`, res.ok ? "ok" : "err");
          } catch (e) {
            toast(e.message, "err");
          } finally {
            btn.disabled = false;
          }
        })
      );

      panel.querySelectorAll("[data-sizes-dest]").forEach((btn) =>
        btn.addEventListener("click", () => loadDestinations(true, true))
      );

      panel.querySelectorAll("[data-prune-dest]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          const id = btn.dataset.pruneDest;
          try {
            const prev = await api("destinations/prune", { method: "POST", body: { id, dry_run: true } });
            if (!prev.candidates || !prev.candidates.length) {
              toast("Nessuno snapshot da rimuovere secondo la retention.", "ok");
              return;
            }
            const ok = await confirmModal(
              `Pulizia retention [${id}]`,
              `<p>Verranno eliminati definitivamente questi <strong>${prev.candidates.length}</strong> snapshot:</p>
               <div class="log-box" style="max-height:180px;">${prev.candidates.map(esc).join("\n")}</div>`,
              `Elimina ${prev.candidates.length} snapshot`,
              true
            );
            if (!ok) return;
            const res = await api("destinations/prune", { method: "POST", body: { id, dry_run: false } });
            toast(`Rimossi ${res.deleted.length} snapshot.`, "ok");
            loadDestinations(true, false);
          } catch (e) {
            toast(e.message, "err");
          }
        })
      );

      panel.querySelectorAll("[data-del-snap]").forEach((btn) =>
        btn.addEventListener("click", async () => {
          const id = btn.dataset.delDest;
          const snap = btn.dataset.delSnap;
          const ok = await confirmModal(
            "Elimina snapshot",
            `<p>Eliminare definitivamente <code class="mono">${esc(snap)}</code> dalla destinazione <strong>${esc(id)}</strong>?</p>`,
            "Elimina",
            true
          );
          if (!ok) return;
          try {
            await api("destinations/delete-snapshot", { method: "POST", body: { id, snapshot: snap } });
            toast(`Snapshot ${snap} eliminato.`, "ok");
            loadDestinations(true, false);
          } catch (e) {
            toast(e.message, "err");
          }
        })
      );
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore: ${esc(e.message)}</div>`;
    }
  }

  // ---------------------------------------------------------------------------
  // TAB 3: Esecuzioni & Log
  // ---------------------------------------------------------------------------
  async function loadRunsAndLogs(mode = "real") {
    const panel = $("#tab-runs");
    panel.innerHTML = `<div class="card muted">Caricamento storico e log…</div>`;
    try {
      let query = "limit=80";
      if (mode === "real") query += "&exclude_skipped=1";
      else if (mode && mode !== "all") query += `&status=${encodeURIComponent(mode)}`;

      const [runsRes, logsRes] = await Promise.all([
        api(`runs?${query}`),
        api(`logs?source=${state.logs.source}&lines=${state.logs.lines}&filter=${encodeURIComponent(state.logs.filter)}`),
      ]);
      state.runs = runsRes.runs;
      const skippedTotal = runsRes.skipped_total || 0;

      const rows = (state.runs || [])
        .map((r, idx) => {
          const destText = (r.destinations || [])
            .map((d) => `${d.name}: ${d.status}`)
            .join(" · ");
          const errCount = (r.errors || []).length;
          const skipCnt = Number(r.skip_count || 1);
          const pillHtml =
            r.status === "skipped" && skipCnt > 1
              ? `${statusPill(r.status)} <span class="pill pill-muted mono">×${skipCnt}</span>`
              : statusPill(r.status);
          let summary = errCount > 0 ? `${errCount} errori` : destText || r.message || "";
          if (r.status === "skipped" && skipCnt > 1 && r.first_seen) {
            summary = `${r.message || "Saltato"} (dal ${fmtDate(r.first_seen)} al ${fmtDate(r.started_at)})`;
          }
          return `
            <tr>
              <td class="mono small">${esc(fmtDate(r.started_at || r.timestamp))}</td>
              <td>${esc(r.mode === "prune" ? "Retention" : "Backup")}</td>
              <td><div class="row">${pillHtml}</div></td>
              <td class="mono">${fmtDur(r.duration_sec)}</td>
              <td class="small muted">${esc(summary)}</td>
              <td><button class="btn btn-sm btn-ghost" data-run-detail="${idx}">Dettagli</button></td>
            </tr>`;
        })
        .join("");

      panel.innerHTML = `
        <div class="card">
          <div class="row-between">
            <h3 style="margin:0;">Storico esecuzioni</h3>
            <div class="row">
              <button class="btn btn-sm ${mode === "real" ? "btn-primary" : "btn-ghost"}" data-rf="real">Reali</button>
              <button class="btn btn-sm ${mode === "ok" ? "btn-primary" : "btn-ghost"}" data-rf="ok">OK</button>
              <button class="btn btn-sm ${mode === "error" ? "btn-primary" : "btn-ghost"}" data-rf="error">Errori</button>
              <button class="btn btn-sm ${mode === "skipped" ? "btn-primary" : "btn-ghost"}" data-rf="skipped">Saltati (${skippedTotal})</button>
              <button class="btn btn-sm ${mode === "all" ? "btn-primary" : "btn-ghost"}" data-rf="all">Tutte</button>
            </div>
          </div>
          <div class="table-wrap mt-2">
            <table>
              <thead><tr><th>Avvio</th><th>Tipo</th><th>Esito</th><th>Durata</th><th>Riepilogo</th><th></th></tr></thead>
              <tbody>${rows || `<tr><td colspan="6" class="muted">Nessun record.</td></tr>`}</tbody>
            </table>
          </div>
        </div>

        <div class="card mt-3">
          <div class="row-between mb-2">
            <div>
              <h3 style="margin:0;">Log live</h3>
              <div class="tiny muted mono mt-1">${esc(logsRes.source)} · ${logsRes.count} righe mostrate</div>
            </div>
            <div class="row">
              <select id="log-source" style="width:auto;">
                <option value="file" ${state.logs.source === "file" ? "selected" : ""}>backup.log</option>
                <option value="journal" ${state.logs.source === "journal" ? "selected" : ""}>journalctl</option>
              </select>
              <select id="log-lines" style="width:auto;">
                <option value="150" ${state.logs.lines === 150 ? "selected" : ""}>150 righe</option>
                <option value="250" ${state.logs.lines === 250 ? "selected" : ""}>250 righe</option>
                <option value="600" ${state.logs.lines === 600 ? "selected" : ""}>600 righe</option>
                <option value="1500" ${state.logs.lines === 1500 ? "selected" : ""}>1500 righe</option>
              </select>
              <input type="text" id="log-filter" value="${esc(state.logs.filter)}" placeholder="Filtra (es. error, warn, sentinella)" style="width:210px;">
              <button class="btn btn-sm btn-primary" id="log-apply">Applica</button>
              <button class="btn btn-sm btn-ghost" id="log-copy">Copia</button>
            </div>
          </div>
          <div id="log-box" class="log-box">${renderLogLines(logsRes.lines)}</div>
        </div>
      `;

      const lb = $("#log-box");
      if (lb) lb.scrollTop = lb.scrollHeight;

      panel.querySelectorAll("[data-rf]").forEach((b) =>
        b.addEventListener("click", () => loadRunsAndLogs(b.dataset.rf))
      );

      panel.querySelectorAll("[data-run-detail]").forEach((b) =>
        b.addEventListener("click", () => {
          const r = state.runs[Number(b.dataset.runDetail)];
          const destHtml = (r.destinations || [])
            .map((d) => `<li>${statusPill(d.status)} <strong>${esc(d.name)}</strong> <span class="muted mono small">${esc(d.detail || d.target || "")}</span></li>`)
            .join("");
          const errHtml = (r.errors || [])
            .map((e) => `<div class="log-line-err mono small">${esc(e)}</div>`)
            .join("");
          showModal(
            `Esecuzione ${r.timestamp}`,
            `<p>${statusPill(r.status)}${r.skip_count > 1 ? ` <span class="pill pill-muted mono">×${r.skip_count}</span>` : ""} · Avvio: <span class="mono">${esc(fmtDate(r.started_at))}</span> · Fine: <span class="mono">${esc(fmtDate(r.finished_at))}</span> · Durata: <strong>${fmtDur(r.duration_sec)}</strong></p>
             ${r.skip_count > 1 && r.first_seen ? `<p class="tiny muted">Primo skip della serie: <span class="mono">${esc(fmtDate(r.first_seen))}</span> · Ultimo: <span class="mono">${esc(fmtDate(r.started_at))}</span></p>` : ""}
             <p class="muted small">${esc(r.message || "")}</p>
             ${destHtml ? `<h4>Destinazioni</h4><ul style="padding-left:18px;">${destHtml}</ul>` : ""}
             ${errHtml ? `<h4>Errori (${r.errors.length})</h4><div class="log-box" style="max-height:200px;">${errHtml}</div>` : ""}`,
            [{ label: "Chiudi", cls: "btn-primary", onClick: (c) => c() }]
          );
        })
      );

      const refreshLog = async () => {
        state.logs.source = $("#log-source").value;
        state.logs.lines = Number($("#log-lines").value);
        state.logs.filter = $("#log-filter").value.trim();
        const res = await api(`logs?source=${state.logs.source}&lines=${state.logs.lines}&filter=${encodeURIComponent(state.logs.filter)}`);
        $("#log-box").innerHTML = renderLogLines(res.lines);
        $("#log-box").scrollTop = $("#log-box").scrollHeight;
      };
      $("#log-apply").addEventListener("click", refreshLog);
      $("#log-filter").addEventListener("keydown", (e) => {
        if (e.key === "Enter") refreshLog();
      });
      $("#log-source").addEventListener("change", refreshLog);
      $("#log-lines").addEventListener("change", refreshLog);
      $("#log-copy").addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText($("#log-box").innerText);
          toast("Log copiato negli appunti.", "ok");
        } catch {
          toast("Impossibile copiare automaticamente.", "warn");
        }
      });
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore: ${esc(e.message)}</div>`;
    }
  }

  // ---------------------------------------------------------------------------
  // TAB 4: Configurazione (config.env + timer systemd + projects preview)
  // ---------------------------------------------------------------------------
  async function loadConfigTab(refresh = false) {
    const panel = $("#tab-config");
    panel.innerHTML = `<div class="card muted">Caricamento configurazione…</div>`;
    try {
      const [cfg, sched, proj] = await Promise.all([
        api("config"),
        api("schedule"),
        api("projects"),
      ]);
      state.config = cfg;
      state.configDraft = JSON.parse(JSON.stringify(cfg));
      state.configDraft.notify_bot_token = "";
      state.configDraft.clear_notify_token = false;
      state.schedule = sched;
      state.projects = proj;
      renderConfigTab();
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore: ${esc(e.message)}</div>`;
    }
  }

  function renderDestEditorList() {
    const list = state.configDraft.destinations || [];
    if (!list.length) return `<div class="muted small">Nessuna destinazione configurata.</div>`;
    return list
      .map((d, i) => {
        let fields = "";
        if (d.type === "ssh") {
          fields = `
            <div><label>Host SSH (utente@host)</label><input type="text" data-di="${i}" data-dk="host" value="${esc(d.host || "")}" placeholder="pi@100.94.26.74"></div>
            <div><label>Chiave SSH privata</label><input type="text" data-di="${i}" data-dk="key" value="${esc(d.key || "")}" placeholder="$HOME/.ssh/id_ed25519"></div>
            <div><label>Percorso remoto (BASE_PATH)</label><input type="text" data-di="${i}" data-dk="base_path" value="${esc(d.base_path || "")}" placeholder="/srv/.../backup"></div>
            <div><label>Snapshot da mantenere (KEEP)</label><input type="number" min="1" max="365" data-di="${i}" data-dk="keep" value="${esc(d.keep ?? 4)}"></div>`;
        } else if (d.type === "local") {
          fields = `
            <div><label>Percorso cartella (PATH)</label><input type="text" data-di="${i}" data-dk="path" value="${esc(d.path || "")}" placeholder="/media/pi/USB"></div>
            <div><label>Giorni di retention (KEEP_DAYS)</label><input type="number" min="1" max="3650" data-di="${i}" data-dk="keep_days" value="${esc(d.keep_days ?? 30)}"></div>
            <div class="form-full">
              <label class="checkbox-row">
                <input type="checkbox" data-di="${i}" data-dk="require_mount" ${d.require_mount ? "checked" : ""}>
                Richiede mount point attivo (REQUIRE_MOUNT=true — unità USB/disco esterno)
              </label>
            </div>`;
        } else if (d.type === "rclone") {
          fields = `
            <div class="form-full"><label>Remote rclone (REMOTE)</label><input type="text" data-di="${i}" data-dk="remote" value="${esc(d.remote || "")}" placeholder="gdrive:backup-pi"></div>`;
        }
        return `
          <div class="dest-editor-card">
            <div class="row-between mb-2">
              <span class="pill pill-info">${esc(d.type.toUpperCase())} · ${esc(d.id)}</span>
              <button class="btn btn-sm btn-danger" data-remove-dest="${i}">Rimuovi</button>
            </div>
            <div class="form-grid">
              <div><label>ID univoco</label><input type="text" data-di="${i}" data-dk="id" value="${esc(d.id || "")}"></div>
              <div><label>Nome descrittivo (log)</label><input type="text" data-di="${i}" data-dk="name" value="${esc(d.name || "")}"></div>
              ${fields}
            </div>
          </div>`;
      })
      .join("");
  }

  function renderConfigTab() {
    const panel = $("#tab-config");
    const d = state.configDraft;
    const s = state.schedule;
    const p = state.projects;

    const docBadges = (state.config.document_paths_status || [])
      .map((item) => `<span class="pill ${item.exists ? "pill-ok" : "pill-warn"} mono">${item.exists ? "✓" : "✗"} ${esc(item.path)}</span>`)
      .join(" ");

    const projRows = (p.projects || [])
      .map(
        (x) => `
        <tr>
          <td class="mono small">${esc(x.path)}</td>
          <td class="small muted mono">${esc((x.units || []).join(", "))}</td>
          <td>${x.exists ? `<span class="pill pill-ok">OK</span>` : `<span class="pill pill-err">Mancante</span>`}${x.promoted_from ? ` <span class="pill pill-info">promosso</span>` : ""}</td>
        </tr>`
      )
      .join("");

    const exclRows = (p.excluded || [])
      .map(
        (x) => `<div class="tiny muted mono">• ${esc(x.path)} (${esc(x.reason)})</div>`
      )
      .join("");

    panel.innerHTML = `
      <!-- Pianificazione Systemd -->
      <div class="card">
        <div class="row-between">
          <div>
            <h3 style="margin:0;">Pianificazione systemd (${esc(s.unit_name)}.timer)</h3>
            <div class="tiny muted mt-1">
              Stato: ${statusPill(s.enabled)} · Active: <span class="mono">${esc(s.active)}</span>
              ${s.next_elapse ? ` · Prossimo: <span class="mono">${esc(s.next_elapse)}</span>` : ""}
            </div>
          </div>
          <button class="btn btn-sm ${s.enabled === "enabled" ? "btn-danger" : "btn-primary"}" id="sched-toggle">
            ${s.enabled === "enabled" ? "Disattiva timer" : "Attiva timer"}
          </button>
        </div>
        <div class="form-grid mt-2">
          <div>
            <label>Preset rapido</label>
            <select id="sched-preset">
              <option value="">— Scegli preset —</option>
              <option value="*-*-* 03:00:00">Ogni giorno alle 03:00</option>
              <option value="Wed,Sun *-*-* 03:00:00">Mercoledì e Domenica alle 03:00</option>
              <option value="Sun *-*-* 04:00:00">Ogni domenica alle 04:00</option>
              <option value="*-*-* 00/6:00:00">Ogni 6 ore</option>
              <option value="*-*-01 02:00:00">Il 1° di ogni mese alle 02:00</option>
            </select>
          </div>
          <div>
            <label>Espressione OnCalendar</label>
            <input type="text" id="sched-cal" class="mono" value="${esc(s.on_calendar || "")}">
          </div>
          <div>
            <label>Ritardo casuale (RandomizedDelaySec)</label>
            <input type="text" id="sched-delay" class="mono" value="${esc(s.randomized_delay_sec || "300")}">
          </div>
          <div style="display:flex;align-items:flex-end;">
            <label class="checkbox-row" style="padding-bottom:8px;">
              <input type="checkbox" id="sched-persistent" ${s.persistent ? "checked" : ""}>
              Persistent (sconsigliato su Pi senza RTC / con reboot frequenti)
            </label>
          </div>
        </div>
        <div id="sched-preview" class="tiny muted mono mt-2">
          ${s.next_iterations && s.next_iterations.length ? "Prossime esecuzioni: " + s.next_iterations.slice(0, 3).map(esc).join(" · ") : ""}
        </div>
        <div class="row mt-2">
          <button class="btn btn-sm btn-ghost" id="sched-validate">Valida espressione</button>
          <button class="btn btn-sm btn-primary" id="sched-save">Salva pianificazione</button>
        </div>
      </div>

      <!-- Barra azioni config.env -->
      <div class="card mt-3">
        <div class="row-between">
          <div>
            <h3 style="margin:0;">Configurazione <span class="mono small muted">${esc(state.config.path)}</span></h3>
            <div class="tiny muted mt-1">Permessi attuali: <span class="mono">${esc(state.config.permissions || "—")}</span> (backup automatico in config.env.bak ad ogni salvataggio)</div>
          </div>
          <div class="row">
            <button class="btn btn-sm btn-ghost" id="cfg-preview-btn">Anteprima file</button>
            <button class="btn btn-sm btn-primary" id="cfg-save-btn">Salva config.env</button>
          </div>
        </div>
      </div>

      <!-- Destinazioni -->
      <div class="card mt-3">
        <div class="row-between mb-2">
          <h3 style="margin:0;">Destinazioni di backup</h3>
          <div class="row">
            <button class="btn btn-sm btn-ghost" data-add-dest="ssh">+ SSH</button>
            <button class="btn btn-sm btn-ghost" data-add-dest="local">+ Locale / USB</button>
            <button class="btn btn-sm btn-ghost" data-add-dest="rclone">+ rclone</button>
          </div>
        </div>
        <div id="dest-editor-list">${renderDestEditorList()}</div>
      </div>

      <!-- Generali & Discovery -->
      <div class="grid grid-2 mt-3">
        <div class="card">
          <h3 class="card-title">Parametri generali &amp; protezioni</h3>
          <div class="form-grid">
            <div><label>BACKUP_PREFIX (dest. locali)</label><input type="text" id="cfg-prefix" class="mono" value="${esc(d.backup_prefix)}"></div>
            <div><label>MIN_INTERVAL_HOURS</label><input type="number" min="0" max="720" id="cfg-interval" value="${esc(d.min_interval_hours)}"></div>
            <div><label>MIN_UPTIME_MINUTES</label><input type="number" min="0" max="240" id="cfg-uptime" value="${esc(d.min_uptime_minutes)}"></div>
            <div><label>SCHEDULE_WINDOW (es. 02:45-03:55)</label><input type="text" id="cfg-window" class="mono" value="${esc(d.schedule_window || "")}" placeholder="Vuoto = sempre consentito"></div>
            <div><label>MAX_AGE_HOURS (catch-up / dead-man, 0=off)</label><input type="number" min="0" max="2160" id="cfg-max-age" value="${esc(d.max_age_hours ?? 0)}"></div>
            <div><label>LOG_FILE</label><input type="text" id="cfg-logfile" class="mono" value="${esc(d.log_file)}"></div>
            <div class="form-full">
              <label class="checkbox-row">
                <input type="checkbox" id="cfg-ntp" ${d.require_time_sync !== false ? "checked" : ""}>
                REQUIRE_TIME_SYNC (salta finché l'orologio non è sincronizzato via NTP)
              </label>
            </div>
            <div class="form-full">
              <label class="checkbox-row">
                <input type="checkbox" id="cfg-self" ${d.backup_self ? "checked" : ""}>
                BACKUP_SELF (includi la cartella autobackup — attenzione: contiene config.env!)
              </label>
            </div>
          </div>
        </div>

        <div class="card">
          <h3 class="card-title">Discovery progetti</h3>
          <label>PROMOTE_TO_PARENT (uno per riga)</label>
          <textarea id="cfg-promote">${esc((d.promote_to_parent || []).join("\n"))}</textarea>
          <label class="mt-2">EXCLUDE_PROJECT_PATHS (sottostringhe, una per riga)</label>
          <textarea id="cfg-excl-proj">${esc((d.exclude_project_paths || []).join("\n"))}</textarea>
        </div>
      </div>

      <!-- Percorsi documenti -->
      <div class="card mt-3">
        <h3 class="card-title">Percorsi documenti (DOCUMENT_PATHS, uno per riga)</h3>
        <textarea id="cfg-docs" style="min-height:110px;">${esc((d.document_paths || []).join("\n"))}</textarea>
        <div class="row mt-2">${docBadges || `<span class="muted tiny">Nessun percorso configurato.</span>`}</div>
      </div>

      <!-- Esclusioni -->
      <div class="card mt-3">
        <div class="row-between mb-2">
          <h3 style="margin:0;">Esclusioni file (un argomento per riga o separati da spazio)</h3>
          <button class="btn btn-sm btn-ghost" id="cfg-fill-excludes">Applica esclusioni consigliate</button>
        </div>
        <div class="grid grid-3">
          <div><label>RSYNC_EXCLUDES (SSH)</label><textarea id="cfg-rsync-excl">${esc((d.rsync_excludes || []).join("\n"))}</textarea></div>
          <div><label>ZIP_EXCLUDES (Local)</label><textarea id="cfg-zip-excl">${esc((d.zip_excludes || []).join("\n"))}</textarea></div>
          <div><label>RCLONE_EXCLUDES (Cloud)</label><textarea id="cfg-rclone-excl">${esc((d.rclone_excludes || []).join("\n"))}</textarea></div>
        </div>
      </div>

      <!-- Notifiche & DB Dump -->
      <div class="grid grid-2 mt-3">
        <div class="card">
          <h3 class="card-title">Notifiche Telegram</h3>
          <label class="checkbox-row mb-2">
            <input type="checkbox" id="cfg-notif-en" ${d.enable_notifications ? "checked" : ""}>
            Abilita notifiche Telegram
          </label>
          <label>Bot Token ${d.has_notify_token ? `<span class="pill pill-ok">Impostato (${esc(d.notify_bot_token_masked)})</span>` : `<span class="pill pill-muted">Non impostato</span>`}</label>
          <input type="password" id="cfg-notif-token" placeholder="Lascia vuoto per mantenere il token attuale">
          <label class="checkbox-row mt-1 tiny muted">
            <input type="checkbox" id="cfg-notif-clear">
            Rimuovi il token salvato
          </label>
          <label class="mt-2">Chat ID</label>
          <input type="text" id="cfg-notif-chat" class="mono" value="${esc(d.notify_chat_id)}">
          <button class="btn btn-sm btn-ghost mt-2" id="cfg-notif-test">Invia messaggio di test</button>
        </div>

        <div class="card">
          <h3 class="card-title">Dump Database (MySQL/MariaDB)</h3>
          <label class="checkbox-row mb-2">
            <input type="checkbox" id="cfg-db-en" ${d.enable_db_dump ? "checked" : ""}>
            Abilita dump database
          </label>
          <label>DB_NAMES (uno per riga)</label>
          <textarea id="cfg-db-names" style="min-height:68px;">${esc((d.db_names || []).join("\n"))}</textarea>
          <label class="mt-2">DB_CREDENTIALS_FILE</label>
          <input type="text" id="cfg-db-creds" class="mono" value="${esc(d.db_credentials_file)}">
        </div>
      </div>

      <!-- Anteprima progetti scoperti -->
      <div class="card mt-3">
        <h3 class="card-title">Progetti scoperti attualmente da systemd (${p.count})</h3>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Percorso</th><th>Unit systemd</th><th>Stato</th></tr></thead>
            <tbody>${projRows || `<tr><td colspan="3" class="muted">Nessun progetto rilevato.</td></tr>`}</tbody>
          </table>
        </div>
        ${exclRows ? `<div class="mt-2"><strong class="small muted">Esclusi:</strong>${exclRows}</div>` : ""}
      </div>
    `;

    // Bind events — Schedule
    $("#sched-preset").addEventListener("change", (e) => {
      if (e.target.value) $("#sched-cal").value = e.target.value;
    });
    $("#sched-validate").addEventListener("click", async () => {
      try {
        const res = await api("schedule/validate", { method: "POST", body: { on_calendar: $("#sched-cal").value } });
        if (res.valid) {
          $("#sched-preview").innerHTML = `<span class="text-ok">Valida!</span> Normalizzata: ${esc(res.normalized)} · Prossime: ${(res.next_iterations || []).slice(0, 3).map(esc).join(" · ")}`;
        } else {
          $("#sched-preview").innerHTML = `<span class="text-err">Non valida: ${esc(res.error)}</span>`;
        }
      } catch (e) {
        toast(e.message, "err");
      }
    });
    $("#sched-save").addEventListener("click", async () => {
      try {
        const res = await api("schedule", {
          method: "PUT",
          body: {
            on_calendar: $("#sched-cal").value,
            persistent: $("#sched-persistent").checked,
            randomized_delay_sec: $("#sched-delay").value,
          },
        });
        state.schedule = res.schedule;
        toast("Pianificazione systemd aggiornata!", "ok");
        renderConfigTab();
      } catch (e) {
        toast(e.message, "err");
      }
    });
    $("#sched-toggle").addEventListener("click", async () => {
      const enable = state.schedule.enabled !== "enabled";
      try {
        state.schedule = await api("schedule/toggle", { method: "POST", body: { enabled: enable } });
        toast(enable ? "Timer attivato." : "Timer disattivato.", "ok");
        renderConfigTab();
      } catch (e) {
        toast(e.message, "err");
      }
    });

    // Bind destination inputs
    const syncDestInputs = () => {
      panel.querySelectorAll("[data-di]").forEach((el) => {
        el.addEventListener("input", () => {
          const idx = Number(el.dataset.di);
          const key = el.dataset.dk;
          const item = state.configDraft.destinations[idx];
          if (!item) return;
          if (el.type === "checkbox") item[key] = el.checked;
          else if (el.type === "number") item[key] = Number(el.value);
          else item[key] = el.value;
        });
      });
      panel.querySelectorAll("[data-remove-dest]").forEach((btn) =>
        btn.addEventListener("click", () => {
          collectFormIntoDraft();
          state.configDraft.destinations.splice(Number(btn.dataset.removeDest), 1);
          $("#dest-editor-list").innerHTML = renderDestEditorList();
          syncDestInputs();
        })
      );
    };
    syncDestInputs();

    panel.querySelectorAll("[data-add-dest]").forEach((btn) =>
      btn.addEventListener("click", () => {
        collectFormIntoDraft();
        const type = btn.dataset.addDest;
        const base = type === "rclone" ? "cloud" : type;
        let n = 1;
        const ids = new Set(state.configDraft.destinations.map((x) => x.id));
        while (ids.has(`${base}${n}`)) n++;
        const id = `${base}${n}`;
        if (type === "ssh") state.configDraft.destinations.push({ id, type, name: id, host: "", key: "$HOME/.ssh/id_ed25519", base_path: "", keep: 8 });
        else if (type === "local") state.configDraft.destinations.push({ id, type, name: id, path: "", keep_days: 30, require_mount: true });
        else state.configDraft.destinations.push({ id, type, name: id, remote: "" });
        $("#dest-editor-list").innerHTML = renderDestEditorList();
        syncDestInputs();
      })
    );

    const parseLines = (id) =>
      $(id)
        .value.split("\n")
        .map((x) => x.trim())
        .filter(Boolean);

    const parseTokens = (id) =>
      $(id)
        .value.split(/\n+/)
        .flatMap((line) => (line.trim() ? line.trim().match(/(?:[^\s"']+|"[^"]*"|'[^']*')+/g) || [] : []))
        .map((t) => t.replace(/^"(.*)"$/, "$1").replace(/^'(.*)'$/, "$1"))
        .filter(Boolean);

    const collectFormIntoDraft = () => {
      d.backup_prefix = $("#cfg-prefix").value.trim();
      d.min_interval_hours = Number($("#cfg-interval").value);
      d.min_uptime_minutes = Number($("#cfg-uptime").value);
      d.schedule_window = $("#cfg-window").value.trim();
      d.max_age_hours = Number($("#cfg-max-age").value);
      d.require_time_sync = $("#cfg-ntp").checked;
      d.log_file = $("#cfg-logfile").value.trim();
      d.backup_self = $("#cfg-self").checked;
      d.promote_to_parent = parseLines("#cfg-promote");
      d.exclude_project_paths = parseLines("#cfg-excl-proj");
      d.document_paths = parseLines("#cfg-docs");
      d.rsync_excludes = parseTokens("#cfg-rsync-excl");
      d.zip_excludes = parseTokens("#cfg-zip-excl");
      d.rclone_excludes = parseTokens("#cfg-rclone-excl");
      d.enable_notifications = $("#cfg-notif-en").checked;
      d.notify_bot_token = $("#cfg-notif-token").value;
      d.clear_notify_token = $("#cfg-notif-clear").checked;
      d.notify_chat_id = $("#cfg-notif-chat").value.trim();
      d.enable_db_dump = $("#cfg-db-en").checked;
      d.db_names = parseLines("#cfg-db-names");
      d.db_credentials_file = $("#cfg-db-creds").value.trim();
    };

    $("#cfg-fill-excludes").addEventListener("click", () => {
      $("#cfg-rsync-excl").value = RECOMMENDED_RSYNC.join("\n");
      $("#cfg-zip-excl").value = RECOMMENDED_ZIP.join("\n");
      $("#cfg-rclone-excl").value = RECOMMENDED_RCLONE.join("\n");
      toast("Esclusioni consigliate compilate (ricordati di salvare).", "info");
    });

    $("#cfg-preview-btn").addEventListener("click", async () => {
      collectFormIntoDraft();
      try {
        const res = await api("config/preview", { method: "POST", body: d });
        showModal(
          "Anteprima config.env (token mascherato)",
          `<div class="log-box" style="max-height:420px;">${esc(res.preview)}</div>`,
          [{ label: "Chiudi", cls: "btn-primary", onClick: (c) => c() }]
        );
      } catch (e) {
        toast(e.message, "err");
      }
    });

    $("#cfg-save-btn").addEventListener("click", async () => {
      collectFormIntoDraft();
      try {
        const res = await api("config", { method: "PUT", body: d });
        state.config = res.config;
        state.configDraft = JSON.parse(JSON.stringify(res.config));
        state.configDraft.notify_bot_token = "";
        state.configDraft.clear_notify_token = false;
        state.projects = await api("projects");
        toast("config.env salvato e validato!", "ok");
        renderConfigTab();
      } catch (e) {
        toast(e.message, "err");
      }
    });

    $("#cfg-notif-test").addEventListener("click", async () => {
      collectFormIntoDraft();
      try {
        const res = await api("notifications/test", {
          method: "POST",
          body: { notify_bot_token: d.notify_bot_token, notify_chat_id: d.notify_chat_id },
        });
        toast(res.message || "Notifica inviata!", "ok");
      } catch (e) {
        toast(e.message, "err");
      }
    });
  }

  // ---------------------------------------------------------------------------
  // TAB 5: Diagnostica
  // ---------------------------------------------------------------------------
  async function loadDiagnostics(refresh = false) {
    const panel = $("#tab-diagnostics");
    panel.innerHTML = `<div class="card muted">Esecuzione controlli approfonditi…</div>`;
    try {
      const diag = await api(`diagnostics${refresh ? "?refresh=1" : ""}`);
      state.diag = diag;
      updateBadges(diag.counts, state.dests || state.overview?.destinations);

      const findingsHtml = (diag.findings || [])
        .map(
          (f) => `
          <div class="finding ${esc(f.severity)}">
            <div class="finding-title">${sevPill(f.severity)} <span class="pill pill-muted">${esc(f.category)}</span> <span>${esc(f.title)}</span></div>
            <div class="finding-detail">${esc(f.detail)}</div>
            ${f.suggestion ? `<div class="finding-sugg">→ ${esc(f.suggestion)}</div>` : ""}
          </div>`
        )
        .join("");

      const cronRows = (diag.reboot_crons || [])
        .map(
          (c) => `<tr><td class="mono">${esc(c.user)}</td><td class="mono">${esc(c.schedule)}</td><td class="mono small">${esc(c.command)}</td></tr>`
        )
        .join("");

      const recvBlocks = (diag.received_backups || [])
        .map(
          (r) => `
          <div class="card mt-2" style="background:var(--surface-2);">
            <div class="row-between">
              <strong class="mono small">${esc(r.path)}</strong>
              <div class="row">
                <span class="pill pill-muted">${r.count} snapshot</span>
                ${r.incomplete_count ? `<span class="pill pill-err">${r.incomplete_count} incompleti</span>` : ""}
                ${r.mtime_drift_count ? `<span class="pill pill-warn">${r.mtime_drift_count} mtime drift</span>` : ""}
              </div>
            </div>
            <div class="tiny muted mt-1">
              Più vecchio: <span class="mono">${esc(r.oldest || "—")}</span> (${r.oldest_age_days ?? "—"}g) · Più recente: <span class="mono">${esc(r.newest || "—")}</span>
            </div>
          </div>`
        )
        .join("");

      panel.innerHTML = `
        <div class="grid grid-3">
          <div class="card">
            <div class="kpi-label">Critici</div>
            <div class="kpi-value text-err">${diag.counts.critical}</div>
          </div>
          <div class="card">
            <div class="kpi-label">Avvisi</div>
            <div class="kpi-value text-warn">${diag.counts.warning}</div>
          </div>
          <div class="card">
            <div class="kpi-label">Informativi</div>
            <div class="kpi-value" style="color:var(--accent);">${diag.counts.info}</div>
          </div>
        </div>

        <div class="card mt-3">
          <div class="row-between mb-2">
            <h3 style="margin:0;">Risultati verifica</h3>
            <span class="tiny muted mono">Controllato: ${esc(diag.checked_at.replace("T", " "))}</span>
          </div>
          ${findingsHtml || `<div class="text-ok">Nessuna anomalia rilevata!</div>`}
        </div>

        <div class="card mt-3">
          <h3 class="card-title">Reboot programmati rilevati (crontab)</h3>
          <div class="table-wrap">
            <table>
              <thead><tr><th>Utente</th><th>Cron</th><th>Comando</th></tr></thead>
              <tbody>${cronRows || `<tr><td colspan="3" class="muted">Nessun reboot trovato nei crontab.</td></tr>`}</tbody>
            </table>
          </div>
        </div>

        ${
          recvBlocks
            ? `<div class="card mt-3">
                <h3 class="card-title">Backup ricevuti su questa macchina (sola lettura)</h3>
                <p class="tiny muted" style="margin-top:0;">Cartelle tipo <code>backups-*</code> scritte da altri host (es. OMV → DLpi).</p>
                ${recvBlocks}
              </div>`
            : ""
        }
      `;
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore: ${esc(e.message)}</div>`;
    }
  }

  // ---------------------------------------------------------------------------
  // TAB 6: Sistema & UI
  // ---------------------------------------------------------------------------
  async function loadSystem() {
    const panel = $("#tab-system");
    try {
      const sys = await api("system");
      $("#sidebar-ram").textContent = `UI RAM: ${sys.ui_rss_human}`;
      panel.innerHTML = `
        <div class="grid grid-2">
          <div class="card">
            <h3 class="card-title">Risorse Raspberry Pi</h3>
            <table>
              <tbody>
                <tr><td class="muted">Hostname</td><td class="mono">${esc(sys.hostname)}</td></tr>
                <tr><td class="muted">Uptime</td><td class="mono">${fmtUptime(sys.uptime_sec)}</td></tr>
                <tr><td class="muted">Load average</td><td class="mono">${esc(sys.load_avg)}</td></tr>
                <tr><td class="muted">RAM usata</td><td class="mono">${esc(sys.mem_used_human)} / ${esc(sys.mem_total_human)} (${sys.mem_use_pct}%)</td></tr>
                <tr><td class="muted">RAM disponibile</td><td class="mono">${esc(sys.mem_avail_human)}</td></tr>
                <tr><td class="muted">Swap usata</td><td class="mono">${esc(sys.swap_used_human)} / ${esc(sys.swap_total_human)}</td></tr>
                <tr><td class="muted">Memoria processo UI</td><td class="mono text-ok">${esc(sys.ui_rss_human)}</td></tr>
              </tbody>
            </table>
            <div class="row mt-3">
              <button class="btn btn-sm btn-ghost" id="sys-clear-cache">Svuota cache UI</button>
              <button class="btn btn-sm btn-danger" id="sys-logout">Disconnetti sessione</button>
            </div>
          </div>

          <div class="card">
            <h3 class="card-title">Cambia password UI</h3>
            <form id="pwd-form" class="mt-2">
              <label>Password attuale</label>
              <input type="password" id="pwd-cur" required>
              <label class="mt-2">Nuova password (min 8 caratteri)</label>
              <input type="password" id="pwd-new" required minlength="8">
              <label class="mt-2">Conferma nuova password</label>
              <input type="password" id="pwd-new2" required minlength="8">
              <button type="submit" class="btn btn-primary btn-sm mt-3">Aggiorna password</button>
            </form>
          </div>
        </div>
      `;

      $("#sys-clear-cache").addEventListener("click", async () => {
        await api("cache/clear", { method: "POST" });
        toast("Cache UI svuotata.", "ok");
      });
      $("#sys-logout").addEventListener("click", () => $("#btn-logout").click());
      $("#pwd-form").addEventListener("submit", async (e) => {
        e.preventDefault();
        const p1 = $("#pwd-new").value;
        const p2 = $("#pwd-new2").value;
        if (p1 !== p2) {
          toast("Le nuove password non coincidono.", "err");
          return;
        }
        try {
          const res = await api("auth/password", {
            method: "POST",
            body: { current_password: $("#pwd-cur").value, new_password: p1 },
          });
          state.csrf = res.csrf_token;
          $("#pwd-form").reset();
          toast("Password aggiornata con successo!", "ok");
        } catch (err) {
          toast(err.message, "err");
        }
      });
    } catch (e) {
      panel.innerHTML = `<div class="card text-err">Errore: ${esc(e.message)}</div>`;
    }
  }

  // Avvio
  initAuth();
})();
