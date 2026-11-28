/**
 * MOTA Solver - H5mota (mota-js) Real-Time Browser Bridge (MVP)
 *
 * Usage:
 *   1. Start the local companion server:
 *        python3 -B -m mota.assistant --serve --port 8765
 *   2. Open an H5mota game in your browser and paste this script into DevTools Console
 *      (or install via Tampermonkey). It reads `core.status.hero` and renders a lightweight
 *      non-intrusive overlay with live recommendations, breakpoint radar, and warnings.
 */
(function initMotaCompanionBridge() {
  const ENDPOINT = "http://127.0.0.1:8765/api/advise";
  const POLL_MS = 1200;

  let panel = document.getElementById("mota-companion-hud");
  if (!panel) {
    panel = document.createElement("div");
    panel.id = "mota-companion-hud";
    Object.assign(panel.style, {
      position: "fixed",
      top: "12px",
      right: "12px",
      width: "300px",
      maxHeight: "75vh",
      overflowY: "auto",
      zIndex: "999999",
      background: "rgba(18, 22, 32, 0.92)",
      color: "#e6edf3",
      border: "1px solid #30363d",
      borderRadius: "8px",
      padding: "10px 12px",
      fontFamily: "system-ui, -apple-system, sans-serif",
      fontSize: "12px",
      lineHeight: "1.45",
      boxShadow: "0 8px 24px rgba(0,0,0,0.4)",
    });
    document.body.appendChild(panel);
  }

  function snapshotH5State() {
    if (typeof core === "undefined" || !core.status || !core.status.hero) {
      return null;
    }
    const hero = core.status.hero;
    const loc = hero.loc || { x: 0, y: 0 };
    const items = (hero.items && hero.items.keys) || {};
    const floorMatch = String(core.status.floorId || "1").match(/\d+/);
    const floorNum = floorMatch ? parseInt(floorMatch[0], 10) : 1;
    return {
      at: [floorNum, loc.x, loc.y],
      hp: hero.hp || 0,
      attack: hero.atk || 0,
      defense: hero.def || 0,
      ward: hero.mdef || 0,
      xp: hero.exp || 0,
      gold: hero.money || 0,
      keys: [items.yellowKey || 0, items.blueKey || 0, items.redKey || 0],
    };
  }

  function renderAdvice(data) {
    const stepsHtml = (data.recommended_steps || [])
      .map((s, i) => `<div>${i + 1}. <b>${s.kind}</b> ${s.name} @(${s.at.join(",")}) [${s.hp_delta >= 0 ? "+" : ""}${s.hp_delta} HP]</div>`)
      .join("") || "<div>暂无完整路线</div>";

    const radarHtml = (data.breakpoint_radar || [])
      .slice(0, 4)
      .map((r) => `<div>• ${r.name}: 损 ${r.unbreakable ? "无法破防" : r.current_loss} → <span style="color:#7ee787">${r.tip}</span></div>`)
      .join("") || "<div>无可接触怪物</div>";

    const warnHtml = (data.warnings || [])
      .map((w) => `<div style="color:#ff7b72">⚠ ${w.message}</div>`)
      .join("");

    panel.innerHTML = `
      <div style="font-weight:700;margin-bottom:6px;color:#79c0ff">MOTA Companion (${data.status}, ${data.elapsed_ms}ms)</div>
      ${warnHtml ? `<div style="margin-bottom:6px">${warnHtml}</div>` : ""}
      <div style="margin-bottom:6px"><b>推荐下一步</b>${stepsHtml}</div>
      <div><b>临界点雷达</b>${radarHtml}</div>
    `;
  }

  let lastKey = "";
  async function tick() {
    const snap = snapshotH5State();
    if (!snap) {
      panel.innerHTML = "<div>等待 H5mota 游戏加载 (未检测到 core.status.hero)...</div>";
      return;
    }
    const key = JSON.stringify(snap);
    if (key === lastKey) return;
    lastKey = key;
    try {
      const resp = await fetch(ENDPOINT, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: key,
      });
      if (!resp.ok) throw new Error("HTTP " + resp.status);
      renderAdvice(await resp.json());
    } catch (err) {
      panel.innerHTML = `<div style="color:#ffa657">未连接到本地辅助服务 (${ENDPOINT}): ${err.message}</div>`;
    }
  }

  setInterval(tick, POLL_MS);
  tick();
})();
