// ── Routing tab ────────────────────────────────────────────────────────────

var ROUTING = { enabled: false, policy: 'eager', min_score: 0, rules: [], per_task: {}, recent_decisions: [], per_profile: {}, profiles: [] };

function routingScope() {
  const sel = document.getElementById('routingProfile');
  return sel ? sel.value.trim() : '';
}

// Populate the scope dropdown from the global status (called once after the
// first global loadRouting resolves).
function renderRoutingScope() {
  const sel = document.getElementById('routingProfile');
  if (!sel || sel.dataset.built) return;
  const profs = ROUTING.profiles || [];
  const cur = sel.value;
  sel.innerHTML = '<option value="">All profiles (global)</option>' +
    profs.map(function (p) { return '<option value="' + escC(p) + '">' + escC(p) + '</option>'; }).join('');
  if (cur) sel.value = cur;
  sel.dataset.built = '1';
}

function routingScopeChanged() {
  // Reload the editor for the new scope (global or per-profile).
  const sel = document.getElementById('routingProfile');
  const prof = sel ? sel.value.trim() : '';
  const clearBtn = document.getElementById('routingClearOverride');
  if (clearBtn) clearBtn.style.display = prof && ROUTING.per_profile && ROUTING.per_profile[prof] && ROUTING.per_profile[prof].has_override ? '' : 'none';
  loadRouting(prof);
}

async function clearRoutingOverride() {
  const prof = routingScope();
  if (!prof) return;
  if (!confirm('Remove the per-profile routing override for "' + prof + '"? It will fall back to the global settings.')) return;
  const d = await api('POST', '/api/routing/policy', { profile: prof, clear_profile: true });
  if (d.error) { document.getElementById('routingError').textContent = d.error; return; }
  document.getElementById('routingClearOverride').style.display = 'none';
  await loadRouting('');
}

async function disableAllRouting() {
  if (!confirm('Disable dynamic routing globally AND for every profile? This clears all per-profile overrides.')) return;
  const err = document.getElementById('routingError');
  const status = document.getElementById('routingStatus');
  err.textContent = '';
  // 1. Disable the global toggle.
  const g = await api('POST', '/api/routing/policy', { enabled: false });
  if (g.error) { err.textContent = g.error; return; }
  // 2. Clear every profile's override so none stays enabled.
  const profs = ROUTING.profiles || [];
  for (const p of profs) {
    const d = await api('POST', '/api/routing/policy', { profile: p, clear_profile: true });
    if (d.error) { err.textContent = d.error; return; }
  }
  status.textContent = 'Dynamic routing disabled globally and for all profiles.';
  await loadRouting('');
}

async function loadRouting(profile) {
  try {
    const scope = (profile !== undefined) ? profile : routingScope();
    const url = scope ? '/api/routing/status?profile=' + encodeURIComponent(scope) : '/api/routing/status';
    const d = await api('GET', url);
    if (!scope) {
      ROUTING = d;
      renderRoutingScope();
      // Restore the previously selected scope after the global refresh.
      const sel = document.getElementById('routingProfile');
      const cur = sel ? sel.value.trim() : '';
      if (cur && d.per_profile && d.per_profile[cur]) {
        d.enabled = d.per_profile[cur].enabled;
        d.policy = d.per_profile[cur].policy;
        d.min_score = d.per_profile[cur].min_score;
        d.rules = d.per_profile[cur].rules;
        ROUTING = d;
      }
    } else {
      ROUTING = Object.assign({}, ROUTING, d);
    }
    const badge = document.getElementById('routingStatusBadge');
    badge.textContent = d.enabled ? 'enabled' : 'disabled';
    badge.className = 'badge ' + (d.enabled ? 'badge-success' : 'badge-error');
    document.getElementById('routingEnabled').checked = !!d.enabled;
    updateRoutingToggleLabel(d.enabled);
    document.getElementById('routingPolicy').value = d.policy;
    if (d.route_by) document.getElementById('routingRouteBy').value = d.route_by;
    document.getElementById('routingMinScore').value = d.min_score;
    const clearBtn = document.getElementById('routingClearOverride');
    if (clearBtn) {
      const prof = routingScope();
      const hasOv = prof && d.per_profile && d.per_profile[prof] && d.per_profile[prof].has_override;
      clearBtn.style.display = hasOv ? '' : 'none';
    }
    renderRoutingTasks();
    renderRoutingDecisions();
    // The rules table renders canonical (benchmark) names, so the registry
    // must be loaded first — otherwise the first paint falls back to raw
    // provider IDs and one model shows up under three spellings again.
    if (!CANON_NAMES.length) await loadRuleRegistry();
    renderRoutingRules();
  } catch (e) {
    document.getElementById('routingStatus').textContent = 'Failed to load routing: ' + e.message;
  }
}

