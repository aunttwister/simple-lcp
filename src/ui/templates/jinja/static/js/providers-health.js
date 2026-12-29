// ── Provider health MATRIX ────────────────────────────────────────────────
// Rows are profiles, columns are providers, and a cell is the (provider,
// profile) pair — exactly the key provider_health uses. The page can then be
// read two ways: down a column ("is commandcode usable anywhere, and where is
// it broken?") or across a row ("what can profile l2 call right now?"). The
// previous layout grouped by profile, which answered only the second of those
// questions, on a page whose subject is providers.
//
// A cell has FOUR states and the two quiet ones are the point:
//   healthy / degraded / dead — a health row exists for this pair
//   "no data"                 — the provider IS in this profile's chain but has
//                               never carried a request for it, so nothing has
//                               ever assessed it. Silence, not health.
//   "·" (dim)                 — the provider is not registered for this profile
//
// The state is passive: it is written only by real traffic
// (request_pipeline -> circuit_breaker.record_success/record_failure). Nothing
// probes a provider that is not being called, which is why a pair can sit here
// at "no data" indefinitely and why a six-week-old last success can still show
// 100% uptime.
var PH = {cells:{}, chains:{}, provs:[], profs:[], index:{}, sel:null, summary:{}, notice:null, pmeta:{}, testPick:{}, showStale:false};

