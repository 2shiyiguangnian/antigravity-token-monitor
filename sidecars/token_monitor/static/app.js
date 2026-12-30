(() => {
  "use strict";

  const POLL_INTERVAL_MS = 30_000;
  const CURRENCY_KEY = "atm_currency";

  const RANGE_TITLES = {
    today: "今日用量汇总",
    "7d": "近 7 天用量汇总",
    all: "累计用量汇总",
  };

  const state = {
    range: "today",
    view: "overview",
    sort: "tokens",
    reqSort: "time",
    reqConvFilter: "",
    reqLimit: 50,
    currency: loadCurrency(),
    usdToCny: 7.2,
    expandedConvId: "",
    lastStats: null,
    lastReqs: null,
    loading: false,
    pollTimer: null,
  };

  function loadCurrency() {
    try {
      const saved = window.localStorage.getItem(CURRENCY_KEY);
      return saved === "CNY" ? "CNY" : "USD";
    } catch (_e) {
      return "USD";
    }
  }

  function saveCurrency(val) {
    try {
      window.localStorage.setItem(CURRENCY_KEY, val);
    } catch (_e) {
      // ignore storage errors in restricted webviews
    }
  }

  const els = {
    currencyBtn: document.getElementById("currency-btn"),
    updatedAt: document.getElementById("updated-at"),
    refreshBtn: document.getElementById("refresh-btn"),
    rangeBtns: Array.from(document.querySelectorAll(".range-btn")),
    viewTabs: Array.from(document.querySelectorAll(".view-tab")),
    tabReqCount: document.getElementById("tab-req-count"),
    viewOverview: document.getElementById("view-overview"),
    viewRequests: document.getElementById("view-requests"),
    sortBtns: Array.from(document.querySelectorAll(".sort-btn")),
    reqSortBtns: Array.from(document.querySelectorAll(".req-sort-btn")),
    errorBanner: document.getElementById("error-banner"),
    summaryHeading: document.getElementById("summary-heading"),
    cacheHitPill: document.getElementById("cache-hit-pill"),
    totalTokens: document.getElementById("total-tokens"),
    callCount: document.getElementById("call-count"),
    convCount: document.getElementById("conv-count"),
    barInput: document.getElementById("bar-input"),
    barOutput: document.getElementById("bar-output"),
    barCache: document.getElementById("bar-cache"),
    valInput: document.getElementById("val-input"),
    valOutput: document.getElementById("val-output"),
    valCache: document.getElementById("val-cache"),
    pctInput: document.getElementById("pct-input"),
    pctOutput: document.getElementById("pct-output"),
    pctCache: document.getElementById("pct-cache"),
    perfSpeed: document.getElementById("perf-speed"),
    perfLatency: document.getElementById("perf-latency"),
    perfCostBox: document.getElementById("perf-cost-box"),
    perfCost: document.getElementById("perf-cost"),
    perfSavings: document.getElementById("perf-savings"),
    modelsCount: document.getElementById("models-count"),
    modelsList: document.getElementById("models-list"),
    convsList: document.getElementById("convs-list"),
    reqsTotalLabel: document.getElementById("reqs-total-label"),
    reqFilterBar: document.getElementById("req-filter-bar"),
    reqFilterText: document.getElementById("req-filter-text"),
    reqFilterClear: document.getElementById("req-filter-clear"),
    reqsList: document.getElementById("reqs-list"),
    reqsLoadMore: document.getElementById("reqs-load-more"),
    footerStatus: document.getElementById("footer-status"),
  };

  function formatCompact(n) {
    const num = Number(n) || 0;
    if (num >= 1_000_000_000) return (num / 1_000_000_000).toFixed(2) + "B";
    if (num >= 1_000_000) return (num / 1_000_000).toFixed(2) + "M";
    if (num >= 10_000) return (num / 1_000).toFixed(1) + "K";
    if (num >= 1_000) return (num / 1_000).toFixed(2) + "K";
    return String(num);
  }

  function formatExact(n) {
    return (Number(n) || 0).toLocaleString("zh-CN");
  }

  function formatCost(usd) {
    const valUsd = Number(usd) || 0;
    const isCny = state.currency === "CNY";
    const sym = isCny ? "¥" : "$";
    const val = isCny ? valUsd * state.usdToCny : valUsd;
    if (val === 0) return `${sym}0.00`;
    if (val < 0.001) return `<${sym}0.001`;
    if (val < 0.1) return `${sym}${val.toFixed(3)}`;
    if (val < 100) return `${sym}${val.toFixed(2)}`;
    return `${sym}${val.toFixed(1)}`;
  }

  function formatDuration(sec) {
    if (sec === null || sec === undefined || Number.isNaN(Number(sec))) return "--";
    const v = Number(sec);
    if (v >= 60) {
      const m = Math.floor(v / 60);
      const s = Math.round(v % 60);
      return `${m}m${s}s`;
    }
    if (v >= 10) return `${v.toFixed(1)}s`;
    return `${v.toFixed(2)}s`;
  }

  function formatSpeed(tps) {
    if (tps === null || tps === undefined || Number.isNaN(Number(tps))) return "--";
    const v = Number(tps);
    return `${v >= 100 ? v.toFixed(0) : v.toFixed(1)} tok/s`;
  }

  function formatClock(unixSec) {
    if (!unixSec) return "--:--:--";
    const d = new Date(unixSec * 1000);
    const pad = (v) => String(v).padStart(2, "0");
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  }

  function formatConvTime(unixSec, withSeconds = false) {
    if (!unixSec) return "--";
    const d = new Date(unixSec * 1000);
    const now = new Date();
    const pad = (v) => String(v).padStart(2, "0");
    const hm = withSeconds
      ? `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`
      : `${pad(d.getHours())}:${pad(d.getMinutes())}`;

    const isSameDay =
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate();
    if (isSameDay) return withSeconds ? hm : `今天 ${hm}`;

    const yesterday = new Date(now);
    yesterday.setDate(now.getDate() - 1);
    const isYesterday =
      d.getFullYear() === yesterday.getFullYear() &&
      d.getMonth() === yesterday.getMonth() &&
      d.getDate() === yesterday.getDate();
    if (isYesterday) return `昨天 ${hm}`;

    const md = `${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
    if (d.getFullYear() === now.getFullYear()) return `${md} ${hm}`;
    return `${d.getFullYear()}-${md}`;
  }

  function setSegmentWidth(el, pct) {
    const val = Math.max(0, Math.min(100, Number(pct) || 0));
    el.style.width = val > 0 ? `${val}%` : "0%";
    el.style.display = val > 0 ? "block" : "none";
  }

  function buildMiniBar(inTok, outTok, cacheTok, totalTok) {
    const bar = document.createElement("div");
    bar.className = "conv-bar";
    const denom = Number(totalTok) || 0;
    if (denom > 0) {
      const segs = [
        ["seg-input", (inTok / denom) * 100],
        ["seg-output", (outTok / denom) * 100],
        ["seg-cache", (cacheTok / denom) * 100],
      ];
      for (const [cls, w] of segs) {
        if (w <= 0) continue;
        const seg = document.createElement("div");
        seg.className = `seg ${cls}`;
        seg.style.width = `${w.toFixed(2)}%`;
        bar.appendChild(seg);
      }
    }
    return bar;
  }

  function showError(msg) {
    if (!msg) {
      els.errorBanner.classList.add("hidden");
      els.errorBanner.textContent = "";
      return;
    }
    els.errorBanner.textContent = msg;
    els.errorBanner.classList.remove("hidden");
  }

  function syncCurrencyBtn() {
    els.currencyBtn.textContent = state.currency === "CNY" ? "¥" : "$";
  }

  function createEmptyBox(message, showAllShortcut) {
    const box = document.createElement("div");
    box.className = "empty-box";

    const text = document.createElement("div");
    text.textContent = message;
    box.appendChild(text);

    if (showAllShortcut && state.range !== "all") {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "empty-action";
      btn.textContent = "查看累计总计";
      btn.addEventListener("click", () => switchRange("all"));
      box.appendChild(btn);
    }
    return box;
  }

  function renderSummary(data) {
    const s = data.summary || {};
    els.summaryHeading.textContent = RANGE_TITLES[data.range] || "用量汇总";
    els.cacheHitPill.textContent = `缓存命中 ${Number(s.cache_hit_rate || 0).toFixed(1)}%`;
    els.tabReqCount.textContent = formatCompact(s.call_count || 0);

    els.totalTokens.textContent = formatCompact(s.total_tokens);
    els.totalTokens.title = `${formatExact(s.total_tokens)} tokens`;
    els.callCount.textContent = formatExact(s.call_count);
    els.convCount.textContent = formatExact(s.conversation_count);

    setSegmentWidth(els.barInput, s.input_pct);
    setSegmentWidth(els.barOutput, s.output_pct);
    setSegmentWidth(els.barCache, s.cache_pct);

    els.valInput.textContent = formatCompact(s.input_tokens);
    els.valInput.title = `输入 ${formatExact(s.input_tokens)} tokens`;
    els.pctInput.textContent = `${Number(s.input_pct || 0).toFixed(1)}%`;

    els.valOutput.textContent = formatCompact(s.output_tokens);
    const thinkPart =
      s.thinking_tokens > 0
        ? `（思考 ${formatExact(s.thinking_tokens)} + 正文 ${formatExact(s.text_output_tokens)}）`
        : "";
    els.valOutput.title = `输出 ${formatExact(s.output_tokens)} tokens${thinkPart}`;
    els.pctOutput.textContent = `${Number(s.output_pct || 0).toFixed(1)}%`;

    els.valCache.textContent = formatCompact(s.cache_tokens);
    els.valCache.title = `缓存 ${formatExact(s.cache_tokens)} tokens（命中率 ${Number(
      s.cache_hit_rate || 0
    ).toFixed(1)}%）`;
    els.pctCache.textContent = `${Number(s.cache_pct || 0).toFixed(1)}%`;

    els.perfSpeed.textContent = formatSpeed(s.avg_speed_tps);
    els.perfLatency.textContent =
      s.avg_ttft_sec !== null && s.avg_ttft_sec !== undefined
        ? `${formatDuration(s.avg_ttft_sec)} / ${formatDuration(s.avg_duration_sec)}`
        : formatDuration(s.avg_duration_sec);
    els.perfCost.textContent = `~${formatCost(s.cost_usd)}`;
    els.perfSavings.textContent = `省 ${formatCost(s.savings_usd)}`;
  }

  function renderModels(data) {
    const models = Array.isArray(data.models) ? data.models : [];
    els.modelsCount.textContent = `${models.length} 个模型`;
    els.modelsList.replaceChildren();

    if (models.length === 0) {
      els.modelsList.appendChild(
        createEmptyBox(
          state.range === "today" ? "今日暂无模型调用记录" : "当前时间范围内暂无模型记录",
          true
        )
      );
      return;
    }

    const frag = document.createDocumentFragment();
    for (const m of models) {
      const row = document.createElement("div");
      row.className = "model-row";

      const head = document.createElement("div");
      head.className = "model-head";

      const name = document.createElement("span");
      name.className = "model-name";
      name.textContent = m.model || "未知模型";
      name.title = m.model || "未知模型";

      const right = document.createElement("span");
      right.className = "model-right";

      const cost = document.createElement("span");
      cost.className = "model-cost";
      cost.textContent = `~${formatCost(m.cost_usd)}`;
      cost.title = `估算费用 ~${formatCost(m.cost_usd)} · 缓存节省 ${formatCost(m.savings_usd)}`;

      const total = document.createElement("span");
      total.className = "model-total";
      total.title = `${formatExact(m.total_tokens)} tokens`;
      total.textContent = formatCompact(m.total_tokens);

      const share = document.createElement("span");
      share.className = "model-share";
      share.textContent = `${Number(m.share_pct || 0).toFixed(1)}%`;
      total.appendChild(share);

      right.appendChild(cost);
      right.appendChild(total);

      head.appendChild(name);
      head.appendChild(right);

      const track = document.createElement("div");
      track.className = "progress-track";
      const fill = document.createElement("div");
      fill.className = "progress-fill";
      const pct = Math.max(0, Math.min(100, Number(m.share_pct) || 0));
      fill.style.width = pct > 0 ? `${Math.max(pct, 1.5)}%` : "0%";
      track.appendChild(fill);

      const sub = document.createElement("div");
      sub.className = "model-sub";
      const speedPart = m.avg_speed_tps ? ` · ${formatSpeed(m.avg_speed_tps)}` : "";
      sub.textContent = `输入 ${formatCompact(m.input_tokens)} · 输出 ${formatCompact(
        m.output_tokens
      )} · 缓存 ${formatCompact(m.cache_tokens)}${speedPart} · ${formatExact(m.call_count)} 次`;

      row.appendChild(head);
      row.appendChild(track);
      row.appendChild(sub);
      frag.appendChild(row);
    }
    els.modelsList.appendChild(frag);
  }

  function renderConversations(data) {
    const convs = Array.isArray(data.conversations) ? data.conversations : [];
    els.convsList.replaceChildren();

    if (convs.length === 0) {
      els.convsList.appendChild(
        createEmptyBox(
          state.range === "today" ? "今日暂无活跃会话" : "当前时间范围内暂无会话记录",
          false
        )
      );
      return;
    }

    const frag = document.createDocumentFragment();
    for (const c of convs) {
      const item = document.createElement("div");
      item.className = "conv-item";

      const top = document.createElement("div");
      top.className = "conv-top";

      const title = document.createElement("span");
      title.className = "conv-title";
      title.textContent = c.title || `未命名会话 (${c.short_id || "--------"})`;
      title.title = `${title.textContent}（点击展开详情）`;

      const right = document.createElement("span");
      right.className = "conv-right";

      const cost = document.createElement("span");
      cost.className = "conv-cost";
      cost.textContent = `~${formatCost(c.cost_usd)}`;

      const tokens = document.createElement("span");
      tokens.className = "conv-tokens";
      tokens.textContent = formatCompact(c.total_tokens);
      tokens.title = `总计 ${formatExact(c.total_tokens)}（输入 ${formatExact(
        c.input_tokens
      )} / 输出 ${formatExact(c.output_tokens)} / 缓存 ${formatExact(c.cache_tokens)}）`;

      right.appendChild(cost);
      right.appendChild(tokens);

      top.appendChild(title);
      top.appendChild(right);

      const meta = document.createElement("div");
      meta.className = "conv-meta";

      const model = document.createElement("span");
      model.className = "conv-model";
      const modelSuffix = c.models_count > 1 ? ` +${c.models_count - 1}` : "";
      model.textContent = `${c.primary_model || "未知模型"}${modelSuffix}`;
      model.title = model.textContent;

      const time = document.createElement("span");
      time.className = "conv-time";
      time.textContent = `${formatConvTime(c.last_ts)} · ${formatExact(c.call_count)} 次`;

      meta.appendChild(model);
      meta.appendChild(time);

      item.appendChild(top);
      item.appendChild(meta);
      item.appendChild(buildMiniBar(c.input_tokens, c.output_tokens, c.cache_tokens, c.total_tokens));

      if (state.expandedConvId && state.expandedConvId === c.short_id) {
        const exp = document.createElement("div");
        exp.className = "conv-expand";
        exp.addEventListener("click", (e) => e.stopPropagation());

        const grid = document.createElement("div");
        grid.className = "conv-expand-grid";

        const details = [
          `输入 ${formatCompact(c.input_tokens)} · 输出 ${formatCompact(c.output_tokens)}`,
          `缓存 ${formatCompact(c.cache_tokens)}`,
          `均速 ${formatSpeed(c.avg_speed_tps)}`,
          `均耗时 ${formatDuration(c.avg_duration_sec)}`,
          `估算 ${formatCost(c.cost_usd)} · 省 ${formatCost(c.savings_usd)}`,
          c.peak_ctx_used && c.ctx_limit
            ? `峰值上下文 ${formatCompact(c.peak_ctx_used)}/${formatCompact(c.ctx_limit)}`
            : `思考输出 ${formatCompact(c.thinking_tokens || 0)}`,
        ];
        for (const line of details) {
          const span = document.createElement("span");
          span.textContent = line;
          grid.appendChild(span);
        }

        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "conv-detail-btn";
        btn.textContent = `查看该会话的 ${formatExact(c.call_count)} 次请求明细 →`;
        btn.addEventListener("click", () => {
          state.reqConvFilter = c.short_id;
          state.reqLimit = 50;
          switchView("requests");
        });

        exp.appendChild(grid);
        exp.appendChild(btn);
        item.appendChild(exp);
      }

      item.addEventListener("click", () => {
        state.expandedConvId = state.expandedConvId === c.short_id ? "" : c.short_id;
        if (state.lastStats) renderConversations(state.lastStats);
      });

      frag.appendChild(item);
    }
    els.convsList.appendChild(frag);
  }

  function renderRequests(data) {
    const reqs = Array.isArray(data.requests) ? data.requests : [];
    const total = Number(data.total_requests || 0);
    els.reqsTotalLabel.textContent = `显示 ${reqs.length} / ${formatExact(total)} 条`;

    if (data.conv_short_id) {
      els.reqFilterText.textContent = `仅看会话：${data.conv_title || data.conv_short_id}`;
      els.reqFilterBar.classList.remove("hidden");
    } else {
      els.reqFilterBar.classList.add("hidden");
    }

    els.reqsList.replaceChildren();
    if (reqs.length === 0) {
      els.reqsList.appendChild(
        createEmptyBox(
          state.range === "today" ? "今日暂无请求记录" : "当前筛选条件下暂无请求记录",
          !data.conv_short_id
        )
      );
      els.reqsLoadMore.classList.add("hidden");
      return;
    }

    const frag = document.createDocumentFragment();
    for (const r of reqs) {
      const item = document.createElement("div");
      item.className = "req-item";

      const head = document.createElement("div");
      head.className = "req-head";

      const left = document.createElement("div");
      left.className = "req-head-left";

      const time = document.createElement("span");
      time.className = "req-time";
      time.textContent = formatConvTime(r.timestamp, true);

      const model = document.createElement("span");
      model.className = "req-model";
      model.textContent = r.model || "未知模型";
      model.title = r.model || "未知模型";

      left.appendChild(time);
      left.appendChild(model);

      const cost = document.createElement("span");
      cost.className = "req-cost";
      cost.textContent = `~${formatCost(r.cost_usd)}`;
      cost.title = `单次估算费用 ~${formatCost(r.cost_usd)} · 缓存节省 ${formatCost(r.savings_usd)}`;

      head.appendChild(left);
      head.appendChild(cost);
      item.appendChild(head);

      if (!data.conv_short_id && r.conv_title) {
        const convLine = document.createElement("div");
        convLine.className = "req-conv";
        convLine.textContent = r.conv_title;
        convLine.title = r.conv_title;
        item.appendChild(convLine);
      }

      const badges = document.createElement("div");
      badges.className = "req-badges";

      const addBadge = (text, extraCls = "", tip = "") => {
        const b = document.createElement("span");
        b.className = extraCls ? `req-badge ${extraCls}` : "req-badge";
        b.textContent = text;
        if (tip) b.title = tip;
        badges.appendChild(b);
      };

      if (r.speed_tps !== null && r.speed_tps !== undefined) {
        addBadge(formatSpeed(r.speed_tps), "req-badge-speed", "流式输出速度");
      }
      if (r.ttft_sec !== null && r.ttft_sec !== undefined) {
        addBadge(`首字 ${formatDuration(r.ttft_sec)}`, "", "首字延迟 (TTFT)");
      }
      if (r.total_sec !== null && r.total_sec !== undefined) {
        addBadge(
          `耗时 ${formatDuration(r.total_sec)}`,
          "",
          `总耗时 ${formatDuration(r.total_sec)}${r.gen_sec ? `（流式生成 ${formatDuration(r.gen_sec)}）` : ""}`
        );
      }
      if (r.ctx_used && r.ctx_limit) {
        addBadge(
          `上下文 ${formatCompact(r.ctx_used)} (${Number(r.ctx_pct || 0).toFixed(0)}%)`,
          "req-badge-ctx",
          `上下文窗口占用 ${formatExact(r.ctx_used)} / ${formatExact(r.ctx_limit)}`
        );
      }
      item.appendChild(badges);

      const tokLine = document.createElement("div");
      tokLine.className = "req-tokens-line";
      const thinkNote = r.thinking_tokens > 0 ? `(思考 ${formatCompact(r.thinking_tokens)})` : "";
      tokLine.textContent = `输入 ${formatCompact(r.input_tokens)} · 输出 ${formatCompact(
        r.output_tokens
      )}${thinkNote} · 缓存 ${formatCompact(r.cache_tokens)}`;
      tokLine.title = `总计 ${formatExact(r.total_tokens)}（输入 ${formatExact(
        r.input_tokens
      )} / 输出 ${formatExact(r.output_tokens)} / 缓存 ${formatExact(r.cache_tokens)}）`;
      item.appendChild(tokLine);

      item.appendChild(buildMiniBar(r.input_tokens, r.output_tokens, r.cache_tokens, r.total_tokens));
      frag.appendChild(item);
    }

    els.reqsList.appendChild(frag);

    if (reqs.length < total && state.reqLimit < 300) {
      els.reqsLoadMore.textContent = `加载更多（已显示 ${reqs.length} / ${formatExact(total)} 条）`;
      els.reqsLoadMore.classList.remove("hidden");
    } else {
      els.reqsLoadMore.classList.add("hidden");
    }
  }

  function rerenderCached() {
    syncCurrencyBtn();
    if (state.lastStats) {
      renderSummary(state.lastStats);
      renderModels(state.lastStats);
      renderConversations(state.lastStats);
    }
    if (state.lastReqs) {
      renderRequests(state.lastReqs);
    }
  }

  async function fetchActiveData(manual = false) {
    if (state.loading && !manual) return;
    state.loading = true;
    els.refreshBtn.classList.add("spinning");
    els.refreshBtn.disabled = true;

    const statsUrl = `/api/stats?range=${encodeURIComponent(state.range)}&sort=${encodeURIComponent(
      state.sort
    )}`;
    const reqsUrl = `/api/requests?range=${encodeURIComponent(
      state.range
    )}&sort=${encodeURIComponent(state.reqSort)}&conv=${encodeURIComponent(
      state.reqConvFilter
    )}&limit=${encodeURIComponent(state.reqLimit)}`;

    try {
      const promises = [fetch(statsUrl, { cache: "no-store" })];
      if (state.view === "requests") {
        promises.push(fetch(reqsUrl, { cache: "no-store" }));
      }
      const resps = await Promise.all(promises);
      for (const r of resps) {
        if (!r.ok) throw new Error(`HTTP ${r.status}`);
      }

      const statsData = await resps[0].json();
      if (statsData.usd_to_cny) state.usdToCny = Number(statsData.usd_to_cny) || 7.2;
      state.lastStats = statsData;

      showError("");
      renderSummary(statsData);
      renderModels(statsData);
      renderConversations(statsData);

      if (resps[1]) {
        const reqData = await resps[1].json();
        if (reqData.usd_to_cny) state.usdToCny = Number(reqData.usd_to_cny) || 7.2;
        state.lastReqs = reqData;
        renderRequests(reqData);
      }

      els.updatedAt.textContent = formatClock(statsData.updated_at);
      els.footerStatus.textContent = `已扫描 ${statsData.scanned_dbs || 0} 个本地库 · 每 30 秒静默刷新`;
    } catch (_err) {
      showError("本地统计服务暂不可用，稍后将自动重试。");
    } finally {
      state.loading = false;
      els.refreshBtn.classList.remove("spinning");
      els.refreshBtn.disabled = false;
    }
  }

  function switchRange(nextRange) {
    if (state.range === nextRange) return;
    state.range = nextRange;
    state.reqLimit = 50;
    for (const btn of els.rangeBtns) {
      const active = btn.dataset.range === nextRange;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    }
    fetchActiveData(true);
  }

  function switchView(nextView) {
    if (state.view === nextView) {
      if (nextView === "requests") fetchActiveData(true);
      return;
    }
    state.view = nextView;
    for (const tab of els.viewTabs) {
      const active = tab.dataset.view === nextView;
      tab.classList.toggle("active", active);
      tab.setAttribute("aria-selected", active ? "true" : "false");
    }
    els.viewOverview.classList.toggle("hidden", nextView !== "overview");
    els.viewRequests.classList.toggle("hidden", nextView !== "requests");
    fetchActiveData(true);
  }

  function switchSort(nextSort) {
    if (state.sort === nextSort) return;
    state.sort = nextSort;
    for (const btn of els.sortBtns) {
      const active = btn.dataset.sort === nextSort;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
    fetchActiveData(true);
  }

  function switchReqSort(nextSort) {
    if (state.reqSort === nextSort) return;
    state.reqSort = nextSort;
    for (const btn of els.reqSortBtns) {
      const active = btn.dataset.reqSort === nextSort;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }
    fetchActiveData(true);
  }

  function toggleCurrency() {
    state.currency = state.currency === "USD" ? "CNY" : "USD";
    saveCurrency(state.currency);
    rerenderCached();
  }

  function startPolling() {
    stopPolling();
    state.pollTimer = window.setInterval(() => {
      if (document.visibilityState === "visible") {
        fetchActiveData(false);
      }
    }, POLL_INTERVAL_MS);
  }

  function stopPolling() {
    if (state.pollTimer !== null) {
      window.clearInterval(state.pollTimer);
      state.pollTimer = null;
    }
  }

  // Event bindings
  syncCurrencyBtn();
  els.currencyBtn.addEventListener("click", toggleCurrency);
  els.perfCostBox.addEventListener("click", toggleCurrency);
  els.refreshBtn.addEventListener("click", () => fetchActiveData(true));

  for (const btn of els.rangeBtns) {
    btn.addEventListener("click", () => switchRange(btn.dataset.range));
  }
  for (const tab of els.viewTabs) {
    tab.addEventListener("click", () => switchView(tab.dataset.view));
  }
  for (const btn of els.sortBtns) {
    btn.addEventListener("click", () => switchSort(btn.dataset.sort));
  }
  for (const btn of els.reqSortBtns) {
    btn.addEventListener("click", () => switchReqSort(btn.dataset.reqSort));
  }

  els.reqFilterClear.addEventListener("click", () => {
    state.reqConvFilter = "";
    state.reqLimit = 50;
    fetchActiveData(true);
  });

  els.reqsLoadMore.addEventListener("click", () => {
    state.reqLimit = Math.min(300, state.reqLimit + 60);
    fetchActiveData(true);
  });

  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") {
      fetchActiveData(false);
    }
  });

  // Initial load & silent 30s polling
  fetchActiveData(true);
  startPolling();
})();