function updateRoutingToggleLabel(enabled) {
  document.getElementById('routingEnabledLabel').textContent =
    enabled ? 'ON · route by capability' : 'OFF · static chain';
}

async function toggleRouting(el) {
  const err = document.getElementById('routingError');
  const status = document.getElementById('routingStatus');
  err.textContent = '';
  const body = { enabled: el.checked };
  const prof = routingScope();
  if (prof) body.profile = prof;
  const d = await api('POST', '/api/routing/policy', body);
  if (d.error) {
    err.textContent = d.error;
    el.checked = !el.checked;
    updateRoutingToggleLabel(!el.checked);
    loadRouting();
    return;
  }
  updateRoutingToggleLabel(d.enabled);
  status.textContent = d.enabled
    ? 'Dynamic routing enabled — applies to new requests immediately.'
    : 'Dynamic routing disabled — requests use the static chain order.';
  loadRouting();
}

function renderRoutingTasks() {
  const rows = document.getElementById('routingTaskRows');
  const tasks = Object.entries(ROUTING.per_task || {});
  if (!tasks.length) {
    rows.innerHTML = '<tr><td colspan="3" class="empty">No benchmark scores yet — seed the capability matrix to see recommendations.</td></tr>';
    return;
  }
  rows.innerHTML = tasks.map(([task, t]) =>
    '<tr><td class="mono">' + escC(task) + '</td>' +
    '<td class="mono">' + escC(t.model) + '</td>' +
    '<td class="mono">' + (t.score * 100).toFixed(1) + '%</td></tr>'
  ).join('');
}

function renderRoutingDecisions() {
  const rows = document.getElementById('routingDecRows');
  const decs = ROUTING.recent_decisions || [];
  if (!decs.length) {
    rows.innerHTML = '<tr><td colspan="8" class="empty">No decisions yet — routing only logs decisions once requests flow through.</td></tr>';
    return;
  }
  rows.innerHTML = decs.slice().reverse().map(d =>
    '<tr>' +
    '<td class="mono">' + String(d.ts || '').replace('T', ' ').slice(5, 19) + '</td>' +
    '<td class="mono">' + escC(d.profile || '—') + '</td>' +
    '<td class="mono">' + escC(d.task || '—') + '</td>' +
    '<td class="mono">' + escC(d.policy || '—') + '</td>' +
    '<td>' + escC(d.action || '—') + '</td>' +
    '<td class="mono" title="provider-side ID: ' + escC(d.model || '') + '">' + escC((d.provider || '') + '/' + canonFor(d.model || '')) + '</td>' +
    '<td class="mono">' + (d.score != null ? (d.score * 100).toFixed(1) + '%' : '—') + '</td>' +
    '<td class="mono">' + escC((d.rules || []).join(', ') || '—') + '</td>' +
    '</tr>'
  ).join('');
}

// ── Rules ────────────────────────────────────────────────────────────────
var PROV_MODELS = {};  // provider -> [models] for rule dropdowns

async function loadProvModels() {
  try {
    const d = await api('GET', '/api/providers');
    for (const [name, p] of Object.entries(d.providers || {})) {
      PROV_MODELS[name] = (p.models || []).slice();
    }
  } catch (e) { /* dropdowns fall back to '*' */ }
}

// ── Model identity ───────────────────────────────────────────────────────
// The model registry (Models page) is the ONE place a model's identity is
// declared: a logical name, its benchmark key, and the ID each provider
// expects. Rules are written in those canonical terms, so one model offered
// under three provider spellings is ONE option here instead of three.
var RULE_REGISTRY = {};   // logical name -> registry entry
var ALIAS_TO_CANON = {};  // any spelling (lowercased) -> canonical display name
var CANON_NAMES = [];     // canonical display names, sorted
var PROV_CANONS = {};     // provider -> [canonical display names it serves]

function canonFor(model) {
  if (!model) return model;
  return ALIAS_TO_CANON[String(model).trim().toLowerCase()] || model;
}

function registryEntryForCanon(canon) {
  const direct = RULE_REGISTRY[canon];
  if (direct) return direct;
  const key = Object.keys(RULE_REGISTRY).find(function (k) {
    const e = RULE_REGISTRY[k];
    return e.benchmark_key === canon || e.logical_name === canon;
  });
  return key ? RULE_REGISTRY[key] : null;
}

