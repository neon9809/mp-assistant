/* 公众号运营数据大屏 — 前端主逻辑（无构建链、无框架）
   管线约定（探针实证）：
   - 档位边界只在主题包：currentTier() 用视口宽高比与主题数值直接比较（区间 [min_ar, max_ar)），
     分档写 #frame 的 data-tier / data-grid / data-compact / data-low / data-strip，
     CSS 只按属性选择器出栅格（不再有媒体查询镜像与手写比例常量）；
   - 尺度单位 --u 由 CSS clamp 定义，图表字号 = 主题 chart_base_px（1080p 设计像素）× u/10；
   - ECharts init 放布局完成后两帧（rAF x2），规避 0x0 init；
   - ResizeObserver 为主路径：每个图容器带 data-chart-key，回调只调度变化的图；
     window.resize 仅兜底，rAF 合批；
   - resize 前判 clientWidth < 2 直接跳过（echarts 无 0 尺寸告警）；
   - DPR 在 init 时定格：matchMedia dppx 变化时 dispose 后按新 DPR 重建；
   - 数据轮询 setTimeout 链（默认 300s）+ AbortController 超时 + 失败指数退避；
   - 榜单轮播：① 7 日增量榜每次停留 2 个周期，其余各 1 个周期（默认 15s → 一轮 90s）；
     tab 可点击切换（start() 对静态容器一次性委托）并重置停留计时；
   - 全局字号倍率 settings [bigscreen].font_scale 随 playback 下发（v0.1.16）：
     --font-scale/--fs 驱动全部 CSS 字号，chartBaseFont 乘倍率且 clamp 上下限随倍率缩放；
   - 滚动条 rAF 按视口缩放速度（55 × vw/1920 px/s），悬停暂停，内容不超宽停止 rAF；
   - hidden 时暂停、visible 立即补拉；hidden 超 30 分钟回可见即整页 reload；
     每日 04:30 低峰整页 reload（自愈）。 */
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
    playback: { refresh_seconds: 300, carousel_seconds: 15,
                night_dim_enabled: true, night_dim_start: '22:00', night_dim_end: '07:00',
                perf: { dpr_1: false, svg: false, no_animation: true } },
    charts: {},            // key -> echarts 实例
    data: null,
    topIndex: 0,
    topStarted: false,
    carouselNext: 0,
    backoffMs: 0,
    hiddenAt: 0,
    lastReloadDay: '',
    tierNow: '',
    chartBasePx: 15,
    chartLabelMinWidth: 0,
    fontScale: 1
  };

  var TIER_LABELS = { portrait: '竖屏', squarish: '偏方', standard: '标准',
                      wide: '超宽', band: '条带' };

  function numOr(v, d) {
    return (typeof v === 'number' && isFinite(v)) ? v : d;
  }

  /* ---------------- 档位判定（唯一来源 = 主题包） ---------------- */
  function currentTier() {
    var layout = (state.theme && state.theme.layout) || {};
    var tiers = layout.tiers || [];
    var w = window.innerWidth, h = window.innerHeight;
    var ar = w / Math.max(1, h);
    var trig = (layout.strip && layout.strip.trigger) || {};
    var stripMin = numOr(trig.min_ar, Infinity);
    var stripMaxH = numOr(trig.max_height_px, -1);
    var strip = ar >= stripMin && h <= stripMaxH;
    var hit = null;
    for (var i = 0; i < tiers.length; i++) {
      var t = tiers[i];
      var lo = numOr(t.min_ar, -Infinity);
      var hi = numOr(t.max_ar, Infinity);
      if (ar >= lo && ar < hi) { hit = t; break; }
    }
    if (!hit && tiers.length) {
      // 区间不完整时取 min_ar 最小的档兜底（避免竖屏落到最后一个 band 档；P2-8）
      var best = tiers[0], bestLo = numOr(tiers[0].min_ar, -Infinity);
      for (var j = 1; j < tiers.length; j++) {
        var lo2 = numOr(tiers[j].min_ar, -Infinity);
        if (lo2 < bestLo) { best = tiers[j]; bestLo = lo2; }
      }
      hit = best;
    }
    var id = hit ? String(hit.id || 'standard') : 'standard';
    return { id: id, label: TIER_LABELS[id] || id, strip: strip, ar: ar,
             w: w, h: h, conf: hit || {} };
  }

  function applyLayout() {
    var info = currentTier();
    var layout = (state.theme && state.theme.layout) || {};
    var frame = $('frame');
    var grid = (info.conf && info.conf.grid) || 'three-col';
    frame.setAttribute('data-grid', grid);
    frame.setAttribute('data-tier', info.strip ? 'strip' : info.id);

    var shortCfg = layout.short || {};
    var compactMax = numOr(shortCfg.compact_max_height_px, 0);
    var lowMax = numOr(shortCfg.low_max_height_px, 0);
    var trig = (layout.strip && layout.strip.trigger) || {};
    var bandMin = numOr(trig.min_ar, Infinity);
    var compact = !info.strip && info.h <= compactMax;
    var low = !info.strip && info.h <= lowMax && info.ar < bandMin;
    frame.setAttribute('data-compact', compact ? '1' : '0');
    frame.setAttribute('data-low', low ? '1' : '0');
    frame.setAttribute('data-strip', info.strip ? '1' : '0');

    // 主题字号（1080p 设计像素）→ CSS 变量 / JS 字号缓存
    var font = (info.conf && info.conf.font) || {};
    var kpiPx = numOr(font.kpi_value_px, 40);
    frame.style.setProperty('--kpi-scale', String(kpiPx / 10));
    state.chartBasePx = numOr(font.chart_base_px, 15);
    state.chartLabelMinWidth = numOr(layout.chart_label_min_width, 0);

    // 全局字号倍率（settings [bigscreen].font_scale 随 playback 下发，唯一来源）
    var fs = numOr(state.playback && state.playback.font_scale, 1);
    fs = Math.min(2, Math.max(0.5, fs));       // 后端 _clamp_float 已钳制，前端再兜底一次
    state.fontScale = fs;
    document.documentElement.style.setProperty('--font-scale', String(fs));

    // 模块可见性：条带降级按 keep_modules；低矮降级只留页头 + KPI + 滚动条
    var keep = (layout.strip && layout.strip.keep_modules) || ['header', 'kpi', 'ticker'];
    var mods = document.querySelectorAll('[data-module]');
    for (var i = 0; i < mods.length; i++) {
      var el = mods[i];
      var name = el.getAttribute('data-module');
      var visible = true;
      if (info.strip) visible = keep.indexOf(name) >= 0;
      else if (low) visible = (name === 'header' || name === 'kpi' || name === 'ticker');
      if (visible) el.removeAttribute('data-hidden');
      else el.setAttribute('data-hidden', '1');
    }

    $('hd-tier').textContent = info.strip ? '条带降级' : info.label;
    document.body.classList.toggle('strip-mode', info.strip);
    document.body.classList.toggle('portrait-mode', grid === 'single-col');
    state.tierNow = info.id;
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
    applyLayout();     // 主题即布局：先设 data-tier / data-grid，再建图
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
  function uPixels() {
    // CSS 自定义属性在 getComputedStyle 里是未解析的 clamp 文本；用探针元素的
    // 实际渲染宽度拿到 --u 的最终像素值（与样式表同一真相源，含 clamp 上下限）。
    var probe = $('u-probe');
    if (!probe) return 10;
    var r = probe.getBoundingClientRect();
    return (r && r.width > 0) ? r.width : 10;
  }

  function chartBaseFont() {
    // 主题设计像素（按 1080p 解释）× 当前 --u / 10 × 全局字号倍率；clamp 上下限随倍率缩放
    // fs=1 时与旧版 clamp 12–36 逐位一致（像素基线）
    var fs = state.fontScale || 1;
    var f = Math.round((state.chartBasePx || 15) * uPixels() / 10 * fs);
    return Math.max(Math.max(8, Math.round(12 * fs)), Math.min(Math.round(36 * fs), f));
  }

  function perf() { return state.playback.perf || {}; }
  function colorAt(i) {
    var s = state.series || [];
    if (!s.length) s = ['#0784c2', '#37b484', '#e2943d', '#6aa2d1', '#dc5221', '#bf9e6d'];
    return s[i % s.length];
  }
  function palette() {
    var dim = '#9db8d2', text = '#e8f1fa';
    try {
      var cs = getComputedStyle(document.documentElement);
      dim = cs.getPropertyValue('--bs-dim').trim() || dim;
      text = cs.getPropertyValue('--bs-text').trim() || text;
    } catch (e) { /* 忽略 */ }
    return { dim: dim, text: text };
  }

  function makeChart(key, dom, buildOption) {
    var old = state.charts[key];
    if (old) { old.inst.dispose(); }
    var p = perf();
    var dpr = p.dpr_1 ? 1 : (window.devicePixelRatio || 1);
    try { dom.setAttribute('data-chart-key', key); } catch (e) { /* 忽略 */ }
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
    if (w < 2 || h < 2) return;              // 0 尺寸路径（模块隐藏）显式跳过
    var font = chartBaseFont();
    var sizeChanged = force || w !== entry.lastW || h !== entry.lastH;
    var fontChanged = font !== entry.lastFont;
    if (!sizeChanged && !fontChanged) return;
    entry.lastW = w; entry.lastH = h; entry.lastFont = font;
    // option 每次按当前容器重算（label/字号政策独立于缓存）
    // replaceMerge：宽度变窄隐藏"发文"、无粉丝数据隐藏净增线时，系列能真正从图上移除
    entry.inst.setOption(entry.buildOption(w, h, font),
                         { lazyUpdate: true, replaceMerge: ['series', 'yAxis'] });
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
    // 只调度变化的图（data-chart-key），不再每 entry 遍历全部图
    for (var i = 0; i < entries.length; i++) {
      var target = entries[i].target;
      var key = target && target.getAttribute ? target.getAttribute('data-chart-key') : '';
      if (key && state.charts[key]) scheduleResize(key);
    }
  }) : null;

  function observeCharts() {
    Object.keys(state.charts).forEach(function (k) {
      if (ro) ro.observe(state.charts[k].dom);
    });
  }
  if (window.addEventListener) {
    window.addEventListener('resize', function () {
      applyLayout();            // 档位/紧凑/低矮/模块可见性即时重估
      Object.keys(state.charts).forEach(function (k) { scheduleResize(k); });
      tickerWake();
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
    var pal = palette();
    var dim = pal.dim, text = pal.text;

    /* A-1 渠道构成：本期（近 30 天）vs 上期（前 30 天）分组横条，条上标占比 */
    mk('channels', 'chart-channels', function (w, h, font) {
      var cur = (state.data && state.data.channels) || [];
      var prev = (state.data && state.data.channels_previous) || [];
      var names = cur.map(function (d) { return d.name; });
      if (!names.length) names = prev.map(function (d) { return d.name; });
      var curMap = {}, prevMap = {};
      cur.forEach(function (d) { curMap[d.name] = d; });
      prev.forEach(function (d) { prevMap[d.name] = d; });
      var hasPrev = prev.some(function (d) { return Number(d.value) > 0; });
      var showLabel = w > (state.chartLabelMinWidth || 0);
      var seriesArr = [{
        name: '本期', type: 'bar', barMaxWidth: Math.max(8, font * 1.05),
        itemStyle: { color: colorAt(0), borderRadius: [0, 4, 4, 0] },
        data: names.map(function (n) {
          var d = curMap[n] || { value: 0, pct: 0 };
          // v0.1.16：柱长 = 期内占比（0–100，xAxis.max=100），与柱上标签同口径；绝对人次只在 tooltip
          return { value: Number(d.pct) || 0, pct: Number(d.pct) || 0 };
        }),
        label: { show: showLabel, position: 'right', fontSize: font, color: dim,
                 formatter: function (p) {
                   var pct = (p.data && p.data.pct != null) ? Number(p.data.pct) : 0;
                   return pct.toFixed(1) + '%';
                 } }
      }];
      if (hasPrev) {
        seriesArr.push({
          name: '上期', type: 'bar', barMaxWidth: Math.max(8, font * 1.05),
          itemStyle: { color: colorAt(3), opacity: 0.55, borderRadius: [0, 4, 4, 0] },
          data: names.map(function (n) {
            var d = prevMap[n] || { value: 0, pct: 0 };
            return { value: Number(d.pct) || 0, pct: Number(d.pct) || 0 };
          }),
          label: { show: showLabel, position: 'right', fontSize: font, color: dim,
                   formatter: function (p) {
                     var pct = (p.data && p.data.pct != null) ? Number(p.data.pct) : 0;
                     return pct.toFixed(1) + '%';
                   } }
        });
      }
      return {
        tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' },
          textStyle: { fontSize: font },
          formatter: function (params) {
            if (!params || !params.length) return '';
            var idx = params[0].dataIndex;
            var name = names[idx] || '';
            var c = curMap[name] || { value: 0, pct: 0 };
            var p = prevMap[name] || { value: 0, pct: 0 };
            return escapeHtml(name) + '<br/>本期 ' + fmtWan(c.value) + ' 人次（' +
              Number(c.pct || 0).toFixed(1) + '%）<br/>上期 ' + fmtWan(p.value) +
              ' 人次（' + Number(p.pct || 0).toFixed(1) + '%）';
          } },
        legend: { show: hasPrev, top: 0, right: 0, itemWidth: 12, itemHeight: 8,
                  textStyle: { fontSize: font, color: dim } },
        grid: { left: 4, right: showLabel ? font * 4.2 : 8,
                top: hasPrev ? font + 10 : 6, bottom: 4, containLabel: true },
        xAxis: { type: 'value', show: false, max: 100 },   // 柱长严格表示占比
        yAxis: {
          type: 'category', inverse: true,
          data: names,
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim }
        },
        series: seriesArr,
        animation: !perf().no_animation
      };
    });

    /* A-2 近 12 个月渠道构成 100% 堆叠条 */
    mk('channelsTrend', 'chart-channels-trend', function (w, h, font) {
      var rows = (state.data && state.data.channels_trend) || [];
      var names = (rows.length && rows[0].items) ? rows[0].items.map(function (x) { return x.name; }) : [];
      var months = rows.map(function (r) { return String(r.month || '').slice(2); });
      // 渠道固定语义色（后端 BIG_COLORS 下发）：与上图「本期/上期」主题系列色区分（L2）
      var nameColor = {};
      ((rows.length && rows[0].items) || []).forEach(function (x) {
        if (x && x.name) nameColor[x.name] = x.color;
      });
      var seriesArr = names.map(function (n, i) {
        return {
          name: n, type: 'bar', stack: 'total', barMaxWidth: font * 1.8,
          itemStyle: { color: nameColor[n] || colorAt(i),
                       borderRadius: i === names.length - 1 ? [3, 3, 0, 0] : 0 },
          data: rows.map(function (r) {
            var it = (r.items || []).filter(function (x) { return x.name === n; })[0];
            return it ? (Number(it.pct) || 0) : 0;
          })
        };
      });
      return {
        tooltip: { trigger: 'axis', textStyle: { fontSize: font },
          formatter: function (params) {
          if (!params || !params.length) return '';
          var r = rows[params[0].dataIndex];
          if (!r) return '';
          var lines = [escapeHtml(r.month || '')];
          (r.items || []).forEach(function (it) {
            lines.push(escapeHtml(it.name) + ': ' + fmtWan(it.value) + '（' +
              Number(it.pct || 0).toFixed(1) + '%）');
          });
          return lines.join('<br/>');
        } },
        legend: { show: names.length > 0, top: 0, right: 0, itemWidth: 12, itemHeight: 8,
                  textStyle: { fontSize: Math.max(8, font - 1), color: dim } },
        grid: { left: 4, right: 4, top: font + 6, bottom: 2, containLabel: true },
        xAxis: {
          type: 'category', data: months,
          axisLine: { lineStyle: { color: dim } }, axisTick: { show: false },
          axisLabel: { fontSize: Math.max(8, font - 1), color: dim,
                       interval: Math.max(0, Math.ceil(months.length / 6) - 1) }   // L5：少月份不藏当前月
        },
        yAxis: { type: 'value', max: 100, show: false },
        series: seriesArr,
        animation: !perf().no_animation
      };
    });

    /* B 近 30 天增长趋势：新增阅读 + MA7 + 每日发文 + 每日净增粉丝 */
    mk('trend', 'chart-trend', function (w, h, font) {
      var rows = (state.data && state.data.trend) || [];
      var dates = rows.map(function (r) { return String(r.date || '').slice(5); });
      var reads = rows.map(function (r) { return Number(r.reads) || 0; });
      var posts = rows.map(function (r) { return Number(r.posts) || 0; });
      var hasFans = rows.some(function (r) {
        return r.fans !== null && r.fans !== undefined && r.fans !== '';
      });
      var fans = rows.map(function (r) {
        if (!hasFans || r.fans === null || r.fans === undefined || r.fans === '') return null;
        return Number(r.fans) || 0;
      });
      var ma = reads.map(function (_, i) {
        if (i < 6) return null;
        var s = 0;
        for (var k = i - 6; k <= i; k++) s += reads[k];
        return Math.round(s / 7);
      });
      var showPosts = w > 300;
      var showRight = showPosts || hasFans;
      var yAxis = [{ type: 'value', splitLine: { lineStyle: { opacity: 0.18 } },
        axisLabel: { fontSize: font, color: dim,
                     formatter: function (v) { return fmtWan(v); } } }];
      if (showRight) {
        yAxis.push({ type: 'value', show: true, min: 0, splitLine: { show: false },
          // L1：右轴同时承载「发文（篇）/净增粉丝（人）」，只显数值，单位交给图例与 tooltip
          axisLabel: { fontSize: font, color: dim, formatter: '{value}' } });
      }
      var seriesArr = [
        { name: '新增阅读', type: 'line', smooth: true, symbol: 'none', data: reads,
          lineStyle: { width: 2.5, color: colorAt(0) }, itemStyle: { color: colorAt(0) },
          areaStyle: { opacity: 0.16, color: colorAt(0) } },
        { name: 'MA7', type: 'line', smooth: true, symbol: 'none', data: ma,
          lineStyle: { width: 2, type: 'dashed', color: colorAt(3) },
          itemStyle: { color: colorAt(3) } }
      ];
      if (showPosts) {
        seriesArr.push({ name: '发文', type: 'bar', yAxisIndex: 1,
          barMaxWidth: font * 0.9,
          itemStyle: { color: colorAt(2), opacity: 0.8, borderRadius: [2, 2, 0, 0] },
          data: posts });
      }
      if (hasFans) {
        seriesArr.push({ name: '净增粉丝', type: 'line', smooth: true, symbol: 'none',
          data: fans, yAxisIndex: showRight ? 1 : 0,
          lineStyle: { width: 2, color: colorAt(1) }, itemStyle: { color: colorAt(1) } });
      }
      return {
        tooltip: { trigger: 'axis', textStyle: { fontSize: font } },
        legend: { top: 0, right: 0, itemWidth: 12, itemHeight: 8,
                  textStyle: { fontSize: font, color: dim } },
        grid: { left: 6, right: showRight ? 8 : 10, top: font + 12, bottom: 4,
                containLabel: true },
        xAxis: {
          type: 'category', boundaryGap: false, data: dates,
          axisLine: { lineStyle: { color: dim } }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim,
                       interval: Math.max(0, Math.ceil(rows.length / 8) - 1) }
        },
        yAxis: yAxis,
        series: seriesArr,
        animation: !perf().no_animation
      };
    });

    /* C 分类效能：近 30 天分类 × 阅读量（y 轴单行分类名；条尾两行 = 阅读值 / 篇数·完读率） */
    mk('categories', 'chart-categories', function (w, h, font) {
      var cats = (state.data && state.data.categories) || [];
      // 矮主区（chart 高度 < 280px：偏方/紧凑/竖屏等）行带不足以放两行柱尾标签：
      // 自动降为单行「阅读值 · X 篇 · 完读率 Y%」，避免相邻行相碰（v0.1.16 实机验收修补）
      var compactish = h < 280;
      return {
        tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' },
          textStyle: { fontSize: font },
          formatter: function (params) {
            if (!params || !params.length) return '';
            var c = cats[params[0].dataIndex];
            if (!c) return '';
            return escapeHtml(c.name) + '<br/>阅读 ' + fmtWan(c.reads) + ' · 发文 ' +
              (c.posts || 0) + ' 篇<br/>完读率中位 ' +
              (c.finish_median != null
                ? Number(c.finish_median).toFixed(1) + '%（n=' + c.n + '）' : '—');
          } },
        grid: { left: 6, right: font * (compactish ? 13 : 9.5), top: 4, bottom: 4, containLabel: true },
        xAxis: { type: 'value', show: false },
        yAxis: {
          type: 'category', inverse: true,
          data: cats.map(function (c) { return c.name; }),
          axisLine: { show: false }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim }   // 单行分类名：默认与刻度垂直居中
        },
        series: [{
          type: 'bar',
          data: cats.map(function (c) { return Number(c.reads) || 0; }),
          barMaxWidth: font * 1.1,
          itemStyle: { color: function (p) { return colorAt(p.dataIndex); },
                       borderRadius: [0, 4, 4, 0] },
          label: { show: true, position: 'right', fontSize: compactish ? Math.max(9, font - 1) : font,
            color: dim,
            formatter: function (p) {
              var c = cats[p.dataIndex] || {};
              var meta = (c.posts || 0) + ' 篇 · 完读率 ' +
                (c.finish_median != null ? Math.round(c.finish_median) + '%' : '—');
              if (compactish) return fmtWan(p.value) + ' · ' + meta;
              return '{v|' + fmtWan(p.value) + '}\n{m|' + meta + '}';
            },
            rich: {
              v: { fontSize: font, color: text, fontWeight: 600, lineHeight: font * 1.15 },
              m: { fontSize: Math.max(8, font - 1), color: dim, lineHeight: font * 1.1 }
            }
          }
        }],
        animation: !perf().no_animation
      };
    });

    /* D 生命周期：中位线 + 25–75 分位带 + 样本数 tooltip + D7/D14 参考线 */
    mk('lifecycle', 'chart-lifecycle', function (w, h, font) {
      var pts = (state.data && state.data.lifecycle) || [];
      var days = pts.map(function (p) { return String(p.day); });
      var lower = pts.map(function (p) { return Number(p.p25) || 0; });
      var band = pts.map(function (p) {
        return Math.max(0, (Number(p.p75) || 0) - (Number(p.p25) || 0));
      });
      var med = pts.map(function (p) { return Number(p.pct) || 0; });
      var markData = [{ yAxis: 50, label: { formatter: '半程' } }];
      if (days.indexOf('7') >= 0) markData.push({ xAxis: '7', label: { formatter: 'D7' } });
      if (days.indexOf('14') >= 0) markData.push({ xAxis: '14', label: { formatter: 'D14' } });
      return {
        tooltip: { trigger: 'axis', textStyle: { fontSize: font },
          formatter: function (params) {
          if (!params || !params.length) return '';
          var p = pts[params[0].dataIndex];
          if (!p) return '';
          return 'D' + p.day + '<br/>中位 ' + Number(p.pct).toFixed(1) + '%<br/>25–75 分位 ' +
            Number(p.p25).toFixed(1) + '% – ' + Number(p.p75).toFixed(1) +
            '%<br/>样本 n=' + p.n + ' 篇';
        } },
        grid: { left: 6, right: 14, top: 14, bottom: 4, containLabel: true },
        xAxis: {
          type: 'category', boundaryGap: false, data: days,
          axisLine: { lineStyle: { color: dim } }, axisTick: { show: false },
          axisLabel: { fontSize: font, color: dim, interval: 4,
                       formatter: function (v) { return 'D' + v; } }
        },
        yAxis: {
          type: 'value', max: 100,
          axisLabel: { fontSize: font, color: dim, formatter: '{value}%' },
          splitLine: { lineStyle: { opacity: 0.18 } }
        },
        series: [
          { name: 'p25', type: 'line', stack: 'band', symbol: 'none', data: lower,
            lineStyle: { width: 0, opacity: 0 }, areaStyle: { opacity: 0 },
            silent: true, z: 1 },
          { name: 'p75', type: 'line', stack: 'band', symbol: 'none', data: band,
            lineStyle: { width: 0, opacity: 0 },
            areaStyle: { color: colorAt(1), opacity: 0.16 }, silent: true, z: 1 },
          { name: '中位', type: 'line', symbol: 'none', smooth: true, data: med,
            lineStyle: { width: 2.5, color: colorAt(1) },
            itemStyle: { color: colorAt(1) },
            markLine: pts.length ? {
              silent: true, symbol: 'none',
              lineStyle: { type: 'dashed', color: dim, opacity: 0.6 },
              label: { fontSize: font, color: dim },
              data: markData
            } : undefined }
        ],
        animation: !perf().no_animation
      };
    });

    // 布局完成后两帧再首绘，规避 0x0 init
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        Object.keys(state.charts).forEach(function (k) { resizeEntry(state.charts[k], force); });
        observeCharts();
      });
    });
  }

  /* 数据刷新：实例常驻，仅按当前容器重算 option。 */
  function updateCharts() {
    if (!window.echarts) return;
    Object.keys(state.charts).forEach(function (k) {
      var e = state.charts[k];
      var w = e.dom.clientWidth, h = e.dom.clientHeight;
      if (w < 2 || h < 2) return;
      var font = chartBaseFont();
      e.lastW = w; e.lastH = h; e.lastFont = font;
      e.inst.setOption(e.buildOption(w, h, font),
                       { lazyUpdate: true, replaceMerge: ['series', 'yAxis'] });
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
    return fmtNum(v);   // L4/N2：<1 万带千分位，与副行/页头 fmtNum 风格一致
  }
  function fmtNum(v) {
    return String(Math.round(Number(v) || 0)).replace(/\B(?=(\d{3})+(?!\d))/g, ',');
  }
  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function safeUrl(u) {
    var s = String(u == null ? '' : u).trim();
    return /^https?:\/\//i.test(s) ? s : '';
  }

  function renderStatus(data) {
    var st = data.status || {};
    var empty = !!data.empty;
    $('st-reads').textContent = empty ? '—' : fmtWan(st.total_reads || 0);
    $('st-posts').textContent = empty ? '—' : (Number(st.total_posts || 0) + ' 篇');
    var delay = Number(st.delay_days || 0);
    var delayEl = $('st-delay');
    delayEl.textContent = empty ? '—' : (delay + ' 天');
    delayEl.classList.toggle('warn', !empty && delay > 1);
    var syncEl = $('st-sync');
    var map = { running: '同步中', success: '同步正常', partial: '部分成功', failed: '同步失败' };
    var code = st.sync_status || '';
    syncEl.textContent = map[code] || '未同步';
    syncEl.className = 'hd-v' + (code === 'success' ? ' ok'
      : (code === 'failed' ? ' bad' : (code ? ' warn' : '')));
    if (st.sync_at) syncEl.title = '最近同步：' + String(st.sync_at).replace('T', ' ');
  }

  function renderKpi(kpi) {
    var box = $('kpi');
    box.innerHTML = '';
    (kpi || []).forEach(function (c) {
      var div = document.createElement('div');
      div.className = 'kpi-card';
      var valHtml;
      if (c.value === null || c.value === undefined) {
        valHtml = '—';
      } else if (c.unit === '%') {
        valHtml = Number(c.value).toFixed(1) + '<span class="kpi-unit">%</span>';
      } else {
        valHtml = fmtWan(c.value) + '<span class="kpi-unit">' +
          escapeHtml(c.unit || '') + '</span>';
      }
      var sub = c.subtitle || '';
      var arrow = '';
      if (c.key === 'g7' && c.compare && c.compare.pct !== null && c.compare.pct !== undefined) {
        var up = Number(c.compare.pct) >= 0;
        arrow = '<span class="kpi-arrow ' + (up ? 'up' : 'down') + '">' +
          (up ? ' ↑' : ' ↓') + '</span>';
      }
      div.innerHTML = '<div class="kpi-label">' + escapeHtml(c.label || '') + '</div>' +
        '<div class="kpi-value">' + valHtml + '</div>' +
        (sub ? '<div class="kpi-sub">' + escapeHtml(sub) + arrow + '</div>' : '');
      box.appendChild(div);
    });
  }

  function renderSecondary(items) {
    var box = $('secondary');
    box.innerHTML = '';
    var list = items || [];
    box.hidden = !list.length;
    list.forEach(function (it) {
      var span = document.createElement('span');
      span.className = 'sec-item';
      var v = it.value;
      var txt;
      if (v === null || v === undefined) {
        txt = '—';
      } else if (it.key === 'delivery') {
        txt = Number(v).toFixed(1) + '%' + (it.n ? '（' + it.n + ' 篇）' : '');
      } else if (it.key === 'activetime') {
        txt = Number(v).toFixed(2) + ' 分钟';
      } else if (it.unit === '%') {
        txt = Number(v).toFixed(1) + '%';
      } else if (it.unit === '人' || it.unit === '人次') {
        txt = fmtWan(v) + ' ' + it.unit;
      } else {
        txt = String(v);
      }
      span.innerHTML = '<span class="sec-k">' + escapeHtml(it.label || '') +
        '</span> <b>' + escapeHtml(txt) + '</b>';
      if (it.key === 'subscribe' && typeof v === 'number' && v < 0) {
        span.title = '含平台负修订（最新快照低于 7 天前）';
      }
      box.appendChild(span);
    });
  }

  function renderTrendFoot(meta) {
    var n = Number((meta && meta.negative_revisions) || 0);
    $('trend-foot').textContent = n > 0 ? ('含 ' + n + ' 条平台负修订，未计入新增') : '';
  }

  function renderLifecycleFoot(el) {
    var box = $('lifecycle-foot');
    if (!el || !el.at_days || !el.at_days.length) { box.textContent = ''; return; }
    var labels = el.at_days.map(function (d) { return 'D' + d.day; }).join('/');
    var vals = el.at_days.map(function (d) {
      return d.n > 0 ? fmtWan(d.reads_median) : '—';
    });
    box.textContent = '未成熟文章 n=' + Number(el.n_immature || 0) + ' 篇 · ' +
      labels + ' 阅读中位数 ' + vals.join(' / ') + '（数值会继续增长）';
  }

  function renderCategoriesFoot(kw, mkw) {
    var a = (kw || []).slice(0, 3);
    var b = (mkw || []).slice(0, 3);
    var parts = [];
    if (a.length) parts.push('近 30 天热词：' + a.join(' · '));
    if (b.length) parts.push('本月热词：' + b.join(' · '));
    $('categories-foot').textContent = parts.join(' ｜ ');
  }

  var TOP_TABS = [];
  function renderTops(tops) {
    TOP_TABS = tops || [];
    var tabs = $('tops-tabs');
    tabs.innerHTML = '';
    TOP_TABS.forEach(function (b, i) {
      var el = document.createElement('button');
      el.type = 'button';
      el.className = 'tops-tab' + (i === state.topIndex ? ' on' : '');
      el.setAttribute('data-idx', String(i));
      el.setAttribute('role', 'tab');
      el.setAttribute('aria-selected', i === state.topIndex ? 'true' : 'false');
      el.textContent = b.label;
      tabs.appendChild(el);
    });
    if (state.topIndex >= TOP_TABS.length) state.topIndex = 0;
    if (!state.topStarted && TOP_TABS.length) {
      state.topStarted = true;
      state.carouselNext = Date.now() + dwellMs(0);
    }
    renderTopBoard();
  }

  function topMeta(kind, r) {
    if (kind === 'growth') {
      var pct = (r.extra === null || r.extra === undefined) ? null : Number(r.extra);
      var ptxt = pct === null ? '—' : ((pct >= 0 ? '+' : '') + pct.toFixed(1) + '%');
      return ptxt + ' · 当前 ' + fmtNum(r.base);
    }
    if (kind === 'finish') return '阅读 ' + fmtNum(r.base);
    if (kind === 'total') return String(r.date || '').slice(5);
    if (kind === 'gain') return '增量 ' + fmtNum(r.base);
    if (kind === 'share') return '分享率 ' + (Number(r.extra) || 0).toFixed(1) + '%';
    return '';
  }

  function renderTopBoard() {
    var body = $('tops-body');
    if (!TOP_TABS.length) {
      body.innerHTML = '<div class="tops-rows"></div>';
      $('tops-note').textContent = '';
      return;
    }
    if (state.topIndex >= TOP_TABS.length) state.topIndex = 0;
    var board = TOP_TABS[state.topIndex];
    var rows = board.items || [];
    Array.prototype.forEach.call($('tops-tabs').children, function (el, i) {
      if (el.classList) el.classList.toggle('on', i === state.topIndex);
      if (el.setAttribute) el.setAttribute('aria-selected', i === state.topIndex ? 'true' : 'false');
    });
    $('tops-note').textContent = board.note || '';
    var html = '<div class="tops-rows">';
    rows.forEach(function (r, i) {
      var meta = topMeta(board.kind, r);
      var valTxt = r.unit === '%'
        ? Number(r.value).toFixed(1) + '<span class="top-unit">%</span>'
        : fmtWan(r.value);
      var inner = '<span class="top-no">' + (i + 1) + '</span>' +
        '<span class="top-title">' + escapeHtml(r.title || '') + '</span>' +
        (meta ? '<span class="top-meta">' + escapeHtml(meta) + '</span>' : '') +
        '<span class="top-val">' + valTxt + '</span>';
      var u = safeUrl(r.url);
      if (u) {
        html += '<a class="top-row" href="' + escapeHtml(u) +
          '" target="_blank" rel="noopener" title="' + escapeHtml(r.title || '') + '">' +
          inner + '</a>';
      } else {
        html += '<div class="top-row">' + inner + '</div>';
      }
    });
    html += '</div>';
    body.innerHTML = html;
  }

  /* 榜单 tab 点击：start() 对静态容器 #tops-tabs 一次性事件委托（v0.1.16）。
     禁止在 renderTops 内绑定——它每轮轮询都会执行，匿名监听器会线性叠加。
     点击唯一入口：改 index + 重置停留计时，高亮/内容/aria 全部由 renderTopBoard 统一维护。 */
  function setupTopsTabs() {
    var box = $('tops-tabs');
    if (!box || !box.addEventListener) return;
    box.addEventListener('click', function (e) {
      var el = (e.target && e.target.closest) ? e.target.closest('.tops-tab') : null;
      if (!el || !box.contains(el)) return;
      var i = parseInt(el.getAttribute('data-idx'), 10);
      if (isNaN(i) || !TOP_TABS[i]) return;
      state.topIndex = i;
      state.carouselNext = Date.now() + dwellMs(i);
      renderTopBoard();
    });
  }

  function renderTicker(items) {
    var track = $('ticker-track');
    track.innerHTML = '';
    var list = items || [];
    if (!list.length) {
      track.innerHTML = '<span class="ticker-item">暂无发文记录</span>';
      track.style.transform = '';
      tickerX = 0;
      tickerWake();
      return;
    }
    var frag = document.createDocumentFragment();
    for (var copy = 0; copy < 2; copy++) {          // 双份内容实现无缝滚动
      list.forEach(function (it) {
        var deltaTxt = (it.delta_72h === null || it.delta_72h === undefined)
          ? '+—' : ('+' + fmtWan(it.delta_72h));
        var html = '<span class="t-date">' +
          escapeHtml(String(it.date || '').slice(5)) + '</span><b>' +
          escapeHtml(it.title || '') + '</b>' +
          '<span class="t-delta"> · ' + escapeHtml(it.window || '72h') + ' ' +
          deltaTxt + '</span>';
        var u = safeUrl(it.url);
        var el;
        if (u) {
          el = document.createElement('a');
          el.href = u; el.target = '_blank'; el.rel = 'noopener';
          el.title = it.title || '';
        } else {
          el = document.createElement('span');
        }
        el.className = 'ticker-item';
        el.innerHTML = html;
        frag.appendChild(el);
      });
    }
    track.appendChild(frag);
    track.style.transform = 'translateX(' + tickerX.toFixed(1) + 'px)';
    tickerWake();
  }

  function renderAll(data) {
    state.data = data;
    var acc = data.account || {};
    $('hd-title').textContent = (acc.name ? acc.name + ' · ' : '') + '公众号运营数据大屏';
    $('hd-sub').textContent = data.empty
      ? '暂无数据'
      : ('账号：' + (acc.name || '—') + (acc.mock ? '（演示数据）' : '') +
         ' · 快照口径：发表后 30 天累计阅读人数');
    $('hd-asof').textContent = data.as_of || '—';
    $('hd-gen').textContent = (data.generated_at || '').replace('T', ' ').slice(5, 16) || '—';
    $('empty-state').hidden = !data.empty;
    $('main').style.visibility = data.empty ? 'hidden' : 'visible';
    renderStatus(data);
    renderKpi(data.kpi);
    renderSecondary(data.secondary);
    if (!data.empty) {
      renderTrendFoot(data.trend_meta);
      renderLifecycleFoot(data.lifecycle_early);
      renderCategoriesFoot(data.keywords, data.month_keywords);
      if (Object.keys(state.charts).length) {
        updateCharts();              // 实例常驻，只刷 option（轮询路径）
      } else {
        buildCharts(false);
      }
      renderTops(data.tops);
      renderTicker(data.ticker);
    }
  }

  /* ---------------- 轮播（主榜 2 个周期，其余 1 个周期） ---------------- */
  function dwellMs(idx) {
    var base = (state.playback.carousel_seconds || 15) * 1000;
    return base * (idx === 0 ? 2 : 1);
  }
  function carouselTick() {
    var now = Date.now();
    if (document.hidden) { state.carouselNext = now + 1000; return; }   // 冻结
    if (!TOP_TABS.length) return;
    if (now >= state.carouselNext) {
      state.topIndex = (state.topIndex + 1) % TOP_TABS.length;
      renderTopBoard();
      state.carouselNext = Math.max(state.carouselNext + dwellMs(state.topIndex),
                                    now + 1000);
    }
  }

  /* ---------------- 滚动条（速度随视口缩放 / 悬停暂停 / 不超宽停 rAF） ---------------- */
  var tickerX = 0, tickerLast = 0, tickerPaused = false, tickerRunning = false;

  function tickerSpeed() {
    return 55 * (window.innerWidth / 1920);       // px/s
  }
  function tickerWake() {
    if (tickerRunning) return;
    var track = $('ticker-track');
    if (!track) return;
    tickerRunning = true;
    tickerLast = 0;
    requestAnimationFrame(tickerFrame);
  }
  function tickerFrame(ts) {
    tickerRunning = false;
    var track = $('ticker-track');
    if (!track) return;
    var vp = track.parentElement;
    var vw = vp ? vp.clientWidth : 0;
    var tw = track.scrollWidth;
    if (!(tw > vw) || vw <= 0) return;   // 内容不超宽：停止 rAF，resize / 数据刷新时再评估
    if (!tickerLast) tickerLast = ts;
    var dt = Math.min(ts - tickerLast, 100);   // 帧差钳制：长隐藏回可见首帧不大跳
    tickerLast = ts;
    if (!document.hidden && !tickerPaused) {
      tickerX -= dt * (tickerSpeed() / 1000);
      var half = tw / 2;
      if (half > 0 && -tickerX >= half) tickerX += half;     // 无缝回卷
      track.style.transform = 'translateX(' + tickerX.toFixed(1) + 'px)';
    }
    tickerRunning = true;
    requestAnimationFrame(tickerFrame);
  }
  function setupTickerHover() {
    var vp = document.querySelector('.ticker-viewport');
    if (!vp || !vp.addEventListener) return;
    vp.addEventListener('mouseenter', function () { tickerPaused = true; });
    vp.addEventListener('mouseleave', function () { tickerPaused = false; });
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
  var pollBusy = false;
  function poll() {
    if (stopped || pollBusy) return;
    pollBusy = true;
    fetchJSON(API.data, 15000).then(function (data) {
      state.backoffMs = 0;
      if (data.playback) {
        var fsBefore = state.fontScale;
        state.playback = data.playback;
        applyLayout();                 // 读取最新 playback.font_scale，重设 --font-scale
        if (state.fontScale !== fsBefore) {
          // 倍率变化：全图重算 option（CSS 字号靠变量自动更新）
          Object.keys(state.charts).forEach(function (k) { scheduleResize(k); });
        }
      }
      renderAll(data);
      checkNight();
    }).catch(function (e) {
      state.backoffMs = state.backoffMs ? Math.min(state.backoffMs * 2, 300000) : 10000;
      console.warn('[bigscreen] 数据拉取失败，' + Math.round(state.backoffMs / 1000) + 's 后重试：', e);
      $('hd-gen').textContent = '拉取失败，重试中';
    }).then(function () {
      pollBusy = false;
      if (stopped) return;
      var perfRaw = JSON.stringify(state.playback.perf || {});
      if (state.lastPerfRaw !== undefined && perfRaw !== state.lastPerfRaw) buildCharts(true);
      state.lastPerfRaw = perfRaw;
      // 主题变更跟随（N3）：面板切主题/改主题文件后下一轮询生效，无需刷新页面；
      // loadTheme 内部按 raw 比对，主题未变不重建
      loadTheme(false).catch(function () { /* 拉取失败保留现有主题，下轮再试 */ });
      var iv = state.backoffMs || (state.playback.refresh_seconds || 300) * 1000;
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
        state.carouselNext = Date.now() + dwellMs(state.topIndex);
        tickerWake();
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
    setupTickerHover();
    setupTopsTabs();
    tickerWake();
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
