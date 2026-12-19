/* 轻量 SVG 图表：不依赖任何 CDN，离线可用。
   图表只负责表达数值关系，不做业务计算。 */
(function (global) {
  const PALETTE = {
    green: '#3E7A5F', greenLight: '#7FAE95', amber: '#A9762F', red: '#B4553F',
    line: '#DDE4DD', ink3: '#8A988F', paper: '#fff'
  };

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  function fmt(n, digits) {
    if (n == null || isNaN(n)) return '—';
    const d = digits == null ? 0 : digits;
    return Number(n).toLocaleString('zh-CN', { minimumFractionDigits: d, maximumFractionDigits: d });
  }

  function pct(x, digits) {
    if (x == null || isNaN(x)) return '—';
    return (x * 100).toFixed(digits == null ? 1 : digits) + '%';
  }

  /** 漏斗：每一层宽度按占首层比例 */
  function funnel(stages) {
    if (!stages || !stages.length) return '<div class="dim" style="padding:12px">暂无数据</div>';
    const max = stages[0].count || 1;
    const h = 30, gap = 6, w = 520, labelW = 86, valueW = 118;
    const height = stages.length * (h + gap);
    let out = `<svg viewBox="0 0 ${w} ${height}" width="100%" height="${height}" role="img">`;
    stages.forEach((s, i) => {
      const y = i * (h + gap);
      const bw = Math.max(4, (s.count / max) * (w - labelW - valueW));
      const color = i === 0 ? PALETTE.green : (i === stages.length - 1 ? PALETTE.amber : PALETTE.greenLight);
      out += `<text x="0" y="${y + h / 2 + 4}" font-size="11" fill="#55655C">${esc(s.stage)}</text>`;
      out += `<rect x="${labelW}" y="${y + 4}" width="${bw}" height="${h - 8}" rx="4" fill="${color}" opacity="${1 - i * 0.11}"></rect>`;
      const count = fmt(s.count);
      const rate = s.rate == null ? '' : ` · ${pct(s.rate, 1)}`;
      out += `<text x="${labelW + bw + 8}" y="${y + h / 2 + 4}" font-size="10.5" fill="#55655C">${count}${rate}</text>`;
    });
    out += '</svg>';
    return out;
  }

  /** 结构对比：成对横条（本期 vs 上期） */
  function compareBars(buckets, opts) {
    if (!buckets || !buckets.length) return '<div class="dim" style="padding:12px">暂无数据</div>';
    const options = opts || {};
    const max = Math.max.apply(null, buckets.map(b => Math.max(b.cur || 0, b.prev || 0)).concat([0.01]));
    let out = '<div style="display:flex;flex-direction:column;gap:7px">';
    buckets.forEach(b => {
      const curW = (b.cur / max) * 100, prevW = (b.prev / max) * 100;
      const delta = b.delta || 0;
      const cls = delta < 0 ? 'neg' : 'pos';
      const sign = delta > 0 ? '+' : '';
      out += `<div class="bar-row">
        <div class="lbl" title="${esc(b.bucket)}">${esc(b.bucket)}</div>
        <div style="flex:1;display:flex;flex-direction:column;gap:2px">
          <div class="bar" style="height:9px"><div class="fill" style="width:${curW.toFixed(1)}%"></div></div>
          <div class="bar" style="height:5px;background:#F4F7F4"><div class="fill" style="width:${prevW.toFixed(1)}%;background:#C9D8CF"></div></div>
        </div>
        <div class="val"><span class="num">${pct(b.cur, 1)}</span><br><span class="tiny ${cls}">${sign}${(delta * 100).toFixed(1)}pt</span></div>
      </div>`;
    });
    out += '</div>';
    if (options.legend !== false) {
      out += '<div class="tiny muted" style="margin-top:6px">上：本期占比　下：上期占比</div>';
    }
    return out;
  }

  /** 归因瀑布：各因子对 GMV 变化的贡献 */
  function waterfall(factors, totalDelta) {
    if (!factors || !factors.length) return '<div class="dim" style="padding:12px">暂无数据</div>';
    const w = 560, rowH = 30, labelW = 82, valueW = 96;
    const maxAbs = Math.max.apply(null, factors.map(f => Math.abs(f.impact_gmv)).concat([1]));
    const height = factors.length * rowH + 8;
    const zeroX = labelW + (w - labelW - valueW) / 2;
    const scale = (w - labelW - valueW) / 2 / maxAbs;
    let out = `<svg viewBox="0 0 ${w} ${height}" width="100%" height="${height}">`;
    out += `<line x1="${zeroX}" y1="0" x2="${zeroX}" y2="${height}" stroke="${PALETTE.line}" stroke-dasharray="3 3"></line>`;
    factors.forEach((f, i) => {
      const y = i * rowH + 4;
      const v = f.impact_gmv || 0;
      const bw = Math.max(2, Math.abs(v) * scale);
      const x = v >= 0 ? zeroX : zeroX - bw;
      const color = v >= 0 ? PALETTE.green : PALETTE.red;
      out += `<text x="0" y="${y + 17}" font-size="11" fill="#55655C">${esc(f.label || f.key)}</text>`;
      out += `<rect x="${x}" y="${y + 5}" width="${bw}" height="16" rx="3" fill="${color}" opacity=".85"></rect>`;
      out += `<text x="${zeroX + (v >= 0 ? bw + 8 : -bw - 8)}" y="${y + 17}" font-size="10.5" text-anchor="${v >= 0 ? 'start' : 'end'}" fill="#55655C">${v >= 0 ? '+' : '−'}${fmt(Math.abs(v))} · ${pct(f.weight, 0)}</text>`;
    });
    out += '</svg>';
    return out;
  }

  /** ROI 预测 vs 实际 的紧凑对照 */
  function roiPair(predicted, actual) {
    if (predicted == null || actual == null) return '<div class="dim">暂无回读</div>';
    const max = Math.max(predicted, actual, 0.001);
    const w = 300, h = 16;
    const pw = (predicted / max) * (w - 40), aw = (actual / max) * (w - 40);
    return `<svg viewBox="0 0 ${w} 52" width="100%" height="52">
      <text x="0" y="12" font-size="10" fill="#8A988F">预测</text>
      <rect x="34" y="4" width="${pw.toFixed(1)}" height="10" rx="3" fill="#C9D8CF"></rect>
      <text x="${34 + pw + 6}" y="13" font-size="10" fill="#55655C">${predicted.toFixed(2)}</text>
      <text x="0" y="34" font-size="10" fill="#8A988F">实际</text>
      <rect x="34" y="26" width="${aw.toFixed(1)}" height="10" rx="3" fill="${PALETTE.green}"></rect>
      <text x="${34 + aw + 6}" y="35" font-size="10" fill="#55655C">${actual.toFixed(2)}</text>
    </svg>`;
  }

  /** 站点份额条形 */
  function shareBars(items) {
    if (!items || !items.length) return '<div class="dim">暂无数据</div>';
    const max = Math.max.apply(null, items.map(i => Math.max(i.share_cur || 0, i.share_prev || 0)).concat([0.01]));
    return items.map(i => {
      const w = ((i.share_cur || 0) / max) * 100;
      const wPrev = (i.share_prev || 0) ? 0 : 0;
      return `<div class="bar-row">
        <div class="lbl" title="${esc(i.peer)}">${esc(i.peer)}${i.is_self ? ' ★' : ''}</div>
        <div class="bar"><div class="fill" style="width:${w.toFixed(1)}%;background:${i.is_self ? PALETTE.green : '#C9D8CF'}"></div></div>
        <div class="val">${pct(i.share_cur, 2)}</div>
      </div>`;
    }).join('');
  }

  /** 日走势：柱=成交额，线=广告消耗（双轴独立缩放） */
  function trend(points, opts) {
    if (!points || points.length < 2) return '<div class="dim" style="padding:12px">数据不足</div>';
    const o = opts || {};
    const w = 920, h = 210, padL = 56, padR = 14, padT = 12, padB = 24;
    const iw = w - padL - padR, ih = h - padT - padB;
    const gmv = points.map(p => p.gmv || 0);
    const spend = points.map(p => p.ad_spend || 0);
    const maxG = Math.max.apply(null, gmv.concat([1]));
    const maxS = Math.max.apply(null, spend.concat([1]));
    const step = iw / points.length;
    const bw = Math.max(3, step * 0.56);
    const yG = v => padT + ih - (v / maxG) * ih * 0.86;
    const yS = v => padT + ih - (v / maxS) * ih * 0.70;
    let out = `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" role="img">`;
    // 网格与左轴（GMV）
    for (let i = 0; i <= 3; i++) {
      const v = (maxG / 3) * i, y = yG(v);
      out += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="${PALETTE.line}" stroke-width="1"></line>`;
      out += `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" font-size="9.5" text-anchor="end" fill="#8A988F">${fmt(v)}</text>`;
    }
    points.forEach((p, i) => {
      const x = padL + i * step + (step - bw) / 2;
      out += `<rect x="${x.toFixed(1)}" y="${yG(p.gmv || 0).toFixed(1)}" width="${bw.toFixed(1)}" height="${(padT + ih - yG(p.gmv || 0)).toFixed(1)}" rx="2" fill="${PALETTE.greenLight}"></rect>`;
    });
    const line = points.map((p, i) => `${(padL + i * step + step / 2).toFixed(1)},${yS(p.ad_spend || 0).toFixed(1)}`).join(' ');
    out += `<polyline points="${line}" fill="none" stroke="${PALETTE.amber}" stroke-width="1.8"></polyline>`;
    points.forEach((p, i) => {
      out += `<circle cx="${(padL + i * step + step / 2).toFixed(1)}" cy="${yS(p.ad_spend || 0).toFixed(1)}" r="2.2" fill="${PALETTE.amber}"></circle>`;
      if (i % Math.ceil(points.length / 8) === 0 || i === points.length - 1) {
        out += `<text x="${(padL + i * step + step / 2).toFixed(1)}" y="${h - 8}" font-size="9" text-anchor="middle" fill="#8A988F">${esc(p.date.slice(5))}</text>`;
      }
    });
    out += `<text x="${w - padR}" y="${h - 8}" font-size="9" text-anchor="end" fill="#8A988F">${esc(o.currency || '')}</text></svg>`;
    return out + `<div class="tiny muted" style="margin-top:4px">柱=成交额（左轴） · 线=广告消耗（按自身峰值缩放）</div>`;
  }

  global.Charts = { funnel, compareBars, waterfall, roiPair, shareBars, trend, fmt, pct, esc };
})(window);