async function loadRuleRegistry() {
  try {
    const d = await api('GET', '/api/models/registry');
    RULE_REGISTRY = {}; ALIAS_TO_CANON = {}; CANON_NAMES = []; PROV_CANONS = {};
    (d.registry || []).forEach(function (e) {
      if (!e.logical_name) return;
      const canon = e.benchmark_key || e.logical_name;
      RULE_REGISTRY[e.logical_name] = e;
      ALIAS_TO_CANON[String(e.logical_name).toLowerCase()] = canon;
      ALIAS_TO_CANON[String(canon).toLowerCase()] = canon;
      if (CANON_NAMES.indexOf(canon) === -1) CANON_NAMES.push(canon);
      const mappings = e.provider_mappings || {};
      Object.keys(mappings).forEach(function (p) {
        if (mappings[p]) ALIAS_TO_CANON[String(mappings[p]).toLowerCase()] = canon;
        if (!PROV_CANONS[p]) PROV_CANONS[p] = [];
        if (PROV_CANONS[p].indexOf(canon) === -1) PROV_CANONS[p].push(canon);
      });
    });
    CANON_NAMES.sort();
    Object.keys(PROV_CANONS).forEach(function (p) { PROV_CANONS[p].sort(); });
  } catch (e) { /* the model dropdown falls back to raw provider lists */ }
}

function ruleModelLabel(canon, provider) {
  // Show the canonical (benchmark) name, with the provider-side ID in
  // parentheses so the operator can see WHICH spelling this maps to. That is
  // the whole point: one entry, several provider names.
  const entry = registryEntryForCanon(canon);
  const mappings = (entry && entry.provider_mappings) || {};
  if (provider && provider !== '*' && mappings[provider] && mappings[provider] !== canon) {
    return canon + ' (' + mappings[provider] + ')';
  }
  const ids = Object.keys(mappings)
    .map(function (p) { return mappings[p]; })
    .filter(function (v, i, a) { return v && v !== canon && a.indexOf(v) === i; });
  return ids.length ? canon + ' (' + ids.join(', ') + ')' : canon;
}

function ruleOptionsHtml(options, cur) {
  return options.map(o =>
    '<option value="' + escC(o.value) + '"' + (String(o.value) === String(cur) ? ' selected' : '') + '>' +
    escC(o.label) + '</option>'
  ).join('');
}

function ruleSelect(name, options, cur, onchange) {
  const oc = onchange ? ' onchange="' + onchange + '"' : '';
  return '<select class="rule-' + name + '"' + oc +
    ' style="padding:0.25rem 0.4rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:var(--radius);color:hsl(var(--foreground));font-size:0.72rem;max-width:170px">' +
    ruleOptionsHtml(options, cur) + '</select>';
}

function ruleTaskOptions(cur, taken) {
  // Tasks come from the capability matrix. *taken* (used only for the draft
  // row) hides intents that already have a rule for this profile, because a
  // second rule for one intent is order-dependent and refused by the API.
  const tasks = Object.keys(ROUTING.per_task || {});
  return [{value:'*', label:'*'}, ...tasks.map(t => ({value:t, label:t}))]
    .filter(o => o.value === '*' || !taken || !taken[o.value]);
}

function usedIntents(profile) {
  const taken = {};
  (ROUTING.rules || []).forEach(function (r) {
    if (String(r.profile || '*') !== String(profile || '*')) return;
    if (Array.isArray(r.task)) { r.task.forEach(function (t) { taken[t] = 1; }); }
    else { taken[String(r.task || '*')] = 1; }
  });
  return taken;
}

function syncDraftIntents(sel) {
  const tr = sel.closest('tr');
  const taskSel = tr.querySelector('.rule-task');
  if (!taskSel) return;
  const cur = taskSel.value;
  const taken = usedIntents(sel.value);
  taskSel.innerHTML = ruleOptionsHtml(ruleTaskOptions(cur, taken), cur);
}

function ruleProfileOptions(cur) {
  const profs = ROUTING.profiles || [];
  const opts = [{value:'*', label:'*'}, ...profs.map(p => ({value:p, label:p}))];
  if (cur && cur !== '*' && !profs.includes(cur)) opts.push({value: cur, label: cur});
  return opts;
}

