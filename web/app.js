(() => {
  "use strict";

  const state = {
    data: null,
    lastVirtualSig: "",
    ws: null,
    wsReady: false,
    calcExpr: "0",
    pointerDown: false,
    toastTimer: null,
    editingNoteId: null,
    frameChain: Promise.resolve(),
    readerData: null,
    readerLoading: false,
    showBmForm: false,
    lastWheelTs: 0,
  };

  const $ = (id) => document.getElementById(id);

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function safeUrl(raw, allowMedia = false) {
    const s = String(raw || "").trim();
    if (!s) return "";
    if (allowMedia && s.startsWith("/media/") && !s.includes("..")) return s;
    if (/^https?:\/\//i.test(s)) return s;
    return "";
  }

  function showToast(text) {
    const el = $("phone-toast");
    el.textContent = text;
    el.classList.remove("hidden");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => el.classList.add("hidden"), 2800);
  }

  async function api(path, method = "GET", body = null) {
    const opts = { method, headers: {} };
    if (body !== null) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok && data.error) {
      showToast(data.error);
    }
    return { ok: resp.ok, data };
  }

  async function uploadBinary(path, file) {
    const resp = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/octet-stream" },
      body: file,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok && data.error) showToast(data.error);
    return { ok: resp.ok, data };
  }

  function fmtTime(ts) {
    const d = ts ? new Date(ts * 1000) : new Date();
    return d.toTimeString().slice(0, 5);
  }

  // CSP-safe recursive-descent math evaluator
  function evalMathExpr(expr) {
    const tokens = expr.match(/\d+(?:\.\d+)?|[+\-*/()]/g);
    if (!tokens || tokens.join("") !== expr.replace(/\s+/g, "")) {
      throw new Error("Invalid expression");
    }
    let pos = 0;
    function peek() { return tokens[pos]; }
    function next() { return tokens[pos++]; }
    function parseExpr() {
      let left = parseTerm();
      while (peek() === "+" || peek() === "-") {
        const op = next();
        const right = parseTerm();
        left = op === "+" ? left + right : left - right;
      }
      return left;
    }
    function parseTerm() {
      let left = parseFactor();
      while (peek() === "*" || peek() === "/") {
        const op = next();
        const right = parseFactor();
        if (op === "/" && right === 0) throw new Error("Div0");
        left = op === "*" ? left * right : left / right;
      }
      return left;
    }
    function parseFactor() {
      if (peek() === "-") { next(); return -parseFactor(); }
      if (peek() === "+") { next(); return parseFactor(); }
      if (peek() === "(") {
        next();
        const val = parseExpr();
        if (next() !== ")") throw new Error("Paren");
        return val;
      }
      const tok = next();
      if (tok === undefined || Number.isNaN(Number(tok))) throw new Error("Num");
      return Number(tok);
    }
    const result = parseExpr();
    if (pos !== tokens.length || !Number.isFinite(result)) throw new Error("EOF");
    return String(Number(result.toPrecision(12)));
  }

  function iconSvg(kind) {
    const map = {
      android: '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="9" width="14" height="10" rx="3"/><path d="M8 9a4 4 0 0 1 8 0M7 5l2 2M17 5l-2 2"/></svg>',
      globe: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>',
      play: '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor"><path d="M8 5v14l11-7z"/></svg>',
      note: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 3h12v18H6zM9 8h6M9 12h6M9 16h4"/></svg>',
      chat: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M4 5h16v11H8l-4 4z"/></svg>',
      image: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9.5" r="1.5"/><path d="M21 16l-5-5-6 6-2-2-5 5"/></svg>',
      grid: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>',
      clock: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>',
      calc: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="3" width="14" height="18" rx="2"/><path d="M8 7h8M8 12h2M14 12h2M8 16h2M14 16h2"/></svg>',
      gear: '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M2 12h3M19 12h3M4.9 19.1L7 17M17 7l2.1-2.1"/></svg>',
    };
    return map[kind] || map.grid;
  }

  // -- WebSocket + Strictly Ordered Binary Screen Frame Decoder --
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.binaryType = "arraybuffer";
    state.ws = ws;

    ws.onopen = () => {
      state.wsReady = true;
      const badge = $("ws-badge");
      badge.textContent = "实时同步";
      badge.className = "tag ok";
      ws.send(JSON.stringify({ type: "request_full_frame" }));
    };

    ws.onclose = () => {
      state.wsReady = false;
      const badge = $("ws-badge");
      badge.textContent = "重连中...";
      badge.className = "tag err";
      setTimeout(connectWS, 2000);
    };

    ws.onmessage = (ev) => {
      if (typeof ev.data === "string") {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.type === "state" && msg.payload && msg.payload.state) {
            applyState(msg.payload.state);
          } else if (msg.type === "toast" && msg.payload) {
            showToast(msg.payload.text);
          }
        } catch (_e) {}
      } else if (ev.data instanceof ArrayBuffer) {
        // CRITICAL: serialize async DecompressionStream frames so dirty rects NEVER paint out of order!
        const frameBuf = ev.data;
        state.frameChain = state.frameChain
          .then(() => handleBinaryFrame(frameBuf))
          .catch(() => {});
      }
    };
  }

  async function handleBinaryFrame(buf) {
    if (buf.byteLength < 16) return;
    const view = new DataView(buf);
    if (view.getUint8(0) !== 77 || view.getUint8(1) !== 68) return; // "MD"
    const pktType = view.getUint8(2);
    const fbW = view.getUint16(4);
    const fbH = view.getUint16(6);
    const rx = view.getUint16(8);
    const ry = view.getUint16(10);
    const rw = view.getUint16(12);
    const rh = view.getUint16(14);
    const payload = buf.slice(16);

    const canvas = $("android-canvas");
    if (fbW > 0 && fbH > 0 && (canvas.width !== fbW || canvas.height !== fbH)) {
      canvas.width = fbW;
      canvas.height = fbH;
    }
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    if (pktType === 1 && rw > 0 && rh > 0 && typeof DecompressionStream !== "undefined") {
      const ds = new DecompressionStream("deflate");
      const rawBuf = await new Response(new Blob([payload]).stream().pipeThrough(ds)).arrayBuffer();
      const pixels = new Uint8ClampedArray(rawBuf);
      if (pixels.length >= rw * rh * 4) {
        for (let i = 3; i < pixels.length; i += 4) pixels[i] = 255;
        const img = new ImageData(pixels.subarray(0, rw * rh * 4), rw, rh);
        ctx.putImageData(img, rx, ry);
      }
    } else if (pktType === 2) {
      const blob = new Blob([payload], { type: "image/png" });
      const bmp = await createImageBitmap(blob);
      if (canvas.width !== bmp.width || canvas.height !== bmp.height) {
        canvas.width = bmp.width;
        canvas.height = bmp.height;
      }
      ctx.drawImage(bmp, 0, 0);
      bmp.close();
    }
  }

  function applyTelemetry(t) {
    if (!t) return;
    $("m-total-rss").textContent = `${t.total_rss_mb ?? 0} MB`;
    $("m-rss-break").textContent = `守护 ${t.daemon_rss_mb ?? 0}M · 安卓 ${t.guest_rss_mb ?? 0}M`;
    const disk = t.disk || {};
    $("m-disk-total").textContent = `${disk.total_mb ?? 0} MB`;
    $("m-disk-break").textContent = `镜像 ${disk.images_mb ?? 0}M · 数据 ${disk.data_mb ?? 0}M`;
    if (t.engine_state) {
      $("m-engine-state").textContent = String(t.engine_state).toUpperCase();
      $("m-engine-idle").textContent =
        t.engine_state === "running"
          ? `闲置 ${t.engine_idle_sec}s / ${t.engine_idle_freeze_sec}s 自动冻结`
          : t.engine_state === "frozen"
          ? `已冻结 (累计 ${t.engine_freeze_count} 次) · 0% CPU`
          : "未唤醒 (0% CPU)";
    }
    const heroStats = $("hero-stats");
    if (heroStats) {
      heroStats.textContent = `${t.total_rss_mb ?? 0}MB RAM · ${disk.total_mb ?? 0}MB`;
    }
    if (state.data && t.state_rev && t.state_rev !== state.data.state_rev) {
      api("/api/state").then((r) => {
        if (r.ok) applyState(r.data);
      });
    }
  }

  function computeVirtualSig(d) {
    const app = d.active_app || "home";
    if (app === "home") {
      return `home|${d.unread_messages}|${(d.installed_apps || []).length}|${d.settings && d.settings.device_name}`;
    }
    if (app === "browser") {
      const rKey = state.readerData ? state.readerData.url : state.readerLoading ? "loading" : "iframe";
      return `browser|${d.browser_url}|${rKey}|${state.showBmForm}|${(d.bookmarks || []).map((b) => b.id).join(",")}`;
    }
    if (app === "video") {
      return `video|${d.video_url}|${d.video_title}|${(d.media || []).map((m) => m.id).join(",")}`;
    }
    if (app === "notes") {
      return `notes|${state.editingNoteId}|${JSON.stringify(d.notes || [])}`;
    }
    if (app === "messages") {
      return `messages|${(d.messages || []).length}|${d.unread_messages}`;
    }
    if (app === "gallery") {
      return `gallery|${(d.media || []).map((m) => m.id).join(",")}`;
    }
    if (app === "apps") {
      return `apps|${(d.installed_apps || []).map((a) => a.pkg_id).join(",")}`;
    }
    if (app === "clock") {
      return `clock|${JSON.stringify(d.alarms || [])}`;
    }
    if (app === "calculator") {
      return "calculator";
    }
    if (app === "settings") {
      return `settings|${JSON.stringify(d.settings || {})}|${d.config && d.config.preferred_backend}|${d.config && d.config.vga_mode}|${d.config && d.config.disk_bus}`;
    }
    return app;
  }

  function applyState(data) {
    const prevApp = state.data ? state.data.active_app : null;
    if (state.data && data.browser_url !== state.data.browser_url) {
      state.readerData = null;
      state.readerLoading = false;
    }
    state.data = data;
    renderTopAndDeck(data);
    renderPhoneScreen(data, prevApp !== data.active_app);
  }

  function renderTopAndDeck(d) {
    const mode = d.mode || "virtual";
    $("btn-mode-virtual").classList.toggle("active", mode === "virtual");
    $("btn-mode-android").classList.toggle("active", mode === "android");

    const t = d.telemetry || {};
    const eng = d.engine || {};
    const caps = d.capabilities || {};

    $("sb-mode").textContent =
      mode === "android"
        ? `ANDROID · ${String(eng.state || "stopped").toUpperCase()}`
        : `VIRTUAL · ${Math.round(t.daemon_rss_mb || 0)}MB`;
    $("phone-screen").dataset.wallpaper = (d.settings && d.settings.wallpaper) || "aurora-night";

    applyTelemetry({
      ...t,
      engine_state: eng.state,
      engine_idle_sec: eng.idle_sec,
      engine_idle_freeze_sec: eng.idle_freeze_sec,
      engine_freeze_count: eng.freeze_count,
    });

    $("m-backend").textContent = eng.active_backend || caps.recommended_backend || "virtual";
    $("m-env-tag").textContent = `${caps.os_name || "?"} · ${caps.container_runtime || "host"}`;

    const selProf = $("select-profile");
    if (d.config && d.config.profile_name && selProf.value !== d.config.profile_name) {
      selProf.value = d.config.profile_name;
    }
    const adbInput = $("input-remote-adb");
    if (d.config && d.config.remote_adb_target && !adbInput.matches(":focus")) {
      adbInput.value = d.config.remote_adb_target;
    }

    const chips = [
      { label: caps.kvm_accessible ? "KVM 加速" : "无 KVM", cls: caps.kvm_accessible ? "yes" : "warn" },
      { label: caps.qemu_binary ? "QEMU 就绪" : "未装 QEMU", cls: caps.qemu_binary ? "yes" : "" },
      { label: caps.has_binder ? "Binder 支持" : "无 Binder", cls: caps.has_binder ? "yes" : "" },
      { label: caps.adb_binary ? "ADB 就绪" : "无 ADB", cls: caps.adb_binary ? "yes" : "" },
      caps.atl_binary ? { label: "ATL 实验支持", cls: "yes" } : null,
      { label: caps.unprivileged_userns ? "受限容器 (零特权)" : caps.container_runtime, cls: caps.unprivileged_userns ? "warn" : "" },
      caps.has_outbound_proxy ? { label: "代理/Sentinel", cls: "warn" } : null,
    ].filter(Boolean);
    $("probe-chips").innerHTML = chips
      .map((c) => `<span class="chip ${c.cls}">${esc(c.label)}</span>`)
      .join("");
    $("probe-notes").innerHTML = (caps.notes || []).map((n) => `<div>• ${esc(n)}</div>`).join("");

    const acts = d.activity || [];
    $("activity-list").innerHTML = acts.length
      ? acts
          .slice(0, 15)
          .map(
            (a) => `<div class="act-item">
              <span><span class="act-actor">[${esc(a.actor)}]</span> ${esc(a.action)} ${esc(a.detail)}</span>
              <span class="act-time">${fmtTime(a.created_at)}</span>
            </div>`
          )
          .join("")
      : '<div class="hint">暂无操作记录</div>';
  }

  function renderPhoneScreen(d, forceRender = false) {
    const isAndroid = d.mode === "android" || d.active_app === "android-engine";
    $("virtual-layer").classList.toggle("hidden", isAndroid);
    $("android-layer").classList.toggle("hidden", !isAndroid);

    if (isAndroid) {
      renderAndroidOverlay(d);
      if (state.wsReady && state.ws && d.engine && d.engine.state === "running") {
        state.ws.send(JSON.stringify({ type: "request_full_frame" }));
      }
      return;
    }

    const sig = computeVirtualSig(d);
    if (!forceRender && sig === state.lastVirtualSig) {
      return;
    }
    const root = $("virtual-layer");
    const activeEl = document.activeElement;
    const isTypingInVirtual =
      !forceRender &&
      activeEl &&
      root.contains(activeEl) &&
      ["INPUT", "TEXTAREA", "SELECT"].includes(activeEl.tagName);
    const savedId = isTypingInVirtual ? activeEl.id : null;
    const savedVal = isTypingInVirtual ? activeEl.value : null;

    state.lastVirtualSig = sig;
    renderVirtualApp(d);

    if (savedId && $(savedId)) {
      $(savedId).value = savedVal;
      $(savedId).focus();
    }
  }

  function renderAndroidOverlay(d) {
    const eng = d.engine || {};
    const overlay = $("android-overlay");
    const streaming =
      eng.state === "running" &&
      (eng.rfb_connected || eng.active_backend === "remote-adb" || eng.active_backend === "redroid");
    overlay.classList.toggle("hidden", streaming);
    if (streaming) return;

    const title = $("overlay-title");
    const desc = $("overlay-desc");
    const meta = $("overlay-meta");
    const btn = $("btn-overlay-start");

    if (eng.state === "frozen") {
      title.textContent = "真安卓已冻结休眠";
      desc.textContent = "当前 CPU 占用 0%，VirtIO 气球已回收闲置运存。点击唤醒可在毫秒级恢复原界面。";
      btn.textContent = "立即唤醒";
    } else if (eng.state === "starting") {
      title.textContent = "正在冷启动微缩安卓...";
      desc.textContent = `后端: ${eng.active_backend}。纯用户态 TCG 首次启动约需 1-3 分钟，就绪后画面将自动显示。`;
      btn.textContent = "等待连接中...";
    } else {
      title.textContent = "真安卓微缩引擎待命中";
      desc.textContent = eng.last_error || "按需唤醒以运行原生 .apk；平时关闭可保持总内存 <35MB。也可点击「模拟真安卓流」立即测试实时触控推流。";
      btn.textContent = "唤醒真安卓";
    }

    const img = (eng.images && eng.images.base) || {};
    const ovl = (eng.images && eng.images.overlay) || {};
    const prof = (d.config && d.config.profile) || {};
    meta.innerHTML = [
      `<div>• 目标后端: <strong>${esc(eng.resolved_backend || "virtual-desktop")}</strong></div>`,
      `<div>• 压缩档位: ${esc(prof.label || "ultra_micro")} (${prof.width || 360}×${prof.height || 640})</div>`,
      `<div>• 底座镜像: ${img.exists ? `就绪 (${img.actual_mb} MB)` : "未放置 android-base.qcow2"}</div>`,
      ovl.exists ? `<div>• CoW 增量盘: ${ovl.actual_mb} MB</div>` : "",
    ].join("");
  }

  async function openReaderMode(targetUrl) {
    state.readerLoading = true;
    state.readerData = null;
    renderPhoneScreen(state.data, true);
    const r = await api(`/api/browser/reader?url=${encodeURIComponent(targetUrl)}`);
    state.readerLoading = false;
    if (r.ok && r.data.ok) {
      state.readerData = r.data;
    } else {
      state.readerData = null;
    }
    renderPhoneScreen(state.data, true);
  }

  function renderVirtualApp(d) {
    const root = $("virtual-layer");
    const app = d.active_app || "home";

    if (app === "home") {
      const built = d.builtin_apps || [];
      const pwas = (d.installed_apps || []).filter((x) => x.kind === "pwa");
      const t = d.telemetry || {};
      const unread = d.unread_messages || 0;

      root.innerHTML = `
        <div class="home-wrap">
          <div class="hero-widget">
            <div class="hero-clock" id="hero-clock">${fmtTime()}</div>
            <div class="hero-sub">
              <span>${esc((d.settings && d.settings.device_name) || "Muse Phone")}</span>
              <span id="hero-stats">${t.total_rss_mb ?? 0}MB RAM · ${(t.disk && t.disk.total_mb) ?? 0}MB</span>
            </div>
          </div>
          <div class="app-grid">
            ${built
              .map(
                (a) => `<button class="app-tile" data-open-app="${esc(a.id)}">
                  <div class="app-icon" style="background:${esc(a.color)}">
                    ${iconSvg(a.icon)}
                    ${a.badge ? `<span class="app-badge">${esc(a.badge)}</span>` : ""}
                    ${a.id === "messages" && unread > 0 ? `<span class="app-badge">${unread}</span>` : ""}
                  </div>
                  <span class="app-label">${esc(a.name)}</span>
                </button>`
              )
              .join("")}
            ${pwas
              .map(
                (p) => `<button class="app-tile" data-open-pwa="${esc(p.launch_target)}">
                  <div class="app-icon" style="background:#0284c7">${iconSvg("globe")}</div>
                  <span class="app-label">${esc(p.name)}</span>
                </button>`
              )
              .join("")}
          </div>
        </div>`;

      root.querySelectorAll("[data-open-app]").forEach((btn) => {
        btn.onclick = () => api("/api/app/open", "POST", { app: btn.dataset.openApp });
      });
      root.querySelectorAll("[data-open-pwa]").forEach((btn) => {
        btn.onclick = () =>
          api("/api/app/open", "POST", { app: "browser", url: btn.dataset.openPwa });
      });
      return;
    }

    if (app === "browser") {
      const url = safeUrl(d.browser_url) || "https://en.m.wikipedia.org";
      const bms = d.bookmarks || [];
      let contentHtml = `<iframe class="browser-frame" src="${esc(url)}" sandbox="allow-scripts allow-same-origin allow-forms allow-popups"></iframe>`;
      if (state.readerLoading) {
        contentHtml = `<div class="card"><div class="card-meta">正在以移动端阅读模式抓取页面...</div></div>`;
      } else if (state.readerData) {
        const rd = state.readerData;
        contentHtml = `
          <div class="card" style="flex:1;overflow-y:auto;display:flex;flex-direction:column;gap:8px">
            <div class="card-title" style="font-size:15px">${esc(rd.title)}</div>
            <div class="card-meta">${esc(rd.url)}</div>
            ${(rd.blocks || [])
              .map((b) =>
                b.tag.startsWith("h")
                  ? `<div style="font-weight:700;color:#bae6fd;margin-top:4px">${esc(b.text)}</div>`
                  : `<div class="card-text">${esc(b.text)}</div>`
              )
              .join("")}
            ${
              (rd.links || []).length
                ? `<div style="border-top:1px solid rgba(255,255,255,0.1);padding-top:6px;display:flex;flex-wrap:wrap;gap:5px">
                    ${rd.links
                      .slice(0, 12)
                      .map((l) => `<button class="mini-btn" data-reader-link="${esc(l.url)}">${esc(l.text)}</button>`)
                      .join("")}
                  </div>`
                : ""
            }
          </div>`;
      }

      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header">
            <span class="vapp-title">移动浏览器</span>
            <div style="display:flex;gap:4px">
              <button class="mini-btn" id="br-reader">${state.readerData ? "网页原貌" : "阅读模式"}</button>
              <button class="mini-btn" id="br-add-bm">收藏</button>
              <button class="mini-btn" id="br-popout">新标签</button>
            </div>
          </div>
          <div class="vapp-body">
            <form class="inline-form" id="br-form">
              <input id="br-url" value="${esc(url)}" placeholder="输入移动网址 https://..." />
              <button class="mini-btn" type="submit">前往</button>
            </form>
            ${
              state.showBmForm
                ? `<form class="inline-form card" id="bm-inline-form">
                    <input id="bm-title-in" placeholder="书签名称" value="${esc(url.replace(/^https?:\/\//, "").slice(0, 18))}" required />
                    <button class="primary-btn" type="submit" style="padding:5px 8px">保存</button>
                    <button class="ghost-btn" type="button" id="bm-cancel" style="padding:5px 8px">取消</button>
                  </form>`
                : ""
            }
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              ${bms
                .map(
                  (b) => `<span style="display:inline-flex;align-items:center;gap:2px">
                    <button class="mini-btn" data-bm-url="${esc(b.url)}">${esc(b.title)}</button>
                    <button class="mini-btn" data-del-bm="${b.id}" style="padding:4px 5px;opacity:0.7" title="删除书签">×</button>
                  </span>`
                )
                .join("")}
            </div>
            ${contentHtml}
            <div class="card-meta">提示：若网站禁止内嵌预览，点右上角「阅读模式」或「新标签」观看。</div>
          </div>
        </div>`;

      $("br-form").onsubmit = (e) => {
        e.preventDefault();
        let u = $("br-url").value.trim();
        if (u && !/^https?:\/\//i.test(u)) u = "https://" + u;
        state.readerData = null;
        api("/api/app/open", "POST", { app: "browser", url: u });
      };
      $("br-reader").onclick = () => {
        if (state.readerData) {
          state.readerData = null;
          renderPhoneScreen(state.data, true);
        } else {
          openReaderMode($("br-url").value.trim() || url);
        }
      };
      $("br-add-bm").onclick = () => {
        state.showBmForm = !state.showBmForm;
        renderPhoneScreen(state.data, true);
      };
      if ($("bm-inline-form")) {
        $("bm-inline-form").onsubmit = async (e) => {
          e.preventDefault();
          const title = $("bm-title-in").value.trim();
          const target = $("br-url").value.trim() || url;
          state.showBmForm = false;
          if (title) await api("/api/bookmarks", "POST", { title, url: target });
        };
        $("bm-cancel").onclick = () => {
          state.showBmForm = false;
          renderPhoneScreen(state.data, true);
        };
      }
      $("br-popout").onclick = () => {
        const u = safeUrl($("br-url").value.trim() || url);
        if (u) window.open(u, "_blank", "noopener");
      };
      root.querySelectorAll("[data-bm-url]").forEach((b) => {
        b.onclick = () => {
          state.readerData = null;
          api("/api/app/open", "POST", { app: "browser", url: b.dataset.bmUrl });
        };
      });
      root.querySelectorAll("[data-reader-link]").forEach((b) => {
        b.onclick = () => openReaderMode(b.dataset.readerLink);
      });
      root.querySelectorAll("[data-del-bm]").forEach((b) => {
        b.onclick = () => api(`/api/bookmarks/${b.dataset.delBm}`, "DELETE");
      });
      return;
    }

    if (app === "video") {
      const vurl = safeUrl(d.video_url, true);
      const media = (d.media || []).filter((m) => m.kind === "video" || m.kind === "audio");
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header">
            <span class="vapp-title">影院观看</span>
            <span class="hint">流畅低耗 · 64KB流式</span>
          </div>
          <div class="vapp-body">
            <form class="inline-form" id="vid-form">
              <input id="vid-url" value="${esc(vurl)}" placeholder="MP4/WebM 视频链接或 /media/..." />
              <button class="mini-btn" type="submit">播放</button>
            </form>
            ${
              vurl
                ? `<video class="video-player" controls autoplay src="${esc(vurl)}"></video>
                   <div class="card-meta">正在播放: ${esc(d.video_title || vurl)}</div>`
                : `<div class="card"><div class="card-meta">输入直链视频地址，或在下方选择已收藏/上传的媒体进行观看（64KB 分块推流，零内存峰值）。</div></div>`
            }
            <div class="card">
              <div class="card-title">媒体库 (${media.length})</div>
              ${
                media.length
                  ? media
                      .map(
                        (m) => `<div style="display:flex;justify-content:space-between;align-items:center;margin-top:6px">
                          <span style="overflow:hidden;text-overflow:ellipsis">${esc(m.title)}</span>
                          <button class="mini-btn" data-play="${esc(m.source_ref)}" data-title="${esc(m.title)}">观看</button>
                        </div>`
                      )
                      .join("")
                  : '<div class="card-meta">可前往「相册媒体」添加本地视频或网络链接。</div>'
              }
            </div>
          </div>
        </div>`;
      $("vid-form").onsubmit = (e) => {
        e.preventDefault();
        const u = $("vid-url").value.trim();
        if (u) api("/api/app/open", "POST", { app: "video", url: u, title: u });
      };
      root.querySelectorAll("[data-play]").forEach((b) => {
        b.onclick = () =>
          api("/api/app/open", "POST", { app: "video", url: b.dataset.play, title: b.dataset.title });
      });
      return;
    }

    if (app === "notes") {
      const notes = d.notes || [];
      const editing = notes.find((n) => n.id === state.editingNoteId) || null;
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">备忘录 (${notes.length})</span></div>
          <div class="vapp-body">
            <form class="card" id="note-form" style="display:flex;flex-direction:column;gap:6px">
              <input id="note-title" value="${esc(editing ? editing.title : "")}" placeholder="笔记标题" required />
              <textarea id="note-body" placeholder="记录内容（Muse 也可通过 CLI/MCP 读写）">${esc(editing ? editing.body : "")}</textarea>
              <div class="btn-row">
                <button class="primary-btn" type="submit">${editing ? "更新笔记" : "保存笔记"}</button>
                ${editing ? '<button class="ghost-btn" type="button" id="note-cancel-edit">取消</button>' : ""}
              </div>
            </form>
            ${notes
              .map(
                (n) => `<div class="card">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:4px">
                    <span class="card-title">${n.pinned ? "📌 " : ""}${esc(n.title)}</span>
                    <div style="display:flex;gap:4px">
                      <button class="mini-btn" data-pin-note="${n.id}" data-pinned="${n.pinned ? 0 : 1}">${n.pinned ? "取消置顶" : "置顶"}</button>
                      <button class="mini-btn" data-edit-note="${n.id}">编辑</button>
                      <button class="mini-btn" data-del-note="${n.id}">删</button>
                    </div>
                  </div>
                  <div class="card-text">${esc(n.body)}</div>
                </div>`
              )
              .join("")}
          </div>
        </div>`;
      $("note-form").onsubmit = async (e) => {
        e.preventDefault();
        if (state.editingNoteId) {
          await api(`/api/notes/${state.editingNoteId}`, "PUT", {
            title: $("note-title").value,
            body: $("note-body").value,
          });
          state.editingNoteId = null;
        } else {
          await api("/api/notes", "POST", {
            title: $("note-title").value,
            body: $("note-body").value,
          });
        }
        if ($("note-title")) $("note-title").value = "";
        if ($("note-body")) $("note-body").value = "";
      };
      if ($("note-cancel-edit")) {
        $("note-cancel-edit").onclick = () => {
          state.editingNoteId = null;
          renderPhoneScreen(state.data, true);
        };
      }
      root.querySelectorAll("[data-pin-note]").forEach((b) => {
        b.onclick = () => api(`/api/notes/${b.dataset.pinNote}`, "PUT", { pinned: b.dataset.pinned === "1" });
      });
      root.querySelectorAll("[data-edit-note]").forEach((b) => {
        b.onclick = () => {
          state.editingNoteId = parseInt(b.dataset.editNote, 10);
          renderPhoneScreen(state.data, true);
        };
      });
      root.querySelectorAll("[data-del-note]").forEach((b) => {
        b.onclick = () => api(`/api/notes/${b.dataset.delNote}`, "DELETE");
      });
      return;
    }

    if (app === "messages") {
      const msgs = d.messages || [];
      if (d.unread_messages > 0) api("/api/messages/read", "POST", {});
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">消息与 Muse 日记</span></div>
          <div class="vapp-body" style="justify-content:space-between">
            <div id="msg-scroll" style="display:flex;flex-direction:column;gap:8px;overflow-y:auto">
              ${msgs
                .map(
                  (m) => `<div class="msg-bubble ${m.sender.toLowerCase() === "muse" ? "muse" : ""}">
                    <div class="msg-sender">${esc(m.sender)} · ${fmtTime(m.created_at)}</div>
                    <div>${esc(m.body)}</div>
                  </div>`
                )
                .join("")}
            </div>
            <form class="inline-form" id="msg-form">
              <input id="msg-sender" style="max-width:74px" value="主人" />
              <input id="msg-body" placeholder="给 Muse 的手机发条消息..." required />
              <button class="primary-btn" type="submit" style="padding:6px 10px">发送</button>
            </form>
          </div>
        </div>`;
      const scroll = $("msg-scroll");
      if (scroll) scroll.scrollTop = scroll.scrollHeight;
      $("msg-form").onsubmit = async (e) => {
        e.preventDefault();
        const bodyVal = $("msg-body").value;
        $("msg-body").value = "";
        await api("/api/messages", "POST", {
          sender: $("msg-sender").value || "主人",
          body: bodyVal,
        });
      };
      return;
    }

    if (app === "gallery") {
      const media = d.media || [];
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">相册与媒体 (${media.length})</span></div>
          <div class="vapp-body">
            <form class="card" id="media-url-form" style="display:flex;flex-direction:column;gap:6px">
              <input id="med-title" placeholder="标题" required />
              <div class="inline-form">
                <select id="med-kind" style="max-width:90px">
                  <option value="video">视频</option>
                  <option value="image">图片</option>
                  <option value="audio">音频</option>
                </select>
                <input id="med-url" placeholder="网络直链 URL" required />
              </div>
              <button class="primary-btn" type="submit">添加到媒体库</button>
            </form>
            <div class="card">
              <div class="card-meta" style="margin-bottom:6px">或流式上传本地图片/视频（零内存膨胀）：</div>
              <input type="file" id="med-file" accept="image/*,video/*,audio/*" />
            </div>
            ${media
              .map(
                (m) => `<div class="card">
                  <div style="display:flex;justify-content:space-between;align-items:center">
                    <span class="card-title">${esc(m.title)} (${esc(m.kind)})</span>
                    <div style="display:flex;gap:5px">
                      ${m.kind !== "image" ? `<button class="mini-btn" data-watch="${esc(m.source_ref)}" data-title="${esc(m.title)}">播放</button>` : ""}
                      <button class="mini-btn" data-del-med="${m.id}">删</button>
                    </div>
                  </div>
                  ${m.kind === "image" ? `<img src="${esc(safeUrl(m.source_ref, true))}" style="width:100%;border-radius:8px;margin-top:6px" />` : `<div class="card-meta">${esc(m.source_ref)}</div>`}
                </div>`
              )
              .join("")}
          </div>
        </div>`;
      $("media-url-form").onsubmit = (e) => {
        e.preventDefault();
        api("/api/media", "POST", {
          title: $("med-title").value,
          kind: $("med-kind").value,
          url: $("med-url").value,
        });
      };
      $("med-file").onchange = async (e) => {
        const f = e.target.files && e.target.files[0];
        if (!f) return;
        const kind = f.type.startsWith("image/") ? "image" : f.type.startsWith("audio/") ? "audio" : "video";
        const r = await uploadBinary(
          `/api/media?filename=${encodeURIComponent(f.name)}&title=${encodeURIComponent(f.name)}&kind=${kind}`,
          f
        );
        if (r.ok) showToast(`已流式上传: ${f.name}`);
      };
      root.querySelectorAll("[data-watch]").forEach((b) => {
        b.onclick = () => api("/api/app/open", "POST", { app: "video", url: b.dataset.watch, title: b.dataset.title });
      });
      root.querySelectorAll("[data-del-med]").forEach((b) => {
        b.onclick = () => api(`/api/media/${b.dataset.delMed}`, "DELETE");
      });
      return;
    }

    if (app === "apps") {
      const apps = d.installed_apps || [];
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">应用管理 (PWA + APK)</span></div>
          <div class="vapp-body">
            <form class="card" id="pwa-form" style="display:flex;flex-direction:column;gap:6px">
              <div class="card-title">添加桌面移动应用 (PWA · 0MB 额外运存)</div>
              <input id="pwa-name" placeholder="应用名称 (如 微博/知乎)" required />
              <input id="pwa-url" placeholder="移动版网址 https://..." required />
              <button class="primary-btn" type="submit">添加到主屏</button>
            </form>
            <div class="card">
              <div class="card-title">已安装应用 (${apps.length})</div>
              ${
                apps.length
                  ? apps
                      .map(
                        (a) => `<div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px">
                          <div>
                            <div><strong>${esc(a.name)}</strong> <span class="chip">${esc(a.kind.toUpperCase())}</span></div>
                            <div class="card-meta">${esc(a.pkg_id)}</div>
                          </div>
                          <button class="mini-btn" data-rm-app="${esc(a.pkg_id)}">卸载</button>
                        </div>`
                      )
                      .join("")
                  : '<div class="card-meta" style="margin-top:4px">可在上方添加 PWA，或在右侧控制面板上传原生 .apk。</div>'
              }
            </div>
          </div>
        </div>`;
      $("pwa-form").onsubmit = (e) => {
        e.preventDefault();
        api("/api/apps/pwa", "POST", { name: $("pwa-name").value, url: $("pwa-url").value });
      };
      root.querySelectorAll("[data-rm-app]").forEach((b) => {
        b.onclick = () => api(`/api/apps/${encodeURIComponent(b.dataset.rmApp)}`, "DELETE");
      });
      return;
    }

    if (app === "clock") {
      const alarms = d.alarms || [];
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">时钟与闹钟</span></div>
          <div class="vapp-body">
            <div class="card" style="text-align:center">
              <div style="font-size:36px;font-weight:700">${fmtTime()}</div>
              <div class="card-meta">${new Date().toLocaleDateString("zh-CN")}</div>
            </div>
            <form class="inline-form" id="alarm-form">
              <input id="al-time" type="time" value="09:00" style="max-width:105px" />
              <input id="al-label" placeholder="闹钟标签" value="提醒" />
              <button class="mini-btn" type="submit">添加</button>
            </form>
            ${alarms
              .map(
                (a) => `<div class="card" style="display:flex;justify-content:space-between;align-items:center">
                  <div>
                    <div style="font-size:18px;font-weight:700">${esc(a.time_hhmm)}</div>
                    <div class="card-meta">${esc(a.label)} · ${esc(a.days)}</div>
                  </div>
                  <div style="display:flex;gap:6px">
                    <button class="mini-btn" data-toggle-al="${a.id}" data-en="${a.enabled ? 0 : 1}">${a.enabled ? "已开" : "已关"}</button>
                    <button class="mini-btn" data-del-al="${a.id}">删</button>
                  </div>
                </div>`
              )
              .join("")}
          </div>
        </div>`;
      $("alarm-form").onsubmit = (e) => {
        e.preventDefault();
        api("/api/alarms", "POST", { time_hhmm: $("al-time").value, label: $("al-label").value });
      };
      root.querySelectorAll("[data-toggle-al]").forEach((b) => {
        b.onclick = () => api(`/api/alarms/${b.dataset.toggleAl}`, "PUT", { enabled: b.dataset.en === "1" });
      });
      root.querySelectorAll("[data-del-al]").forEach((b) => {
        b.onclick = () => api(`/api/alarms/${b.dataset.delAl}`, "DELETE");
      });
      return;
    }

    if (app === "calculator") {
      const keys = ["C", "(", ")", "/", "7", "8", "9", "*", "4", "5", "6", "-", "1", "2", "3", "+", "0", ".", "←", "="];
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">计算器</span></div>
          <div class="vapp-body">
            <div class="calc-display" id="calc-disp">${esc(state.calcExpr)}</div>
            <div class="calc-grid">
              ${keys
                .map(
                  (k) => `<button class="calc-key ${["/", "*", "-", "+", "="].includes(k) ? "op" : ""}" data-ck="${esc(k)}">${esc(k)}</button>`
                )
                .join("")}
            </div>
          </div>
        </div>`;
      root.querySelectorAll("[data-ck]").forEach((b) => {
        b.onclick = () => {
          const k = b.dataset.ck;
          if (k === "C") state.calcExpr = "0";
          else if (k === "←") state.calcExpr = state.calcExpr.length > 1 ? state.calcExpr.slice(0, -1) : "0";
          else if (k === "=") {
            try {
              state.calcExpr = evalMathExpr(state.calcExpr);
            } catch (_e) {
              state.calcExpr = "Error";
            }
          } else {
            state.calcExpr = state.calcExpr === "0" || state.calcExpr === "Error" ? k : state.calcExpr + k;
          }
          $("calc-disp").textContent = state.calcExpr;
        };
      });
      return;
    }

    if (app === "settings") {
      const s = d.settings || {};
      const cfg = d.config || {};
      root.innerHTML = `
        <div class="vapp">
          <div class="vapp-header"><span class="vapp-title">手机设置</span></div>
          <div class="vapp-body">
            <div class="card" style="display:flex;flex-direction:column;gap:8px">
              <label class="card-meta">手机名称</label>
              <input id="set-name" value="${esc(s.device_name || "Muse Phone")}" />
              <label class="card-meta">壁纸主题</label>
              <select id="set-wall">
                <option value="aurora-night" ${s.wallpaper === "aurora-night" ? "selected" : ""}>极光夜空</option>
                <option value="emerald" ${s.wallpaper === "emerald" ? "selected" : ""}>深翠绿洲</option>
                <option value="obsidian" ${s.wallpaper === "obsidian" ? "selected" : ""}>纯黑极简 (最省资源)</option>
                <option value="sunset" ${s.wallpaper === "sunset" ? "selected" : ""}>紫霞暮光</option>
              </select>
              <label class="card-meta">真安卓后端策略</label>
              <select id="set-backend">
                <option value="auto" ${cfg.preferred_backend === "auto" ? "selected" : ""}>自动探测最佳引擎 (推荐)</option>
                <option value="qemu-kvm" ${cfg.preferred_backend === "qemu-kvm" ? "selected" : ""}>强制 QEMU-KVM</option>
                <option value="qemu-tcg" ${cfg.preferred_backend === "qemu-tcg" ? "selected" : ""}>强制无特权 QEMU-TCG</option>
                <option value="redroid" ${cfg.preferred_backend === "redroid" ? "selected" : ""}>强制 Redroid 容器</option>
                <option value="remote-adb" ${cfg.preferred_backend === "remote-adb" ? "selected" : ""}>远程 ADB 桥接</option>
                <option value="demo-rfb" ${cfg.preferred_backend === "demo-rfb" ? "selected" : ""}>内置模拟真安卓流 (Demo)</option>
              </select>
              <div class="inline-form">
                <div style="flex:1">
                  <label class="card-meta">QEMU 显卡</label>
                  <select id="set-vga">
                    <option value="virtio-vga" ${cfg.vga_mode === "virtio-vga" ? "selected" : ""}>virtio-vga (推荐)</option>
                    <option value="std" ${cfg.vga_mode === "std" ? "selected" : ""}>std (VESA兼容)</option>
                  </select>
                </div>
                <div style="flex:1">
                  <label class="card-meta">磁盘总线</label>
                  <select id="set-bus">
                    <option value="virtio" ${cfg.disk_bus === "virtio" ? "selected" : ""}>virtio (最省)</option>
                    <option value="ahci" ${cfg.disk_bus === "ahci" ? "selected" : ""}>ahci (SATA)</option>
                    <option value="ide" ${cfg.disk_bus === "ide" ? "selected" : ""}>ide (旧镜像)</option>
                  </select>
                </div>
              </div>
              <button class="primary-btn" id="btn-save-settings">保存设置</button>
            </div>
            <div class="card">
              <div class="card-title">数据目录与存储维护</div>
              <div class="card-meta">${esc(cfg.home_dir || "")}</div>
              <div class="btn-row" style="margin-top:8px">
                <button class="ghost-btn" id="set-compact">压缩空间</button>
                <button class="danger-btn" id="set-reset-ovl">重置增量盘</button>
              </div>
            </div>
          </div>
        </div>`;
      $("btn-save-settings").onclick = () =>
        api("/api/settings", "POST", {
          device_name: $("set-name").value,
          wallpaper: $("set-wall").value,
          preferred_backend: $("set-backend").value,
          vga_mode: $("set-vga").value,
          disk_bus: $("set-bus").value,
        }).then(() => showToast("手机设置已保存"));
      $("set-compact").onclick = async () => {
        const r = await api("/api/storage/compact", "POST", {});
        if (r.ok) showToast("已完成 SQLite 与镜像压缩清理");
      };
      $("set-reset-ovl").onclick = async () => {
        const r = await api("/api/storage/reset-overlay", "POST", {});
        showToast(r.data.message || "操作完成");
      };
    }
  }

  // -- Real Android Canvas Pointer + Letterbox-Exact Coords + Wheel Swipe + Keys --
  function bindCanvasControls() {
    const canvas = $("android-canvas");

    function mapCoords(ev) {
      const rect = canvas.getBoundingClientRect();
      if (!rect.width || !rect.height || !canvas.width || !canvas.height) return [0, 0];
      // Account for object-fit: contain letterboxing so clicks stay pixel-accurate on ANY aspect ratio!
      const scale = Math.min(rect.width / canvas.width, rect.height / canvas.height);
      const renderedW = canvas.width * scale;
      const renderedH = canvas.height * scale;
      const offsetX = rect.left + (rect.width - renderedW) / 2;
      const offsetY = rect.top + (rect.height - renderedH) / 2;
      const x = Math.round(((ev.clientX - offsetX) / renderedW) * canvas.width);
      const y = Math.round(((ev.clientY - offsetY) / renderedH) * canvas.height);
      return [Math.max(0, Math.min(canvas.width - 1, x)), Math.max(0, Math.min(canvas.height - 1, y))];
    }

    function sendPtr(ev, buttons) {
      const [x, y] = mapCoords(ev);
      if (state.wsReady && state.ws) {
        state.ws.send(JSON.stringify({ type: "pointer", x, y, buttons }));
      } else if (buttons === 0) {
        api("/api/engine/tap", "POST", { x, y });
      }
    }

    canvas.addEventListener("pointerdown", (ev) => {
      canvas.focus();
      try { canvas.setPointerCapture(ev.pointerId); } catch (_e) {}
      state.pointerDown = true;
      sendPtr(ev, 1);
    });
    canvas.addEventListener("pointermove", (ev) => {
      if (!state.pointerDown) return;
      sendPtr(ev, 1);
    });
    const releasePtr = (ev) => {
      if (!state.pointerDown) return;
      state.pointerDown = false;
      sendPtr(ev, 0);
    };
    canvas.addEventListener("pointerup", releasePtr);
    canvas.addEventListener("pointercancel", releasePtr);
    canvas.addEventListener("blur", () => { state.pointerDown = false; });

    // Translate mouse wheel into throttled Android vertical swipe
    canvas.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      const now = Date.now();
      if (now - state.lastWheelTs < 260) return;
      state.lastWheelTs = now;
      const cx = Math.round(canvas.width / 2);
      const cy = Math.round(canvas.height / 2);
      const delta = Math.round(canvas.height * 0.22);
      const y1 = ev.deltaY > 0 ? Math.min(canvas.height - 20, cy + delta) : Math.max(20, cy - delta);
      const y2 = ev.deltaY > 0 ? Math.max(20, cy - delta) : Math.min(canvas.height - 20, cy + delta);
      if (state.wsReady && state.ws) {
        state.ws.send(JSON.stringify({ type: "swipe", x1: cx, y1, x2: cx, y2, duration_ms: 180 }));
      } else {
        api("/api/engine/swipe", "POST", { x1: cx, y1, x2: cx, y2, duration_ms: 180 });
      }
    }, { passive: false });

    canvas.addEventListener("keydown", (ev) => {
      ev.preventDefault();
      if (state.wsReady && state.ws) {
        state.ws.send(JSON.stringify({ type: "key", key: ev.key, down: true }));
      }
    });
    canvas.addEventListener("keyup", (ev) => {
      ev.preventDefault();
      if (state.wsReady && state.ws) {
        state.ws.send(JSON.stringify({ type: "key", key: ev.key, down: false }));
      }
    });
  }

  function bindStaticEvents() {
    $("btn-mode-virtual").onclick = () => api("/api/mode", "POST", { mode: "virtual" });
    $("btn-mode-android").onclick = () => api("/api/mode", "POST", { mode: "android" });
    $("btn-toggle-deck").onclick = () => $("control-deck").classList.toggle("collapsed");

    $("nav-home").onclick = () => {
      if (state.data && state.data.mode === "android") {
        api("/api/engine/key", "POST", { key: "home" });
      } else {
        api("/api/app/open", "POST", { app: "home" });
      }
    };
    $("nav-back").onclick = () => {
      if (state.data && state.data.mode === "android") {
        api("/api/engine/key", "POST", { key: "back" });
      } else {
        api("/api/app/open", "POST", { app: "home" });
      }
    };
    $("nav-switch").onclick = () => {
      const next = state.data && state.data.mode === "android" ? "virtual" : "android";
      api("/api/mode", "POST", { mode: next });
    };

    $("btn-overlay-start").onclick = () => {
      const eng = state.data && state.data.engine;
      if (eng && eng.state === "frozen") api("/api/engine/wake", "POST", {});
      else api("/api/engine/start", "POST", {});
    };
    $("btn-overlay-demo").onclick = () => api("/api/engine/start", "POST", { backend: "demo-rfb" });
    $("btn-eng-demo").onclick = () => api("/api/engine/start", "POST", { backend: "demo-rfb" });
    $("btn-overlay-back").onclick = () => api("/api/mode", "POST", { mode: "virtual" });

    $("btn-eng-start").onclick = () => api("/api/engine/start", "POST", {});
    $("btn-eng-freeze").onclick = () => api("/api/engine/freeze", "POST", {});
    $("btn-engine-freeze-mini").onclick = () => api("/api/engine/freeze", "POST", {});
    $("btn-eng-wake").onclick = () => api("/api/engine/wake", "POST", {});
    $("btn-eng-stop").onclick = () => api("/api/engine/stop", "POST", {});

    $("adb-text-form").onsubmit = async (e) => {
      e.preventDefault();
      const inp = $("adb-text-input");
      const txt = inp.value;
      if (!txt) return;
      inp.value = "";
      const r = await api("/api/engine/text", "POST", { text: txt });
      if (r.ok) showToast("已发送文本到真安卓");
    };
    $("btn-engine-shot").onclick = () => window.open("/api/engine/screen.png", "_blank");

    $("select-profile").onchange = (e) =>
      api("/api/settings", "POST", { profile_name: e.target.value }).then(() =>
        showToast("压缩档位已更新，下次启动真安卓生效")
      );

    $("btn-compact-all").onclick = async () => {
      const r = await api("/api/storage/compact", "POST", {});
      if (r.ok) showToast("空间压缩与内存整理完成");
    };
    $("btn-adb-tune").onclick = async () => {
      const r = await api("/api/engine/tune", "POST", {});
      if (r.ok) showToast("已向真安卓下发低分辨率与后台内存压榨指令");
    };
    $("btn-refresh-probe").onclick = async () => {
      await api("/api/probe");
      const r = await api("/api/state");
      if (r.ok) applyState(r.data);
      showToast("已刷新 Linux 宿主能力探测");
    };

    $("btn-save-adb").onclick = async () => {
      const target = $("input-remote-adb").value.trim();
      await api("/api/settings", "POST", { remote_adb_target: target, preferred_backend: target ? "remote-adb" : "auto" });
      if (target) {
        const r = await api("/api/engine/start", "POST", { backend: "remote-adb" });
        if (r.ok) showToast("远程 ADB 已连接");
      }
    };
    $("btn-attach-vnc").onclick = async () => {
      const port = parseInt($("input-vnc-port").value, 10) || 5901;
      const r = await api("/api/engine/attach-vnc", "POST", { host: "127.0.0.1", port });
      if (r.ok) showToast(`已直连本地 VNC :${port}`);
    };
    $("btn-upload-apk").onclick = async () => {
      const f = $("input-apk-file").files && $("input-apk-file").files[0];
      if (!f) return showToast("请先选择一个 .apk 文件");
      const r = await uploadBinary(`/api/apps/apk?filename=${encodeURIComponent(f.name)}`, f);
      if (r.ok) showToast((r.data.adb && r.data.adb.message) || "APK 已流式上传");
    };
  }

  setInterval(() => {
    const t = fmtTime();
    $("sb-time").textContent = t;
    const hc = $("hero-clock");
    if (hc) hc.textContent = t;
  }, 5000);

  setInterval(async () => {
    const r = await api("/api/telemetry");
    if (r.ok) applyTelemetry(r.data);
  }, 5000);

  bindStaticEvents();
  bindCanvasControls();
  api("/api/state").then((r) => {
    if (r.ok) applyState(r.data);
  });
  connectWS();
})();