function phEsc(s){
  return String(s == null ? '' : s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
function phSev(st){ return st === 'dead' ? 2 : st === 'degraded' ? 1 : st === 'healthy' ? 0
                  : st === 'unprobeable' ? 3 : 3; }
function phDotCls(st){
  return st === 'healthy' ? 'ok' : st === 'degraded' ? 'warn' : st === 'dead' ? 'dead'
       : st === 'unprobeable' ? 'none' : st === 'cancelled' ? 'cancel' : 'none';
}
function phDot(st){
  return '<span class="ph-dot ph-dot-' + phDotCls(st) + '"></span>';
}
function phId(s){ return String(s).replace(/[^a-zA-Z0-9]/g, '_'); }
function phBase(prof, prov){
  var es = PH.cells[prof + '|' + prov] || [];
  return es.length ? (es[0].h.base_url || '') : '';
}
function phModel(prof, prov){
  var hit = (PH.chains[prof] || []).filter(function(s){ return s.provider === prov; })[0];
  return hit ? (hit.model || '') : '';
}

// Every model this provider is REGISTERED to serve, in declared order — read
// from /api/providers, which is the same source the Configuration tab shows.
// Never a fixed list: a provider registered a minute ago has its models here.
function phModelsOf(prov){
  var m = (PH.pmeta || {})[prov] || {};
  var out = [], seen = {};
  (m.models || []).forEach(function(x){
    if(x && !seen[x]){ seen[x] = 1; out.push(x); }
  });
  // A model only a chain step names is still a model this endpoint can be
  // asked for, so it is probeable even when the row's catalogue lags.
  Object.keys(PH.chains || {}).forEach(function(p){
    (PH.chains[p] || []).forEach(function(s){
      if(s && s.provider === prov && s.model && !seen[s.model]){ seen[s.model] = 1; out.push(s.model); }
    });
  });
  return out;
}

// The model a probe for THIS pair should use: the operator's explicit pick if
// they made one, else the model this chain step routes to, else the provider's
// first registered model. Mirrors the server's own resolution order.
function phTestModel(prof, prov){
  var key = prof + '|' + prov;
  if(PH.testPick && PH.testPick[key]) return PH.testPick[key];
  var chainModel = phModel(prof, prov);
  var models = phModelsOf(prov);
  if(chainModel && models.indexOf(chainModel) !== -1) return chainModel;
  return models.length ? models[0] : chainModel;
}

function phPickTestModel(model){
  if(!PH.sel) return;
  PH.testPick = PH.testPick || {};
  PH.testPick[PH.sel.prof + '|' + PH.sel.prov] = model;
  // The choice is state, not a DOM value: phPanel rebuilds this detail column
  // after every action, and a bare <select> value would revert to its first
  // option — the operator's pick would silently change under them.
  PH.notice = null;
  phPanel(PH.sel.prof, PH.sel.prov);
}

function loadProviderHealth(){
  // Guarded: the probe bar lives in a later <script> block, and this function is
  // first invoked at the bottom of THIS block — where phLoadProbe does not exist
  // yet. Calling it unguarded threw a ReferenceError that killed the matrix
  // render entirely (proven in-browser: body stuck on "Loading…").
  if (typeof phLoadProbe === 'function') phLoadProbe();
  // Both reads are independent; running them in parallel halves the wait before
  // the matrix can paint (they used to be nested: health waited for providers).
  Promise.all([
    api('GET','/api/providers'),
    api('GET','/api/providers/health' + (PH.showStale ? '?include_orphans=1' : ''))
  ]).then(function (both) {
    var p = both[0], h = both[1];
    PH.chains = (p && p.profile_chains) || {};
      PH.provs  = Object.keys((p && p.providers) || {});
      // The per-provider metadata the column HEADER is built from. The column
      // set must never come from a literal list here: a provider registered a
      // minute ago has to get a column with no code change, and a provider
      // removed from the config must lose its column the same way.
      PH.pmeta  = (p && p.providers) || {};
      PH.profs  = Object.keys(PH.chains);
      var hp = (h && h.providers) || {};
      var cells = {};
      Object.keys(hp).forEach(function(k){
        var e = hp[k];
        // Read provider/profile from the entry, not from the dict key: two
        // configs can share a pair with different base URLs, and the key then
        // carries a discriminator that is not part of the profile name.
        var prof = e.profile || k.split('/')[1] || '';
        var prov = e.provider || k.split('/')[0] || '';
        var key = prof + '|' + prov;
        (cells[key] = cells[key] || []).push({prof:prof, prov:prov, h:e});
      });
      PH.cells = cells;
      // A profile or provider appearing only in health data still gets a
      // row/column, so a stray row is visible instead of silently absent.
      Object.keys(cells).forEach(function(k){
        var prof = k.split('|')[0], prov = k.split('|')[1];
        if(prof && PH.profs.indexOf(prof) === -1) PH.profs.push(prof);
        if(prov && PH.provs.indexOf(prov) === -1) PH.provs.push(prov);
      });
      PH.profs = PH.profs.filter(function(x){ return x; }).sort();
      PH.provs = PH.provs.filter(function(x){ return x; }).sort();
      PH.summary = (h && h.summary) || {};
      phRender();
  }).catch(function(e){ console.error('provider matrix load failed', e); });
}

function phRender(){
  var head = document.getElementById('phHead');
  var body = document.getElementById('providerHealthBody');
  if(!head || !body) return;

  // Which providers any profile's chain actually names. A provider that is
  // registered but in no chain still gets a column — it exists, it can be
  // called by nothing, and that is exactly the state worth seeing — but it is
  // labelled, because otherwise it reads as a working option.
  var inAnyChain = {};
  Object.keys(PH.chains || {}).forEach(function(prof){
    (PH.chains[prof] || []).forEach(function(s){
      if(s && s.provider) inAnyChain[s.provider] = true;
    });
  });

  var hh = '<th scope="col" class="ph-rowhead">Profile</th>';
  PH.provs.forEach(function(pr){
    var m = (PH.pmeta || {})[pr] || null;
    var tip = pr;
    var tags = '';
    if(m){
      var models = (m.models || []).length;
      tip = pr + ' \u2014 ' + (m.type || 'untyped') + ' \u00b7 ' + (m.api_base || 'no base url')
          + ' \u00b7 ' + models + ' model' + (models === 1 ? '' : 's')
          + ' \u00b7 key ' + (m.has_api_key ? 'stored' : 'MISSING');
      // The column already says the provider's NAME, so a chip that repeats it
      // renders "commandcode2 commandcode" / "local-zgx local" — which a reader
      // parses as one duplicated word, not as two facts. Suppress the chip when the
      // name already STARTS WITH the type (`commandcode2` is a second account of
      // `commandcode`, `local-zgx` is a local engine); keep it when the two are
      // genuinely different words, which is the only case it informs.
      var ty = (m.type || '').toLowerCase();
      if (ty && !String(pr).toLowerCase().startsWith(ty)) {
        tags = ' <span class="ph-tag">' + phEsc(m.type) + '</span>';
      }
      if(!inAnyChain[pr]) tags += ' <span class="ph-tag ph-tag-warn" title="Registered, but no profile chain names it — nothing can call it">unused</span>';
    } else {
      // A column that exists only in health data has no config behind it: it is
      // a remnant of a renamed or deleted provider, and it must say so.
      tip = pr + ' \u2014 no provider config (deleted or renamed); health rows only';
      tags = ' <span class="ph-tag ph-tag-warn" title="No provider config behind this column">unconfigured</span>';
    }
    hh += '<th scope="col" title="' + phEsc(tip) + '">' + phEsc(pr) + tags + '</th>';
  });
  hh += '<th scope="col" title="Providers registered in this profile\'s chain">Chain</th>';
  head.innerHTML = hh;

  // State the column set's provenance and size, so an ABSENT provider reads as
  // "it is not registered" rather than "the columns are hardcoded and this one
  // was forgotten". A provider that was just deleted is the case that misleads:
  // its column disappears correctly, and nothing on the page says why.
  var cap = document.getElementById('phCaption');
  if(cap){
    var reg = Object.keys(PH.pmeta || {}).length;
    var orphans = PH.provs.filter(function(x){ return !(PH.pmeta || {})[x]; }).length;
    cap.innerHTML = 'Columns are <b>every provider registered in this gateway</b> ('
      + reg + ') — read live from <code>/api/providers</code>, not a fixed list'
      + (PH.showStale
          ? (orphans ? ', plus <b>' + orphans + '</b> still holding health rows with no config behind them' : ', plus any stale health rows')
          : ', with stale/unconfigured rows hidden — tick <b>Show stale rows</b> to include them')
      + '. A provider you deleted has no column; one that no chain names is tagged <span class="ph-tag ph-tag-warn">unused</span>; a column with no config is tagged <span class="ph-tag ph-tag-warn">unconfigured</span>.';
  }

  PH.index = {};
  var unassessed = 0, rows = '';

  PH.profs.forEach(function(prof){
    var steps = (PH.chains[prof] || []).map(function(s){ return s.provider; });
    rows += '<tr><th scope="row">' + phEsc(prof) + '</th>';

    PH.provs.forEach(function(prov){
      var es = PH.cells[prof + '|' + prov] || [];
      var inChain = steps.indexOf(prov) !== -1;

      if(!es.length){
        if(inChain){
          unassessed++;
          rows += '<td><span class="ph-cell ph-static" title="Registered in '
               + phEsc(prof) + "'s chain but never assessed — no request has carried it"
               + ' yet, so no health row exists. Unassessed, not healthy.">'
               + '<span class="ph-dot ph-dot-none"></span>no data</span></td>';
        } else {
          rows += '<td><span class="ph-cell ph-static" title="Not registered for '
               + phEsc(prof) + '">·</span></td>';
        }
        return;
      }

      var worst = phWorst(es);
      var st = worst.h.status;
      var extra = '';
      if(es.length > 1) extra = ' <span class="ph-tag">' + es.length + ' urls</span>';
      else if(!inChain) extra = ' <span class="ph-tag">' + (st === 'cancelled' ? 'not active' : 'retired') + '</span>';
      var sid = 'phc-' + phId(prof) + '-' + phId(prov);
      PH.index[sid] = {prof:prof, prov:prov};
      var pressed = (PH.sel && PH.sel.prof === prof && PH.sel.prov === prov) ? 'true' : 'false';
      // "unprobeable" is a verdict, not a fault and not an absence: the pair was
      // assessed and found to have no HTTP endpoint to call (a stdio/subscription
      // wire). Say that in words, and keep the full reason in the tooltip —
      // rendering the raw enum would be jargon, rendering "no data" would be a lie.
      var label = st, tip2 = prof + ' / ' + prov + ' — click for actions';
      if(st === 'unprobeable'){
        label = 'not probeable';
        tip2 = prof + ' / ' + prov + ' — ' + (worst.h.last_failure_reason || 'no HTTP endpoint to probe');
      }
      // Cancelled plan: the account is gone, not the lane. Say "cancelled" in
      // words instead of a red "dead" that implies the breaker is still
      // counting failures the prober will never refresh.
      if(st === 'cancelled'){
        label = 'cancelled';
        tip2 = prof + ' / ' + prov + ' — subscription cancelled'
             + (worst.h.cancelled_at ? ' ' + worst.h.cancelled_at : '')
             + ' — not probed, not routed';
      }
      rows += '<td><button type="button" class="ph-cell" id="' + sid + '" aria-pressed="' + pressed
           +  '" onclick="phSelect(\'' + sid + '\')" title="' + phEsc(tip2) + '">'
           +  phDot(st) + phEsc(label) + extra + '</button></td>';
    });

    rows += '<td style="text-align:center"><button type="button" class="ph-cell ph-chainbtn"'
         +  ' onclick="phSelectProfile(\'' + phId(prof) + '\')"'
         +  ' title="Show this profile\'s chain in order, with each step\'s status">'
         +  steps.length + '</button></td></tr>';
  });
  body.innerHTML = rows;

  var sum = PH.summary || {};
  document.getElementById('hcHealthy').textContent  = sum.healthy  != null ? sum.healthy  : '–';
  document.getElementById('hcDegraded').textContent = sum.degraded != null ? sum.degraded : '–';
  document.getElementById('hcDead').textContent     = sum.dead     != null ? sum.dead     : '–';
  var hcc = document.getElementById('hcCancelled');
  if(hcc) hcc.textContent = sum.cancelled != null ? sum.cancelled : '–';
  document.getElementById('hcTotal').textContent    = sum.total    != null ? sum.total    : '–';
  var ua = document.getElementById('hcUnassessed');
  if(ua) ua.textContent = unassessed;

  var legend = document.getElementById('phLegend');
  if(legend) legend.innerHTML =
      '<span>' + phDot('healthy') + 'healthy</span>'
    + '<span>' + phDot('degraded') + 'degraded</span>'
    + '<span>' + phDot('dead') + 'dead</span>'
    + '<span>' + phDot('cancelled') + 'cancelled — subscription gone, not probed</span>'
    + '<span>' + phDot(null) + 'no data — in the chain, never assessed</span>'
    + '<span class="ph-legend-sep">· not registered for that profile</span>'
    + '<span class="ph-legend-sep">Click a cell for actions</span>';

  if(PH.sel) phPanel(PH.sel.prof, PH.sel.prov);
}

// ── Profile view: the chain IN ORDER, with each step's status ─────────────
// The matrix answers "which providers work for this profile". This answers the
// question an operator actually asks when a profile is misbehaving: "walk my
// chain top to bottom — what will it try, in what order, and where will it stop?"
// Chain order is not derivable from the matrix (it is a set of pairs), so it has
// to be read from the configured chain.
function phSelectProfile(profId){
  var prof = null;
  PH.profs.forEach(function(p){ if(phId(p) === profId) prof = p; });
  if(prof === null) return;
  if(!PH.sel || PH.sel.prof !== prof || PH.sel.prov) PH.notice = null;
  PH.sel = {prof: prof, prov: null};
  phRender();
  var host = document.getElementById('phCellPanel');
  if(host && host.scrollIntoView) host.scrollIntoView({block:'nearest'});
}

function phProfilePanel(prof, host){
  var steps = PH.chains[prof] || [];
  var h = '<div class="ph-cp-head">profile <b>' + phEsc(prof) + '</b> — chain in order'
        + ' <span class="ph-tag">' + steps.length + ' step' + (steps.length===1?'':'s') + '</span></div>';

  if(!steps.length){
    h += '<p class="ph-cp-msg">This profile has no chain — it cannot call anything.</p>';
    h += '<div class="ph-cp-actions"><button class="btn-sm" onclick="phClose()">Close</button></div>';
    host.innerHTML = h; host.style.display = ''; return;
  }

  h += '<ol class="ph-chain">';
  steps.forEach(function(s, i){
    var prov = s.provider, model = s.model || '';
    var es = PH.cells[prof + '|' + prov] || [];
    var worst = phWorst(es);
    var st = worst ? worst.h.status : null;
    var ls = worst ? worst.h.last_success : null;
    var age = phAge(ls);
    h += '<li><span class="ph-dot ph-dot-' + (worst ? phDotCls(st) : 'none') + '"></span>'
      +  '<span class="ph-chain-step">' + (i+1) + '. <b>' + phEsc(prov) + '</b>'
      +  (model ? ' <span class="mono">' + phEsc(model) + '</span>' : '')
      +  '</span>'
      +  '<span class="ph-chain-state">'
      +  (worst ? (st === 'cancelled' ? 'cancelled — not active, not probed, not routed' : phEsc(st)) : 'no data — never assessed')
      +  (age ? ' · last success ' + phEsc(age) : '') + '</span></li>';
  });
  h += '</ol>';
  h += '<p class="ph-cp-msg">Steps are tried top to bottom. A step whose provider is not'
    +  ' available is skipped and the chain advances — so a descending order of status here'
    +  ' is what a fallback actually costs.</p>';
  h += '<div class="ph-cp-actions"><button class="btn-sm" onclick="phClose()">Close</button></div>';
  if(PH.notice){
    h += '<div class="ph-cp-msg" style="color:'
      + (PH.notice.cls === 'ok' ? 'hsl(var(--green-fg))'
       : PH.notice.cls === 'err' ? 'hsl(var(--red-fg))'
       : 'hsl(var(--muted-foreground))') + '">' + phEsc(PH.notice.text) + '</div>';
  }
  host.innerHTML = h;
  host.style.display = '';
}

// Pick the row that BEST represents a (profile, provider) pair.
//
// Worst status governs, because that is the risk. But among EQUAL statuses the
// FRESHEST wins: l2|local-sparks has two healthy rows — the retired
// https://dgx.local.curci.cc/v1 (last success 2026-10-04) and the live
// http://192.168.1.107:18300/v1 (seconds ago). Picking by array order showed
// "healthy · last success 28d ago" for a step that was serving traffic at that
// moment, which reads as a stalled provider when nothing is wrong.
function phWorst(es){
  if(!es || !es.length) return null;
  return es.slice().sort(function(a, b){
    var d = phSev(b.h.status) - phSev(a.h.status);
    if(d) return d;
    var ta = Date.parse(a.h.last_success) || 0, tb = Date.parse(b.h.last_success) || 0;
    return tb - ta;
  })[0];
}

function phAge(iso){
  if(!iso) return '';
  var t = Date.parse(iso);
  if(isNaN(t)) return '';
  var s = Math.round((Date.now() - t)/1000);
  if(s < 90) return s + 's ago';
  if(s < 5400) return Math.round(s/60) + 'm ago';
  if(s < 172800) return Math.round(s/3600) + 'h ago';
  return Math.round(s/86400) + 'd ago';
}

function phSelect(sid){
  var pair = PH.index[sid];
  if(!pair) return;
  // Switching cells clears any previous action result, so a "Done" from one
  // pair can never be read as belonging to another.
  if(!PH.sel || PH.sel.prof !== pair.prof || PH.sel.prov !== pair.prov) PH.notice = null;
  PH.sel = pair;
  phRender();
  var host = document.getElementById('phCellPanel');
  if(host && host.scrollIntoView) host.scrollIntoView({block:'nearest'});
}

function phClose(){
  PH.sel = null;
  PH.notice = null;
  var host = document.getElementById('phCellPanel');
  if(host) host.style.display = 'none';
  phRender();
}

function phPanel(prof, prov){
  var host = document.getElementById('phCellPanel');
  if(!host) return;
  if(!prov){ phProfilePanel(prof, host); return; }
  var es = PH.cells[prof + '|' + prov] || [];
  var model = phModel(prof, prov);
  var inChain = model !== '' || (PH.chains[prof] || []).some(function(s){ return s.provider === prov; });
  // Same rule as the cell: the pair is as healthy as its WORST row. Using
  // entries[0] here made the cell read "dead" and the panel header "degraded"
  // for the same click.
  var worst = phWorst(es);

  var h = '<div class="ph-cp-head"><b>' + phEsc(prof) + '</b> / <b>' + phEsc(prov) + '</b> '
        + (worst ? phDot(worst.h.status) + phEsc(worst.h.status) : '<span class="ph-dot ph-dot-none"></span>no data')
        + (es.length > 1 ? ' <span class="ph-tag">' + ((worst && worst.h.status === 'cancelled') ? es.length + ' endpoints — not probed' : 'worst of ' + es.length + ' endpoints') + '</span>' : '')
        + (inChain ? '' : ' <span class="ph-tag">not in this profile\'s chain</span>')
        + '</div>';

  // Not active is a state, not a fault: the subscription is cancelled, so the
  // router skips the provider and the prober stopped writing its row. Say it
  // once at the top, before the frozen failure counters, so nobody reads them
  // as a lane that is still being tested and still failing.
  if(worst && worst.h.status === 'cancelled'){
    h += '<p class="ph-cp-msg">This provider is <b>not active</b> — subscription cancelled'
      + (worst.h.cancelled_at ? ' ' + phEsc(worst.h.cancelled_at) : '')
      + (worst.h.cancelled_note ? ' (' + phEsc(worst.h.cancelled_note) + ')' : '')
      + '. Requests skip it and the health prober no longer probes it, so the failure'
      + ' counters below are frozen history.</p>';
  }

  if(es.length){
    // One block per endpoint. Two rows for the same provider are two different
    // base URLs, so each block carries its own heading — otherwise the labels
    // repeat and there is no way to tell which values belong together.
    h += '<div class="ph-eps">';
    es.forEach(function(e){
      h += '<div class="ph-ep">';
      if(es.length > 1)
        h += '<div class="ph-ep-head">' + phDot(e.h.status) + ' <span class="mono">' + phEsc(e.h.base_url || '—') + '</span></div>';
      h += '<dl class="ph-facts">';
      h += '<div><dt>Status</dt><dd>' + phEsc(e.h.status) + '</dd></div>';
      if(e.h.status === 'cancelled' || e.h.plan_status === 'cancelled')
        h += '<div style="grid-column:1/-1"><dt>Subscription</dt><dd>cancelled'
          + (e.h.cancelled_at ? ' ' + phEsc(e.h.cancelled_at) : '')
          + ' — not active, not probed, not routed'
          + (e.h.cancelled_note ? ' — ' + phEsc(e.h.cancelled_note) : '') + '</dd></div>';
      h += '<div><dt>Consecutive failures</dt><dd>' + phEsc(e.h.failures) + '</dd></div>';
      h += '<div><dt>Last success</dt><dd>' + phEsc(e.h.last_success || 'never') + '</dd></div>';
      h += '<div><dt>Last failure</dt><dd>' + phEsc(e.h.last_failure || '—') + '</dd></div>';
      h += '<div><dt>Cooldown until</dt><dd>' + phEsc(e.h.tripped_until || '—') + '</dd></div>';
      h += '<div><dt>Manual override</dt><dd>' + phEsc(e.h.manual_override || '—') + '</dd></div>';
      if(e.h.last_failure_reason)
        h += '<div style="grid-column:1/-1"><dt>Reason</dt><dd>' + phEsc(e.h.last_failure_reason) + '</dd></div>';
      h += '</dl></div>';
    });
    h += '</div>';
    if(!inChain)
      h += '<p class="ph-cp-msg" style="color:hsl(var(--amber-fg))">This pair has a health row but the provider is no longer in this profile\'s chain — the row outlived the config.</p>';
  } else {
    h += '<p class="ph-cp-msg">No health row for this pair. The provider is in the chain'
      +  (model ? ' at step model <span class="mono">' + phEsc(model) + '</span>' : '')
      +  ', but it has never carried a request for this profile and nothing probes it.'
      +  ' It is unassessed, not healthy.</p>';
  }

  var base = phBase(prof, prov);
  // Test-with-model: the probe must name a model the ENDPOINT serves, and the
  // operator gets to choose it — same control as the registration form. It
  // defaults to the model THIS chain step routes to, because that is the link
  // the operator is asking about when the pair reads dead.
  var tested = phTestModel(prof, prov);
  var provModels = phModelsOf(prov);
  h += '<div class="ph-cp-testrow">';
  if(provModels.length > 1){
    h += '<label class="ph-test-label" for="phTestModel-' + phId(prof) + '-' + phId(prov) + '">Test with model</label>';
    h += '<select class="form-select ph-test-select" id="phTestModel-' + phId(prof) + '-' + phId(prov)
       + '" onchange="phPickTestModel(this.value)" title="The model id sent to the endpoint for this probe">';
    provModels.forEach(function(m){
      h += '<option value="' + phEsc(m) + '"' + (m === tested ? ' selected' : '') + '>' + phEsc(m) + '</option>';
    });
    h += '</select>';
  } else if(provModels.length === 1){
    h += '<span class="ph-test-label">Test model</span><span class="mono ph-test-one">' + phEsc(provModels[0]) + '</span>';
  } else {
    h += '<span class="ph-test-label" style="color:hsl(var(--amber-fg))">No model registered for this provider — add one on the Configuration tab before testing</span>';
  }
  h += '</div>';
  h += '<div class="ph-cp-actions">';
  if(es.length) h += '<button class="btn-sm" onclick="phAct(\'reset\')" title="Clear this pair\'s breaker state to healthy">Reset breaker</button>';
  h += '<button class="btn-sm" onclick="phAct(\'test\')" title="Send one minimal completion to this provider\'s base URL now"'
     + (provModels.length ? '' : ' disabled') + '>Test connection</button>';
  if(inChain){
    h += '<button class="btn-sm" onclick="phAct(\'degrade\')" title="Force this pair to degraded until reset">Degrade</button>';
    h += '<button class="btn-sm" onclick="phAct(\'kill\')" title="Force this pair to dead until reset">Kill</button>';
    h += '<button class="btn-sm" onclick="phAct(\'resume\')" title="Clear a manual override and return to health tracking">Resume</button>';
  }
  h += '<button class="btn-sm" onclick="phClose()">Close</button></div>';
  // The result of an action lives in PH.notice, not just in the DOM: a reload
  // (which reloadProviderHealth triggers after every action) rebuilds this panel
  // and would otherwise wipe the answer 6 s after showing it. Same class of bug
  // as a save confirmation cleared by the table refresh that follows it.
  if(PH.notice){
    h += '<div class="ph-cp-msg" id="phCpMsg" style="color:'
      + (PH.notice.cls === 'ok' ? 'hsl(var(--green-fg))'
       : PH.notice.cls === 'err' ? 'hsl(var(--red-fg))'
       : 'hsl(var(--muted-foreground))') + '">' + phEsc(PH.notice.text) + '</div>';
  } else {
    h += '<div class="ph-cp-msg" id="phCpMsg">Actions are audited and apply to '
      +  phEsc(prof + ' / ' + prov) + ' only'
      +  (base ? ' (<span class="mono">' + phEsc(base) + '</span>)' : '') + '.</div>';
  }

  host.innerHTML = h;
  host.style.display = '';
}

function phAct(kind){
  var s = PH.sel;
  if(!s) return;
  var base = phBase(s.prof, s.prov);
  var p;
  if(kind === 'reset')
    p = api('POST','/api/circuit-breaker/reset',{provider:s.prov, base_url:base, profile:s.prof});
  else if(kind === 'test')
    // Model AND profile travel together: the server probes this profile's chain
    // model for this provider, which is the link the operator asked about. A
    // probe with no model used to default to a literal "gpt-3.5-turbo" and every
    // namespaced vendor answered 400 unsupported_model — a working provider
    // reported as broken.
    p = api('POST','/api/providers/test',{provider:s.prov, api_base:base,
                                         profile:s.prof,
                                         model:phTestModel(s.prof, s.prov)});
  else
    p = api('POST','/api/providers/' + encodeURIComponent(s.prov) + '/toggle',{profile:s.prof, action:kind});

  phMsg('Working…', '');
  p.then(function(d){
    if(kind !== 'test'){
      var ok = !!(d && !d.error && (d.ok || d.status || d.success || d.latency_ms != null));
      phMsg((ok ? 'Done' : 'Not applied') + ' — ' + JSON.stringify(d).slice(0, 400), ok ? 'ok' : 'err');
      loadProviderHealth();
      return;
    }
    // A connection test has exactly two outcomes and the reader wants the
    // verdict in words, not a JSON blob. Always say WHICH model was probed —
    // without it an unsupported-model answer reads as a provider fault.
    var tested = (d && d.tested_model) ? d.tested_model : phTestModel(s.prof, s.prov);
    if(d && d.ok){
      phMsg('Connected — probed ' + tested + ' (HTTP ' + (d.status || 200) + ')', 'ok');
    } else {
      var err = (d && d.error) || ('HTTP ' + ((d && d.status) || '?') + ' failed');
      phMsg('Not connected — probed ' + tested + ': ' + err, 'err');
    }
    loadProviderHealth();
  }).catch(function(e){
    phMsg('Request failed: ' + e, 'err');
  });
}

function phMsg(text, cls){
  // Panel state first, DOM second: the panel is rebuilt on every reload.
  PH.notice = {text: text, cls: cls};
  var el = document.getElementById('phCpMsg');
  if(!el) return;
  el.textContent = text;
  el.style.color = cls === 'ok' ? 'hsl(var(--green-fg))'
                 : cls === 'err' ? 'hsl(var(--red-fg))'
                 : 'hsl(var(--muted-foreground))';
}

function uptimeBar(pct){
  var color = pct >= 99 ? 'green' : pct >= 95 ? 'yellow' : 'orange';
  return '<div style="display:flex;align-items:center;gap:0.375rem;min-width:88px">'+
    '<div style="flex:1;height:6px;border-radius:3px;background:hsl(var(--secondary));overflow:hidden">'+
    '<div class="hp-usage-pop-fill '+color+'" style="height:100%;width:'+Math.min(pct,100)+'%"></div></div>'+
    '<span style="font-size:0.6875rem;color:hsl(var(--foreground));font-family:ui-monospace,monospace">'+pct.toFixed(1)+'%</span></div>';
}

function failureBars(buckets){
  var order = [['timeout','Timeout'],['credits','Credits'],['rate_limit','Rate Limit'],['auth','Auth'],['bad_request','Bad Request'],['internal_error','Internal'],['other','Other']];
  var total = 0; order.forEach(function(o){ total += (buckets[o[0]]||0); });
  var html = '<div style="display:flex;flex-direction:column;gap:0.3rem">';
  if(total === 0){ html += '<span style="font-size:0.6875rem;color:hsl(var(--muted-foreground))">No failures in window</span>'; }
  order.forEach(function(o){
    var n = buckets[o[0]]||0;
    if(n === 0) return;
    var pct = (n/total*100);
    var color = o[0]==='timeout'?'yellow':o[0]==='auth'?'red':o[0]==='rate_limit'?'orange':o[0]==='credits'?'red':'green';
    html += '<div style="display:flex;align-items:center;gap:0.375rem">'+
      '<span style="font-size:0.625rem;width:72px;color:hsl(var(--muted-foreground))">'+o[1]+'</span>'+
      '<div style="flex:1;height:6px;border-radius:3px;background:hsl(var(--secondary));overflow:hidden">'+
      '<div class="hp-usage-pop-fill '+color+'" style="height:100%;width:'+pct+'%"></div></div>'+
      '<span style="font-size:0.625rem;width:24px;text-align:right;color:hsl(var(--foreground))">'+n+'</span></div>';
  });
  html += '</div>';
  return html;
}

function loadFailovers(){
  api('GET','/api/providers/failovers?limit=20').then(function(d){
    var rows = d.failovers || [];
    var body = document.getElementById('failoverBody');
    if(!body) return;
    if(rows.length === 0){
      body.innerHTML = '<tr><td colspan="6" class="empty">No failovers recorded yet.</td></tr>';
      return;
    }
    var html = '';
    rows.forEach(function(f){
      var reason = f.reason || '—';
      if(reason.length > 40) reason = reason.slice(0,37)+'…';
      var msg = f.error_message || '—';
      if(msg.length > 80) msg = msg.slice(0,77)+'…';
      html += '<tr>'+
        '<td class="mono" style="font-size:0.6875rem">'+esc(f.timestamp||'—')+'</td>'+
        '<td>'+esc(f.profile||'—')+'</td>'+
        '<td><span class="badge badge-error" style="font-size:0.625rem">'+esc(f.from_provider||'—')+'</span></td>'+
        '<td><span class="badge badge-success" style="font-size:0.625rem">'+esc(f.to_provider||'—')+'</span></td>'+
        '<td class="mono" style="font-size:0.6875rem">'+esc(reason)+'</td>'+
        '<td class="mono" style="font-size:0.6875rem;max-width:240px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="'+esc(f.error_message||'')+'">'+esc(msg)+'</td>'+
        '</tr>';
    });
    body.innerHTML = html;
  });
}

// ── Active assessment control bar ─────────────────────────────────────────
// The matrix says what the state IS. This says how often that is established,
// and lets it be established now — because an operator staring at a stale cell
// should not have to wait out the interval to find out if it is still true.

var PH_PROBE = {loaded: false, saving: false};

function phLoadProbe(){
  api('GET','/api/providers/probe').then(function(d){
    var p = (d && d.prober) || {};
    var st = document.getElementById('phProbeState');
    if(!st) return;
    if(!d || d.ok === false){
      st.innerHTML = '<b>Prober status unavailable</b> — ' + phEsc((d && d.error) || 'unknown');
      return;
    }
    PH_PROBE.loaded = true;
    var iv = p.interval_seconds || 60;
    var sel = document.getElementById('phProbeInterval');
    // Keep the select honest if the stored value is not one of the presets.
    if(sel && !Array.prototype.some.call(sel.options, function(o){ return +o.value === iv; })){
      var o = document.createElement('option');
      o.value = iv; o.textContent = iv + ' s (custom)';
      sel.appendChild(o);
    }
    if(sel) sel.value = String(iv);
    var en = document.getElementById('phProbeEnabled');
    if(en) en.checked = !!p.enabled;

    var last = p.last_cycle_at ? new Date(p.last_cycle_at) : null;
    var age = last ? Math.round((Date.now() - last.getTime())/1000) : null;
    var when = age === null ? 'not yet run'
             : (age < 90 ? age + ' s ago' : Math.round(age/60) + ' min ago');
    st.innerHTML = (p.enabled
        ? '<b>Assessing</b> every <b>' + iv + ' s</b>'
        : '<b>Probing off</b> — health is only written by real traffic')
      + ' · ' + phEsc(p.tracked) + ' pairs tracked'
      + ' · last cycle ' + phEsc(when)
      + (p.running ? '' : ' · <b>thread not running</b>');

    var sk = p.skipped || {};
    var keys = Object.keys(sk);
    var covered = p.covered_by_traffic || 0;
    var msg = document.getElementById('phProbeMsg');
    if(msg){
      var bits = [];
      if(covered) bits.push(covered + ' covered by real traffic (not probed — no cost, no new information)');
      if(keys.length) bits.push(keys.length + ' not probed: '
        + keys.slice(0,2).map(function(k){ return sk[k]; }).join('; ')
        + (keys.length > 2 ? ' (+' + (keys.length-2) + ' more)' : ''));
      msg.textContent = bits.join(' · ');
    }
  }).catch(function(){});
}

function phSaveProbe(){
  if(PH_PROBE.saving) return;
  PH_PROBE.saving = true;
  var iv = +(document.getElementById('phProbeInterval').value || 60);
  var en = document.getElementById('phProbeEnabled').checked;
  var msg = document.getElementById('phProbeMsg');
  api('POST','/api/providers/probe',{action:'config', interval_seconds:iv, enabled:en})
    .then(function(d){
      PH_PROBE.saving = false;
      if(msg) msg.textContent = (d && d.ok)
        ? 'Saved — assesses every ' + ((d.effective && d.effective.interval_seconds) || iv) + ' s from the next cycle'
        : 'Not saved: ' + ((d && d.error) || 'unknown error');
      phLoadProbe();
    }).catch(function(e){
      PH_PROBE.saving = false;
      if(msg) msg.textContent = 'Not saved: ' + e;
    });
}

function phProbeNow(){
  var btn = document.getElementById('phProbeNow');
  var msg = document.getElementById('phProbeMsg');
  if(btn){ btn.disabled = true; btn.textContent = 'Checking…'; }
  api('POST','/api/providers/probe',{action:'check'}).then(function(d){
    if(btn){ btn.disabled = false; btn.textContent = 'Check now'; }
    var rs = (d && d.results) || [];
    var ok = rs.filter(function(r){ return r.ok && !r.skipped; }).length;
    var sk = rs.filter(function(r){ return r.skipped; }).length;
    var fa = rs.length - ok - sk;
    if(msg) msg.textContent = 'Checked ' + rs.length + ': ' + ok + ' reachable, '
      + fa + ' failing, ' + sk + ' skipped';
    loadProviderHealth();
  }).catch(function(e){
    if(btn){ btn.disabled = false; btn.textContent = 'Check now'; }
    if(msg) msg.textContent = 'Check failed: ' + e;
  });
}

(function wireProbeBar(){
  var sel = document.getElementById('phProbeInterval');
  var en = document.getElementById('phProbeEnabled');
  var now = document.getElementById('phProbeNow');
  if(sel) sel.addEventListener('change', phSaveProbe);
  if(en) en.addEventListener('change', phSaveProbe);
  if(now) now.addEventListener('click', phProbeNow);
})();

// ── stale health rows ──
// The API answers configured (provider, profile) pairs by default; the checkbox
// asks for ?include_orphans=1 so rows left behind by deleted providers or
// renamed profiles are visible on demand, never mixed into the normal matrix.
function phToggleStale(checked){
  PH.showStale = !!checked;
  loadProviderHealth();
}

function phCleanStale(){
  if(!confirm('Delete health rows for providers or profiles that are not configured, plus retired duplicate base-URL rows?')) return;
  var msg = document.getElementById('phProbeMsg');
  api('POST','/api/providers/health/prune',{include_stale_urls:true}).then(function(d){
    if(d && typeof d.deleted === 'number'){
      if(msg) msg.textContent = 'Removed ' + d.deleted + ' stale health row' + (d.deleted === 1 ? '' : 's');
      loadProviderHealth();
    } else {
      if(msg) msg.textContent = 'Clean failed: ' + ((d && d.error) || 'unknown error');
    }
  }).catch(function(e){
    if(msg) msg.textContent = 'Clean failed: ' + e;
  });
}

// ── start ──
// Refresh button: one action that re-reads BOTH surfaces on this tab.
function phReload(){ loadProviderHealth(); loadFailovers(); }

$t(loadProviderHealth);
$t(loadFailovers);
// Poll only while the panel is still in the document — a matrix that has been
// navigated away from must not keep a timer alive behind the page.
LCPUI.everyVisible(10000, function () { if (document.getElementById('providerHealthBody')) loadProviderHealth(); });
LCPUI.everyVisible(15000, function () { if (document.getElementById('failoverBody')) loadFailovers(); });
