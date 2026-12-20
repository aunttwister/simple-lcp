(function () {
  // ── Smart Routing Classifier ──
  var scSel = document.getElementById('scClassifierModel');
  var scTo = document.getElementById('scClassifierTimeout');
  var scSave = document.getElementById('scClassifierSave');
  var scSt = document.getElementById('scClassifierStatus');
  var scPill = document.getElementById('scGlobalPill');
  var scTestBtn = document.getElementById('scTestBtn');
  var scTestIn = document.getElementById('scTestPrompt');
  var scTestOut = document.getElementById('scTestResult');

  function parsePair(val) {
    if (!val || val.indexOf('::') < 0) return { provider: '', model: '' };
    var idx = val.indexOf('::');
    return { provider: val.slice(0, idx), model: val.slice(idx + 2) };
  }

  if (scSave) scSave.addEventListener('click', function () {
    var pair = parsePair(scSel.value);
    var timeoutMs = parseInt(scTo.value, 10) || 1500;
    scSave.disabled = true;
    scSt.textContent = 'Saving…';
    scSt.style.color = '';
    api('POST', '/api/routing/smart/classifier', {
      provider: pair.provider,
      model: pair.model,
      timeout_ms: timeoutMs
    }).then(function (d) {
      if (d && d.ok) {
        var c = d.classifier || {};
        scSt.textContent = c.configured ? ('Saved (' + c.provider + ' / ' + c.model + ').') : 'Classifier disabled.';
        scSt.style.color = 'hsl(var(--green-fg))';
        if (scPill) {
          scPill.textContent = c.configured ? (c.provider + ' / ' + c.model) : 'Disabled';
          scPill.classList.toggle('on', !!c.configured);
        }
      } else {
        scSt.textContent = (d && d.error) || 'Save failed.';
        scSt.style.color = 'hsl(var(--red-fg))';
      }
    }).catch(function () {
      scSt.textContent = 'Save failed.';
      scSt.style.color = 'hsl(var(--red-fg))';
    }).finally(function () { scSave.disabled = false; });
  });

  if (scTestBtn) scTestBtn.addEventListener('click', function () {
    var msg = (scTestIn.value || '').trim();
    if (!msg) { scTestIn.focus(); return; }
    var pair = parsePair(scSel.value);
    var timeoutMs = parseInt(scTo.value, 10) || 1500;
    scTestBtn.disabled = true;
    scTestOut.style.display = 'flex';
    scTestOut.innerHTML = '<span class="muted">Classifying…</span>';
    api('POST', '/api/routing/smart/test', {
      message: msg,
      provider: pair.provider,
      model: pair.model,
      timeout_ms: timeoutMs
    }).then(function (d) {
      if (d && d.ok && d.tier) {
        var cls = d.tier === 'trivial' ? 'tier-trivial' : (d.tier === 'complex' ? 'tier-complex' : 'tier-standard');
        scTestOut.innerHTML =
          '<span class="tier-badge ' + cls + '">' + d.tier + '</span>' +
          '<span class="mono muted">' + d.latency_ms + ' ms · ' + d.provider + '/' + d.model + '</span>';
      } else {
        var err = document.createElement('span');
        err.style.color = 'hsl(var(--red-fg))';
        err.textContent = (d && d.error) || 'Classification failed.';
        scTestOut.textContent = '';
        scTestOut.appendChild(err);
      }
    }).catch(function () {
      scTestOut.textContent = 'Request failed.';
    }).finally(function () { scTestBtn.disabled = false; });
  });

  // ── Relay limits ──
  var relayInput = document.getElementById('relayReadTimeout');
  var relayHelp = document.getElementById('relayReadTimeoutHelp');
  var relayOverrides = document.getElementById('relayOverrides');
  var relayBtn = document.getElementById('relaySaveBtn');
  var relayStatus = document.getElementById('relayStatus');

  function loadRelay() {
    fetch('/api/settings/relay', {credentials: 'same-origin'}).then(function (r) { return r.json(); })
      .then(function (d) {
        relayInput.value = d.upstream_read_timeout_s != null ? d.upstream_read_timeout_s : d.effective_s;
        var src = d.source === 'settings' ? 'custom' : (d.source === 'env' ? 'env var' : 'default');
        relayHelp.textContent = 'Effective: ' + d.effective_s + 's (' + src + ', min ' + d.min_s + 's).';
        var names = Object.keys(d.provider_overrides || {});
        relayOverrides.textContent = names.length
          ? 'Provider overrides: ' + names.map(function (n) { return n + ' = ' + d.provider_overrides[n] + 's'; }).join(', ')
          : '';
      }).catch(function () { relayHelp.textContent = 'Could not load relay timeout.'; });
  }
  if (relayBtn) relayBtn.addEventListener('click', function () {
    var v = parseFloat(relayInput.value);
    relayStatus.style.display = 'block';
    if (!isFinite(v) || v < 30) {
      relayStatus.textContent = 'Minimum timeout is 30 seconds.';
      relayStatus.style.color = 'hsl(var(--red-fg))';
      return;
    }
    relayBtn.disabled = true;
    relayStatus.textContent = 'Saving…';
    relayStatus.style.color = '';
    fetch('/api/settings/relay', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({upstream_read_timeout_s: v})
    }).then(function (r) { return r.json().then(function (d) { return {ok: r.ok, data: d}; }); })
      .then(function (res) {
        relayStatus.textContent = res.ok ? 'Timeout saved.' : (res.data.error || 'Save failed.');
        relayStatus.style.color = res.ok ? 'hsl(var(--green-fg))' : 'hsl(var(--red-fg))';
        if (res.ok) loadRelay();
      }).catch(function () {
        relayStatus.textContent = 'Save failed.';
        relayStatus.style.color = 'hsl(var(--red-fg))';
      }).finally(function () { relayBtn.disabled = false; });
  });
  loadRelay();

  // ── Usage scrape cache ──
  var ttlIn = document.getElementById('setCacheTtl');
  var cSt = document.getElementById('setCacheStatus');
  fetch('/api/settings', {credentials: 'same-origin'}).then(function (r) { return r.json(); })
    .then(function (d) {
      var sec = (d && d.settings && d.settings.cost_cache_default_ttl) || (d && d.default_ttl_seconds) || 900;
      if (ttlIn) ttlIn.value = Math.max(1, Math.round(Number(sec) / 60));
    }).catch(function () { if (ttlIn) ttlIn.value = 15; });

  var saveCacheBtn = document.getElementById('setCacheSave');
  if (saveCacheBtn) saveCacheBtn.addEventListener('click', function () {
    var mins = parseInt(ttlIn.value, 10) || 15;
    cSt.textContent = 'Saving…';
    api('POST', '/api/settings', { cost_cache_default_ttl: mins * 60 }).then(function (d) {
      cSt.textContent = (d && d.error) ? d.error : ('Refresh interval saved (' + mins + ' min).');
      cSt.style.color = (d && d.error) ? 'hsl(var(--red-fg))' : 'hsl(var(--green-fg))';
    }).catch(function () { cSt.textContent = 'Save failed.'; });
  });
  var refBtn = document.getElementById('setCacheRefresh');
  if (refBtn) refBtn.addEventListener('click', function () {
    cSt.textContent = 'Refreshing…';
    api('POST', '/api/settings/cache/refresh', {}).then(function () {
      cSt.textContent = 'Background cache refresh queued.';
      cSt.style.color = 'hsl(var(--green-fg))';
    }).catch(function () { cSt.textContent = 'Refresh failed.'; });
  });
  var clrBtn = document.getElementById('setCacheClear');
  if (clrBtn) clrBtn.addEventListener('click', function () {
    cSt.textContent = 'Clearing…';
    api('POST', '/api/settings/cache/clear', {}).then(function () {
      cSt.textContent = 'Usage cache cleared.';
      cSt.style.color = 'hsl(var(--green-fg))';
    }).catch(function () { cSt.textContent = 'Clear failed.'; });
  });

  // ── Conversation titling ──
  var btn = document.getElementById('titlingSave');
  var status = document.getElementById('titlingStatus');
  var runBtn = document.getElementById('titlingRun');
  var lastRun = document.getElementById('titlingLastRun');
  var intervalInput = document.getElementById('titlingInterval');
  var toggleBox = document.getElementById('titlingEnabled');
  var toggleTxt = document.getElementById('titlingToggleText');

  if (toggleBox && toggleTxt) toggleBox.addEventListener('change', function () {
    toggleTxt.textContent = toggleBox.checked ? 'Enabled' : 'Disabled';
  });

  function scopeValue() {
    var r = document.querySelector('input[name="titlingScope"]:checked');
    return r ? r.value : 'untitled';
  }
  if (intervalInput) intervalInput.addEventListener('change', function () {
    var v = parseInt(intervalInput.value, 10);
    if (isNaN(v)) return;
    intervalInput.value = Math.min(168, Math.max(1, v));
  });

  if (btn) btn.addEventListener('click', function () {
    var body = {
      enabled: toggleBox.checked,
      model: document.getElementById('titlingModel').value || null,
      interval_hours: parseInt(intervalInput.value, 10) || 24,
      scope: scopeValue()
    };
    btn.disabled = true;
    status.textContent = 'Saving…';
    status.style.color = '';
    fetch('/api/settings/conversations', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)
    }).then(function (r) { return r.json().then(function (data) { return {ok: r.ok, data: data}; }); })
      .then(function (res) {
        status.textContent = (res.ok && res.data.ok) ? 'Titling settings saved.' : ((res.data && res.data.error) || 'Save failed.');
        status.style.color = (res.ok && res.data.ok) ? 'hsl(var(--green-fg))' : 'hsl(var(--red-fg))';
      }).catch(function () {
        status.textContent = 'Save failed.';
        status.style.color = 'hsl(var(--red-fg))';
      }).finally(function () { btn.disabled = false; });
  });

  if (runBtn) runBtn.addEventListener('click', function () {
    runBtn.disabled = true;
    status.textContent = 'Titling…';
    fetch('/api/settings/conversations/title', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({scope: scopeValue()})
    }).then(function (r) { return r.json().then(function (data) { return {ok: r.ok, data: data}; }); })
      .then(function (res) {
        if (res.ok && res.data.ok) {
          status.textContent = 'Titled ' + res.data.titled + ' / ' + res.data.scanned + '.';
          status.style.color = 'hsl(var(--green-fg))';
          if (res.data.at && lastRun) lastRun.textContent = res.data.at;
        } else {
          status.textContent = (res.data && res.data.error) || 'Titling failed.';
          status.style.color = 'hsl(var(--red-fg))';
        }
      }).catch(function () { status.textContent = 'Titling failed.'; })
      .finally(function () { runBtn.disabled = false; });
  });
})();

