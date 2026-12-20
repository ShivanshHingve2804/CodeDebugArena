(() => {
  const $ = (sel) => document.querySelector(sel);

  const state = {
    overview: null,
    selectedModels: new Set(["gemini", "groq"]),
    selectedChallenges: new Set(),
    inspectedModel: null,
    inspectedChallenge: null,
    activeRun: null,
    codeView: "diff",
    eventSource: null,
  };

  function esc(value) {
    return String(value ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function formatMs(ms) {
    const num = Number(ms || 0);
    if (!num) return "—";
    if (num < 1000) return `${num} ms`;
    return `${(num / 1000).toFixed(2)}s`;
  }

  function setNotice(message, kind = "error") {
    const node = $("#runner-notice");
    if (!message) {
      node.hidden = true;
      node.textContent = "";
      return;
    }
    node.hidden = false;
    node.className = kind === "info" ? "notice info" : "notice";
    node.textContent = message;
  }

  function setSseStatus(label, cssClass = "") {
    const node = $("#sse-status");
    node.textContent = label;
    node.className = `sse-status ${cssClass}`.trim();
  }

  function clearLog() {
    $("#sse-log").innerHTML = "";
  }

  function appendLog(phase, message) {
    const root = $("#sse-log");
    const line = document.createElement("div");
    line.className = "log-line";
    line.innerHTML = `<span class="log-phase">[${esc(phase)}]</span><span>${esc(message)}</span>`;
    root.appendChild(line);
    root.scrollTop = root.scrollHeight;
  }

  function updateBatchProgress(completed, total, label) {
    const box = $("#batch-progress");
    if (!total || total <= 1) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    const pct = Math.min(100, Math.round((completed / total) * 100));
    $("#batch-progress-label").textContent = label || "Running selected evaluations…";
    $("#batch-progress-count").textContent = `${completed} / ${total} (${pct}%)`;
    $("#batch-progress-bar").style.width = `${pct}%`;
  }

  function updateSelectionSummary() {
    const mCount = state.selectedModels.size;
    const cCount = state.selectedChallenges.size;
    const total = mCount * cCount;
    $("#selection-summary").textContent =
      `Selected: ${mCount} model${mCount === 1 ? "" : "s"} × ${cCount} challenge${cCount === 1 ? "" : "s"} = ${total} run${total === 1 ? "" : "s"}`;

    const allModels = state.overview?.models || [];
    const allChallenges = state.overview?.challenges || [];
    $("#select-all-models").checked =
      allModels.length > 0 && allModels.every((m) => state.selectedModels.has(m.key));
    $("#select-all-challenges").checked =
      allChallenges.length > 0 && allChallenges.every((c) => state.selectedChallenges.has(c.id));
  }

  function renderLeaderboard(board) {
    const tbody = $("#leaderboard-body");
    if (!board || !board.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="muted">No models configured.</td></tr>';
      return;
    }
    tbody.innerHTML = board.map((row) => {
      const pct = row.evaluated_challenges ? `${row.pass_at_1}%` : "—";
      const ratio = `${row.passed_challenges}/${row.evaluated_challenges || row.total_challenges}`;
      const latency = row.evaluated_challenges ? formatMs(row.avg_latency_ms) : "—";
      const tokens = row.evaluated_challenges ? String(row.avg_tokens) : "—";
      const keyState = row.configured ? "Live Ready" : "Cached Replay Only";
      return `
        <tr>
          <td class="model-cell">
            <strong>${esc(row.short_label)}</strong>
            <small>${esc(row.model_name)} · ${esc(keyState)}</small>
          </td>
          <td>
            <div class="pass-bar">
              <div class="pass-track"><i style="width:${row.evaluated_challenges ? row.pass_at_1 : 0}%"></i></div>
              <span class="mono"><b>${esc(pct)}</b> (${esc(ratio)})</span>
            </div>
          </td>
          <td class="mono">${esc(latency)}</td>
          <td class="mono">${esc(tokens)}</td>
          <td class="mono">${esc(row.total_runs)}</td>
        </tr>
      `;
    }).join("");
  }

  function cellGlyph(status) {
    if (status === "passed") return "OK";
    if (status === "failed" || status === "agent_error") return "NO";
    if (status === "timeout") return "T/O";
    return "--";
  }

  function renderHeatmap(heatmap, challenges) {
    const root = $("#heatmap-root");
    if (!heatmap || !heatmap.length || !challenges || !challenges.length) {
      root.innerHTML = '<div class="muted">No challenge heatmap data available.</div>';
      return;
    }

    const headCells = challenges.map(
      (c) => `<div class="hm-head" title="${esc(c.name)}">${esc(c.code)}</div>`
    ).join("");

    const rowsHtml = heatmap.map((row) => {
      const cells = row.cells.map((cell) => {
        const isSelected =
          row.model_key === state.inspectedModel &&
          cell.challenge_id === state.inspectedChallenge;
        const selectedCls = isSelected ? "selected" : "";
        const title = `${row.short_label} · ${cell.code} ${cell.challenge_name}: ${cell.status.toUpperCase()} (${cell.failure_mode})`;
        return `
          <button
            type="button"
            class="hm-cell ${esc(cell.status)} ${selectedCls}"
            data-model="${esc(row.model_key)}"
            data-challenge="${esc(cell.challenge_id)}"
            data-run-id="${esc(cell.run_id || "")}"
            title="${esc(title)}"
          >${cellGlyph(cell.status)}</button>
        `;
      }).join("");
      return `<div class="hm-model" title="${esc(row.model_name)}">${esc(row.short_label)}</div>${cells}`;
    }).join("");

    root.innerHTML = `<div class="heatmap-grid"><div></div>${headCells}${rowsHtml}</div>`;
    root.querySelectorAll(".hm-cell").forEach((btn) => {
      btn.addEventListener("click", async () => {
        state.inspectedModel = btn.dataset.model;
        state.inspectedChallenge = btn.dataset.challenge;
        renderHeatmap(state.overview.heatmap, state.overview.challenges);

        const runId = btn.dataset.runId;
        if (runId) {
          await loadRunDetails(runId);
        } else {
          renderEmptyInspector(state.inspectedModel, state.inspectedChallenge);
        }
      });
    });
  }

  function renderCheckboxes(models, challenges) {
    const modelRoot = $("#model-checks");
    const challengeRoot = $("#challenge-checks");

    if (state.selectedChallenges.size === 0 && challenges.length > 0) {
      challenges.forEach((c) => state.selectedChallenges.add(c.id));
    }

    modelRoot.innerHTML = models.map((m) => {
      const checked = state.selectedModels.has(m.key) ? "checked" : "";
      const availability = m.configured ? "Live + Replay" : "Replay Only";
      return `
        <label class="model-check">
          <input type="checkbox" value="${esc(m.key)}" ${checked}>
          <span>
            <strong>${esc(m.short_label)}</strong>
            <small>${esc(m.model_name)} · ${esc(availability)}</small>
          </span>
        </label>
      `;
    }).join("");

    challengeRoot.innerHTML = challenges.map((c) => {
      const checked = state.selectedChallenges.has(c.id) ? "checked" : "";
      return `
        <label class="challenge-check" title="${esc(c.id)}">
          <input type="checkbox" value="${esc(c.id)}" ${checked}>
          <span>
            <strong>${esc(c.code)} · ${esc(c.name)}</strong>
            <small>${esc(c.id)}</small>
          </span>
        </label>
      `;
    }).join("");

    modelRoot.querySelectorAll("input[type=checkbox]").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedModels.add(cb.value);
        else state.selectedModels.delete(cb.value);
        updateSelectionSummary();
      });
    });

    challengeRoot.querySelectorAll("input[type=checkbox]").forEach((cb) => {
      cb.addEventListener("change", () => {
        if (cb.checked) state.selectedChallenges.add(cb.value);
        else state.selectedChallenges.delete(cb.value);
        updateSelectionSummary();
      });
    });

    updateSelectionSummary();
  }

  function renderCodeViewer() {
    const viewer = $("#code-viewer");
    const run = state.activeRun;
    if (!run) {
      viewer.innerHTML = '<div class="muted pad">No run selected yet.</div>';
      return;
    }

    if (state.codeView === "diff") {
      const diffText = (run.unified_diff || "").trim();
      if (!diffText) {
        viewer.innerHTML = '<div class="muted pad">No code diff recorded (0 lines changed or agent failed before returning code).</div>';
        return;
      }
      viewer.innerHTML = diffText.split("\n").map((line) => {
        let cls = "ctx";
        if (line.startsWith("+++") || line.startsWith("---")) cls = "meta";
        else if (line.startsWith("@@")) cls = "hunk";
        else if (line.startsWith("+")) cls = "add";
        else if (line.startsWith("-")) cls = "del";
        return `<div class="diff-line ${cls}">${esc(line)}</div>`;
      }).join("");
      return;
    }

    const source = state.codeView === "after" ? run.after_code : run.before_code;
    if (!source) {
      viewer.innerHTML = '<div class="muted pad">Source code not available for this run.</div>';
      return;
    }
    viewer.innerHTML = source.split("\n").map(
      (line, idx) => `<div class="diff-line">${esc(String(idx + 1).padStart(3, " "))} | ${esc(line)}</div>`
    ).join("");
  }

  function renderEmptyInspector(modelKey, challengeId) {
    state.activeRun = null;
    $("#inspector-title").textContent = `${modelKey} · ${challengeId}`;
    $("#inspector-meta").textContent = "No persisted evaluation yet for this cell. Run it live to inspect and cache.";
    $("#mode-tag").hidden = true;
    const tag = $("#failure-tag");
    tag.textContent = "UNTESTED";
    tag.dataset.tag = "UNTESTED";
    $("#m-status").textContent = "—";
    $("#m-latency").textContent = "—";
    $("#m-test-time").textContent = "—";
    $("#m-tokens").textContent = "—";
    $("#m-lines").textContent = "—";
    $("#pytest-viewer").textContent = "No pytest output recorded for this (model, challenge) pair yet.";
    renderCodeViewer();
  }

  function renderRunInspector(run) {
    state.activeRun = run;
    state.inspectedModel = run.model_key;
    state.inspectedChallenge = run.challenge_id;
    $("#inspector-title").textContent = `${run.model_name} · ${run.challenge_id}`;
    $("#inspector-meta").textContent = `Run ${run.id} · Created ${run.created_at || "—"}`;

    const modeTag = $("#mode-tag");
    modeTag.hidden = false;
    modeTag.textContent = run.mode === "replay" ? "CACHED REPLAY" : "LIVE SANDBOX";

    const fTag = $("#failure-tag");
    const tagValue = run.failure_mode || "NONE";
    fTag.textContent = tagValue;
    fTag.dataset.tag = tagValue;

    $("#m-status").textContent = (run.status || "—").toUpperCase();
    $("#m-latency").textContent = formatMs(run.latency_ms);
    $("#m-test-time").textContent = formatMs(run.test_time_ms);
    $("#m-tokens").textContent = String(run.total_tokens ?? 0);
    $("#m-lines").textContent = String(run.lines_changed ?? 0);

    const output = run.pytest_output || run.error_message || "Waiting for sandbox pytest output…";
    $("#pytest-viewer").textContent = output;
    renderCodeViewer();
    if (state.overview) renderHeatmap(state.overview.heatmap, state.overview.challenges);
  }

  async function loadRunDetails(runId) {
    try {
      const res = await fetch(`/api/runs/${encodeURIComponent(runId)}`, { cache: "no-store" });
      if (!res.ok) return;
      const run = await res.json();
      if (!run.is_batch) renderRunInspector(run);
    } catch (_) {
      // Ignore transient inspection fetch errors
    }
  }

  async function loadOverview({ autoSelectFirst = false } = {}) {
    const res = await fetch("/api/overview", { cache: "no-store" });
    if (!res.ok) throw new Error(`Server returned HTTP ${res.status}`);
    const data = await res.json();
    state.overview = data;

    if (data.limits) {
      const mins = Math.round((data.limits.rate_limit_window_seconds || 600) / 60);
      $("#quota-pill").textContent =
        `${data.limits.rate_limit_max} live / ${mins}m · Max ${data.limits.max_concurrency} concurrent`;
    }

    renderCheckboxes(data.models || [], data.challenges || []);
    renderLeaderboard(data.leaderboard || []);
    renderHeatmap(data.heatmap || [], data.challenges || []);

    if (autoSelectFirst && !state.activeRun) {
      const firstRun = (data.recent_runs || []).find((r) => r.mode === "live") || (data.recent_runs || [])[0];
      if (firstRun) {
        await loadRunDetails(firstRun.id);
      }
    }
  }

  function closeStream() {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
  }

  function setButtonsBusy(busy) {
    $("#run-live-btn").disabled = busy;
    $("#run-replay-btn").disabled = busy;
  }

  function subscribeEvents(runId, mode, totalPairs) {
    closeStream();
    clearLog();
    setSseStatus(mode === "replay" ? "REPLAY SSE" : "LIVE SSE", "streaming");
    setButtonsBusy(true);
    updateBatchProgress(0, totalPairs, mode === "replay" ? "Replaying selected suite…" : "Running selected suite…");

    const es = new EventSource(`/api/runs/${encodeURIComponent(runId)}/events`);
    state.eventSource = es;

    es.addEventListener("log", (ev) => {
      const payload = JSON.parse(ev.data);
      appendLog(payload.phase || "log", payload.message || "");
    });

    es.addEventListener("pair_done", async (ev) => {
      const payload = JSON.parse(ev.data);
      appendLog(payload.phase || "pair_done", payload.message || "");
      updateBatchProgress(
        payload.completed_pairs || 0,
        payload.total_pairs || totalPairs,
        `${payload.passed_pairs || 0} passed so far`
      );
      if (payload.child_run_id) {
        await loadRunDetails(payload.child_run_id);
      }
      await loadOverview();
    });

    es.addEventListener("done", async (ev) => {
      const payload = JSON.parse(ev.data);
      appendLog(payload.phase || "done", payload.message || "Completed.");
      if (totalPairs > 1) {
        updateBatchProgress(
          payload.completed_pairs || totalPairs,
          payload.total_pairs || totalPairs,
          `Complete: ${payload.passed_pairs || 0}/${payload.total_pairs || totalPairs} passed`
        );
      }
      setSseStatus("COMPLETE", payload.status === "passed" ? "done" : "error");
      closeStream();
      setButtonsBusy(false);
      await loadRunDetails(payload.last_run_id || runId);
      await loadOverview();
    });

    es.onerror = () => {
      if (es.readyState === EventSource.CLOSED) return;
      appendLog("sse", "Stream connection interrupted.");
      setSseStatus("DISCONNECTED", "error");
      closeStream();
      setButtonsBusy(false);
    };
  }

  async function triggerRun(mode) {
    setNotice("");
    const modelKeys = (state.overview?.models || [])
      .map((m) => m.key)
      .filter((k) => state.selectedModels.has(k));
    const challengeIds = (state.overview?.challenges || [])
      .map((c) => c.id)
      .filter((id) => state.selectedChallenges.has(id));

    if (!modelKeys.length) {
      setNotice("Select at least one model.");
      return;
    }
    if (!challengeIds.length) {
      setNotice("Select at least one challenge.");
      return;
    }

    setButtonsBusy(true);
    try {
      const res = await fetch("/api/runs", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ model_keys: modelKeys, challenge_ids: challengeIds, mode }),
      });
      const body = await res.json();
      if (!res.ok) {
        setNotice(body.error || `Request failed (${res.status})`, res.status === 404 ? "info" : "error");
        setButtonsBusy(false);
        return;
      }
      subscribeEvents(body.id, mode, body.total_pairs || modelKeys.length * challengeIds.length);
    } catch (err) {
      setNotice(`Could not contact server: ${err.message}`);
      setButtonsBusy(false);
    }
  }

  $("#select-all-models").addEventListener("change", (e) => {
    const models = state.overview?.models || [];
    state.selectedModels.clear();
    if (e.target.checked) models.forEach((m) => state.selectedModels.add(m.key));
    renderCheckboxes(models, state.overview?.challenges || []);
  });

  $("#select-all-challenges").addEventListener("change", (e) => {
    const challenges = state.overview?.challenges || [];
    state.selectedChallenges.clear();
    if (e.target.checked) challenges.forEach((c) => state.selectedChallenges.add(c.id));
    renderCheckboxes(state.overview?.models || [], challenges);
  });

  $("#run-live-btn").addEventListener("click", () => triggerRun("live"));
  $("#run-replay-btn").addEventListener("click", () => triggerRun("replay"));
  $("#refresh-btn").addEventListener("click", () => loadOverview());

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      state.codeView = tab.dataset.view;
      renderCodeViewer();
    });
  });

  window.addEventListener("beforeunload", closeStream);
  loadOverview({ autoSelectFirst: true }).catch((err) => {
    setNotice(`Failed to load benchmark overview: ${err.message}`);
  });
})();
