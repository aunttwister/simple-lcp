/* ── Detail panel (column 3) ── */
var FAMILY_LABEL = {
  metered: 'Metered', subs: 'Subscription', local: 'Local',
  unknown: 'Unclassified', nonroute: '—'
};

function esc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g, function(c) {
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];
  });
}
function fmtMoney(v) {
  var n = Number(v) || 0;
  return '$' + n.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
function fmtTok(n) {
  // Delegates to the one shared formatter (LCPUI.tokens): a count renders the
  // same here as on Usage, on Providers and in the server-side cards.
  return LCPUI.tokens(n);
}
function pct(hit, miss) {
  var t = (Number(hit)||0) + (Number(miss)||0);
  return t > 0 ? ((Number(hit)||0) / t * 100).toFixed(1) + '%' : '—';
}

var DP_EMPTY = '<div class="dp-empty-state">Click a card or a trend bar — the breakdown opens here and stays until you pick another one.</div>';

/* The panel is a permanent column-3 lane: openDetail only swaps content, the
   dashboard never re-flows and nothing dismisses the panel on its own. The
   backdrop + .open slide-over remain for < 1100px viewports only. */
function openDetail(kind, arg) {
  var panel = document.getElementById('detailPanel');
  var backdrop = document.getElementById('dpBackdrop');
  var title = document.getElementById('dpTitle');
  var body = document.getElementById('dpBody');
  var html = '';
  if (kind === 'cost') { title.textContent = 'Cost breakdown'; html = _costHtml(); }
  else if (kind === 'requests') { title.textContent = 'Requests breakdown'; html = _requestsHtml(); }
  else if (kind === 'cache') { title.textContent = 'Cache breakdown'; html = _cacheHtml(); }
  else if (kind === 'tokens') { title.textContent = 'Tokens breakdown'; html = _tokensHtml(); }
  else if (kind === 'day') { title.textContent = 'Day — ' + esc(arg); html = _dayHtml(arg); }
  else { return; }
  body.innerHTML = html;
  panel.classList.add('open');
  /* Backdrop ONLY on narrow viewports (< 1100px) where the panel overlays.
     On the desktop three-column layout there is no backdrop: clicking empty
     space in column 2 must never dismiss or dim anything — the panel only
     ever changes when another artifact is clicked. */
  if (backdrop) backdrop.classList.toggle('open', window.innerWidth < 1100);
}
function closeDetail() {
  var panel = document.getElementById('detailPanel');
  var backdrop = document.getElementById('dpBackdrop');
  panel.classList.remove('open');
  if (backdrop) backdrop.classList.remove('open');
  /* Desktop: the lane stays; clear it back to the empty state instead of
     hiding anything. Mobile: the slide-over closes. */
  var body = document.getElementById('dpBody');
  var title = document.getElementById('dpTitle');
  if (body && window.innerWidth >= 1100) {
    body.innerHTML = DP_EMPTY;
    if (title) title.textContent = 'Details';
  }
}

/* The billing-family label is a closed vocabulary (Metered / Subscription /
   Local / Unclassified): keep it on one line and let the provider name wrap
   instead — a 55px column was splitting "Subscription" across two lines. */
function _famCell(family) {
  var label = FAMILY_LABEL[family] || family || '';
  return '<span class="dp-tag" title="' + esc(label) + '">' + esc(label) + '</span>';
}

/* One table shape for every breakdown, with the lane's constraints built in:
   - every cell carries data-label, so the table can restack as labelled blocks
     when the panel is dragged narrow (see the @container rule on .dp-table);
   - columns from `numFrom` on are NUMERIC: right-aligned header and cells
     (house rule — numeric columns right-align, headers included);
   - wrapping is allowed inside name cells, so a long identifier can never
     dictate a table wider than the lane. */
/* ── Column-3 drag handle (file-explorer splitter) ────────────────────────
   The lane is the SAME component the conversations and models pages use, so it
   takes the same handle: pull the inner edge to resize, double-click to reset.
   The dragged width rides --dp-width on <body> (CSS: var(--dp-width,
   var(--detail-width))) and is stored under ONE key shared by every page that
   shows the lane — a width chosen here is the width the other panels open with.
   Clamped to 280..760px AND <= 60% of the viewport so a drag can never collapse
   the lane to nothing or cover column 2. Below 1100px the lane is a slide-over
   and the handle does nothing. */
(function dpResizer() {
  var handle = document.getElementById('dpResizer');
  if (!handle) return;
  var KEY = 'lcp-detail-width';
  var MIN_W = 280, MAX_W = 760;
  var desktop = window.matchMedia('(min-width: 1100px)');
  var dragging = false, moved = false, startX = 0, startW = 0;

  function clamp(px) {
    return Math.max(MIN_W, Math.min(px, Math.min(window.innerWidth * 0.6, MAX_W)));
  }
  function setWidth(px, persist) {
    var w = clamp(px);
    document.body.style.setProperty('--dp-width', w + 'px');
    if (persist) { try { localStorage.setItem(KEY, String(w)); } catch (e) { /* private mode */ } }
  }
  try {
    var saved = parseInt(localStorage.getItem(KEY) || '', 10);
    if (saved && desktop.matches) setWidth(saved, false);
  } catch (e) { /* private mode */ }

  handle.addEventListener('pointerdown', function(ev) {
    if (!desktop.matches) return;   /* slide-over below 1100px: no drag */
    dragging = true;
    moved = false;
    startX = ev.clientX;
    /* measured, not derived from innerWidth: the lane is anchored to the right
       edge minus the scrollbar, so innerWidth - clientX is a few px off and a
       plain click would creep the lane wider on every press. */
    startW = document.getElementById('detailPanel').getBoundingClientRect().width;
    handle.classList.add('dragging');
    try { handle.setPointerCapture(ev.pointerId); } catch (e) { /* not capturable */ }
    document.body.classList.add('dp-resizing');
  });
  handle.addEventListener('pointermove', function(ev) {
    if (!dragging) return;
    var dx = startX - ev.clientX;
    if (Math.abs(dx) > 2) moved = true;
    setWidth(startW + dx, false);
  });
  handle.addEventListener('pointerup', function(ev) {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove('dragging');
    try { handle.releasePointerCapture(ev.pointerId); } catch (e) { /* already released */ }
    document.body.classList.remove('dp-resizing');
    /* a click that never moved must not change (or persist) anything */
    if (moved) setWidth(startW + (startX - ev.clientX), true);
  });
  handle.addEventListener('dblclick', function() {
    document.body.style.removeProperty('--dp-width');
    try { localStorage.removeItem(KEY); } catch (e) { /* private mode */ }
  });
})();

function _table(headers, rows, numFrom) {
  var numericFrom = (typeof numFrom === 'number') ? numFrom : headers.length;
  function cls(i) { return i >= numericFrom ? ' class="dp-num"' : ''; }
  var h = '<table class="dp-table"><thead><tr>';
  headers.forEach(function(x, i) {
    h += '<th' + cls(i) + ' data-label="' + esc(x) + '">' + esc(x) + '</th>';
  });
  h += '</tr></thead><tbody>';
  if (!rows.length) {
    h += '<tr><td colspan="' + headers.length + '" class="dp-empty" data-label="">No data in this period</td></tr>';
  }
  rows.forEach(function(r) {
    h += '<tr>';
    r.forEach(function(c, i) {
      var label = headers[i] == null ? '' : headers[i];
      h += '<td' + cls(i) + ' data-label="' + esc(label) + '">' + c + '</td>';
    });
    h += '</tr>';
  });
  return h + '</tbody></table>';
}

/* A provider cell is normally one name. On a handful of ledger rows the
   provider column holds a whole comma-joined chain
   ("commandcode2,commandcode,opencode,deepseek", 45 chars) — printed raw it
   forced its column to 284px and pushed the By-provider table 211px past a
   380px lane, so the Prompt column sat off-screen. Show the first two names
   plus a count; the full list stays in the title. */
function _provCell(name) {
  var raw = (name == null) ? '' : String(name);
  var parts = raw.split(',').map(function(s) { return s.trim(); }).filter(Boolean);
  if (parts.length <= 2) return '<span class="dp-name" title="' + esc(raw) + '">' + esc(raw) + '</span>';
  return '<span class="dp-name" title="' + esc(raw) + '">' + esc(parts.slice(0, 2).join(', '))
       + ' <span class="dp-more">+' + (parts.length - 2) + ' more</span></span>';
}

function _costHtml() {
  var t = breakdown.cost.totals;
  var h = '<div class="dp-note">Metered providers bill per token — these are real invoice dollars. '
        + 'Subscription providers (Command Code, OpenCode) are usage <em>valued at list price</em>: '
        + 'you pay a flat sub, so the number shows what the same usage would have cost metered. '
        + 'Local engines carry synthetic near-zero cost.</div>';
  h += _table(['Billing model', 'Cost', 'Share'], [
    ['Metered', fmtMoney(t.metered), (t.total > 0 ? (t.metered/t.total*100).toFixed(1) : '0.0') + '%'],
    ['Subscription (est. value)', fmtMoney(t.subs), (t.total > 0 ? (t.subs/t.total*100).toFixed(1) : '0.0') + '%'],
    ['Local (synthetic)', fmtMoney(t.local), (t.total > 0 ? (t.local/t.total*100).toFixed(1) : '0.0') + '%'],
    ['<strong>Total</strong>', '<strong>' + fmtMoney(t.total) + '</strong>', '100%']
  ], 1);
  h += '<div class="dp-subhead">By provider</div>';
  h += _table(['Provider', 'Model', 'Requests', 'Cost'],
    breakdown.cost.providers.map(function(p) {
      return [_provCell(p.provider), _famCell(p.family),
              fmtTok(p.reqs), fmtMoney(p.cost)];
    }), 2);
  h += '<div class="dp-subhead">By profile</div>';
  h += _table(['Profile', 'Requests', 'Cost'],
    breakdown.cost.profiles.map(function(p) {
      return [esc(p.profile), fmtTok(p.reqs), fmtMoney(p.cost)];
    }), 1);
  return h;
}

function _requestsHtml() {
  var t = breakdown.requests.totals;
  var h = '<div class="dp-note">Off-primary = a request served by a chain step '
        + 'other than the profile\'s primary. The dynamic router scores every '
        + 'step and legitimately picks non-first steps, so a high share is '
        + 'routing working as designed — the log does not record WHY a step '
        + 'was chosen, so a primary-failure fallback cannot be told apart '
        + 'from a router decision here. Errors are failed calls.</div>';
  h += _table(['Metric', 'Count'], [
    ['Successful', fmtTok(t.ok)],
    ['Off-primary', fmtTok(t.fallbacks) + ' (' + t.fb_pct + '%)'],
    ['Errors', fmtTok(t.errors)]
  ], 1);
  h += '<div class="dp-subhead">By profile</div>';
  h += _table(['Profile', 'Total', 'OK', 'Off-primary', 'Errors'],
    breakdown.requests.profiles.map(function(p) {
      return [esc(p.profile), fmtTok(p.reqs), fmtTok(p.ok), fmtTok(p.fallbacks), fmtTok(p.err)];
    }), 1);
  return h;
}

function _cacheHtml() {
  var t = breakdown.cache.totals;
  var h = '<div class="dp-note">Token-weighted hit ratio, counted only where the provider reports '
        + 'cache telemetry in its usage payload (DeepSeek, Command Code and OpenCode do; the local '
        + 'engines mostly do not, so they do not dilute this table). "Saved" values prefix-cache '
        + 'savings at the provider\'s own hit/miss price gap.</div>';
  h += _table(['Scope', 'Hit tok', 'Miss tok', 'Ratio', 'Saved'], [
    ['All reporting providers', fmtTok(t.hit), fmtTok(t.miss),
     t.ratio + '%', fmtMoney(t.saved)]
  ], 1);
  h += '<div class="dp-subhead">By provider</div>';
  h += _table(['Provider', 'Model', 'Hit tok', 'Miss tok', 'Ratio', 'Saved'],
    breakdown.cache.providers.map(function(p) {
      var rel = p.family === 'local'
        ? ' <span class="dp-flag">partial telemetry</span>' : '';
      return [_provCell(p.provider) + rel, _famCell(p.family),
              fmtTok(p.hit), fmtTok(p.miss),
              p.cache_ratio == null ? '—' : p.cache_ratio.toFixed(1) + '%',
              fmtMoney(p.saved || 0)];
    }), 2);
  return h;
}

function _tokensHtml() {
  var t = breakdown.tokens.totals;
  var h = '<div class="dp-note">Tokens as logged by the gateway from each provider\'s usage payload. '
        + 'Engine-side counters (llama.cpp etc.) also count retries and non-LCP traffic, so they read '
        + 'higher than what routed through LCP.</div>';
  h += _table(['Scope', 'Generated tok', 'Prompt tok'], [
    ['All providers', fmtTok(t.completion), fmtTok(t.prompt)]
  ], 1);
  h += '<div class="dp-subhead">By provider</div>';
  h += _table(['Provider', 'Model', 'Requests', 'Generated', 'Prompt'],
    breakdown.tokens.providers.map(function(p) {
      return [_provCell(p.provider), _famCell(p.family),
              fmtTok(p.reqs), fmtTok(p.completion), fmtTok(p.prompt)];
    }), 2);
  h += '<div class="dp-subhead">By model</div>';
  h += _table(['Model', 'Requests', 'Generated', 'Prompt'],
    breakdown.tokens.models.map(function(m) {
      return [esc(m.model), fmtTok(m.reqs), fmtTok(m.completion), fmtTok(m.prompt)];
    }), 1);
  return h;
}

function _dayHtml(date) {
  var day = null;
  for (var i = 0; i < (breakdown.days || []).length; i++) {
    if (breakdown.days[i].date === date) { day = breakdown.days[i]; break; }
  }
  if (!day) return '<div class="dp-note">No data for ' + esc(date) + '.</div>';
  var h = '<div class="dp-note">Click-through from the trend: this day, ' + fmtTok(day.completion)
        + ' generated tokens, ' + fmtMoney(day.cost) + ' usage value.</div>';
  h += '<div class="dp-subhead">By provider</div>';
  h += _table(['Provider', 'Model', 'Requests', 'Generated tok', 'Cost'],
    (day.providers || []).map(function(p) {
      return [_provCell(p.provider), _famCell(p.family),
              fmtTok(p.reqs), fmtTok(p.completion), fmtMoney(p.cost)];
    }), 2);
  h += '<div class="dp-subhead">By profile</div>';
  h += _table(['Profile', 'Requests', 'Generated tok', 'Cost'],
    (day.profiles || []).map(function(p) {
      return [esc(p.profile), fmtTok(p.reqs), fmtTok(p.completion), fmtMoney(p.cost)];
    }), 1);
  return h;
}

/* ── Charts ── */
var currentView = 'aggregate';
var costChart = null, tokChart = null;
/* ── Chart palette ──
   Colours are assigned from the NAME, never from the array position, so a
   series keeps its colour when other series appear or disappear.

   The four original entries are pinned: l2 green, l1 cyan, career amber, cron
   red, so every chart already in the ledger keeps its identity. `coder` and
   `naptune-admin` used to fall through to a shared grey — two lines, same colour,
   one of them the largest spender on the page.

   Everything else hashes to a slot in a twelve-hue ring. Same name, same hue, in
   every session and on every page. A collision with an already-taken hue steps
   forward until it finds a free one, so two profiles on one chart are never the
   same colour. */
var CHART_HUES = [142.1, 190, 43.3, 0, 280, 30, 210, 320, 160, 60, 250, 100];
var PROFILE_HUE = {
  'l2': 142.1, 'l1': 190, 'career': 43.3, 'cron': 0,
  'coder': 280, 'naptune-admin': 210, 'blog': 30
};

function _hashHue(name) {
  var h = 2166136261;                       // FNV-1a: cheap, well spread
  for (var i = 0; i < name.length; i++) {
    h ^= name.charCodeAt(i);
    h = (h * 16777619) >>> 0;
  }
  return CHART_HUES[h % CHART_HUES.length];
}

function _hueFor(name, taken) {
  var hue = PROFILE_HUE[name] !== undefined ? PROFILE_HUE[name] : _hashHue(name);
  var guard = 0;
  while (taken.indexOf(hue) !== -1 && guard < CHART_HUES.length) {
    hue = CHART_HUES[(CHART_HUES.indexOf(hue) + 1) % CHART_HUES.length];
    guard++;
  }
  taken.push(hue);
  return hue;
}

function chartColor(hue, fillAlpha) {
  return {
    bg: 'hsla(' + hue + ', 70%, 50%, ' + (fillAlpha === undefined ? 0.4 : fillAlpha) + ')',
    border: 'hsl(' + hue + ', 70%, 50%)'
  };
}

/* Axis colours read off the theme tokens, never hardcoded: a hex would
   silently drift from the CSS. */
function _axisColor() {
  var muted = (getComputedStyle(document.documentElement)
               .getPropertyValue('--muted-foreground') || '').trim();
  return muted ? 'hsl(' + muted + ')' : '#a1a1aa';
}

/* CUR-330 item 9: shared restyle — no dots, smooth lines, subtle grid,
   formatted tooltips, compact y ticks, click-through to the detail panel. */
function _baseOpts(yTickFmt, tooltipFmt) {
  var axisColor = _axisColor();
  var gridColor = 'hsl(var(--card-border) / 0.35)';
  return {
    responsive: true,
    maintainAspectRatio: false,
    interaction: { mode: 'index', intersect: false },
    plugins: {
      legend: { labels: { color: axisColor, boxWidth: 12, boxHeight: 12,
                          usePointStyle: true, pointStyle: 'circle' } },
      tooltip: {
        backgroundColor: 'hsl(var(--popover, 240 5% 12%))',
        titleColor: 'hsl(var(--foreground))',
        bodyColor: 'hsl(var(--foreground))',
        borderColor: gridColor, borderWidth: 1,
        padding: 10, displayColors: true, boxPadding: 4,
        callbacks: { label: tooltipFmt }
      }
    },
    scales: {
      // `grid` belongs INSIDE each scale. As a sibling of x/y Chart.js treats it
      // as a scale named "grid" with no axis, and throws
      // "Cannot read properties of undefined (reading 'axis')".
      x: { ticks: { color: axisColor, maxTicksLimit: 10, maxRotation: 0 },
           grid: { display: false },
           border: { color: gridColor } },
      y: { beginAtZero: true,
           ticks: { color: axisColor, callback: yTickFmt },
           grid: { color: gridColor },
           border: { display: false } }
    }
  };
}

function _moneyTick(v) { return '$' + Number(v).toFixed(2); }
function _tokTick(v) { return fmtTok(v); }
function _moneyTip(items) {
  return items.map(function(it) {
    return it.dataset.label + ': ' + fmtMoney(it.parsed.y);
  });
}
function _tokTip(items) {
  return items.map(function(it) {
    return it.dataset.label + ': ' + fmtTok(it.parsed.y);
  });
}

function buildCharts(view) {
  if (costChart) { costChart.destroy(); costChart = null; }
  if (tokChart) { tokChart.destroy(); tokChart = null; }

  var labels, costDatasets, tokDatasets;

  if (view === 'aggregate') {
    labels = tsDates;
    costDatasets = [{
      label: 'Usage value ($)',
      data: tsCosts,
      backgroundColor: 'hsla(142.1, 70.6%, 45.3%, 0.55)',
      hoverBackgroundColor: 'hsla(142.1, 70.6%, 45.3%, 0.75)',
      borderColor: 'hsl(142.1, 70.6%, 45.3%)',
      borderWidth: 0, borderRadius: 3, maxBarThickness: 28
    }];
    tokDatasets = [
      {
        label: 'Generated tokens',
        data: tsCtok,
        borderColor: 'hsl(142.1, 70.6%, 45.3%)',
        backgroundColor: 'hsla(142.1, 70.6%, 45.3%, 0.12)',
        fill: true, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, borderWidth: 2
      },
      {
        label: 'Prompt tokens',
        data: tsPtok,
        borderColor: 'hsl(190, 80%, 50%)',
        backgroundColor: 'transparent',
        fill: false, tension: 0.35, pointRadius: 0, pointHoverRadius: 4,
        borderWidth: 1.5, borderDash: [4, 3]
      }
    ];
  } else if (view === 'per-profile') {
    labels = ppData.dates;
    costDatasets = [];
    tokDatasets = [];
    var profs = Object.keys(ppData.profiles);
    var taken = [];
    for (var i = 0; i < profs.length; i++) {
      var p = profs[i];
      var c = chartColor(_hueFor(p, taken));
      costDatasets.push({
        label: p.toUpperCase() + ' ($)',
        data: ppData.profiles[p].costs,
        backgroundColor: c.bg, hoverBackgroundColor: c.border,
        borderColor: c.border, borderWidth: 0, borderRadius: 3, maxBarThickness: 28
      });
      tokDatasets.push({
        label: p.toUpperCase() + ' generated tok',
        data: ppData.profiles[p].toks,
        borderColor: c.border, backgroundColor: 'transparent',
        fill: false, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, borderWidth: 2
      });
    }
  } else if (view === 'per-model') {
    labels = pmData.dates;
    costDatasets = [];
    tokDatasets = [];
    var models = Object.keys(pmData.models);
    var takenM = [];
    for (var i = 0; i < models.length; i++) {
      var m = models[i];
      // Keyed by model name, not by position: the six-hue ring indexed by `i`
      // repainted every model whenever the model list changed, so the same model
      // was green one day and violet the next.
      var hue = _hueFor(m, takenM);
      costDatasets.push({
        label: m + ' ($)',
        data: pmData.models[m].costs,
        backgroundColor: 'hsla(' + hue + ', 70%, 50%, 0.55)',
        hoverBackgroundColor: 'hsl(' + hue + ', 70%, 50%)',
        borderColor: 'hsl(' + hue + ', 70%, 50%)',
        borderWidth: 0, borderRadius: 3, maxBarThickness: 28
      });
      tokDatasets.push({
        label: m + ' generated tok',
        data: pmData.models[m].toks,
        borderColor: 'hsl(' + hue + ', 70%, 50%)', backgroundColor: 'transparent',
        fill: false, tension: 0.35, pointRadius: 0, pointHoverRadius: 4, borderWidth: 2
      });
    }
  }

  var ctx1 = document.getElementById('costChart');
  if (ctx1) {
    var costOpts = _baseOpts(_moneyTick, _moneyTip);
    costOpts.onClick = function(evt, elements) {
      if (elements.length) openDetail('day', labels[elements[0].index]);
    };
    costOpts.plugins.tooltip.callbacks.afterBody = function(items) {
      return '\nClick bar for the day breakdown';
    };
    // MERGE RESOLUTION (2026-11-19). Commit 0c8735a resolved this hunk by keeping BOTH
    // sides: a per-chart IIFE copy of darkOpts, and prod's `costOpts`. Two `options:` keys
    // with no comma between them is a SyntaxError — `Unexpected identifier 'options'` — and
    // because a script block is parsed as a unit it killed this ENTIRE block, so the whole
    // Overview home page was inert. Caught by node-checking the SERVED page, which nothing
    // had done.
    //
    // The resolution keeps prod's side, because `costOpts` carries the click-to-breakdown
    // (onClick) and the tooltip hint (afterBody) that the copy would drop, and folds in the
    // one thing the other side wanted that it lacked: the smaller legend swatch. Its "$
    // y-ticks" intent is already what _moneyTick does.
    costOpts.plugins.legend.labels.boxWidth = 8;
    costChart = new Chart(ctx1, {
      type: 'bar',
      data: { labels: labels, datasets: costDatasets },
      options: costOpts
    });
  }
  var ctx2 = document.getElementById('tokensChart');
  if (ctx2) {
    var tokOpts = _baseOpts(_tokTick, _tokTip);
    tokOpts.onClick = function(evt, elements) {
      if (elements.length) openDetail('day', labels[elements[0].index]);
    };
    tokChart = new Chart(ctx2, {
      type: 'line',
      data: { labels: labels, datasets: tokDatasets },
      options: tokOpts
    });
  }
}

function switchView(view) {
  currentView = view;
  document.getElementById('btnAgg').className = view === 'aggregate' ? 'view-toggle active' : 'view-toggle';
  document.getElementById('btnPP').className = view === 'per-profile' ? 'view-toggle active' : 'view-toggle';
  document.getElementById('btnPM').className = view === 'per-model' ? 'view-toggle active' : 'view-toggle';
  buildCharts(view);
}

buildCharts('aggregate');

// The detail panel is a permanent column-3 lane with the Cost breakdown as
// its default content — on DESKTOP. On mobile (< 1100px) the panel is a
// slide-over sheet and must NEVER open on init (reload, navbar click, bfcache
// restore all re-run this): the operator lands on the dashboard itself and
// the sheet only ever appears when a card or trend bar is tapped (operator,
// 2026-11-08). A live media-query listener keeps the rule across viewport
// flips, the same pattern the conversations panel uses.
var DP_DESKTOP = window.matchMedia('(min-width: 1100px)');
if (DP_DESKTOP.matches) {
  openDetail('cost');
} else {
  closeDetail();
}
DP_DESKTOP.addEventListener('change', function (mq) {
  if (mq.matches) openDetail('cost');
  else closeDetail();
});

function loadProvBadges(){
  fetch('/health').then(function(r){return r.json()}).then(function(d){
    var ps = d.providers || {};
    var healthy=0, degraded=0, dead=0, cancelled=0;
    Object.values(ps).forEach(function(h){
      if(h.status==='healthy')healthy++;
      else if(h.status==='degraded')degraded++;
      else if(h.status==='cancelled')cancelled++;
      else dead++;
    });
    var html='';
    if(healthy)html+='<span class="badge badge-success" style="font-size:0.625rem">'+healthy+' healthy</span>';
    if(degraded)html+='<span class="badge badge-warning" style="font-size:0.625rem">'+degraded+' degraded</span>';
    if(dead)html+='<span class="badge badge-error" style="font-size:0.625rem">'+dead+' dead</span>';
    // Cancelled subscriptions are not active: counted apart so the strip does
    // not read "dead" forever for accounts that were closed on purpose.
    if(cancelled)html+='<span class="badge" style="font-size:0.625rem;background:hsl(var(--secondary));color:hsl(var(--muted-foreground))">'+cancelled+' cancelled</span>';
    if(!html)html='<span class="badge badge-success" style="font-size:0.625rem">all healthy</span>';
    document.getElementById('provHealthInner').innerHTML=html;
  });
}
loadProvBadges();
