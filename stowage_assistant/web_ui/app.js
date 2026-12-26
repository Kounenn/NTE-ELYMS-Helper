/* Frontend controller for Y2K Liquid-Chrome × 曳尔沐「旧梦终端」 v3.0 */

(() => {
  const $ = (id) => document.getElementById(id);

  let stateCache = null;
  let metaCache = null;
  let metaFilter = "ALL";
  let isBusy = false;
  let pinned = true;
  let voiceEnabled = localStorage.getItem("elyms_voice_enabled") !== "0";
  let showLinkOverlay = localStorage.getItem("elyms_show_links") !== "0";
  let toastTimer = null;
  let voiceWaveTimer = null;
  let activeDialogCancel = null;
  let splashStarted = false;
  let splashDismissed = false;

  const QUALITY_CN = { WHITE: "白", GREEN: "绿", BLUE: "蓝", PURPLE: "紫", ORANGE: "橙" };
  const JP_GREETING_LINE = "「うん、起きた？ もしもし、聞こえてる？」· 醒了吗？听得到吗？";

  function api() {
    return window.pywebview && window.pywebview.api ? window.pywebview.api : null;
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function showToast(text, duration = 1800) {
    const t = $("toast");
    t.textContent = text;
    t.classList.remove("hidden");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => t.classList.add("hidden"), duration);
  }

  function startIntro() {
    if (splashStarted || splashDismissed) return;
    splashStarted = true;
    const el = $("splash-overlay");
    if (el) el.classList.add("playing");
    if (voiceEnabled) {
      playGreetingVoice(false);
    }
    // Brief ~1.05s intro once window is visibly painted (click anywhere / ESC to skip immediately)
    setTimeout(dismissSplash, 1050);
  }

  function dismissSplash() {
    if (splashDismissed) return;
    splashDismissed = true;
    const el = $("splash-overlay");
    if (!el) return;
    el.classList.add("done");
    setTimeout(() => el.classList.add("hidden"), 280);
  }

  function triggerVoiceAnimation() {
    const wave = $("badge-wave");
    if (!wave) return;
    if (voiceWaveTimer) clearTimeout(voiceWaveTimer);
    wave.classList.remove("speaking");
    void wave.offsetWidth;
    wave.classList.add("speaking");
    $("elyms-quote").textContent = JP_GREETING_LINE;
    voiceWaveTimer = setTimeout(() => wave.classList.remove("speaking"), 3200);
  }

  async function playGreetingVoice(force = false) {
    if (!force && !voiceEnabled) return;
    const a = api();
    if (!a) return;
    triggerVoiceAnimation();
    try {
      await a.play_greeting();
    } catch (_e) {}
  }

  function updateVoiceButtonUI() {
    const btn = $("btn-voice");
    btn.classList.toggle("active", voiceEnabled);
    btn.setAttribute("aria-pressed", String(voiceEnabled));
    btn.textContent = voiceEnabled ? "🔊 语音" : "🔇 静音";
  }

  function appendLog(msg, ts) {
    const box = $("log-box");
    const line = document.createElement("div");
    let cls = "log-line";
    if (msg.includes("[完成]") || msg.includes("标定完成") || msg.includes("成功") || msg.includes("200")) {
      cls += " ok";
    } else if (msg.includes("[安全暂停]") || msg.includes("[!]") || msg.includes("暂停") || msg.includes("警告")) {
      cls += " warn";
    } else if (msg.includes("失败") || msg.includes("异常") || msg.includes("中止") || msg.includes("未提权") || msg.includes("404") || msg.includes("504")) {
      cls += " err";
    }
    line.className = cls;
    const t = ts || new Date().toTimeString().slice(0, 8);
    line.innerHTML = `<span class="ts">[${escapeHtml(t)}]</span>${escapeHtml(msg)}`;
    box.appendChild(line);
    while (box.children.length > 140) {
      box.removeChild(box.firstChild);
    }
    box.scrollTop = box.scrollHeight;
  }

  function setBusy(busy, modeLabel) {
    isBusy = !!busy;
    $("btn-calc").disabled = isBusy;
    $("btn-autoplay").disabled = isBusy;
    $("btn-loop").disabled = isBusy;
    $("btn-refresh").disabled = isBusy;
    $("btn-autoplay").querySelector(".gel-label").textContent =
      isBusy && modeLabel === "single" ? "代操中..." : "⚡ 单次代操";
    $("btn-loop").querySelector(".gel-label").textContent =
      isBusy && modeLabel === "loop" ? "刷买循环中..." : "✦ 自动刷买循环";
  }

  function showDialog(title, body, buttons) {
    return new Promise((resolve) => {
      const modal = $("dialog-modal");
      $("dlg-title").textContent = title;
      $("dlg-body").textContent = body;
      const acts = $("dlg-actions");
      acts.innerHTML = "";
      const finish = (val) => {
        activeDialogCancel = null;
        modal.classList.add("hidden");
        resolve(val);
      };
      activeDialogCancel = () => finish(buttons.length ? buttons[0].value : false);
      buttons.forEach((b) => {
        const btn = document.createElement("button");
        btn.className = b.cls || "sub-gel";
        btn.style.padding = "0 16px";
        btn.textContent = b.label;
        btn.onclick = () => finish(b.value);
        acts.appendChild(btn);
      });
      modal.classList.remove("hidden");
      const lastBtn = acts.lastElementChild;
      if (lastBtn) lastBtn.focus();
    });
  }

  function renderTelemetry(st) {
    let lvl = 0;
    if (st.admin_ok) lvl += 1;
    if (st.window_found) lvl += 1;
    if (st.cap_running && st.udp_packets > 0) lvl += 1;
    const meter = $("signal-meter");
    meter.className = `signal-meter lvl-${Math.max(1, lvl)}`;
    const sigNames = { 0: "弱信号", 1: "弱信号", 2: "中等信号", 3: "强信号" };
    $("signal-label").textContent = sigNames[lvl] || "弱信号";

    const httpBadge = $("http-status");
    if (!st.window_found) {
      httpBadge.textContent = "404 遥望一座孤岛";
      httpBadge.className = "http-badge warn";
    } else if (!st.admin_ok) {
      httpBadge.textContent = "403 权限不足";
      httpBadge.className = "http-badge err";
    } else if (st.shop_events > 0) {
      httpBadge.textContent = "200 后台连线";
      httpBadge.className = "http-badge";
    } else {
      httpBadge.textContent = "200 节点彼此相连";
      httpBadge.className = "http-badge";
    }

    const pAdmin = $("pill-admin");
    pAdmin.className = `drop-pill ${st.admin_ok ? "ok" : "err"}`;
    pAdmin.innerHTML = `<i class="dot"></i>${st.admin_ok ? "管理员直控" : "未提权!"}`;

    const pWin = $("pill-win");
    pWin.className = `drop-pill ${st.window_found ? "cyan" : "warn"}`;
    pWin.innerHTML = `<i class="dot"></i>${st.window_found ? escapeHtml(st.window_label) : "未见《异环》"}`;

    const pCap = $("pill-cap");
    const capCls = !st.cap_running ? "err" : st.udp_packets > 0 ? "ok" : "warn";
    pCap.className = `drop-pill ${capCls}`;
    const portTag = st.ports && st.ports.length ? `:${st.ports[0]}` : "";
    pCap.innerHTML = `<i class="dot"></i>${st.cap_running ? `UDP ${st.udp_packets} · 店${st.shop_events}${portTag}` : "抓包停止"}`;

    if (st.quote && !$("badge-wave").classList.contains("speaking")) {
      $("elyms-quote").textContent = st.quote;
    }
  }

  function renderShop(offers, freeCount, rec) {
    const container = $("shop-slots");
    const freeBadge = $("free-badge");
    if (freeCount > 0) {
      freeBadge.textContent = (rec && rec.free_pick_text) ? rec.free_pick_text : `免费自选 ×${freeCount}`;
      freeBadge.classList.remove("hidden");
    } else {
      freeBadge.classList.add("hidden");
    }

    const buySet = new Set((rec && rec.buy_slots) || []);
    const mergeSet = new Set((rec && rec.merge_slots) || []);
    const lockArr = (rec && rec.lock_slots) || [];
    const lockSet = new Set(lockArr);

    const lockBtn = $("btn-lock-slots");
    if (lockBtn) {
      if (lockArr.length > 0) {
        lockBtn.textContent = `🔒 锁槽 #${lockArr.join(",#")}`;
        lockBtn.title = (rec && rec.lock_reason) || "一键点击锁定推荐商店槽位";
        lockBtn.classList.remove("hidden");
      } else {
        lockBtn.classList.add("hidden");
      }
    }

    const bySlot = {};
    (offers || []).forEach((o) => { bySlot[o.slot] = o; });
    container.innerHTML = "";
    for (let i = 0; i < 4; i++) {
      const o = bySlot[i];
      const div = document.createElement("div");
      if (!o) {
        div.className = "shop-slot empty";
        div.innerHTML = `<div class="slot-top"><span>#${i}</span><span>--</span></div><div class="slot-name">等待同步</div>`;
      } else {
        const qCls = `q-${o.quality}`;
        const isBuy = !o.sold && buySet.has(i);
        const isMerge = !o.sold && mergeSet.has(i);
        const isLock = !o.sold && lockSet.has(i);
        let recCls = "";
        if (isMerge && isBuy) recCls = " rec-merge";
        else if (isBuy) recCls = " rec-buy";
        else if (isLock) recCls = " rec-lock";
        else if (isMerge) recCls = " rec-merge";

        const tags = [];
        if (isMerge) tags.push('<span class="slot-tag merge">⬆合</span>');
        if (isBuy) tags.push('<span class="slot-tag buy">★买</span>');
        if (isLock) tags.push('<span class="slot-tag lock">🔒锁</span>');

        div.className = `shop-slot ${qCls}${o.sold ? " sold" : ""}${recCls}`;
        div.title = `${o.item_id} ${o.name} (${QUALITY_CN[o.quality] || o.quality}) ${o.sold ? "[已购]" : o.cost + "G"}`;
        div.innerHTML = `
          <div class="slot-top">
            <span>#${i} ${escapeHtml(o.item_id)}</span>
            <span>${o.sold ? "已购" : o.cost + "G"}</span>
          </div>
          <div class="slot-name">${escapeHtml(o.name)}</div>
          <div class="slot-badges">${tags.length ? tags.join("") : `<span class="slot-meta">${escapeHtml(QUALITY_CN[o.quality] || "")}</span>`}</div>
        `;
      }
      container.appendChild(div);
    }
  }

  function renderLinksOverlay(links) {
    const svg = $("lattice-links");
    if (!svg) return;
    svg.classList.toggle("hidden", !showLinkOverlay);
    if (!links || !links.length) {
      svg.innerHTML = "";
      return;
    }
    const defs = `
      <defs>
        <marker id="arr-cyan" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#7ef9ff" />
        </marker>
        <marker id="arr-holo" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="5.5" markerHeight="5.5" orient="auto-start-reverse">
          <path d="M 1 1.5 L 8.5 5 L 1 8.5 z" fill="#ff9cf8" />
        </marker>
      </defs>`;
    const lines = links.map((lk) => {
      const dx = lk.x2 - lk.x1;
      const dy = lk.y2 - lk.y1;
      const dist = Math.hypot(dx, dy) || 1;
      const trim = Math.min(20, dist * 0.24);
      const ux = dx / dist;
      const uy = dy / dist;
      const x1 = (lk.x1 + ux * trim).toFixed(1);
      const y1 = (lk.y1 + uy * trim).toFixed(1);
      const x2 = (lk.x2 - ux * trim).toFixed(1);
      const y2 = (lk.y2 - uy * trim).toFixed(1);
      if (lk.mutual) {
        return `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#ff9cf8" stroke-width="3.6" stroke-opacity="0.88" stroke-linecap="round" marker-start="url(#arr-holo)" marker-end="url(#arr-holo)" />`;
      }
      return `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#7ef9ff" stroke-width="2.4" stroke-opacity="0.78" stroke-dasharray="7 4" stroke-linecap="round" marker-end="url(#arr-cyan)" />`;
    });
    svg.innerHTML = defs + lines.join("");
  }

  function renderBoard(boardData, whItems) {
    const grid = $("lattice-grid");
    if (!boardData) return;
    const rowsU = boardData.rows || 3;
    const colsU = boardData.cols || 5;
    $("board-dim-badge").textContent = `${rowsU}×${colsU}`;

    const cellMap = {};
    (boardData.cells || []).forEach((c) => { cellMap[`${c.r},${c.c}`] = c; });

    grid.innerHTML = "";
    for (let r = 0; r < 5; r++) {
      for (let c = 0; c < 7; c++) {
        const unlocked = r < rowsU && c < colsU;
        const item = cellMap[`${r},${c}`];
        const el = document.createElement("div");
        if (!unlocked) {
          el.className = "cell locked";
        } else if (item) {
          el.className = `cell occupied q-${item.quality}`;
          el.title = `${item.item_id} ${item.name} [${QUALITY_CN[item.quality] || ""}] 锚点(${item.anchor_x},${item.anchor_y}) 旋转${item.rotation}`;
          if (item.is_label_cell) {
            const rot = item.rotation ? `↻${item.rotation}` : "";
            el.innerHTML = `<span class="cell-id">${escapeHtml(item.item_id)}${rot}</span><span class="cell-name">${escapeHtml(item.short_name)}</span>`;
          } else {
            el.innerHTML = `<span class="cell-sub">${escapeHtml(item.item_id)}</span>`;
          }
        } else {
          el.className = "cell";
        }
        grid.appendChild(el);
      }
    }
    renderLinksOverlay(boardData.links || []);

    // Warehouse strip
    const whStrip = $("warehouse-strip");
    const whChips = $("wh-chips");
    if (whItems && whItems.length > 0) {
      whChips.innerHTML = whItems
        .map((w) => `<span class="meta-chip q-${escapeHtml(w.quality)}">${escapeHtml(w.item_id)} ${escapeHtml(w.name)}(${escapeHtml(QUALITY_CN[w.quality] || "")})</span>`)
        .join("");
      whStrip.classList.remove("hidden");
    } else {
      whStrip.classList.add("hidden");
    }
  }

  function renderRec(rec) {
    if (!rec) return;
    $("strat-pill").textContent = rec.strategy || "动态·最优";
    const pve = $("pve-pill");
    const wr = Number(rec.pve_min_wr || 0);
    pve.className = `pve-pill ${wr >= 1.15 ? "safe" : "risk"}`;
    pve.textContent = wr >= 1.15 ? `PVE稳 ${wr.toFixed(2)}x` : `PVE险 ${wr.toFixed(2)}x`;
    const delta = rec.score_delta >= 0 ? `+${rec.score_delta.toFixed(0)}` : rec.score_delta.toFixed(0);
    $("rec-metrics").textContent = `分 ${rec.baseline_score.toFixed(0)}→${rec.board_score.toFixed(0)}(${delta}) · 剩${rec.gold_left}G · ${rec.refresh_tag}`;
    const lockPart = rec.lock_reason ? ` · ${rec.lock_reason}` : "";
    $("rec-buy-line").textContent = `推荐：买[${rec.buy_text || "不买"}]${rec.merges_text ? " · 合" + rec.merges_text : ""}${lockPart} · ${rec.refresh_reason}`;

    const cStats = $("combat-stats");
    if (cStats && typeof rec.eff_dps === "number") {
      const tCls = rec.trait_active ? "trait-ok" : "trait-miss";
      const mutTxt = rec.mutual_links > 0 ? `(互连${rec.mutual_links})` : "";
      cStats.innerHTML = `<span class="${tCls}">${escapeHtml(rec.trait_desc || "")}</span> · DPS ${Math.round(rec.eff_dps)} · 有效HP ${Math.round(rec.eff_hp)} · 有效连线 ${rec.useful_links || 0}${mutTxt}`;
    }
  }

  function populateSelect(sel, options, selectedValue) {
    sel.innerHTML = "";
    options.forEach((opt) => {
      const o = document.createElement("option");
      o.value = opt.value;
      o.textContent = opt.label;
      if (opt.value === selectedValue) o.selected = true;
      sel.appendChild(o);
    });
  }

  function applyState(st, isFullInit = false) {
    stateCache = st;
    if (isFullInit) {
      populateSelect($("sel-monster"), st.monster_options, st.monster);
      populateSelect($("sel-preset"), st.preset_options, st.preset_value);
      populateSelect($("sel-economy"), st.economy_options, st.economy_mode);
    } else {
      if ($("sel-monster").value !== st.monster) {
        $("sel-monster").value = st.monster;
        populateSelect($("sel-preset"), st.preset_options, st.preset_value);
      }
      if (st.preset_options_changed) {
        populateSelect($("sel-preset"), st.preset_options, st.preset_value);
      }
    }

    if (document.activeElement !== $("inp-round")) $("inp-round").value = st.round;
    if (document.activeElement !== $("inp-gold")) $("inp-gold").value = st.gold;
    if (document.activeElement !== $("inp-refresh")) $("inp-refresh").value = st.refresh_count;
    if (document.activeElement !== $("inp-board")) $("inp-board").value = st.board_text;
    if (document.activeElement !== $("inp-shop")) $("inp-shop").value = st.shop_text;

    const boardCnt = st.board_count || 0;
    const whCnt = (st.warehouse_items || []).length;
    $("drawer-summary").textContent = whCnt > 0 ? `背包 ${boardCnt}件 · 仓库 ${whCnt}件` : `背包 ${boardCnt}件`;

    renderTelemetry(st);
    renderShop(st.shop_offers, st.free_count, st.rec_view);
    renderBoard(st.board_view, st.warehouse_items);
    if (st.rec_view) renderRec(st.rec_view);
    if (typeof st.busy === "boolean") setBusy(st.busy, st.busy_mode || "");
  }

  function collectInputs() {
    return {
      monster: $("sel-monster").value,
      round: parseInt($("inp-round").value || "1", 10),
      gold: parseInt($("inp-gold").value || "0", 10),
      refresh_count: parseInt($("inp-refresh").value || "0", 10),
      preset_value: $("sel-preset").value,
      economy_mode: $("sel-economy").value,
      board_text: $("inp-board").value,
      shop_text: $("inp-shop").value,
      auto_refresh: $("chk-auto-ref").checked,
    };
  }

  function renderMetaList() {
    const list = $("meta-list");
    if (!metaCache) return;
    const rows = metaFilter === "ALL" ? metaCache : metaCache.filter((r) => r.monster_id === metaFilter);
    list.innerHTML = "";
    rows.forEach((r) => {
      const card = document.createElement("div");
      card.className = "meta-item";
      const chips = (r.placements || [])
        .map((it) => `<span class="meta-chip q-${escapeHtml(it.quality)}">${escapeHtml(it.item_id)}(${escapeHtml(it.quality_cn || "")})</span>`)
        .join("");
      card.innerHTML = `
        <div class="meta-item-head">
          <span class="meta-rank-title">#${r.rank} [${escapeHtml(r.monster_name)}] ${escapeHtml(r.name)}</span>
          <button class="micro-gel apply-meta-btn" data-monster="${escapeHtml(r.monster_id)}" data-cores="${escapeHtml((r.core_items || []).join(","))}">套用目标</button>
        </div>
        <div class="meta-stats">
          <span>PVP ${r.meta_wins}/${r.meta_total} (${Number(r.meta_avg_win_ratio || 0).toFixed(2)}x)</span>
          <span>PVE ${r.pve_wins}/${r.pve_total} (${Number(r.pve_avg_win_ratio || 0).toFixed(2)}x)</span>
          <span>预算 ${r.budget_used}G · ${(r.placements || []).length}件</span>
        </div>
        <div class="meta-chips">${chips}</div>
      `;
      list.appendChild(card);
    });

    list.querySelectorAll(".apply-meta-btn").forEach((btn) => {
      btn.onclick = async () => {
        const a = api();
        if (!a) return;
        const st = await a.apply_meta_target(btn.dataset.monster, btn.dataset.cores);
        if (st) applyState(st, false);
        $("meta-modal").classList.add("hidden");
        showToast("已套用榜单目标流派");
      };
    });
  }

  window.__ELYMS_PUSH__ = {
    state(st) { applyState(st, false); },
    log(msg, ts) { appendLog(msg, ts); },
    telemetry(st) { renderTelemetry(st); },
    startIntro() { startIntro(); },
  };

  async function initApp() {
    const a = api();
    if (!a) return;
    const init = await a.get_initial_state();
    if (init) {
      applyState(init, true);
      (init.logs || []).forEach((item) => appendLog(item.msg, item.ts));
    }
    // Trigger intro after two animation frames so WebView2 has visibly painted!
    requestAnimationFrame(() => requestAnimationFrame(() => {
      setTimeout(startIntro, 180);
    }));
  }

  function bindEvents() {
    updateVoiceButtonUI();
    $("splash-overlay").onclick = dismissSplash;

    $("btn-elyms-badge").onclick = () => {
      playGreetingVoice(true);
      showToast("曳尔沐：うん、起きた？ もしもし、聞こえてる？");
    };

    $("btn-voice").onclick = () => {
      voiceEnabled = !voiceEnabled;
      localStorage.setItem("elyms_voice_enabled", voiceEnabled ? "1" : "0");
      updateVoiceButtonUI();
      showToast(voiceEnabled ? "已开启启动日文语音问候" : "已静音启动语音（点头像仍可播放）");
    };

    $("btn-pin").onclick = async () => {
      pinned = !pinned;
      $("btn-pin").classList.toggle("active", pinned);
      $("btn-pin").setAttribute("aria-pressed", String(pinned));
      const a = api(); if (a) await a.set_on_top(pinned);
      showToast(pinned ? "窗口已置顶" : "已取消窗口置顶");
    };
    $("btn-min").onclick = async () => { const a = api(); if (a) await a.minimize_window(); };
    $("btn-close").onclick = async () => { const a = api(); if (a) await a.close_window(); };

    // Collapsible manual override drawer
    $("btn-toggle-manual").onclick = () => {
      const dr = $("manual-drawer");
      const open = dr.classList.toggle("hidden") === false;
      $("btn-toggle-manual").setAttribute("aria-expanded", String(open));
    };

    // Round stepper buttons
    async function stepRound(delta) {
      const inp = $("inp-round");
      const nxt = Math.max(1, Math.min(12, parseInt(inp.value || "1", 10) + delta));
      inp.value = String(nxt);
      const a = api(); if (!a) return;
      const st = await a.update_config(collectInputs());
      if (st) applyState(st, false);
    }
    $("btn-rnd-dec").onclick = () => stepRound(-1);
    $("btn-rnd-inc").onclick = () => stepRound(1);

    $("sel-monster").onchange = async () => {
      const a = api(); if (!a) return;
      const st = await a.change_monster($("sel-monster").value);
      if (st) applyState(st, false);
    };
    $("inp-round").onchange = async () => {
      const a = api(); if (!a) return;
      const st = await a.update_config(collectInputs());
      if (st) applyState(st, false);
    };
    $("sel-economy").onchange = async () => {
      const a = api(); if (!a) return;
      await a.compute_recommendation(collectInputs(), true);
    };
    $("sel-preset").onchange = async () => {
      const a = api(); if (!a) return;
      await a.compute_recommendation(collectInputs(), true);
    };
    $("btn-reset-board").onclick = async () => {
      const a = api(); if (!a) return;
      const st = await a.reset_birth_board(collectInputs());
      if (st) applyState(st, false);
      showToast("已重置为初始背包");
    };

    $("btn-calc").onclick = async () => {
      const a = api(); if (!a) return;
      await a.compute_recommendation(collectInputs(), false);
    };

    function updateLinkToggleUI() {
      const btn = $("btn-toggle-links");
      if (!btn) return;
      btn.classList.toggle("active", showLinkOverlay);
      btn.setAttribute("aria-pressed", String(showLinkOverlay));
      btn.textContent = showLinkOverlay ? "连线图 ✓" : "连线图";
      const svg = $("lattice-links");
      if (svg) svg.classList.toggle("hidden", !showLinkOverlay);
    }
    updateLinkToggleUI();
    $("btn-toggle-links").onclick = () => {
      showLinkOverlay = !showLinkOverlay;
      localStorage.setItem("elyms_show_links", showLinkOverlay ? "1" : "0");
      updateLinkToggleUI();
    };

    const scanBtn = $("btn-scan-board");
    if (scanBtn) {
      scanBtn.onclick = async () => {
        const a = api();
        if (!a || scanBtn.disabled) return;
        scanBtn.disabled = true;
        scanBtn.textContent = "识图中…";
        try {
          const res = await a.scan_board_visual();
          if (res && res.ok) {
            showToast(`已识图同步：背包 ${res.board_count} 件 / 仓库 ${res.wh_count} 件`, 2200);
          } else if (res && res.error) {
            showToast(res.error, 2800);
          }
        } finally {
          scanBtn.disabled = false;
          scanBtn.textContent = "👁 识图读盘";
        }
      };
    }

    $("btn-lock-slots").onclick = async () => {
      const a = api();
      const slots = (stateCache && stateCache.rec_view && stateCache.rec_view.lock_slots) || [];
      if (!a || !slots.length) return;
      const res = await a.lock_recommended_slots(slots);
      if (res && res.ok) {
        showToast(`已锁定商店槽位 #${slots.join(", #")}`);
      } else if (res && res.error) {
        showToast(res.error, 2600);
      }
    };

    $("btn-autoplay").onclick = async () => {
      const a = api(); if (!a) return;
      const res = await a.start_single_autoplay(collectInputs(), false, false);
      if (res && res.need_refresh_confirm) {
        const btns = [{ label: "取消", value: "cancel", cls: "sub-gel" }];
        if (res.can_rearrange_only) {
          btns.push({ label: "仅重排当前盘面", value: "rearrange", cls: "sub-gel amber" });
        }
        btns.push({ label: "刷新并代操", value: "refresh", cls: "gel-btn gel-electric" });
        const choice = await showDialog(
          "尚未抓到当前商店数据包",
          "当前这页商店尚未被捕获。\n可选择不花钱直接重排优化现有背包，或自动点击游戏内【刷新】获取新商店并执行代操：",
          btns
        );
        if (choice === "refresh") await a.start_single_autoplay(collectInputs(), true, false);
        else if (choice === "rearrange") await a.start_single_autoplay(collectInputs(), false, true);
      } else if (res && res.error) {
        await showDialog("无法执行代操", res.error, [{ label: "知道了", value: true, cls: "sub-gel" }]);
      }
    };

    $("btn-loop").onclick = async () => {
      const a = api(); if (!a) return;
      const res = await a.start_auto_loop(collectInputs(), false);
      if (res && res.need_refresh_confirm) {
        const go = await showDialog(
          "尚未抓到当前商店数据包",
          `当前经济策略：【${$("sel-economy").selectedOptions[0].textContent}】\n\n是否先自动点击一次游戏内【刷新】获取新商店，并直接启动自动刷买循环？`,
          [
            { label: "取消", value: false, cls: "sub-gel" },
            { label: "刷新并启动循环", value: true, cls: "gel-btn gel-holo" },
          ]
        );
        if (go) await a.start_auto_loop(collectInputs(), true);
      } else if (res && res.error) {
        await showDialog("无法启动自动刷买循环", res.error, [{ label: "知道了", value: true, cls: "sub-gel" }]);
      }
    };

    $("btn-stop").onclick = async () => {
      const a = api(); if (a) await a.stop_action();
      showToast("已发送停止信号");
    };

    $("btn-refresh").onclick = async () => {
      const a = api(); if (a) await a.click_refresh_sync(collectInputs());
    };

    $("btn-next").onclick = async () => {
      const a = api(); if (!a) return;
      const choice = await showDialog(
        "开战 / 切换下一回合",
        "选择是否同时点击游戏内【开始战斗】按钮，并将旧梦终端切换至下一回合：",
        [
          { label: "取消", value: "cancel", cls: "sub-gel" },
          { label: "仅切下回合", value: "next_only", cls: "sub-gel" },
          { label: "开战并切下回合", value: "click_and_next", cls: "gel-btn gel-electric" },
        ]
      );
      if (choice === "cancel") return;
      const st = await a.next_round(collectInputs(), choice === "click_and_next");
      if (st) applyState(st, false);
    };

    $("btn-calib").onclick = async () => {
      const a = api(); if (!a) return;
      const res = await a.calibrate_resolution();
      if (res && res.ok) {
        await showDialog("分辨率标定成功", res.detail, [{ label: "太棒了", value: true, cls: "sub-gel" }]);
      } else if (res && res.error) {
        await showDialog("标定失败", res.error, [{ label: "知道了", value: true, cls: "sub-gel" }]);
      }
    };

    $("btn-meta").onclick = async () => {
      const a = api(); if (!a) return;
      if (!metaCache) {
        metaCache = await a.get_meta_rankings();
      }
      renderMetaList();
      $("meta-modal").classList.remove("hidden");
    };

    $("btn-close-meta").onclick = () => $("meta-modal").classList.add("hidden");
    $("meta-modal").onclick = (e) => {
      if (e.target === $("meta-modal")) $("meta-modal").classList.add("hidden");
    };

    $("meta-tabs").querySelectorAll(".tab-pill").forEach((tab) => {
      tab.onclick = () => {
        metaFilter = tab.dataset.monster;
        $("meta-tabs").querySelectorAll(".tab-pill").forEach((t) => t.classList.toggle("active", t === tab));
        renderMetaList();
      };
    });

    $("btn-copy-log").onclick = async () => {
      const txt = $("log-box").innerText || "";
      try {
        await navigator.clipboard.writeText(txt);
        showToast("已复制终端日志到剪贴板");
      } catch (_e) {
        showToast("日志复制失败");
      }
    };

    $("btn-clear-log").onclick = () => { $("log-box").innerHTML = ""; };

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        if (!splashDismissed) {
          dismissSplash();
        } else if (!$("dialog-modal").classList.contains("hidden") && activeDialogCancel) {
          activeDialogCancel();
        } else if (!$("meta-modal").classList.contains("hidden")) {
          $("meta-modal").classList.add("hidden");
        } else {
          const a = api(); if (a) a.stop_action();
        }
      }
    });
  }

  bindEvents();
  window.addEventListener("pywebviewready", initApp);
  setTimeout(() => { if (!stateCache && api()) initApp(); }, 250);
  // Safety guarantee: splash never sticks
  setTimeout(startIntro, 900);
  setTimeout(dismissSplash, 2600);
})();
