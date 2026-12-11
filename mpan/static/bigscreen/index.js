/* 公众号运营数据大屏 — 前端主逻辑（无构建链、无框架）
   管线约定（探针实证）：
   - ECharts init 放布局完成后两帧（rAF x2），规避 0x0 init；
   - ResizeObserver 为主路径（窗口 resize 不覆盖栅格重排），window.resize 仅兜底，
     两路汇入同一 rAF 合批队列；
   - resize 前判 clientWidth < 2 直接跳过（echarts 无 0 尺寸告警）；
   - 字号缓存不能作为 setOption 守卫的唯一键——label 政策每次 resize 独立重估；
   - DPR 在 init 时定格：matchMedia dppx 变化时 dispose 后按新 DPR 重建（保险丝）；
   - 数据轮询 setTimeout 链（完成后再排下一次，慢请求不堆积）+ AbortController 超时
     + 失败指数退避；轮播用目标时间戳防漂移；hidden 时暂停、visible 立即补拉；
     hidden 超 30 分钟回可见即整页 reload；每日 04:30 低峰整页 reload（自愈）。 */
(function () {
  'use strict';

  var $ = function (id) { return document.getElementById(id); };
  var qs = new URLSearchParams(location.search);
  var TOKEN = qs.get('token') || '';
  var API = {
    theme: '/api/v1/bs/theme',
    data: '/api/v1/bs/data'
  };
  function url(p) {
    return p + (TOKEN ? (p.indexOf('?') < 0 ? '?' : '&') + 'token=' + encodeURIComponent(TOKEN) : '');
  }

  /* ---------------- 状态 ---------------- */
  var state = {
    themeRaw: '',
    theme: null,
    playback: { refresh_seconds: 30, carousel_seconds: 15,
                night_dim_enabled: true, night_dim_start: '22:00', night_dim_end: '07:00',
                perf: { dpr_1: false, svg: false, no_animation: true } },
    charts: {},            // key -> echarts 实例
    data: null,
    topIndex: 0,
    carouselNext: 0,
    backoffMs: 0,
    hiddenAt: 0,
    lastReloadDay: '',
    tierNow: ''
  };

  var STRIP_MAX_HEIGHT = 519;   // 与主题包 layout.strip.trigger.max_height_px 及 CSS 保持一致

  function currentTier() {
    // 档位判定用 matchMedia 镜像 CSS 断言（同一真相源；innerWidth/innerHeight 在
    // 部分仿真/嵌入环境下不跟随布局视口，CSS 媒体查询才是真正生效的那一侧）。
    var mq = function (q) { return !!(window.matchMedia && window.matchMedia(q).matches); };
    var strip = mq('(min-aspect-ratio: 37/10)') && mq('(max-height: ' + STRIP_MAX_HEIGHT + 'px)');
    var id = 'standard', label = '标准';
    if (strip) {
      id = 'strip'; label = '条带降级';
    } else if (mq('(min-aspect-ratio: 37/10)')) {
      id = 'band'; label = '条带';
    } else if (mq('(min-aspect-ratio: 21/10)') && mq('(max-aspect-ratio: 369/100)')) {
      // 上界与 CSS W 档同值镜像：[3.69, 3.7) 缝隙里 JS/CSS 同落标准档，角标不说谎
      id = 'wide'; label = '超宽';
    } else if (mq('(max-aspect-ratio: 149/100)')) {
      id = 'squarish'; label = '偏方';
    }
    return { id: id, label: label, strip: strip,
             ar: window.innerWidth / Math.max(1, window.innerHeight) };
  }

  function tierConf() {
    var t = currentTier();
    var layout = (state.theme && state.theme.layout) || {};
    var tiers = layout.tiers || [];
    var conf = null;
    var want = t.strip ? 'band' : t.id;     // 条带降级沿用条带全量档的收纳/字号配置
    for (var i = 0; i < tiers.length; i++) if (tiers[i].id === want) { conf = tiers[i]; break; }
    return { tier: t, conf: conf || {} };
  }

  /* ---------------- 主题注入 ---------------- */
  function hex(v, fallback) {
    return (typeof v === 'string' && /^#[0-9a-fA-F]{6}$/.test(v)) ? v : fallback;
  }
  function applyTheme(theme) {
    state.theme = theme;
    var tk = (theme && theme.tokens) || {};
    var root = document.documentElement.style;
    root.setProperty('--bs-bg', hex(tk.bg, '#081e32'));
    root.setProperty('--bs-panel', hex(tk.panel, '#0e2c49'));
    root.setProperty('--bs-border', hex(tk.panel_border, '#1c4269'));
    root.setProperty('--bs-text', hex(tk.text, '#e8f1fa'));
    root.setProperty('--bs-dim', hex(tk.text_dim, '#9db8d2'));
    root.setProperty('--bs-accent', hex(tk.accent, '#0075c2'));
    if (tk.font_family) root.setProperty('--bs-font', tk.font_family);
    $('hd-theme').textContent = (theme && theme.label) || '默认主题';
    var series = (tk.series && tk.series.length ? tk.series : ['#0784c2', '#37b484', '#e2943d', '#6aa2d1', '#dc5221', '#bf9e6d'])
      .map(function (c) { return hex(c, '#0075c2'); });
    var ecBase = (theme && theme.echarts) || {};
    var ecTheme = JSON.parse(JSON.stringify(ecBase));
    ecTheme.color = series;
    if (window.echarts) {
      window.echarts.registerTheme('mpa-bs', ecTheme);
    }
    state.series = series;
  }

  function fetchJSON(path, timeoutMs) {
    var ctrl = new AbortController();
    var timer = setTimeout(function () { ctrl.abort(); }, timeoutMs || 10000);
    return fetch(url(path), { signal: ctrl.signal, cache: 'no-store' })
      .then(function (r) {
        clearTimeout(timer);
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      })
      .catch(function (e) { clearTimeout(timer); throw e; });
  }

  function loadTheme(rebuild) {
    return fetchJSON(API.theme, 8000).then(function (res) {
      var raw = JSON.stringify(res.theme || {});
      var changed = raw !== state.themeRaw;
      state.themeRaw = raw;
      if (changed || rebuild) {
        applyTheme(res.theme || {});
        disposeCharts();
        buildCharts(true);
        if (state.data) renderAll(state.data);
      }
    });
  }

  /* ---------------- 图表封装 ---------------- */
  function chartBaseFont(dom) {
    var cf = (state.theme && state.theme.layout && state.theme.layout.chart_font) || {};
    var minPx = cf.min_px || 10, maxPx = cf.max_px || 22;
    var m = /\/\s*(\d+)/.exec(cf.formula || '');
    var denom = m ? parseInt(m[1], 10) : 64;
    var w = Math.max(0, dom.clientWidth);
    return Math.max(minPx, Math.min(maxPx, Math.round(w / denom)));
  }

  function perf() { return state.playback.perf || {}; }

  function makeChart(key, dom, buildOption) {
    var old = state.charts[key];
    if (old) { old.dispose(); }
    var p = perf();
    var dpr = p.dpr_1 ? 1 : (window.devicePixelRatio || 1);
    var inst = window.echarts.init(dom, 'mpa-bs', {
      renderer: p.svg ? 'svg' : 'canvas',
      devicePixelRatio: dpr
    });
    var entry = {
      inst: inst, dom: dom, buildOption: buildOption,
      lastFont: 0, lastW: 0, lastH: 0
    };
    state.charts[key] = entry;
    resizeEntry(entry, true);
    return entry;
  }

  function resizeEntry(entry, force) {
    var dom = entry.dom;
    var w = dom.clientWidth, h = dom.clientHeight;
    if (w < 2 || h < 2) return;              // 0 尺寸路径（strip 隐藏）显式跳过
    var font = chartBaseFont(dom);
    var sizeChanged = force || w !== entry.lastW || h !== entry.lastH;
    var fontChanged = font !== entry.lastFont;
    if (!sizeChanged && !fontChanged) return;
    entry.lastW = w; entry.lastH = h; entry.lastFont = font;
    // option 每次按当前容器重算（label/字号政策独立于缓存，探针坑 #1）
    entry.inst.setOption(entry.buildOption(w, h, font), { lazyUpdate: true });
    entry.inst.resize();
  }

  var pendingResize = {};
  var rafScheduled = false;
  function scheduleResize(key) {
    pendingResize[key] = true;
    if (rafScheduled) return;
    rafScheduled = true;
    requestAnimationFrame(function () {
      rafScheduled = false;
      var keys = Object.keys(pendingResize);
      pendingResize = {};
      keys.forEach(function (k) {
        var e = state.charts[k];
        if (e) resizeEntry(e, false);
      });
    });
  }

  var ro = ('ResizeObserver' in window) ? new ResizeObserver(function (entries) {
    for (var i = 0; i < entries.length; i++) {
      var target = entries[i].target;
      Object.keys(state.charts).forEach(function (k) {
        if (state.charts[k].dom === target) scheduleResize(k);
      });
    }
  }) : null;

  function observeCharts() {
    Object.keys(state.charts).forEach(function (k) {
      if (ro) ro.observe(state.charts[k].dom);
    });
  }
  if (window.addEventListener) {
    window.addEventListener('resize', function () {
      applyKpiPolicy();          // 档位/KPI 政策即时重估（不等下一次数据轮询）
      Object.keys(state.charts).forEach(function (k) { scheduleResize(k); });
    });
  }

  function disposeCharts() {
    Object.keys(state.charts).forEach(function (k) {
      try { if (ro) ro.unobserve(state.charts[k].dom); } catch (e) { /* 忽略 */ }
      state.charts[k].inst.dispose();
    });
    state.charts = {};
  }

  function buildCharts(force) {
    if (!window.echarts) return;
    var mk = function (key, domId, builder) {
      var dom = $(domId);
      if (dom) makeChart(key, dom, builder);
    };
    var series = state.series || [];
    var dim = '#9db8d2';
    try { dim = getComputedStyle(document.documentElement).getPropertyValue('--bs-dim').trim() || dim; } catch (e) { /* 忽略 */ }

    mk('channels', 'chart-channels', function (w, h, font) {
      var data = (state.data && state.data.channels) || [];
      return {
        tooltip: { trigger: 'item', formatter: '{b}: {c} 人次（{d}%）' },
        grid: { left: 6, right: 46, top: 8, bottom: 6, containLabel: true },
        xAxis: { type: 'value', show: false },
        yAxis: {
          type: 'category',
          inverse: true,
          data: data.map(function (d) { return d.name; }),
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim }
        },
        series: [{
          type: 'bar',
          data: data.map(function (d, i) {
            return { value: d.value,
                     itemStyle: { color: series[i % series.length], borderRadius: [0, 4, 4, 0] } };
          }),
          barMaxWidth: font * 1.4,
          label: { show: w > 260, position: 'right', fontSize: font, color: dim,
                   formatter: function (p) { return fmtWan(p.value); } }
        }],
        animation: !perf().no_animation
      };
    });

    mk('trend', 'chart-trend', function (w, h, font) {
      var rows = (state.data && state.data.trend) || [];
      return {
        tooltip: { trigger: 'axis' },
        legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8,
                  textStyle: { fontSize: font, color: dim } },
        grid: { left: 6, right: 10, top: font + 12, bottom: 4, containLabel: true },
        xAxis: {
          type: 'category', boundaryGap: false,
          data: rows.map(function (r) { return r.date.slice(5); }),
          axisLine: { lineStyle: { color: dim } },
          axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim, interval: Math.max(0, Math.ceil(rows.length / 8) - 1) }
        },
        yAxis: [
          { type: 'value', splitLine: { lineStyle: { opacity: 0.18 } },
            axisLabel: { fontSize: font, color: dim, formatter: function (v) { return fmtWan(v); } } },
          { type: 'value', show: w > 300, min: 0,
            splitLine: { show: false },
            axisLabel: { fontSize: font, color: dim, formatter: '{value} 篇' } }
        ],
        series: [
          { name: '新增阅读', type: 'line', smooth: true, symbol: 'none',
            data: rows.map(function (r) { return r.reads; }),
            lineStyle: { width: 2.5, color: series[0] },
            itemStyle: { color: series[0] },
            areaStyle: { opacity: 0.18, color: series[0] } },
          { name: '发文', type: 'bar', yAxisIndex: 1, barMaxWidth: font * 0.9,
            itemStyle: { color: series[2], opacity: 0.85, borderRadius: [2, 2, 0, 0] },
            data: rows.map(function (r) { return r.posts; }) }
        ],
        animation: !perf().no_animation
      };
    });

    mk('lifecycle', 'chart-lifecycle', function (w, h, font) {
      var pts = (state.data && state.data.lifecycle) || [];
      return {
        tooltip: { trigger: 'axis', valueFormatter: function (v) { return v + '%'; } },
        grid: { left: 6, right: 14, top: 14, bottom: 4, containLabel: true },
        xAxis: {
          type: 'category', boundaryGap: false,
          data: pts.map(function (p) { return p.day; }),
          axisLine: { lineStyle: { color: dim } }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim, interval: 4,
                       formatter: function (v) { return 'D' + v; } }
        },
        yAxis: {
          type: 'value', max: 100,
          axisLabel: { fontSize: font, color: dim, formatter: '{value}%' },
          splitLine: { lineStyle: { opacity: 0.18 } }
        },
        series: [{
          type: 'line', symbol: 'none', smooth: true,
          data: pts.map(function (p) { return p.pct; }),
          lineStyle: { width: 2.5, color: series[1] },
          itemStyle: { color: series[1] },
          areaStyle: { opacity: 0.15, color: series[1] },
          markLine: pts.length ? {
            silent: true, symbol: 'none',
            lineStyle: { type: 'dashed', color: dim, opacity: 0.6 },
            label: { fontSize: font, color: dim, formatter: '半程' },
            data: [{ yAxis: 50 }]
          } : undefined
        }],
        animation: !perf().no_animation
      };
    });

    // 布局完成后两帧再首绘，规避 0x0 init（探针 #2）
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        Object.keys(state.charts).forEach(function (k) { resizeEntry(state.charts[k], force); });
        observeCharts();
      });
    });
  }

  /* 数据刷新：实例常驻（7x24 不做 dispose/init 抖动），仅按当前容器重算 option。
     新建/主题切换/档位重排走 buildCharts，这里只走 setOption + resize。 */
  function updateCharts() {
    if (!window.echarts) return;
    Object.keys(state.charts).forEach(function (k) {
      var e = state.charts[k];
      var w = e.dom.clientWidth, h = e.dom.clientHeight;
      if (w < 2 || h < 2) return;
      var font = chartBaseFont(e.dom);
      e.lastW = w; e.lastH = h; e.lastFont = font;
      e.inst.setOption(e.buildOption(w, h, font), { lazyUpdate: true });
      e.inst.resize();
    });
  }

  /* ---------------- DPR 保险丝 ---------------- */
  function watchDpr() {
    if (!window.matchMedia) return;
    var dpr = window.devicePixelRatio || 1;
    var mq = window.matchMedia('(resolution: ' + dpr + 'dppx)');
    var onChange = function () {
      mq.removeEventListener ? mq.removeEventListener('change', onChange) : mq.removeListener(onChange);
      disposeCharts();
      buildCharts(true);
      if (state.data) renderAll(state.data);
      watchDpr();
    };
    mq.addEventListener ? mq.addEventListener('change', onChange) : mq.addListener(onChange);
  }

  /* ---------------- 渲染 ---------------- */
  function fmtWan(v) {
    v = Number(v) || 0;
    if (v >= 100000000) return (v / 100000000).toFixed(2).replace(/\.?0+$/, '') + ' 亿';
    if (v >= 10000) return (v / 10000).toFixed(1).replace(/\.0$/, '') + ' 万';
    return String(Math.round(v));
  }

  function renderKpi(kpi) {
    var box = $('kpi');
    box.innerHTML = '';
    (kpi || []).forEach(function (c, i) {
      var div = document.createElement('div');
      div.className = 'kpi-card';
      if (i >= 4) div.setAttribute('data-small-hide', '1');
      var valHtml;
      if (c.unit === '%') {
        valHtml = c.value.toFixed(1) + '<span class="kpi-unit">%</span>';
      } else {
        valHtml = fmtWan(c.value) + '<span class="kpi-unit">' + (c.unit || '') + '</span>';
      }
      div.innerHTML = '<div class="kpi-label">' + c.label + '</div>' +
        '<div class="kpi-value">' + valHtml + '</div>' +
        (c.subtitle ? '<div class="kpi-sub">' + c.subtitle + '</div>' : '');
      box.appendChild(div);
    });
    applyKpiPolicy();
  }

  function applyKpiPolicy() {
    var info = tierConf();
    var maxCards = (info.conf && info.conf.kpi_max_cards) || 6;
    $('kpi').classList.toggle('hide-extra', maxCards <= 4);
    document.body.classList.toggle('strip-mode', info.tier.strip);
    $('hd-tier').textContent = info.tier.strip ? '条带降级' : info.tier.label;
    $('frame').setAttribute('data-tier', info.tier.strip ? 'strip' : info.tier.id);
  }

  var TOP_TABS = [];
  function renderTops(tops) {
    TOP_TABS = tops || [];
    var tabs = $('tops-tabs');
    tabs.innerHTML = '';
    TOP_TABS.forEach(function (b, i) {
      var el = document.createElement('span');
      el.className = 'tops-tab' + (i === state.topIndex ? ' on' : '');
      el.textContent = b.label;
      tabs.appendChild(el);
    });
    renderTopBoard();
  }

  function renderTopBoard() {
    var body = $('tops-body');
    if (!TOP_TABS.length) { body.innerHTML = '<div class="tops-rows"></div>'; return; }
    if (state.topIndex >= TOP_TABS.length) state.topIndex = 0;
    var board = TOP_TABS[state.topIndex];
    var rows = board.items || [];
    Array.prototype.forEach.call($('tops-tabs').children, function (el, i) {
      el.classList && el.classList.toggle('on', i === state.topIndex);
    });
    var html = '<div class="tops-rows">';
    rows.forEach(function (r, i) {
      html += '<div class="top-row">' +
        '<span class="top-no">' + (i + 1) + '</span>' +
        '<span class="top-title">' + escapeHtml(r.title || '') + '</span>' +
        '<span class="top-val">' + (r.unit === '%' ? Number(r.value).toFixed(1) : fmtWan(r.value)) +
        (r.unit ? '<span class="top-unit">' + (r.unit === '%' ? '%' : '') + '</span>' : '') +
        '</span></div>';
    });
    html += '</div>';
    body.innerHTML = html;
  }

  function renderTicker(items) {
    var track = $('ticker-track');
    track.innerHTML = '';
    var list = items || [];
    if (!list.length) {
      track.innerHTML = '<span class="ticker-item">暂无发文记录</span>';
      return;
    }
    var frag = document.createDocumentFragment();
    for (var copy = 0; copy < 2; copy++) {          // 双份内容实现无缝滚动
      list.forEach(function (it) {
        var span = document.createElement('span');
        span.className = 'ticker-item';
        span.innerHTML = '<span class="t-date">' + escapeHtml(it.date || '') + '</span><b>' +
          escapeHtml(it.title || '') + '</b>' +
          (it.category ? '<span class="t-cat"> · ' + escapeHtml(it.category) + '</span>' : '');
        frag.appendChild(span);
      });
    }
    track.appendChild(frag);
  }

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function renderAll(data) {
    state.data = data;
    var acc = data.account || {};
    $('hd-title').textContent = (acc.name ? acc.name + ' · ' : '') + '公众号运营数据大屏';
    $('hd-sub').textContent = data.empty
      ? '暂无数据'
      : ('账号：' + (acc.name || '—') + (acc.mock ? '（演示数据）' : '') + ' · 快照口径：发表后 30 天累计阅读人数');
    $('hd-asof').textContent = data.as_of || '—';
    $('hd-gen').textContent = (data.generated_at || '').replace('T', ' ').slice(5, 16) || '—';
    $('empty-state').hidden = !data.empty;
    $('main').style.visibility = data.empty ? 'hidden' : 'visible';
    renderKpi(data.kpi);
    if (!data.empty) {
      if (Object.keys(state.charts).length) {
        updateCharts();              // 实例常驻，只刷 option（30s 轮询路径）
      } else {
        buildCharts(false);
      }
      renderTops(data.tops);
      renderTicker(data.ticker);
    }
  }

  /* ---------------- 轮播 ---------------- */
  function carouselTick() {
    var now = Date.now();
    if (document.hidden) { state.carouselNext = now + 1000; return; }   // 冻结
    if (now >= state.carouselNext) {
      if (TOP_TABS.length > 1) {
        state.topIndex = (state.topIndex + 1) % TOP_TABS.length;
        renderTopBoard();
      }
      var iv = (state.playback.carousel_seconds || 15) * 1000;
      state.carouselNext = Math.max(state.carouselNext + iv, now + 1000);   // 防漂移
    }
  }

  /* ---------------- 滚动条 ---------------- */
  var tickerX = 0, tickerLast = 0;
  function tickerFrame(ts) {
    var track = $('ticker-track');
    var vw = track.parentElement ? track.parentElement.clientWidth : 0;
    var tw = track.scrollWidth;
    if (!document.hidden && tw > vw && vw > 0) {
      if (!tickerLast) tickerLast = ts;
      var dt = Math.min(ts - tickerLast, 100);   // 帧差钳制：长隐藏回可见首帧不大跳
      tickerLast = ts;
      tickerX -= dt * 0.055;                              // 约 55px/s
      var half = tw / 2;
      if (-tickerX >= half) tickerX += half;              // 无缝回卷
      track.style.transform = 'translateX(' + tickerX.toFixed(1) + 'px)';
    } else {
      tickerLast = ts;
    }
    requestAnimationFrame(tickerFrame);
  }

  /* ---------------- 夜间降亮度 ---------------- */
  function inNightWindow(now, start, end) {
    function mins(s) {
      var m = /^(\d{1,2}):(\d{2})$/.exec(s || '');
      return m ? (parseInt(m[1], 10) * 60 + parseInt(m[2], 10)) : -1;
    }
    var cur = now.getHours() * 60 + now.getMinutes();
    var a = mins(start), b = mins(end);
    if (a < 0 || b < 0) return false;
    return a <= b ? (cur >= a && cur < b) : (cur >= a || cur < b);
  }
  function checkNight() {
    var on = state.playback.night_dim_enabled &&
      inNightWindow(new Date(), state.playback.night_dim_start, state.playback.night_dim_end);
    document.body.classList.toggle('night', !!on);
  }

  /* ---------------- 数据轮询（setTimeout 链，单飞） ---------------- */
  var stopped = false;
  var pollBusy = false;          // in-flight 守卫：亮屏补拉与排队中的旧跳并发时只保留一条链
  function poll() {
    if (stopped || pollBusy) return;
    pollBusy = true;
    fetchJSON(API.data, 15000).then(function (data) {
      state.backoffMs = 0;
      if (data.playback) state.playback = data.playback;
      renderAll(data);
      checkNight();
    }).catch(function (e) {
      state.backoffMs = state.backoffMs ? Math.min(state.backoffMs * 2, 300000) : 10000;
      console.warn('[bigscreen] 数据拉取失败，' + Math.round(state.backoffMs / 1000) + 's 后重试：', e);
      $('hd-gen').textContent = '拉取失败，重试中';
    }).then(function () {
      pollBusy = false;
      if (stopped) return;
      // 低配降载开关变化 → 重建实例（devicePixelRatio/renderer 定格于 init，换值必须重建）
      var perfRaw = JSON.stringify(state.playback.perf || {});
      if (state.lastPerfRaw !== undefined && perfRaw !== state.lastPerfRaw) buildCharts(true);
      state.lastPerfRaw = perfRaw;
      var iv = state.backoffMs || (state.playback.refresh_seconds || 30) * 1000;
      setTimeout(poll, iv);
    });
  }

  /* ---------------- 自愈 ---------------- */
  function setupVisibility() {
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        state.hiddenAt = Date.now();
      } else {
        var gone = state.hiddenAt ? (Date.now() - state.hiddenAt) : 0;
        state.hiddenAt = 0;
        if (gone > 30 * 60 * 1000) { location.reload(); return; }   // 亮屏自愈
        checkNight();
        state.carouselNext = Date.now() + 500;
        poll();                                                     // 立即补拉一跳
      }
    });
  }
  function setupDailyReload() {
    setInterval(function () {
      var n = new Date();
      var day = n.toDateString();
      if (n.getHours() === 4 && n.getMinutes() === 30 && state.lastReloadDay !== day) {
        state.lastReloadDay = day;
        location.reload();
      }
    }, 60000);
  }

  /* ---------------- 时钟 ---------------- */
  function tickClock() {
    var n = new Date();
    var p = function (x) { return (x < 10 ? '0' : '') + x; };
    $('hd-clock').textContent = p(n.getHours()) + ':' + p(n.getMinutes()) + ':' + p(n.getSeconds());
  }

  /* ---------------- 启动 ---------------- */
  function start() {
    tickClock();
    setInterval(tickClock, 1000);
    setInterval(carouselTick, 500);
    requestAnimationFrame(tickerFrame);
    setInterval(checkNight, 30000);
    setupVisibility();
    setupDailyReload();
    watchDpr();
    loadTheme(true).then(function () { return poll(); })
      .catch(function (e) {
        console.warn('[bigscreen] 主题加载失败，使用内置配色：', e);
        applyTheme(null);
        poll();
      });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start);
  } else {
    start();
  }
})();