function ruleProviderOptions(cur) {
  const names = Object.keys(PROV_MODELS);
  const opts = [{value:'*', label:'*'}, ...names.map(n => ({value:n, label:n}))];
  if (cur && cur !== '*' && !names.includes(cur)) opts.push({value: cur, label: cur});
  return opts;
}

function ruleModelOptions(provider, cur) {
  // Options are CANONICAL models — the benchmark name shown on the Models
  // page — never raw provider IDs. A model offered as ``deepseek-flash``,
  // ``deepseek-v4.1-flash`` and ``deepseek/deepseek-v4.1-flash`` is therefore
  // ONE option, not three. When a provider is pinned, only the models that
  // provider is mapped to are offered.
  let models = CANON_NAMES.slice();
  if (!models.length) return [];   // registry unavailable → caller falls back
  if (provider && provider !== '*' && PROV_CANONS[provider]) {
    models = PROV_CANONS[provider].slice();
  }
  const opts = [{value:'*', label:'*'},
    ...models.map(m => ({value:m, label:ruleModelLabel(m, provider)}))];
  // Keep an unregistered/legacy value selectable rather than silently
  // resetting the rule to '*'.
  if (cur && cur !== '*' && !models.includes(cur)) {
    opts.push({value: cur, label: ruleModelLabel(cur, provider)});
  }
  return opts;
}

// The picker falls back to the old raw-provider-ID list only when the
// registry could not be read, so the control is never empty.
function ruleModelOptionsCompat(provider, cur) {
  const canon = ruleModelOptions(provider, cur);
  if (canon.length) return canon;
  let models = [];
  if (provider && provider !== '*' && PROV_MODELS[provider]) {
    models = PROV_MODELS[provider].slice();
  } else {
    const seen = {};
    Object.keys(PROV_MODELS).forEach(function (p) {
      (PROV_MODELS[p] || []).forEach(function (m) { if (!seen[m]) { seen[m] = 1; models.push(m); } });
    });
    models.sort();
  }
  const opts = [{value:'*', label:'*'}, ...models.map(m => ({value:m, label:m}))];
  if (cur && cur !== '*' && !models.includes(cur)) opts.push({value: cur, label: cur});
  return opts;
}

function syncRuleModelSelect(sel) {
  // Provider changed → repopulate the same row's model dropdown.
  const tr = sel.closest('tr');
  const modelSel = tr.querySelector('.rule-model');
  if (!modelSel) return;
  const cur = modelSel.value;
  modelSel.innerHTML = ruleOptionsHtml(ruleModelOptionsCompat(sel.value, cur), cur);
}

function renderRoutingRules() {
  const rows = document.getElementById('routingRulesRows');
  // Preserve an in-progress draft row across the 15s auto-refresh re-render.
  // NOTE: outerHTML loses live <select> values (it only keeps the default
  // 'selected' attributes), so we read the current values and rebuild.
  const draft = rows.querySelector('tr.rule-draft');
  const draftRule = draft ? _readRuleRow(draft) : null;
  const rules = ROUTING.rules || [];
  if (!rules.length && !draftRule) {
    rows.innerHTML = '<tr><td colspan="7" class="empty">No rules — routing uses policy + benchmark scores only.</td></tr>';
    return;
  }
  rows.innerHTML = rules.map((r, i) => {
    const model = canonFor(r.model);
    return '<tr>' +
    '<td>' + ruleSelect('task', ruleTaskOptions(r.task), r.task) + '</td>' +
    '<td>' + ruleSelect('profile', ruleProfileOptions(r.profile), r.profile) + '</td>' +
    '<td>' + ruleSelect('action', [{value:'prefer', label:'prefer'}, {value:'block', label:'block'}, {value:'policy', label:'policy'}], r.action) + '</td>' +
    '<td>' + ruleSelect('provider', ruleProviderOptions(r.provider), r.provider, 'syncRuleModelSelect(this)') + '</td>' +
    '<td>' + ruleSelect('model', ruleModelOptionsCompat(r.provider, model), model) + '</td>' +
    '<td><input class="rule-min" type="number" min="0" max="1" step="0.05" value="' + escC(r.min_score != null ? r.min_score : '') + '" placeholder="—" style="width:52px;padding:0.25rem 0.4rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:var(--radius);color:hsl(var(--foreground));font-size:0.72rem"></td>' +
    '<td style="white-space:nowrap">' +
      '<button class="btn btn-outline btn-sm" onclick="saveRulesRow(' + i + ')">Save</button> ' +
      '<button class="btn btn-outline btn-sm" onclick="deleteRule(' + i + ')">✕</button>' +
    '</td></tr>';
  }).join('');
  if (draftRule) rows.insertAdjacentHTML('beforeend', ruleDraftHtml(draftRule));
}

