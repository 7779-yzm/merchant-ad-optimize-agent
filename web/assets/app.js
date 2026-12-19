/* 前端控制台：全部调用真实后端接口，无 mock。
   状态集中在 state 里，视图渲染都是纯函数式地从 state 生成。 */
(function () {
  const C = window.Charts;
  const $ = sel => document.querySelector(sel);
  const $$ = sel => Array.from(document.querySelectorAll(sel));

  const state = {
    token: null,
    refreshToken: null,
    identity: null,
    shops: [],
    shopId: null,
    runId: null,
    threadId: null,
    round: 1,
    architecture: null,
    dictionary: null,
    report: null,
    nodeMap: {},
    live: false,
    es: null,
    evalData: null,
    traceData: null,
    lastApproval: null,
    startedAt: 0,
  };

  /* ------------------------------------------------------------ 基础工具 */
  function toast(msg, ms) {
    const el = $('#toast');
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(el._t);
    el._t = setTimeout(() => { el.hidden = true; }, ms || 2600);
  }

  function fmtMoney(n, cur) {
    if (n == null || isNaN(n)) return '—';
    const symbol = cur === 'GBP' ? '£' : (cur === 'USD' ? '$' : '¥');
    if (Math.abs(n) >= 1e8) return symbol + (n / 1e8).toFixed(2) + ' 亿';
    if (Math.abs(n) >= 1e4) return symbol + (n / 1e4).toFixed(1) + ' 万';
    return symbol + Number(n).toFixed(1);
  }
  const pct = (x, d) => (x == null || isNaN(x)) ? '—' : (x * 100).toFixed(d == null ? 1 : d) + '%';
  const signedPct = (x, d) => (x == null || isNaN(x)) ? '—' : (x >= 0 ? '+' : '') + (x * 100).toFixed(d == null ? 1 : d) + '%';
  const esc = C.esc;
  const num = (n, d) => (n == null || isNaN(n)) ? '—' : Number(n).toLocaleString('zh-CN', { minimumFractionDigits: d || 0, maximumFractionDigits: d || 0 });

  async function api(path, options) {
    const opts = Object.assign({ headers: {} }, options || {});
    if (state.token) opts.headers['Authorization'] = 'Bearer ' + state.token;
    if (opts.body && typeof opts.body !== 'string') {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(path, opts);
    if (res.status === 401 && state.refreshToken) {
      const r = await fetch('/api/auth/refresh', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: state.refreshToken })
      });
      if (r.ok) {
        const data = await r.json();
        state.token = data.access.token;
        opts.headers['Authorization'] = 'Bearer ' + state.token;
        return fetch(path, opts).then(handle);
      }
    }
    return handle(res);
  }

  async function handle(res) {
    const text = await res.text();
    let data = null;
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = { detail: text }; }
    if (!res.ok) throw new Error((data && data.detail) || ('HTTP ' + res.status));
    return data;
  }

  /* ------------------------------------------------------------ 登录 */
  async function login(role, shopId) {
    const body = { role: role };
    if (role === 'merchant' && shopId) body.shop_id = shopId;
    const data = await api('/api/auth/login', { method: 'POST', body: body });
    state.token = data.access.token;
    state.refreshToken = data.refresh.token;
    state.identity = data.identity;
    state.shopId = data.identity.shop_id || state.shopId;
    renderIdentity();
  }

  function renderIdentity() {
    const i = state.identity;
    if (!i) return;
    $('#role-select').value = i.role;
    $('#llm-line').textContent = '模型网关：' + (state.architecture && state.architecture.llm.mode === 'remote' ? state.architecture.llm.model : '离线桩（模板兜底）');
    const shop = state.shops.find(s => s.shop_id === state.shopId);
    $('#shop-meta').textContent = shop ? `${shop.name} · ${shop.category}` : '—';
  }

  /* ------------------------------------------------------------ 初始化 */
  async function boot() {
    try {
      const health = await api('/api/meta/health');
      $('#env-line').textContent = `服务正常 · ${health.shops} 家店铺 · v${health.version}`;
      state.architecture = await api('/api/meta/architecture');
      state.dictionary = await api('/api/meta/dictionary');
      await login('operator');
      await loadShops();
      buildPipeline();
      renderArch();
      buildKpisFromShop();
      renderAll();
      connectMeta();
    } catch (e) {
      $('#env-line').textContent = '连接失败：' + e.message;
      toast('服务未就绪：' + e.message, 5000);
    }
  }

  async function loadShops() {
    const data = await api('/api/shops');
    state.shops = data.shops;
    const sel = $('#shop-select');
    const current = state.shopId || (state.shops[0] && state.shops[0].shop_id);
    sel.innerHTML = state.shops.map(s =>
      `<option value="${s.shop_id}" ${s.shop_id === current ? 'selected' : ''}>${esc(s.name)} · ${esc(s.shop_id)}</option>`).join('');
    state.shopId = current;
    renderIdentity();
    buildKpisFromShop();
    loadTrend(current);
  }

  async function loadTrend(shopId) {
    const box = $('#trend-chart');
    if (!box) return;
    box.innerHTML = '<div class="dim" style="padding:12px">加载中…</div>';
    try {
      const r = await api(`/api/shops/${shopId}/trend?days=21`);
      box.innerHTML = Charts.trend(r.points, { currency: r.currency });
      const hint = $('#trend-hint');
      if (hint) hint.textContent = `${r.points.length} 天 · ${r.currency} · 来自店铺日报与计划日报`;
    } catch (e) {
      box.innerHTML = '<div class="dim" style="padding:12px">走势加载失败</div>';
    }
  }

  function currentShop() {
    return state.shops.find(s => s.shop_id === state.shopId);
  }

  function buildKpisFromShop() {
    const shop = currentShop();
    const row = $('#kpi-row');
    if (!shop) { row.innerHTML = ''; return; }
    const run = shop.last_run;
    row.innerHTML = `
      <div class="kpi"><div class="k">本期 GMV（7 天）</div><div class="v">${fmtMoney(shop.gmv, shop.currency)}</div>
        <div class="d">环比 <span class="${shop.gmv_change < 0 ? 'neg' : 'pos'}">${signedPct(shop.gmv_change)}</span></div></div>
      <div class="kpi ${shop.gmv_change < -0.05 ? 'bad' : ''}"><div class="k">GMV 环比</div><div class="v">${signedPct(shop.gmv_change)}</div>
        <div class="d">${shop.site} 站 · ${shop.scale}</div></div>
      <div class="kpi"><div class="k">广告 ROI</div><div class="v">${(shop.ad_roi || 0).toFixed(2)}</div>
        <div class="d">近 7 日消耗 ${fmtMoney(shop.ad_spend, shop.currency)}</div></div>
      <div class="kpi"><div class="k">最近一次运行</div><div class="v" style="font-size:14px">${run ? run.status : '未运行'}</div>
        <div class="d">${run ? run.run_id : '点击「开始诊断」'}</div></div>`;
    $('#shop-meta').textContent = `${shop.name} · ${shop.category} · 日限额 ${fmtMoney(shop.daily_budget_cap, shop.currency)}`;
  }

  /* ------------------------------------------------------------ 节点流 */
  function buildPipeline() {
    const nodes = state.architecture.nodes;
    const groups = [
      { key: 'diagnose', title: '诊断 Agent', count: 8, note: '三轨并行' },
      { key: 'creative', title: '素材 Agent', count: 7, note: '并行供给' },
      { key: 'ads', title: '投放 Agent', count: 10, note: '五步 + 审批' },
    ];
    const wrap = $('#pipeline');
    wrap.innerHTML = groups.map(g => `
      <div class="agent-col">
        <h3>${g.title}<em>${g.count} 节点 · ${g.note}</em></h3>
        <div data-agent="${g.key}">
          ${nodes.filter(n => n.agent === g.key).map(n => `
            <div class="node idle ${n.money ? 'money' : ''}" data-node="${n.id}">
              <span class="dot"></span><span class="nid">${n.id}</span>
              <span>${esc(n.name)}</span><span class="ms"></span>
            </div>`).join('')}
        </div>
      </div>`).join('');
    state.nodeMap = {};
    nodes.forEach(n => { state.nodeMap[n.id] = n; });
  }

  function resetPipeline() {
    $$('.node').forEach(el => {
      el.className = 'node idle' + (state.nodeMap[el.dataset.node].money ? ' money' : '');
      el.querySelector('.ms').textContent = '';
    });
    $('#run-progress').style.width = '0%';
  }

  function markNode(id, status, ms) {
    const el = document.querySelector(`.node[data-node="${id}"]`);
    if (!el) return;
    const money = el.classList.contains('money');
    el.className = 'node ' + status + (money ? ' money' : '');
    if (ms != null) el.querySelector('.ms').textContent = ms + 'ms';
    const done = $$('.node.ok, .node.degraded, .node.failed').length;
    $('#run-progress').style.width = Math.min(100, (done / 25) * 100) + '%';
    const meta = $('#run-meta').children[2];
    if (meta) meta.querySelector('b').textContent = done + ' / 25';
  }

  function log(msg, cls, node) {
    const box = $('#event-log');
    const now = new Date();
    const t = now.toTimeString().slice(0, 8);
    const line = document.createElement('div');
    line.className = 'log-line' + (cls ? ' ' + cls : '');
    line.innerHTML = `<span class="t">${t}</span>${node ? `<b>${esc(node)}</b>` : ''}<span>${esc(msg)}</span>`;
    box.appendChild(line);
    box.scrollTop = box.scrollHeight;
    while (box.children.length > 300) box.removeChild(box.firstChild);
  }

  /* ------------------------------------------------------------ 运行 */
  function degradationPayload() {
    const payload = { http_rate_limit: false, vector_timeout: false, llm_unavailable: false, track_missing: null };
    $$('#degradation-list input').forEach(cb => {
      if (!cb.checked) return;
      if (cb.dataset.flag === 'track_missing') payload.track_missing = 'funnel';
      else payload[cb.dataset.flag] = true;
    });
    return payload;
  }

  async function startRun() {
    if (state.live) return;
    try {
      const degradation = degradationPayload();
      const data = await api('/api/runs', { method: 'POST', body: { shop_id: state.shopId, mode: 'prod', degradation: degradation } });
      state.runId = data.run_id;
      state.threadId = data.thread_id;
      state.round = 1;
      state.report = null;
      state.lastApproval = null;
      $('#thread-meta').textContent = '会话 ' + state.threadId;
      $('#approval-banner').hidden = true;
      $('#btn-open-approval-2').hidden = true;
      resetPipeline();
      $('#event-log').innerHTML = '';
      log('创建会话 ' + data.thread_id + '（shop_id + thread_id 双维度隔离）');
      Object.keys(degradation).forEach(k => {
        if (degradation[k]) log('已开启降级：' + k + (degradation[k] === true ? '' : '=' + degradation[k]), 'err');
      });
      state.startedAt = Date.now();
      subscription();
    } catch (e) {
      toast('启动失败：' + e.message, 4000);
    }
  }

  let currentES = null;
  function subscription() {
    if (currentES) { currentES.close(); currentES = null; }
    state.live = true;
    $('#btn-run').disabled = true;
    $('#btn-stop').disabled = false;
    const es = new EventSource(`/api/runs/${state.runId}/stream?token=${encodeURIComponent(state.token)}`);
    currentES = es;
    state.es = es;

    es.onmessage = async ev => {
      let data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      handleEvent(data);
    };
    es.onerror = () => {
      if (!state.live) return;
      es.close();
      state.live = false;
      $('#btn-run').disabled = false;
      $('#btn-stop').disabled = true;
      log('流已断开（Checkpointer 已保存进度，可重新订阅续跑）', 'err');
    };
  }

  function closeStream() {
    if (currentES) { currentES.close(); currentES = null; }
    state.live = false;
    $('#btn-run').disabled = false;
    $('#btn-stop').disabled = true;
  }

  async function handleEvent(data) {
    switch (data.type) {
      case 'connected':
        log('SSE 已连接，等待节点事件');
        break;
      case 'run_started':
        state.threadId = data.thread_id;
        state.round = data.round;
        $('#thread-meta').textContent = '会话 ' + data.thread_id;
        log(`开始执行 · ${data.shop.name} · 第 ${data.round} 轮`, null);
        $('#run-meta').children[0].querySelector('b').textContent = data.thread_id.slice(0, 12);
        $('#run-meta').children[1].querySelector('b').textContent = '第 ' + data.round + ' 轮';
        break;
      case 'round_start':
        state.round = data.round;
        log(`第 ${data.round} 轮：${data.reason}`, 'err');
        $('#run-meta').children[1].querySelector('b').textContent = '第 ' + data.round + ' 轮';
        break;
      case 'node_start':
        markNode(data.node, 'running');
        log(`${data.name} 开始`, null, data.node);
        break;
      case 'node_end':
        markNode(data.node, data.status === 'ok' ? 'ok' : (data.status === 'degraded' ? 'degraded' : (data.status === 'interrupt' ? 'degraded' : 'failed')), data.ms);
        log(`${data.name || ''} ${data.summary || ''}`, data.status === 'degraded' ? 'err' : null, data.node);
        if (data.note) log('备注：' + data.note, 'err', data.node);
        break;
      case 'state':
        renderStateChips(data.state);
        break;
      case 'interrupted':
        state.lastApproval = data.approval;
        closeStream();
        log('审批拦截：预算与出价等待人工确认', 'err', 'A6');
        $('#approval-banner').hidden = false;
        $('#approval-summary').textContent = approvalSummary(data.approval);
        $('#btn-open-approval-2').hidden = false;
        renderApprovalModal(data.approval);
        openApproval();
        toast('已挂起，等待你确认预算与出价', 4000);
        break;
      case 'rejected':
        closeStream();
        log('审批驳回，本次未执行任何写操作', 'err');
        toast('已驳回：' + (data.reason || '未填写原因'), 4000);
        await loadReport();
        break;
      case 'completed':
        closeStream();
        log(`执行完成，耗时 ${data.cost_ms}ms`, null);
        toast('诊断完成，耗时 ' + (data.cost_ms / 1000).toFixed(1) + 's');
        $('#run-meta').children[3].querySelector('b').textContent = (data.cost_ms / 1000).toFixed(1) + 's';
        await loadReport();
        break;
      case 'error':
        closeStream();
        log('错误：' + data.message, 'err');
        toast('执行失败：' + data.message, 5000);
        break;
      default:
        break;
    }
  }

  function renderStateChips(s) {
    if (!s) return;
    const box = $('#degradation-live');
    const chips = [];
    if (s.p0_count) chips.push(`<span class="tag red">P0 ${s.p0_count} 条</span>`);
    if (s.issue_count) chips.push(`<span class="tag blue">问题 ${s.issue_count} 条</span>`);
    if (s.proposal_count) chips.push(`<span class="tag">建议 ${s.proposal_count} 条</span>`);
    if (s.approval_required) chips.push(`<span class="tag">待审批</span>`);
    if (s.roi_after) chips.push(`<span class="tag green">回读 ROI ${Number(s.roi_after).toFixed(2)}</span>`);
    if (s.degraded) chips.push(`<span class="tag">存在降级</span>`);
    box.innerHTML = chips.join('');
  }

  /* ------------------------------------------------------------ 审批 */
  function approvalSummary(p) {
    if (!p) return '—';
    return `${p.shop_name} · ${p.items.length} 条动作 · 预算 ${num(p.total_budget_before)} → ${num(p.total_budget_after)}（限额 ${num(p.shop_cap)}）`;
  }

  function renderApprovalModal(p) {
    const body = $('#approval-body');
    if (!p) { body.innerHTML = '<div class="empty">没有待审批内容</div>'; return; }
    const rows = (p.items || []).map(it => {
      const field = it.action === 'bid' ? '出价' : (it.action === 'budget' ? '日预算' : (it.action === 'stop' ? '状态' : '频控'));
      const after = it.action === 'stop' ? '暂停计划' : num(it.after, 2);
      return `<tr>
        <td><b>${esc(it.plan_id)}</b><br><span class="dim">${esc(it.name)}</span></td>
        <td>${field}</td>
        <td class="num">${num(it.before, 2)}<span class="arrow">→</span>${after}</td>
        <td class="num ${it.change_pct < 0 ? 'neg' : 'pos'}">${(it.change_pct >= 0 ? '+' : '') + it.change_pct.toFixed(1)}%</td>
        <td>${esc(it.reason)}</td>
        <td>${it.violations && it.violations.length ? it.violations.map(v => `<span class="tag ${v.level === 'block' ? 'red' : ''}">${esc(v.rule_name)}</span>`).join(' ') : '<span class="dim">—</span>'}</td>
      </tr>`;
    }).join('');
    body.innerHTML = `
      <div class="warn-box">${esc(p.risk_note || '')}</div>
      <div class="kv" style="margin-bottom:12px">
        <div><span>计划动作</span><b>${(p.items || []).length} 条</b></div>
        <div><span>预算合计</span><b>${num(p.total_budget_before)} → ${num(p.total_budget_after)}</b></div>
        <div><span>店铺日限额</span><b>${num(p.shop_cap)}</b></div>
        <div><span>止损计划</span><b>${p.stoploss_count || 0} 个</b></div>
      </div>
      <div class="table-wrap"><table class="diff">
        <thead><tr><th>计划</th><th>字段</th><th>变更</th><th>幅度</th><th>原因</th><th>规则</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="6" class="dim">无需审批的动作</td></tr>'}</tbody>
      </table></div>`;
  }

  function openApproval() { $('#approval-modal').hidden = false; }
  function closeApproval() { $('#approval-modal').hidden = true; }

  async function decide(decision) {
    if (!state.runId) { toast('当前没有待审批的运行，请先开始诊断'); closeApproval(); return; }
    const reason = $('#approval-reason').value.trim();
    if (decision === 'rejected' && !reason) { toast('驳回必须填写原因'); return; }
    const scope = Number($('#approval-scope').value) || 20;
    try {
      closeApproval();
      await api(`/api/runs/${state.runId}/decision`, {
        method: 'POST',
        body: { decision: decision, reason: reason, max_change_pct: scope }
      });
      log(decision === 'approved' ? `审批通过（授权阈值 ${scope}%）` : '审批驳回：' + reason, null);
      $('#approval-banner').hidden = true;
      $('#btn-open-approval-2').hidden = true;
      subscription();
    } catch (e) {
      toast('提交失败：' + e.message, 4000);
      // 运行记录已被重置或过期：清掉本地审批态，避免反复提交同一个失效 run
      if (/不存在|not found/i.test(e.message)) {
        state.runId = null;
        state.lastApproval = null;
        $('#approval-banner').hidden = true;
        $('#btn-open-approval-2').hidden = true;
        toast('该运行已失效，请重新点「开始诊断」', 4200);
      }
    }
  }

  /* ------------------------------------------------------------ 报告渲染 */
  async function loadReport() {
    if (!state.runId) return;
    try {
      state.report = await api(`/api/runs/${state.runId}/report`);
      state.traceData = await api(`/api/runs/${state.runId}/traces`);
      renderAll();
    } catch (e) {
      toast('读取报告失败：' + e.message, 4000);
    }
  }

  function renderAll() {
    if (!state.report) return;
    const r = state.report;
    renderKpis(r);
    renderReport(r);
    renderCreative(r.creative || {});
    renderAds(r.ads || {}, r.approval || {});
    renderAudit(r);
    $$('.node').forEach(el => {
      const t = (r.trace || []).find(x => x.node === el.dataset.node);
      if (!t) return;
      markNode(t.node, t.status === 'ok' ? 'ok' : (t.status === 'degraded' ? 'degraded' : 'failed'), t.ms);
    });
  }

  function renderKpis(r) {
    const ov = r.overview || {};
    const cur = (state.shops.find(s => s.shop_id === r.shop_id) || {});
    const ads = r.ads || {};
    const issues = r.issues || [];
    const p0 = issues.filter(i => i.priority === 'P0').length;
    $('#kpi-row').innerHTML = `
      <div class="kpi"><div class="k">本期 GMV（7 天）</div><div class="v">${fmtMoney(ov.gmv, ov.currency)}</div>
        <div class="d">${ov.window ? ov.window.start + ' ~ ' + ov.window.end : ''}</div></div>
      <div class="kpi ${ov.gmv_change < -0.05 ? 'bad' : ''}"><div class="k">GMV 环比</div><div class="v">${signedPct(ov.gmv_change)}</div>
        <div class="d">同比见报告</div></div>
      <div class="kpi ${p0 ? 'warn' : ''}"><div class="k">问题清单</div><div class="v">${issues.length}</div>
        <div class="d">P0 ${p0} 条</div></div>
      <div class="kpi"><div class="k">回读 ROI</div><div class="v">${(ads.readback && ads.readback.actual_roi) ? ads.readback.actual_roi.toFixed(2) : (cur.ad_roi || 0).toFixed(2)}</div>
        <div class="d">${ads.readback ? '偏离 ' + ads.readback.deviation_pct + '%' : '尚未回读'}</div></div>`;
  }

  function renderReport(r) {
    const box = $('#report-body');
    const ov = r.overview || {};
    const cal = r.caliber || {};
    const att = r.attribution || {};
    const cons = r.consistency || {};
    const ind = r.industry || {};
    const comp = r.competitor || {};
    const ev = r.evidence || {};
    const degradeTags = (r.degradations || []).map(d => `<span class="tag">${esc(d.tag)} · ${esc(d.detail)}</span>`).join('');

    box.innerHTML = `
      <div class="grid-2">
        <div class="panel">
          <div class="panel-head"><h2>口径对账</h2>
            <span class="hint">${cal.passed ? '<span class="tag green">通过</span>' : '<span class="tag red">需复核</span>'}</span></div>
          <div class="kv">
            <div><span>恒等式</span><b style="font-size:11px">${esc(cal.identity || '')}</b></div>
            <div><span>重算 GMV</span><b>${num(cal.recomputed_gmv, 2)}</b></div>
            <div><span>报表 GMV</span><b>${num(cal.reported_gmv, 2)}</b></div>
            <div><span>误差</span><b>${cal.error_pct != null ? cal.error_pct.toFixed(4) + '%' : '—'}</b></div>
          </div>
          <div class="tiny muted" style="margin-top:8px">复购率不参与乘积：它与订单构成相关，乘进去会重复计算。这是评审时最容易被问的口径点。</div>
        </div>
        <div class="panel">
          <div class="panel-head"><h2>归因结论</h2><span class="hint">模型只做转述，不改数字</span></div>
          <p style="font-size:12.5px;line-height:1.75">${esc(r.narrative || '—')}</p>
          <div class="chip-list" style="margin-top:10px">
            <span class="chip">对数分解主导：${esc((cons.dominant_factor_log || '—'))}</span>
            <span class="chip">Shapley 主导：${esc((cons.dominant_factor_shapley || '—'))}</span>
            <span class="chip">方法一致：${cons.dominant_match ? '是' : '否'}</span>
            <span class="chip">对账误差：${att.reconcile_error != null ? att.reconcile_error.toExponential(1) : '—'}</span>
          </div>
        </div>
      </div>

      <div class="grid-2">
        <div class="chart-card"><h4>会话漏斗</h4><div class="csub">曝光会话 → 商品页浏览 → 下单 → 支付 → 复购</div>
          ${C.funnel(r.funnel || [])}</div>
        <div class="chart-card"><h4>GMV 变化归因</h4><div class="csub">四因子对数分解，贡献之和 = GMV 变化</div>
          ${C.waterfall((att.factors || []), att.total_gmv_delta)}
          <div class="tiny muted" style="margin-top:8px">量价拆解：量因子 ${pct((att.volume_price || {}).volume_weight, 0)}，价因子 ${pct((att.volume_price || {}).price_weight, 0)}</div>
        </div>
      </div>

      <div class="section-title">四结构对比</div>
      <div class="grid-2">
        ${(r.structures || []).map(dim => `
          <div class="chart-card">
            <h4>${esc(dim.title)}</h4><div class="csub">按 GMV 占比，本期 vs 上期</div>
            ${C.compareBars(dim.buckets)}
          </div>`).join('')}
      </div>

      <div class="grid-2" style="margin-top:12px">
        <div class="chart-card"><h4>同类站点份额</h4><div class="csub">${esc(comp.source || '')}</div>
          ${C.shareBars(comp.peers ? [comp.self].concat(comp.peers).filter(Boolean) : [])}</div>
        <div class="chart-card"><h4>行业因素剥离</h4><div class="csub">判断是行业问题还是自己的问题</div>
          <div class="kv">
            <div><span>本店变化</span><b class="${ind.self_change < 0 ? 'neg' : 'pos'}">${signedPct(ind.self_change)}</b></div>
            <div><span>同类大盘</span><b>${signedPct(ind.market_growth)}</b></div>
            <div><span>超额变化</span><b class="${ind.excess_change < 0 ? 'neg' : 'pos'}">${signedPct(ind.excess_change)}</b></div>
            <div><span>判定</span><b>${esc(ind.conclusion || '—')}</b></div>
          </div>
        </div>
      </div>

      <div class="section-title">问题清单（带优先级与证据）</div>
      ${(r.issues || []).map(i => `
        <div class="issue">
          <div class="issue-head">
            <span class="prio ${i.priority}">${i.priority}</span>
            <h4>${esc(i.title)}</h4>
            <span class="tag ${i.track === 'ads' ? '' : (i.track === 'competitor' ? 'blue' : 'green')}">${esc(i.dimension)}</span>
            <span class="chip">影响 ${fmtMoney(i.impact_gmv, ov.currency)}</span>
            <span class="chip">可干预 ${(i.intervenability * 100).toFixed(0)}%</span>
          </div>
          <p>${esc(i.detail)}</p>
          <div class="evid">${(i.evidence || []).map(e => `<span>${esc(e.metric)}：${e.value == null ? '—' : num(e.value, 4)}（基线 ${e.baseline == null ? '—' : num(e.baseline, 4)}）· ${esc(e.window || '')}</span>`).join('')}</div>
          <p class="dim" style="font-size:11px">处置建议：${esc(i.action_hint)}</p>
        </div>`).join('')}

      <div class="section-title">证据与校验</div>
      <div class="two-col">
        <div class="panel" style="margin:0">
          <div class="check-list">
            <div class="check"><span class="${ev.passed ? 'ok' : 'no'}">${ev.passed ? '✓' : '×'}</span>
              <div><b>整体校验</b>：${ev.passed ? '通过' : '存在偏差'}（问题 ${(ev.issue_count || 0)} 条）</div></div>
            <div class="check"><span class="${(ev.checks || {}).impact_reconcile ? 'ok' : 'no'}">${(ev.checks || {}).impact_reconcile ? '✓' : '×'}</span>
              <div><b>影响金额对账</b>：因子影响合计 ${num(ev.checks && ev.checks.impact_sum, 2)} vs GMV 变化 ${num(ev.checks && ev.checks.gmv_delta, 2)}</div></div>
            <div class="check"><span class="${(ev.checks || {}).log_reconcile ? 'ok' : 'no'}">${(ev.checks || {}).log_reconcile ? '✓' : '×'}</span>
              <div><b>对数分解对账</b>：误差 ${att.reconcile_error != null ? att.reconcile_error.toExponential(2) : '—'}</div></div>
          </div>
        </div>
        <div class="panel" style="margin:0">
          <div class="tiny muted" style="margin-bottom:6px">四结构占比合计（应等于 1）</div>
          ${((ev.checks || {}).structure_share_sum || []).map(s => `
            <div class="check"><span class="${s.ok ? 'ok' : 'no'}">${s.ok ? '✓' : '×'}</span>
              <div>${esc(s.dim)}：${s.sum_share.toFixed(4)}</div></div>`).join('')}
        </div>
      </div>

      <div class="section-title">数据来源与降级</div>
      <div class="panel" style="margin:0">
        <div class="tiny muted">数据来源：${Object.values(r.data_source || (r.overview || {}).data_source || {}).map(esc).join(' · ') || '见数据字典'}</div>
        <div class="chip-list" style="margin-top:8px">${degradeTags || '<span class="tag green">本次无降级</span>'}</div>
      </div>`;
  }

  /* ------------------------------------------------------------ 素材 */
  function renderCreative(cr) {
    const box = $('#creative-body');
    if (!cr || !cr.brief) {
      box.innerHTML = '<div class="empty">还没有素材产出。素材 Agent 与诊断并行执行，运行后这里会显示卖点、主图、脚本与 A/B 方案。</div>';
      return;
    }
    const brief = cr.brief;
    const points = cr.selling_points || [];
    const match = cr.audience_match || [];
    const images = cr.main_image || [];
    const script = cr.video_script || {};
    const ab = cr.ab_plan || {};
    const audit = cr.compliance || {};
    const retrieved = cr.retrieved || [];

    box.innerHTML = `
      <div class="panel">
        <div class="panel-head"><h2>素材 Brief</h2>
          <span class="hint">${cr.status === 'rejected' ? '<span class="tag red">本次无素材建议</span>' : '<span class="tag green">已就绪</span>'}</span></div>
        <p style="font-size:12.5px">${esc(brief.objective)}</p>
        <div class="chip-list" style="margin-top:8px">
          ${(brief.issues || []).map(i => `<span class="chip">${i.priority} · ${esc(i.title)}</span>`).join('')}
        </div>
        <div class="tiny muted" style="margin-top:8px">约束：${(brief.constraints || []).map(esc).join(' / ')}</div>
      </div>

      <div class="creative-grid">
        <div class="panel">
          <div class="panel-head"><h2>卖点提炼</h2><span class="hint">${points.length} 条</span></div>
          ${points.map(p => `<div class="copy-card" style="margin-bottom:8px">
              <div class="ver">${esc(p.angle)}</div>
              <div class="sub2" style="font-size:12.5px">${esc(p.text)}</div>
              <div class="why">依据：${esc(p.evidence)}</div></div>`).join('') || '<div class="dim">无</div>'}
          <div class="tiny muted" style="margin-top:6px">${esc(cr.selling_point_text || '')}</div>
        </div>
        <div class="panel">
          <div class="panel-head"><h2>人群匹配</h2><span class="hint">来自真实客群结构</span></div>
          ${match.map(m => `<div class="bar-row">
              <div class="lbl">${esc(m.audience)}</div>
              <div class="bar"><div class="fill" style="width:${Math.min(100, m.share * 260).toFixed(0)}%"></div></div>
              <div class="val">${pct(m.share, 1)}</div></div>
            <div class="tiny muted" style="margin:-2px 0 8px 82px">${esc(m.hook)}（优先级 ${m.priority}，占比变化 ${(m.share_delta * 100).toFixed(1)}pt）</div>`).join('') || '<div class="dim">无</div>'}
        </div>
      </div>

      <div class="section-title">主图文案（A/B/C 三版）</div>
      <div class="cards-3">
        ${images.map(c => `<div class="copy-card">
            <div class="ver">版本 ${esc(c.version)}</div>
            <h5>${esc(c.headline)}</h5>
            <div class="sub2">${esc(c.subline)}</div>
            <div class="tiny" style="margin-top:4px"><span class="tag green">${esc(c.cta)}</span></div>
            <div class="why">${esc(c.rationale)}</div></div>`).join('') || '<div class="dim">无</div>'}
      </div>

      <div class="grid-2" style="margin-top:12px">
        <div class="panel">
          <div class="panel-head"><h2>短视频脚本</h2><span class="hint">${script.duration_seconds || 0} 秒 · hook：${esc(script.hook || '')}</span></div>
          ${(script.shots || []).map(s => `<div class="script-line">
              <div class="t">${esc(s.t)}</div>
              <div><div>${esc(s.voiceover)}</div><div class="v">画面：${esc(s.visual)}</div></div></div>`).join('')}
        </div>
        <div class="panel">
          <div class="panel-head"><h2>A/B 方案</h2><span class="hint">一次只测一个变量</span></div>
          <div class="kv" style="margin-bottom:8px">
            <div><span>测试变量</span><b>${esc(ab.variable || '—')}</b></div>
            <div><span>主指标</span><b style="font-size:11px">${esc(ab.primary_metric || '—')}</b></div>
            <div><span>护栏指标</span><b style="font-size:11px">${esc(ab.guardrail_metric || '—')}</b></div>
            <div><span>周期</span><b>${ab.duration_days || '—'} 天 / ${num(ab.min_sample)} 样本</b></div>
          </div>
          ${(ab.arms || []).map(a => `<div class="copy-card" style="margin-bottom:6px">
              <div class="ver">${esc(a.arm)} 组</div><div class="sub2">${esc(a.copy)}</div>
              <div class="why">${esc(a.hypothesis)}</div></div>`).join('')}
          <div class="tiny muted" style="margin-top:6px">判定：${esc(ab.decision_rule || '')}</div>
        </div>
      </div>

      <div class="section-title">合规校验与历史素材复用</div>
      <div class="grid-2">
        <div class="panel" style="margin:0">
          <div class="check-list">
            <div class="check"><span class="${audit.passed ? 'ok' : 'no'}">${audit.passed ? '✓' : '×'}</span>
              <div>禁用词检查：${audit.passed ? '通过' : '命中 ' + (audit.hits || []).length + ' 处'}（共 ${audit.checked || 0} 段文案）</div></div>
            ${(audit.hits || []).map(h => `<div class="check"><span class="no">×</span><div>「${esc(h.word)}」出现在：${esc(h.text)}</div></div>`).join('')}
          </div>
        </div>
        <div class="panel" style="margin:0">
          <div class="tiny muted" style="margin-bottom:6px">向量检索复用（${cr.retrieved_mode || 'vector'}）</div>
          ${retrieved.map(x => `<div class="copy-card" style="margin-bottom:6px">
              <div class="ver">相似度 ${(x.score * 100).toFixed(0)}% · 提升 ${x.roi_lift_pct}%</div>
              <div class="sub2" style="font-size:12px">${esc(x.title)}</div></div>`).join('') || '<div class="dim">无命中</div>'}
        </div>
      </div>`;
  }

  /* ------------------------------------------------------------ 投放 */
  function renderAds(ads, approval) {
    const box = $('#ads-body');
    if (!ads.plans || !ads.plans.length) {
      box.innerHTML = '<div class="empty">还没有投放建议。运行诊断后，投放 Agent 会先做账户体检，再产出出价与预算方案。</div>';
      return;
    }
    const sum = ads.budget_summary || {};
    const composed = ads.composed || {};
    const rb = ads.readback || {};
    const st = ads.stoploss || {};
    const plans = ads.plans || [];
    const diagMap = {};
    (ads.diagnostics || []).forEach(d => { diagMap[d.plan_id] = d; });
    const exec = ads.executions || [];
    const approvalState = approval && approval.decision ? approval.decision : 'pending';

    box.innerHTML = `
      <div class="cards-3">
        <div class="mini-card"><div class="t">日预算合计</div><div class="m">${num(sum.budget_before)} → ${num(sum.budget_after)}</div>
          <div class="s">店铺限额 ${num(sum.shop_cap)}，剩余 ${num(sum.headroom)}</div></div>
        <div class="mini-card"><div class="t">当前加权 ROI</div><div class="m">${(sum.roi_before || 0).toFixed(2)}</div>
          <div class="s">目标 ${(sum.target_roi || 0).toFixed(2)} · 止损 ${sum.stoploss_count || 0} 个</div></div>
        <div class="mini-card"><div class="t">审批状态</div><div class="m" style="font-size:15px">${approvalState === 'approved' ? '已通过' : (approvalState === 'rejected' ? '已驳回' : '待确认')}</div>
          <div class="s">${approval.actor ? '处理人 ' + esc(approval.actor) : '预算与出价不进自动执行路径'}</div></div>
      </div>

      <div class="section-title">账户体检（6 类规则约束）</div>
      <div class="table-wrap"><table>
        <thead><tr><th>计划</th><th>渠道</th><th>日预算</th><th>出价</th><th>消耗</th><th>ROI</th><th>频次</th><th>规则命中</th></tr></thead>
        <tbody>${plans.map(p => {
          const d = diagMap[p.plan_id] || {};
          const hits = (d.violations || []);
          return `<tr>
            <td><b>${esc(p.plan_id)}</b><br><span class="dim">${esc(p.name)}</span></td>
            <td>${esc(p.channel)}</td>
            <td class="num">${num(p.daily_budget)}</td>
            <td class="num">${p.bid.toFixed(2)}</td>
            <td class="num">${num(p.spend)}</td>
            <td class="num ${p.roi < 1.8 ? 'neg' : 'pos'}">${p.roi.toFixed(2)}</td>
            <td class="num ${p.freq > 6 ? 'neg' : ''}">${p.freq.toFixed(1)}</td>
            <td>${hits.map(h => `<span class="tag ${h.level === 'block' ? 'red' : (h.level === 'warn' ? '' : 'blue')}" title="${esc(h.message)}">${esc(h.rule_name)}</span>`).join(' ') || '<span class="dim">—</span>'}</td>
          </tr>`;
        }).join('')}</tbody>
      </table></div>

      <div class="section-title">调整方案（${(ads.proposals || []).length} 条）</div>
      <div class="table-wrap"><table>
        <thead><tr><th>计划</th><th>动作</th><th>变更</th><th>幅度</th><th>预估 ROI</th><th>原因</th><th>审批</th></tr></thead>
        <tbody>${(ads.proposals || []).map(p => `<tr>
            <td><b>${esc(p.plan_id)}</b><br><span class="dim">${esc(p.name)}</span></td>
            <td>${({ bid: '出价', budget: '预算', stop: '止损', freq: '频控' })[p.action] || p.action}</td>
            <td class="num">${num(p.before, 2)}<span class="arrow">→</span>${num(p.after, 2)}</td>
            <td class="num ${p.change_pct < 0 ? 'neg' : 'pos'}">${(p.change_pct >= 0 ? '+' : '') + p.change_pct.toFixed(1)}%</td>
            <td class="num">${p.roi_before.toFixed(2)} → ${p.roi_after_estimate.toFixed(2)}</td>
            <td class="dim" style="font-size:11px">${esc(p.reason)}</td>
            <td>${p.blocked ? '<span class="tag red">规则拒绝</span>' : (p.needs_approval ? '<span class="tag">需人工</span>' : '<span class="tag green">自动</span>')}</td>
          </tr>`).join('')}</tbody>
      </table></div>
      <div class="panel" style="margin-top:10px">
        <div class="tiny muted" style="margin-bottom:4px">策略说明（模型只转述已算好的结论）</div>
        <p style="font-size:12.5px;white-space:pre-wrap">${esc(composed.narrative || '—')}</p>
      </div>

      <div class="section-title">执行与回读</div>
      <div class="grid-2">
        <div class="panel" style="margin:0">
          <div class="panel-head"><h2>执行下发</h2><span class="hint">${exec.length} 条</span></div>
          ${exec.length ? `<div class="table-wrap"><table>
            <thead><tr><th>计划</th><th>动作</th><th>变更</th><th>状态</th></tr></thead>
            <tbody>${exec.map(e => `<tr><td>${esc(e.plan_id)}</td><td>${esc(e.action)}</td>
              <td class="num">${num(e.before, 2)} → ${num(e.after, 2)}</td>
              <td>${e.status === 'applied' ? '<span class="tag green">已下发</span>' : '<span class="tag red">失败</span>'}</td></tr>`).join('')}</tbody>
          </table></div>` : '<div class="dim">尚未执行</div>'}
        </div>
        <div class="panel" style="margin:0">
          <div class="panel-head"><h2>效果回读（${rb.window_hours || 24}h）</h2>
            <span class="hint">${rb.within_threshold === true ? '<span class="tag green">阈值内</span>' : (rb.within_threshold === false ? '<span class="tag red">偏离超阈值</span>' : '')}</span></div>
          ${rb.actual_roi != null ? `
            ${C.roiPair(rb.predicted_roi, rb.actual_roi)}
            <div class="kv" style="margin-top:6px">
              <div><span>预测 ROI</span><b>${rb.predicted_roi.toFixed(2)}</b></div>
              <div><span>实际 ROI</span><b>${rb.actual_roi.toFixed(2)}</b></div>
              <div><span>偏离</span><b class="${rb.within_threshold ? 'pos' : 'neg'}">${rb.deviation_pct}%</b></div>
              <div><span>阈值</span><b>${rb.threshold_pct}%</b></div>
            </div>
            <div class="tiny muted" style="margin-top:8px">处置：${esc(st.reason || '—')}</div>
          ` : '<div class="dim">尚未回读</div>'}
        </div>
      </div>

      ${(ads.executions && ads.executions.length) ? `
      <div class="section-title">计划级回读明细</div>
      <div class="table-wrap"><table>
        <thead><tr><th>计划</th><th>动作</th><th>预测 ROI</th><th>实际 ROI</th><th>偏离</th><th>实际消耗</th></tr></thead>
        <tbody>${(rb.items || []).map(i => `<tr>
          <td>${esc(i.plan_id)}</td><td>${esc(i.action)}</td>
          <td class="num">${i.predicted_roi.toFixed(2)}</td><td class="num">${i.actual_roi.toFixed(2)}</td>
          <td class="num ${i.deviation_pct > 12 ? 'neg' : 'pos'}">${i.deviation_pct}%</td>
          <td class="num">${num(i.actual_spend)}</td></tr>`).join('')}</tbody>
      </table></div>` : ''}

      ${(ads.settle && ads.settle.summary) ? `
      <div class="section-title">结案与沉淀</div>
      <div class="panel" style="margin:0">
        <p style="font-size:12.5px">${esc(ads.settle.summary)}</p>
        <div class="chip-list" style="margin-top:8px">
          <span class="chip">ROI ${(ads.settle.roi_before || 0).toFixed(2)} → ${(ads.settle.roi_after || 0).toFixed(2)}</span>
          <span class="chip">动作 ${ads.settle.executions} 条</span>
          <span class="chip">记忆 #${ads.settle.memory_id || '—'}</span>
        </div>
      </div>` : ''}`;
  }

  /* ------------------------------------------------------------ 审计 */
  function renderAudit(r) {
    const box = $('#audit-body');
    const tr = state.traceData || { llm: [], tools: [], executions: [], readbacks: [] };
    const degs = r.degradations || [];
    const trace = r.trace || [];
    const totalMs = trace.reduce((s, t) => s + (t.ms || 0), 0);

    box.innerHTML = `
      <div class="cards-3">
        <div class="mini-card"><div class="t">节点耗时合计</div><div class="m">${totalMs} ms</div><div class="s">${trace.length} 个节点</div></div>
        <div class="mini-card"><div class="t">模型调用</div><div class="m">${tr.llm.length} 次</div><div class="s">5 个调用点，均走网关</div></div>
        <div class="mini-card"><div class="t">工具调用</div><div class="m">${tr.tools.length} 次</div><div class="s">规则 / MCP / 向量 / HTTP</div></div>
      </div>

      <div class="section-title">节点执行明细</div>
      <div class="table-wrap"><table>
        <thead><tr><th>节点</th><th>名称</th><th>Agent</th><th>状态</th><th>耗时</th><th>结论</th></tr></thead>
        <tbody>${trace.map(t => `<tr>
          <td><b>${esc(t.node)}</b></td><td>${esc(t.name)}</td>
          <td>${({ diagnose: '诊断', creative: '素材', ads: '投放' })[t.agent] || t.agent}</td>
          <td>${t.status === 'ok' ? '<span class="tag green">成功</span>' : (t.status === 'degraded' ? '<span class="tag">降级</span>' : '<span class="tag red">失败</span>')}</td>
          <td class="num">${t.ms || 0}ms</td>
          <td class="dim" style="font-size:11px">${esc(t.summary || '')}</td></tr>`).join('')}</tbody>
      </table></div>

      <div class="section-title">模型调用（Langfuse 等价链路）</div>
      <div class="table-wrap"><table>
        <thead><tr><th>节点</th><th>调用点</th><th>模型</th><th>提供方</th><th>耗时</th><th>状态</th></tr></thead>
        <tbody>${tr.llm.map(l => `<tr>
          <td>${esc(l.node)}</td><td>${esc(l.call_point)}</td><td>${esc(l.model)}</td>
          <td>${l.provider === 'remote' ? '<span class="tag blue">remote</span>' : '<span class="tag">template</span>'}</td>
          <td class="num">${l.latency_ms}ms</td>
          <td>${l.degraded ? '<span class="tag">降级</span>' : '<span class="tag green">ok</span>'} <span class="dim">${esc(l.status)}</span></td></tr>`).join('') || '<tr><td colspan="6" class="dim">本次运行没有模型调用</td></tr>'}</tbody>
      </table></div>

      <div class="section-title">工具调用</div>
      <div class="table-wrap"><table>
        <thead><tr><th>节点</th><th>工具</th><th>层</th><th>耗时</th><th>状态</th></tr></thead>
        <tbody>${tr.tools.map(t => `<tr>
          <td>${esc(t.node)}</td><td class="mono" style="font-size:11px">${esc(t.tool)}</td>
          <td><span class="tag ${t.layer === 'rule' ? 'green' : (t.layer === 'llm' ? 'blue' : '')}">${esc(t.layer)}</span></td>
          <td class="num">${t.latency_ms}ms</td>
          <td>${t.degraded ? '<span class="tag">降级</span>' : '<span class="tag green">ok</span>'}</td></tr>`).join('') || '<tr><td colspan="5" class="dim">无工具调用</td></tr>'}</tbody>
      </table></div>

      <div class="section-title">规则复算与降级</div>
      <div class="two-col">
        <div class="panel" style="margin:0">
          <div class="kv">
            <div><span>规则签名</span><b class="mono">${esc(((r.ads || {}).rules || {}).signature || '—')}</b></div>
            <div><span>复算一致</span><b>${((r.ads || {}).rules || {}).recompute_equal ? '是' : '—'}</b></div>
            <div><span>命中规则</span><b>${((r.ads || {}).rules || {}).violation_count || 0} 条</b></div>
            <div><span>执行记录</span><b>${tr.executions.length} 条</b></div>
          </div>
        </div>
        <div class="panel" style="margin:0">
          <div class="chip-list">${degs.map(d => `<span class="tag">L${d.level} ${esc(d.type)} · ${esc(d.detail)}</span>`).join('') || '<span class="tag green">本次无降级</span>'}</div>
        </div>
      </div>

      <div class="section-title">评测口径</div>
      <div id="eval-box" class="panel"><div class="dim">加载中…</div></div>

      <div class="section-title">检查点与审计日志</div>
      <div class="two-col">
        <div class="panel" style="margin:0" id="ckpt-box"><div class="dim">加载中…</div></div>
        <div class="panel" style="margin:0" id="audit-log-box"><div class="dim">加载中…</div></div>
      </div>`;

    loadEval();
    loadCheckpoints();
    loadAuditLogs();
  }

  async function loadEval() {
    const box = $('#eval-box');
    if (!box) return;
    try {
      const data = state.evalData || await api('/api/eval');
      state.evalData = data;
      const offline = data.offline || [];
      const prod = data.production || {};
      const mape = offline.find(x => x.metric && x.metric.indexOf('MAPE') >= 0) || {};
      const cons = offline.find(x => x.metric && x.metric.indexOf('一致率') >= 0) || {};
      const stop = offline.find(x => x.metric && x.metric.indexOf('止损') >= 0) || {};
      box.innerHTML = `
        <div class="cards-3" style="margin-bottom:10px">
          <div class="mini-card"><div class="t">ROI 预测 MAPE（离线回测）</div><div class="m">${mape.value != null ? (mape.value * 100).toFixed(1) + '%' : '—'}</div>
            <div class="s">样本 ${mape.sample_size || 0}，生产口径 ${(prod.roi_mape * 100).toFixed(0)}%</div></div>
          <div class="mini-card"><div class="t">归因主导因子一致率</div><div class="m">${cons.value != null ? (cons.value * 100).toFixed(1) + '%' : '—'}</div>
            <div class="s">样本 ${cons.sample_size || 0} 个窗口，生产一致率 ${(prod.human_agreement * 100).toFixed(0)}%</div></div>
          <div class="mini-card"><div class="t">止损回测 · 可挽回效能缺口</div><div class="m">${stop.avoided_loss != null ? num(stop.avoided_loss) : '—'}</div>
            <div class="s">命中阈值 ${stop.triggered || 0} 次 · 及时识别 ${stop.timely_rate != null ? (stop.timely_rate * 100).toFixed(0) + '%' : '—'}</div></div>
        </div>
        <div class="two-col">
          <div class="tiny muted">
            <b>离线（本演示实时计算，可复算）</b><br>
            MAPE 公式：${esc(mape.formula || 'pred=0.6×上周+0.4×上上周')}<br>
            方法一致率：${esc(cons.note || '')}<br>
            止损：${esc(stop.note || '')}
          </div>
          <div class="tiny muted">
            <b>生产期（项目上线统计，不重算）</b><br>
            单店诊断 P50 ${prod.diagnosis_minutes_p50} 分钟 · 建议产出 ${prod.suggestion_minutes} 分钟<br>
            与资深投手一致率 ${(prod.human_agreement * 100).toFixed(0)}% · ROI 偏差 ≤${(prod.roi_mape * 100).toFixed(0)}%<br>
            覆盖 ${num(prod.shops_covered)} 家店铺 / ${(prod.budget_covered / 1e8).toFixed(1)} 亿预算
          </div>
        </div>
        <div class="tiny muted" style="margin-top:8px">${esc(data.disclaimer || '')}</div>`;
    } catch (e) {
      box.innerHTML = '<div class="dim">评测加载失败：' + esc(e.message) + '</div>';
    }
  }

  async function loadCheckpoints() {
    const box = $('#ckpt-box');
    if (!box || !state.threadId) return;
    try {
      const data = await api(`/api/threads/${state.threadId}/checkpoints`);
      box.innerHTML = `<div class="panel-head"><h2>检查点</h2><span class="hint">${esc(data.isolation_key)}</span></div>
        <div class="table-wrap"><table><thead><tr><th>#</th><th>节点</th><th>时间</th><th>状态大小</th></tr></thead>
        <tbody>${data.checkpoints.slice(-12).map(c => `<tr><td class="num">${c.seq}</td><td>${esc(c.node)}</td>
          <td class="dim">${esc((c.created_at || '').replace('T', ' ').slice(0, 19))}</td>
          <td class="num">${(c.state_size / 1024).toFixed(1)} KB</td></tr>`).join('')}</tbody></table></div>`;
    } catch (e) {
      box.innerHTML = '<div class="dim">检查点加载失败</div>';
    }
  }

  async function loadAuditLogs() {
    const box = $('#audit-log-box');
    if (!box) return;
    try {
      const data = await api('/api/audit?limit=12');
      box.innerHTML = `<div class="panel-head"><h2>操作审计</h2><span class="hint">最近 12 条</span></div>
        <div class="table-wrap"><table><thead><tr><th>时间</th><th>操作人</th><th>动作</th><th>对象</th></tr></thead>
        <tbody>${data.logs.map(l => `<tr><td class="dim">${esc(l.ts.replace('T', ' ').slice(5, 19))}</td>
          <td>${esc(l.actor)}<br><span class="tiny muted">${esc(l.role_name || l.role)}</span></td>
          <td class="mono" style="font-size:10.5px">${esc(l.action)}</td>
          <td class="dim" style="font-size:10.5px">${esc(l.resource)}</td></tr>`).join('')}</tbody></table></div>`;
    } catch (e) {
      box.innerHTML = '<div class="dim">审计日志加载失败</div>';
    }
  }

  /* ------------------------------------------------------------ 架构页 */
  function renderArch() {
    const box = $('#arch-body');
    const a = state.architecture;
    const d = state.dictionary;
    if (!a) return;
    box.innerHTML = `
      <div class="section-title">六层架构（自下而上）</div>
      <div class="layer-list">
        ${a.layers.map(l => `<div class="layer"><h4>${esc(l.name)}</h4>
          <div class="items">${l.items.map(i => `<span>${esc(i)}</span>`).join('')}</div></div>`).join('')}
      </div>

      <div class="section-title">25 个节点分工（黄色 = 涉及花钱，必须人工确认）</div>
      <div class="node-grid">
        ${a.nodes.map(n => `<div class="node-cell ${n.money ? 'money' : ''}">
          <div class="nid">${n.id} · ${n.kind}</div>
          <div class="nm">${esc(n.name)}</div>
          <div class="ag">${esc(n.agent_name)}</div></div>`).join('')}
      </div>

      <div class="section-title">6 类规则约束（能枚举、能复算的都在这里）</div>
      <div class="two-col">
        <div>${a.rules.map(r => `<div class="rule-item"><b>${esc(r.name)}</b><span class="code mono">${esc(r.code)}</span><br>
          <span class="tiny muted">${esc(r.desc)}</span></div>`).join('')}</div>
        <div>
          <div class="section-title" style="margin-top:0">三级降级</div>
          ${Object.entries(a.degradation).map(([k, v]) => `<div class="rule-item">
            <b>L${v.level} ${esc(v.name)}</b><span class="code mono">${esc(k)}</span><br>
            <span class="tiny muted">${esc(v.effect)}</span></div>`).join('')}
        </div>
      </div>

      <div class="section-title">数据字典</div>
      <div class="two-col">
        <div class="panel" style="margin:0">
          <div class="tiny muted" style="margin-bottom:6px">公开数据来源</div>
          ${d.data_sources.map(s => `<div class="rule-item"><b>${esc(s.name)}</b> · ${esc(s.rows)}<br>
            <span class="tiny muted">${esc(s.usage)}</span></div>`).join('')}
          <div class="tiny muted" style="margin-top:6px">${esc(d.disclaimer)}</div>
        </div>
        <div class="panel" style="margin:0">
          <div class="tiny muted" style="margin-bottom:6px">指标口径与推导</div>
          <div class="kv" style="margin-bottom:8px">
            ${Object.entries(d.metrics).map(([k, v]) => `<div><span>${esc(k)}</span><b style="font-size:10.5px">${esc(v)}</b></div>`).join('')}
          </div>
          ${d.derived.map(x => `<div class="rule-item"><b>${esc(x.field)}</b><br>
            <span class="tiny muted">${esc(x.formula)}${x.note ? ' · ' + esc(x.note) : ''}</span></div>`).join('')}
        </div>
      </div>`;
  }

  function connectMeta() {
    if (!state.architecture) return;
    $('#llm-line').textContent = '模型网关：' + (state.architecture.llm.mode === 'remote' ? state.architecture.llm.model : '离线桩（模板兜底）');
  }

  /* ------------------------------------------------------------ 事件绑定 */
  function bind() {
    $$('.nav-item').forEach(btn => {
      btn.addEventListener('click', () => {
        $$('.nav-item').forEach(b => b.classList.toggle('active', b === btn));
        $$('.view').forEach(v => v.classList.toggle('active', v.id === 'view-' + btn.dataset.view));
        if (btn.dataset.view === 'arch') renderArch();
      });
    });

    $('#btn-run').addEventListener('click', startRun);
    $('#btn-stop').addEventListener('click', () => {
      closeStream();
      toast('已断开前端订阅，后端检查点仍保留，可重新订阅续跑', 4000);
    });

    $('#shop-select').addEventListener('change', async e => {
      state.shopId = e.target.value;
      if (state.identity && state.identity.role === 'merchant') {
        await login('merchant', state.shopId);
      }
      buildKpisFromShop();
      renderIdentity();
      loadTrend(state.shopId);
    });

    $('#role-select').addEventListener('change', async e => {
      const role = e.target.value;
      await login(role, state.shopId);
      await loadShops();
      toast(role === 'operator' ? '已切换为投手端：可见全部店铺' : '已切换为商家端：仅可见本店');
    });

    $('#btn-refresh').addEventListener('click', async () => {
      await loadShops();
      if (state.runId) await loadReport();
      toast('已刷新');
    });

    $('#btn-open-approval').addEventListener('click', () => {
      if (state.lastApproval) { renderApprovalModal(state.lastApproval); openApproval(); }
    });
    $('#btn-open-approval-2').addEventListener('click', () => {
      if (state.lastApproval) { renderApprovalModal(state.lastApproval); openApproval(); }
    });
    $('#btn-close-approval').addEventListener('click', closeApproval);
    $('#btn-approve').addEventListener('click', () => decide('approved'));
    $('#btn-reject').addEventListener('click', () => decide('rejected'));

    $('#btn-export').addEventListener('click', () => {
      if (!state.report) { toast('还没有报告'); return; }
      const blob = new Blob([JSON.stringify(state.report, null, 2)], { type: 'application/json' });
      const a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = `diagnosis-${state.report.shop_id}-${state.report.run_id}.json`;
      a.click();
      URL.revokeObjectURL(a.href);
    });
  }

  document.addEventListener('DOMContentLoaded', () => {
    bind();
    boot();
  });
})();