// ── Vendor plugins (CUR-368) ───────────────────────────────────────────────
// The switch IS the feature, so the row reports what the server actually did
// (registry added/removed, binary provisioned) instead of flipping a checkbox
// and hoping. A failed toggle is rolled back server-side and the checkbox is
// put back here, so the control can never disagree with the gateway.
(function () {
  var rowsEl = document.getElementById('pluginRows');
  var statusEl = document.getElementById('agyStatus');
  var reloadBtn = document.getElementById('pluginReload');
  if (!rowsEl) return;

  function describeTool(tool) {
    if (!tool) return '';
    return tool.installed
      ? tool.name + ' ' + (tool.version || 'installed') + ' at ' + tool.path
      : tool.name + ' not installed (' + (tool.detail || 'absent') + ')';
  }

  function say(text) { if (statusEl) statusEl.textContent = text || ''; }

  // ── the Google sign-in the gemini toggle starts ──
  var loginBox = document.getElementById('agyLogin');
  var loginUrlEl = document.getElementById('agyLoginUrl');
  var loginCodeEl = document.getElementById('agyLoginCode');
  var loginStateEl = document.getElementById('agyLoginState');
  var loginStatusEl = document.getElementById('agyLoginStatus');
  var loginSubmit = document.getElementById('agyLoginSubmit');
  var loginCancel = document.getElementById('agyLoginCancel');

  function renderLogin(login) {
    if (!loginBox) return;
    var st = (login && login.state) || 'idle';
    var needs = st === 'pending' || st === 'failed' || st === 'submitting';
    loginBox.style.display = needs ? '' : 'none';
    if (!needs) return;
    loginStateEl.textContent = st;
    loginStateEl.className = 'sc-pill' + (st === 'failed' ? '' : ' on');
    if (login.url) {
      loginUrlEl.href = login.url;
      loginUrlEl.textContent = 'Open Google sign-in ↗';
    } else {
      loginUrlEl.href = '#';
      loginUrlEl.textContent = 'no URL yet — reload';
    }
    loginStatusEl.textContent = (login.detail || '').slice(0, 300);
    loginSubmit.disabled = st === 'submitting';
  }

  function loginPolling() {
    fetch('/api/settings/plugins/login', {credentials: 'same-origin'})
      .then(function (r) { return r.json(); })
      .then(renderLogin)
      .catch(function () {});
  }

  // ── the audit-log strip: proof install/uninstall happened, in the page ──
  var eventsEl = document.getElementById('pluginEvents');
  function fmtEvent(e) {
    var when = (e.timestamp || '').replace('T', ' ').slice(0, 16);
    var who = e.actor || 'unknown';
    var what = e.action || '';
    var bits = [];
    var d = e.detail || {};
    if (what === 'plugin.toggle') {
      what = (d.plugin || '?') + ' switched ' + (d.enabled ? 'ON' : 'OFF');
    } else if (what === 'agy.install') {
      what = 'agy ' + (d.version || '') + ' installed';
    } else if (what === 'agy.uninstall') {
      what = 'agy removed (' + ((d.removed || []).length) + ' files)';
    } else if (what === 'agy.login') {
      what = 'Google sign-in ' + (d.outcome || '');
    } else if (what === 'agy.login.cancelled') {
      what = 'sign-in cancelled';
    } else if (what === 'codex.install') {
      what = 'codex ' + (d.version || '') + ' installed';
    } else if (what === 'codex.uninstall') {
      what = 'codex removed (' + ((d.removed || []).length) + ' files)';
    } else if (what === 'codex.login') {
      what = 'ChatGPT sign-in ' + (d.outcome || '');
    }
    return when + ' UTC — ' + what + ' — ' + who;
  }
  function renderEvents(events) {
    if (!eventsEl) return;
    if (!events || !events.length) {
      eventsEl.textContent = 'No plugin changes recorded yet.';
      return;
    }
    eventsEl.textContent = '';
    events.forEach(function (e) {
      var line = document.createElement('div');
      line.textContent = fmtEvent(e);
      eventsEl.appendChild(line);
    });
  }

  function render(data) {
    rowsEl.textContent = '';
    rowsEl.className = '';
    var plugins = data.plugins || [];
    if (!plugins.length) {
      rowsEl.className = 'muted';
      rowsEl.textContent = 'No optional vendor is registered in this build.';
      return;
    }
    plugins.forEach(function (p) {
      var row = document.createElement('div');
      row.className = 'set-row';

      var meta = document.createElement('div');
      meta.className = 'set-row-label';
      var name = document.createElement('b');
      name.textContent = p.name + (p.tool ? ' (' + p.tool + ')' : '');
      var desc = document.createElement('span');
      desc.textContent = p.description || '';
      meta.appendChild(name);
      meta.appendChild(desc);

      var label = document.createElement('label');
      label.className = 'toggle';
      var input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = !!p.enabled;
      input.setAttribute('data-plugin', p.name);
      input.setAttribute('aria-label', 'Enable the ' + p.name + ' vendor plugin');
      var track = document.createElement('span');
      track.className = 'toggle-track';
      track.setAttribute('aria-hidden', 'true');
      var text = document.createElement('span');
      text.className = 'toggle-label';
      text.textContent = p.enabled ? 'Enabled' : 'Disabled';
      label.appendChild(input); label.appendChild(track); label.appendChild(text);

      row.appendChild(meta);
      row.appendChild(label);
      rowsEl.appendChild(row);
    });
    var tools = data.tools || {};
    say(Object.keys(tools).map(function (k) { return describeTool(tools[k]); })
        .filter(Boolean).join(' · '));
    renderLogin(data.login);
    renderEvents(data.recent_events);
  }

  function load() {
    return fetch('/api/settings/plugins', {credentials: 'same-origin'})
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () {
        rowsEl.className = 'muted';
        rowsEl.textContent = 'Could not read the plugin list.';
      });
  }

  rowsEl.addEventListener('change', function (ev) {
    var input = ev.target;
    var name = input && input.getAttribute('data-plugin');
    if (!name) return;
    var wanted = input.checked;
    var labelEl = input.parentNode && input.parentNode.querySelector('.toggle-label');
    input.disabled = true;
    if (labelEl) labelEl.textContent = wanted ? 'Enabling…' : 'Disabling…';
    say(wanted && name === 'gemini'
      ? 'Provisioning the Antigravity CLI — this downloads about 280 MB.'
      : (wanted && name === 'chatgpt'
          ? 'Provisioning the Codex CLI — this downloads about 490 MB.'
          : 'Working…'));

    fetch('/api/settings/plugins', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name, enabled: wanted})
    }).then(function (r) {
      return r.json().then(function (d) { return {ok: r.ok, data: d}; });
    }).then(function (res) {
      input.disabled = false;
      if (!res.ok) {
        // The server rolled the toggle back; the checkbox must show that.
        input.checked = !wanted;
        if (labelEl) labelEl.textContent = wanted ? 'Disabled' : 'Enabled';
        say((res.data && res.data.error) || 'Toggle failed.');
        return;
      }
      var reg = res.data.registry || {};
      var moved = (reg.added || []).length + (reg.removed || []).length;
      var tools = {};
      if (res.data.tool && res.data.tool.name) tools[res.data.tool.name] = res.data.tool;
      render({plugins: res.data.plugins || [], tools: tools});
      say((wanted ? 'Enabled ' : 'Disabled ') + name + '.'
          + (moved ? ' Registry updated without a restart.' : ''));
      if (wanted && name === 'gemini') {
        // The server spawned `agy acp --login` while flipping the toggle; show
        // its URL straight away, and start polling in case it is still warming.
        renderLogin(res.data.login);
        setTimeout(loginPolling, 1500);
      }
      load();
    }).catch(function () {
      input.disabled = false;
      input.checked = !wanted;
      if (labelEl) labelEl.textContent = wanted ? 'Disabled' : 'Enabled';
      say('Toggle failed.');
    });
  });

  if (reloadBtn) reloadBtn.addEventListener('click', load);

  loginSubmit.addEventListener('click', function () {
    var code = (loginCodeEl.value || '').trim();
    if (!code) { loginStatusEl.textContent = 'Paste the code (or the full redirect URL) first.'; return; }
    loginSubmit.disabled = true;
    loginStatusEl.textContent = 'Verifying the token with Google…';
    fetch('/api/settings/plugins/login', {
      method: 'POST', credentials: 'same-origin',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({code: code})
    }).then(function (r) {
      return r.json().then(function (d) { return {ok: r.ok, data: d}; });
    }).then(function (res) {
      loginSubmit.disabled = false;
      if (res.ok) {
        loginCodeEl.value = '';
        loginStatusEl.textContent = 'Signed in — the Gemini provider can take turns now.';
        renderLogin({state: 'done'});
        load();
      } else {
        renderLogin({state: 'failed', detail: res.data.error || res.data.detail || 'sign-in failed'});
        load();
      }
    }).catch(function () {
      loginSubmit.disabled = false;
      loginStatusEl.textContent = 'Sign-in failed.';
    });
  });

  loginCancel.addEventListener('click', function () {
    fetch('/api/settings/plugins/login/cancel', {
      method: 'POST', credentials: 'same-origin'
    }).then(function () { renderLogin({state: 'idle'}); load(); });
  });

  // A pending session may have expired or finished while the page sat open.
  setInterval(loginPolling, 30000);

  load();
})();