function ruleDraftHtml(rule) {
  rule = rule || {};
  const profile = rule.profile || '*';
  const taken = usedIntents(profile);
  const model = canonFor(rule.model || '*');
  return '<tr class="rule-draft">' +
    '<td>' + ruleSelect('task', ruleTaskOptions(rule.task || '*', taken), rule.task || '*') + '</td>' +
    '<td>' + ruleSelect('profile', ruleProfileOptions(profile), profile, 'syncDraftIntents(this)') + '</td>' +
    '<td>' + ruleSelect('action', [{value:'prefer', label:'prefer'}, {value:'block', label:'block'}, {value:'policy', label:'policy'}], rule.action || 'prefer') + '</td>' +
    '<td>' + ruleSelect('provider', ruleProviderOptions(rule.provider || '*'), rule.provider || '*', 'syncRuleModelSelect(this)') + '</td>' +
    '<td>' + ruleSelect('model', ruleModelOptionsCompat(rule.provider || '*', model), model) + '</td>' +
    '<td><input class="rule-min" type="number" min="0" max="1" step="0.05" value="' + escC(rule.min_score != null ? rule.min_score : '') + '" placeholder="—" style="width:52px;padding:0.25rem 0.4rem;background:hsl(var(--background));border:1px solid hsl(var(--card-border));border-radius:var(--radius);color:hsl(var(--foreground));font-size:0.72rem"></td>' +
    '<td><button class="btn btn-primary btn-sm" onclick="saveNewRule(this)">Add</button></td>' +
    '</tr>';
}

function addRuleRow() {
  const rows = document.getElementById('routingRulesRows');
  if (rows.querySelector('.empty')) rows.innerHTML = '';
  rows.insertAdjacentHTML('beforeend', ruleDraftHtml({}));
}

function _readRuleRow(tr) {
  const get = (sel) => { const el = tr.querySelector(sel); return el ? el.value.trim() : ''; };
  const min = tr.querySelector('.rule-min') ? tr.querySelector('.rule-min').value : '';
  const rule = {
    task: get('.rule-task'), profile: get('.rule-profile'), action: get('.rule-action'),
    provider: get('.rule-provider'), model: get('.rule-model'),
  };
  if (min !== '') rule.min_score = parseFloat(min);
  return rule;
}

async function saveRulesRow(i) {
  const tr = document.querySelectorAll('#routingRulesRows tr')[i];
  if (!tr) return;
  ROUTING.rules[i] = _readRuleRow(tr);
  await persistRules();
}

async function saveNewRule(btn) {
  const tr = btn.closest('tr');
  const rule = _readRuleRow(tr);
  ROUTING.rules.push(rule);
  tr.remove();
  await persistRules();
}

async function deleteRule(i) {
  ROUTING.rules.splice(i, 1);
  await persistRules();
}

async function persistRules() {
  const err = document.getElementById('routingError');
  const status = document.getElementById('routingStatus');
  err.textContent = '';
  const body = { rules: ROUTING.rules };
  const prof = routingScope();
  if (prof) body.profile = prof;
  const d = await api('POST', '/api/routing/rules', body);
  if (d.error) { err.textContent = d.error; loadRouting(); return; }
  status.textContent = 'Rules saved — apply immediately to new requests.';
  loadRouting();
}

async function saveRouting() {
  const err = document.getElementById('routingError');
  const status = document.getElementById('routingStatus');
  err.textContent = '';
  const body = { policy: document.getElementById('routingPolicy').value };
  body.route_by = document.getElementById('routingRouteBy').value;
  body.enabled = document.getElementById('routingEnabled').checked;
  const prof = routingScope();
  if (prof) body.profile = prof;
  const ms = parseFloat(document.getElementById('routingMinScore').value);
  if (!isNaN(ms)) body.min_score = ms;
  const d = await api('POST', '/api/routing/policy', body);
  if (d.error) { err.textContent = d.error; return; }
  status.textContent = 'Saved — policy applies to new requests immediately.';
  loadRouting();
}

loadRuleRegistry().then(loadRouting);
loadProvModels();
setInterval(function () { loadRouting(); }, 15000);
// Re-read the registry on a slower cadence so an edit made on the Models page
// (a new benchmark key, a new provider mapping) reaches the rule picker
// without a page reload.
setInterval(function () { loadRuleRegistry(); }, 60000);
