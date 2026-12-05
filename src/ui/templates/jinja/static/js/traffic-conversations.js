// ── Relative "last activity" (activity focus) ────────────────────────────────
// The table reads best when the recency is instant: "2m ago" instead of a raw
// ISO timestamp. The absolute value stays in data-ts / title for hover + copy.
function relTime(ts) {
  if (!ts) return '—';
  var t = Date.parse(ts);
  if (isNaN(t)) return ts;
  var s = Math.max(0, Math.round((Date.now() - t) / 1000));
  if (s < 60) return s + 's ago';
  var m = Math.round(s / 60);
  if (m < 60) return m + 'm ago';
  var h = Math.round(m / 60);
  if (h < 24) return h + 'h ago';
  var d = Math.round(h / 24);
  if (d < 30) return d + 'd ago';
  return Math.round(d / 30) + 'mo ago';
}
function renderRelativeActivity() {
  document.querySelectorAll('.conv-last[data-ts]').forEach(function (td) {
    var rel = relTime(td.getAttribute('data-ts'));
    if (rel && rel !== '—') {
      td.textContent = rel;
      td.classList.add('conv-last-rel');
      var fresh = /^(s|m)in?/.test(rel) || /^([0-9]+)s ago/.test(rel) ||
                  (/^([0-9]+)m ago/.test(rel) && parseInt(rel, 10) < 15);
      td.classList.toggle('conv-last-fresh', fresh);
    }
  });
}
renderRelativeActivity();
setInterval(renderRelativeActivity, 30000); // keep "2m ago" honest while the page sits open

// ── History filter ergonomics ────────────────────────────────────────────────
// Profile/Sort submit immediately (they are single-choice; a separate Filter
// click adds nothing), and "/" focuses Search from anywhere on the page.
(function () {
  var form = document.querySelector('.task-toolbar-row');
  if (!form) return;
  ['convProfile', 'convSort'].forEach(function (id) {
    var sel = document.getElementById(id);
    if (sel) sel.addEventListener('change', function () { form.submit(); });
  });
  var q = document.getElementById('convQ');
  document.addEventListener('keydown', function (e) {
    if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
    var t = e.target && e.target.tagName;
    if (t === 'INPUT' || t === 'TEXTAREA' || t === 'SELECT') return;
    e.preventDefault();
    if (q) { q.focus(); q.select(); }
  });
})();

// ── Live refresh ─────────────────────────────────────────────────────────────
var IP_POLL_MS = 2000;

function ipFmt(v) {
  if (v === null || v === undefined || v === '') return '—';
  return String(v);
}

function ipRender(p) {
  // The in-flight cards/table belong to /traffic. The standalone pop-out window
  // carries the panel only, so every element here is optional: a missing one
  // must skip its own update rather than throw and take the transcript with it.
  var set = function (id, val) {
    var n = document.getElementById(id);
    if (n) n.textContent = val;
  };
  set('ipCount', p.count);
  set('ipProfiles', p.profiles.length ? p.profiles.join(', ') : '0');
  set('ipProviders', p.providers.length ? p.providers.join(', ') : '0');
  set('ipOldest', p.items.length ? p.items[0].elapsed_s + 's' : '—');

  var tbody = document.getElementById('ipRows');
  if (!tbody) return;
  tbody.textContent = '';
  p.items.forEach(function (it) {
    var tr = document.createElement('tr');
    // textContent, not innerHTML: a conversation name is model-generated text and
    // must never be parsed as markup.
    [
      {v: it.elapsed_s + 's', mono: true},
      {v: ipFmt(it.profile)},
      {v: ipFmt(it.provider)},
      {v: ipFmt(it.model), mono: true},
      {v: it.task || 'untagged'},
      {v: it.prompt_tokens, mono: true},
      {v: it.tools, mono: true},
      {v: it.stream ? 'stream' : 'buffered'}
    ].forEach(function (cell) {
      var td = document.createElement('td');
      if (cell.mono) td.className = 'mono';
      td.textContent = String(cell.v);
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  });
  var empty = document.getElementById('ipEmpty');
  if (empty) empty.style.display = p.items.length ? 'none' : '';
}

// One poll serves both the in-flight table and the open transcript. The
// standalone window has no table, so it skips the fetch entirely rather than
// polling /api/in-progress for a table that is not on the page.
var IP_POLL_MS = 2000;
function ipPolling() {
  return !!document.getElementById('ipRows');
}

// Self-scheduling: the next poll is booked from the END of the previous one, so a
// slow response cannot stack requests. A stopped gateway cannot hot-loop this.
async function ipPoll() {
  if (!ipPolling()) return;
  try {
    var r = await fetch('/api/in-progress', {headers: {'Accept': 'application/json'}});
    if (r.ok) ipRender(await r.json());
  } catch (e) { /* gateway down or restarting: keep the last view, try again */ }
  setTimeout(ipPoll, IP_POLL_MS);
}

ipPoll();

// ── Row expansion ────────────────────────────────────────────────────────────
// Fetched on demand: a transcript can be megabytes, and a page of 20 would carry
// all of it for rows nobody opened.

function el(tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}

function rep(value, small) {
  // Bold count + muted noun, singularised when the count is exactly 1.
  // The noun arrives as `small` ("messages", "user messages", "tool messages").
  var n = Number(value) || 0;
  var noun = String(small == null ? '' : small);
  if (n === 1) noun = noun.replace(/ies$/, 'y').replace(/s$/, '');
  var b = el('b', null, n.toLocaleString());
  if (noun) b.appendChild(el('small', 'muted', ' ' + noun));
  return b;
}

function tsFmt(v) {
  if (!v) return ipFmt(v);
  // Stored ISO with microseconds, which is wider than the cell and wraps
  // mid-token ("...7007" / "09+00:00"), reading as a corrupted value.
  return String(v).replace('T', ' ').replace(/\.\d+/, '').replace(/(\+00:00|Z)$/, ' UTC');
}

function renderAudit(box, a) {
  box.textContent = '';
  if (!a.available) {
    box.appendChild(el('span', 'muted', 'No audit record for this conversation.'));
    return;
  }

  // The audit is a header, not a panel. These numbers frame the transcript, but
  // rendered open they took 289 of the dialog's 531 pixels and left the transcript
  // a sliver — so the frame collapses to one line and the detail opens on demand.
  // Collapsed-by-default is a presentation choice, not a loss: everything the audit
  // knows is still one click away.
  var det = el('details', 'conv-audit');
  var line = el('summary', 'conv-audit-line');
  function msgWord(n) { return n === 1 ? 'message' : 'messages'; }
  function turnWord(n) { return n === 1 ? 'turn' : 'turns'; }
  [
    ipFmt(a.profile), ipFmt(a.model), ipFmt(a.source),
    ipFmt(a.messages) + ' ' + msgWord(a.messages), ipFmt(a.active_messages) + ' live in context',
    ipFmt(a.tool_calls) + ' tool calls',
    ipFmt(a.user_turns) + ' user / ' + ipFmt(a.assistant_turns) + ' assistant ' + turnWord(a.assistant_turns)
  ].forEach(function (part) {
    line.appendChild(el('span', null, String(part)));
  });
  det.appendChild(line);

  var inner = el('div', 'conv-audit-inner');
  var grid = el('div', 'conv-audit-grid');
  // Usage (tokens/cost) was dropped from the conversation detail: the third
  // column's job now is the transcript itself, and a spend figure beside the
  // messages was framing the wrong thing. Sprinkle: it stays in the HISTORY
  // table (where one reads the estate's spend) and nowhere in the panel.
  [
    ['First seen', tsFmt(a.started_at)],
    ['Last seen', tsFmt(a.last_at)]
  ].forEach(function (pair) {
    var cell = el('div', 'conv-audit-cell');
    cell.appendChild(el('div', 'muted', pair[0]));
    cell.appendChild(el('div', 'mono', pair[1]));
    grid.appendChild(cell);
  });
  inner.appendChild(grid);

  if (a.first_ask) {
    inner.appendChild(el('div', 'muted conv-audit-label', 'Opened with'));
    inner.appendChild(el('div', 'conv-first-ask', a.first_ask));
  }

  if (a.tools && a.tools.length) {
    inner.appendChild(el('div', 'muted conv-audit-label', 'Tools'));
    var list = el('div', 'conv-tools');
    // Ordered by frequency (the API already sorts that way), so the shape of the
    // work reads left-to-right: what was leaned on, then what was touched once.
    a.tools.slice(0, 12).forEach(function (t) {
      var chip = el('span', 'conv-tool');
      chip.appendChild(el('span', 'mono', t.tool));
      chip.appendChild(el('span', 'muted', ' ×' + t.count));
      list.appendChild(chip);
    });
    if (a.tools.length > 12) {
      var rest = a.tools.slice(12);
      list.appendChild(el('span', 'conv-tool conv-tool-more',
        '+' + rest.length + ' more · ' +
        rest.reduce(function (s, t) { return s + t.count; }, 0) + ' further calls'));
    }
    inner.appendChild(list);
  } else {
    inner.appendChild(el('div', 'muted', 'No tool calls in this conversation.'));
  }

  det.appendChild(inner);
  box.appendChild(det);
}

// ── Transcript ───────────────────────────────────────────────────────────────
// A transcript answers two different questions: what was *said* (the turns) and
// what the agent *did* (the tool calls). Scrolling past one to reach the other is
// what makes a 5874-message conversation unreadable, so the filter switches which
// question the transcript is answering rather than showing both at all times.
var PAGE = 200;
// `chat` is the DEFAULT view and the reason is in the message mix: an agent
// conversation is mostly tool scaffolding, so "All" opens on a wall of collapsed
// groups and the prose — the actual exchange — is buried. Chat is the reading
// view; the other filters are for auditing what ran.
// The transcript is fetched as a WINDOW, not whole. A conversation here reaches
// 5.7 MB / 2,563 messages and the panel only ever shows the last screenful, so
// asking for the entire history meant shipping and parsing megabytes to render
// twenty rows. The newest CONV_WINDOW messages load first and older pages are
// fetched on demand by the "show older" control.
var CONV_WINDOW = 300;
var CONV = { msgs: [], total: 0, filter: 'chat', shown: PAGE, cid: null, lastSeq: 0,
             hasOlder: false, firstSeq: 0 };
// One scroll listener for the panel body, replaced on every render — see the
// note in renderMessages for why it cannot be attached per call.
var CONV_SCROLL_HANDLER = null;

// The store records whatever role the source used. Fixed classes keep the styling
// stable without inventing a colour for a role this page has never seen.
var KNOWN_ROLES = ['user', 'assistant', 'tool', 'system'];
function roleClass(role) { return KNOWN_ROLES.indexOf(role) >= 0 ? role : 'unknown'; }

// Chat view = the conversation as a conversation: user and assistant turns, with
// tool-call scaffolding suppressed. An assistant turn that ONLY called tools has
// no prose, so it renders as nothing and is dropped — that is the filter working,
// not a gap.
function isChatRow(m) {
  var role = m.role || 'unknown';
  if (role === 'user') return true;
  if (role !== 'assistant') return false;
  return !!(m.content && String(m.content).trim());
}

// Consecutive tool calls are one collapsed group, not N separate boxes: a
// conversation here has 1085 tool results, and one-line summaries for each would
// fill the scroll with scaffolding.
// An assistant turn that only calls tools has no prose — its content is empty and
// the intent lives in tool_calls (+ reasoning). Rendering it blank loses the work,
// so the calls are shown as an ordered list of name + arguments.
function callsOf(row) {
  if (!row.tool_calls) return [];
  var parsed;
  try { parsed = JSON.parse(row.tool_calls); } catch (e) { return []; }
  if (!Array.isArray(parsed)) return [];
  return parsed.map(function (c) {
    var fn = c.function || {};
    return { name: fn.name || c.name || '(unnamed)', args: fn.arguments || '' };
  });
}

// Is this assistant content a unified diff? The operator approved a real diff
// viewer (old/new in red/green columns) for the patch-shaped messages the
// agent produces. Heuristic: a `---`/`+++` pair (or an `@@` hunk) anywhere in
// the content, which a plan/prose reply never has. Anything else stays a plain
// message — the diff view is opt-in by shape, not a blanket restyle.
function looksLikeDiff(content) {
  if (!content) return false;
  return /(^|\n)--- .*\n\+\+\+ /m.test(content) ||
         /(^|\n)@@ -/m.test(content);
}

// Build the patch view: one monospaced column, per-line colour-coded so the
// old vs new reads immediately — removed lines tinted red with a "-" prefix,
// added lines tinted green with a "+", @@ hunks emphasised, context plain.
// A single stacked column (not two side-by-side panes) because a two-pane
// diff is cramped inside a chat bubble and duplicates every context line;
// this is the standard way patch output reads, and the strongest separation
// of old (red) from new (green).
function renderDiff(body) {
  var col = el('div', 'conv-diff');
  var lines = String(body).split('\n');
  lines.forEach(function (ln) {
    var cls = 'conv-diff-line';
    var text = ln;
    if (ln[0] === '+') { cls += ' conv-diff-add'; }
    else if (ln[0] === '-') { cls += ' conv-diff-del'; }
    else if (ln[0] === '@' && ln[1] === '@') { cls += ' conv-diff-hunk'; }
    col.appendChild(el('div', cls, text || '\u00a0'));
  });
  return col;
}

// Arguments arrive as a JSON string, so rendering it raw shows literal \n and \"
// escapes. Parsing turns them back into real line breaks; a command then reads as
// the command it was. Anything that will not parse is shown as-is rather than
// dropped — the audit view's job is to show what ran.
function callArgs(raw) {
  var parsed;
  try { parsed = JSON.parse(raw); } catch (e) { return [{ text: String(raw) }]; }
  if (!parsed || typeof parsed !== 'object') return [{ text: String(parsed) }];
  var out = [];
  Object.keys(parsed).forEach(function (k) {
    var v = parsed[k];
    out.push({ label: k, text: typeof v === 'string' ? v : JSON.stringify(v, null, 2) });
  });
  return out;
}

function callList(calls) {
  // Tool calls as a compact dotted chip row: each is a `details` whose open
  // state you expand only when you want the args. No more sea of text; the eye
  // sees names. (The operator wants calls to read as the work they were, not
  // as a wall of wrapped JSON.)
  var list = el('div', 'conv-calls');
  calls.forEach(function (c) {
    var chip = el('details', 'conv-call-chip');
    var sum = el('summary', 'conv-call-sum');
    sum.appendChild(el('span', 'conv-call-ico', '\u2699'));
    sum.appendChild(el('span', 'mono conv-call-name', c.name));
    chip.appendChild(sum);
    var body = el('div', 'conv-call-detail');
    callArgs(c.args).forEach(function (a) {
      var field = el('div', 'conv-call-field');
      if (a.label) field.appendChild(el('span', 'muted conv-call-key', a.label));
      field.appendChild(el('pre', 'conv-call-args', a.text));
      body.appendChild(field);
    });
    chip.appendChild(body);
    list.appendChild(chip);
  });
  return list;
}
function toolGroup(run) {
  var det = el('details', 'conv-tool-group');
  var sum = el('summary');
  sum.appendChild(el('span', 'conv-role conv-role-tool',
    run.length === 1 ? 'tool' : run.length + ' tool calls'));
  var names = {};
  run.forEach(function (m) { if (m.tool_name) names[m.tool_name] = (names[m.tool_name] || 0) + 1; });
  var brief = Object.keys(names).map(function (k) { return k + (names[k] > 1 ? ' \u00d7' + names[k] : ''); });
  sum.appendChild(el('span', 'mono conv-tool-names',
    brief.slice(0, 4).join(', ') + (brief.length > 4 ? ', +' + (brief.length - 4) + ' more' : '')));
  det.appendChild(sum);
  run.forEach(function (m) {
    var body = el('div', 'conv-tool-body');
    var h = el('div', 'conv-tool-head');
    h.appendChild(el('span', 'mono', m.tool_name || '(unnamed)'));
    h.appendChild(el('span', 'muted', (m.content_len || 0) + ' chars'));
    body.appendChild(h);
    body.appendChild(el('pre', 'conv-pre', m.content || ''));
    if (m.truncated) {
      body.appendChild(el('div', 'muted conv-trunc-note',
        'Stored body is truncated; original length ' + m.content_len + ' chars.'));
    }
    det.appendChild(body);
  });
  return det;
}

function appendGrouped(scroll, rows) {
  var prev = null;
  for (var i = 0; i < rows.length; i++) {
    var m = rows[i];
    var role = m.role || 'unknown';
    if (role === '__boundary__') {
      scroll.appendChild(el('div', 'conv-boundary', m.content));
      prev = role;
      continue;
    }
    if (role === 'tool') {
      var run = [];
      while (i < rows.length && (rows[i].role || 'unknown') === 'tool') { run.push(rows[i]); i++; }
      i--;
      scroll.appendChild(toolGroup(run));
      prev = role;
      continue;
    }

    var wrap = el('div', 'conv-msg conv-msg-' + roleClass(role) +
                         (role === 'user' ? ' conv-msg-right' : role === 'assistant' ? ' conv-msg-left' : ''));
    if (role === prev) wrap.classList.add('conv-msg-cont');
    // The glyph comes from CSS (::before) so the role distinction is a character,
    // not only a colour — it survives a monochrome render. User messages sit on
    // the RIGHT (the operator's own side), assistant on the LEFT, like a chat.
    wrap.appendChild(el('span', 'conv-role conv-role-' + roleClass(role), role));
    if (m.ts) {
      // Per-message wall-clock time (UTC, from conv_messages.ts): an audit-grade
      // transcript says WHEN each turn happened, not only in what order.
      var d = new Date(m.ts);
      var tLabel = isNaN(d) ? String(m.ts)
        : d.toISOString().replace('T', ' ').slice(0, 16) + ' UTC';
      wrap.appendChild(el('span', 'conv-msg-ts', tLabel));
    }

    var calls = callsOf(m);
    // Chat view suppresses the scaffolding entirely: the filter's promise is
    // "what was said, no tool calls", so an assistant turn's chips must not ride
    // along with its prose.
    var chatOnly = CONV.filter === 'chat';
    if (m.content) {
      // Assistant patch-messages get the real diff view (red/green columns);
      // everything else is a normal monospaced block.
      if (role === 'assistant' && looksLikeDiff(m.content)) {
        wrap.appendChild(renderDiff(m.content));
      } else {
        wrap.appendChild(el('pre', 'conv-pre', m.content));
      }
    }
    if (calls.length && !chatOnly) wrap.appendChild(callList(calls));
    if (!m.content && (!calls.length || chatOnly)) {
      wrap.appendChild(el('div', 'muted conv-trunc-note',
        'No stored text for this turn' + (m.reasoning ? ' (reasoning stored, not shown)' : '')));
    }
    scroll.appendChild(wrap);
    prev = role;
  }
  if (prev === null) {
    // Distinguish an empty archive from a filter that matched nothing:
    // "Assistant" with 0 assistant turns should not read as a bug.
    var emptyNote = (CONV.msgs.length && CONV.filter !== 'all')
      ? el('p', 'muted conv-none',
          'No ' + CONV.filter + ' messages in this view. Choose "All" to see the full transcript.')
      : el('p', 'muted conv-none', 'No messages.');
    scroll.appendChild(emptyNote);
  }
  // The bottom fade is a scroll affordance; with nothing to scroll it's noise.
  // The scrolling container is the panel body (closest scrollable ancestor).
  var scroller = scroll.closest('.conv-panel-body') || scroll;
  scroller.classList.toggle('no-fade', scroller.scrollHeight <= scroller.clientHeight + 2);
}

// The compacted/live split is a property of the archive, not of each message:
// 5719 of this conversation's 5874 rows are compacted, so a per-message badge
// would be ~97% noise. It is stated once, as a boundary, and only against the
// rows the agent actually loaded — in a filter view the unfiltered position says
// nothing about where the live window sits.
function boundaryIndex(rows) {
  for (var i = 0; i < rows.length; i++) { if (rows[i].active) return i; }
  return -1;
}

function withBoundary(rows) {
  var at = boundaryIndex(rows);
  if (at <= 0) return rows;
  var out = rows.slice(0, at);
  out.push({ role: '__boundary__', content: 'Live window — the messages the agent currently sees' });
  return out.concat(rows.slice(at));
}

function renderMessages(box, msgs, truncated, total) {
  CONV = { msgs: msgs, total: total || msgs.length, truncated: !!truncated,
           filter: 'chat', shown: PAGE, cid: CONV.cid, lastSeq: CONV.lastSeq,
           // `truncated` means the server has rows before this window; the
           // first seq is what the next "older" page asks to precede.
           hasOlder: !!truncated,
           firstSeq: msgs.length ? msgs[0].seq : 0 };
  box.textContent = '';

  var head = el('div', 'conv-msgs-head');
  var count = el('span', 'conv-count');
  head.appendChild(count);

  var filters = el('div', 'conv-filters');
  [['chat', 'Chat'], ['all', 'All'], ['user', 'User'], ['assistant', 'Assistant'], ['tool', 'Tools']]
    .forEach(function (pair) {
      var b = el('button', 'btn-sm conv-filter' + (pair[0] === 'chat' ? ' active' : ''), pair[1]);
      b.type = 'button';
      if (pair[0] === 'chat') {
        b.title = 'User and assistant messages only — no tool calls (default)';
      }
      // Switching to a role filter keeps the tool calls visible; only Chat
      // suppresses them, because only Chat is claiming to show the conversation.
      b.setAttribute('data-filter', pair[0]);
      b.addEventListener('click', function () {
        setFilter(pair[0]);
        Array.prototype.forEach.call(filters.children, function (c) {
          c.classList.toggle('active', c === b);
        });
      });
      filters.appendChild(b);
    });
  head.appendChild(filters);
  box.appendChild(head);

  var scroll = el('div', 'conv-scroll');
  box.appendChild(scroll);

  function matched() {
    if (CONV.filter === 'chat') return CONV.msgs.filter(isChatRow);
    if (CONV.filter === 'all') return CONV.msgs;
    return CONV.msgs.filter(function (m) { return (m.role || 'unknown') === CONV.filter; });
  }

  // The REAL scrolling container is the panel body, not .conv-scroll (which has
  // no overflow of its own). Anchoring on .conv-scroll was a no-op, which is why
  // a conversation opened at its OLDEST message instead of its newest.
  function scrollerOf() { return scroll.closest('.conv-panel-body') || scroll; }

  function pinToBottom() {
    var s = scrollerOf();
    s.scrollTop = s.scrollHeight;
  }

  function atBottom(px) {
    var s = scrollerOf();
    return (s.scrollHeight - s.scrollTop - s.clientHeight) <= (px == null ? 24 : px);
  }

  function filterLabel() {
    return CONV.filter === 'chat' ? 'chat messages' : CONV.filter + ' messages';
  }

  function paint(opts) {
    opts = opts || {};
    var rows = matched();
    count.textContent = '';
    count.appendChild(rep(rows.length,
      CONV.filter === 'all' ? 'messages' : filterLabel()));
    var bits = [];
    if (CONV.total > CONV.msgs.length) bits.push(CONV.total + ' in store');
    if (rows.length > CONV.shown) bits.push('showing ' + CONV.shown);
    if (bits.length) count.appendChild(el('span', 'muted', bits.join(' \u00b7 ')));

    // The transcript reads newest-at-bottom, like a chat: we load the TAIL
    // (the most recent CONV.shown), then grow UPWARD as the operator asks for
    // more — "Show older", the opposite of a blog paginator.
    var tail = rows.slice(-CONV.shown);
    var s = scrollerOf();
    var prevTop = s.scrollTop;
    var wasBottom = atBottom();

    scroll.textContent = '';
    if (!tail.length) {
      scroll.appendChild(el('p', 'muted conv-none',
        CONV.filter === 'chat'
          ? 'No user or assistant text in this range — switch to All to see the tool calls.'
          : 'Nothing matches this filter in the loaded range.'));
      return;
    }
    appendGrouped(scroll, withBoundary(tail));
    if (rows.length > CONV.shown) {
      var left = rows.length - CONV.shown;
      var more = el('button', 'btn-sm conv-more',
        'Show ' + Math.min(PAGE, left) + ' older of ' + left + ' remaining');
      more.type = 'button';
      more.addEventListener('click', function () {
        // Growing UPWARD must not move the messages being read: after the
        // repaint, subtract what was added above the viewport.
        var top0 = s.scrollTop, h0 = s.scrollHeight;
        CONV.shown += PAGE;
        paint({ growUp: { top: top0, height: h0 } });
      });
      scroll.insertBefore(more, scroll.firstChild);
    } else if (CONV.hasOlder) {
      // The loaded window is fully shown and the store holds more: ask the
      // server for the page before it. This is the control that makes a windowed
      // fetch honest — without it the panel would present a window as the whole
      // conversation.
      var olderLeft = CONV.total - CONV.msgs.length;
      var older = el('button', 'btn-sm conv-more conv-older',
        'Load older messages' + (olderLeft > 0 ? ' (' + olderLeft + ' more in store)' : ''));
      older.type = 'button';
      older.addEventListener('click', function () {
        if (older.disabled) return;
        older.disabled = true;
        older.textContent = 'Loading older messages…';
        loadOlderWindow().then(function (added) {
          if (!added) {
            CONV.hasOlder = false;
            paint({});
          }
          // paint() restores position; growUp keeps the message under the
          // cursor where it was.
          var top0 = s.scrollTop, h0 = s.scrollHeight;
          CONV.shown += PAGE;
          paint({ growUp: { top: top0, height: h0 } });
        });
      });
      scroll.insertBefore(older, scroll.firstChild);
    }

    if (opts.growUp) {
      // Older messages were prepended: keep the same content under the cursor.
      s.scrollTop = opts.growUp.top + (s.scrollHeight - opts.growUp.height);
    } else if (opts.keepTop != null) {
      s.scrollTop = opts.keepTop;
    } else if (opts.append || wasBottom) {
      // Anchored at the bottom on load, on a filter change, and while pinned.
      pinToBottom();
    } else {
      s.scrollTop = prevTop;
    }
  }

  // Fetch the window immediately BEFORE the oldest loaded row and prepend it.
  // Returns the number of rows added (0 when the store has nothing older).
  function loadOlderWindow() {
    if (!CONV.cid || !CONV.firstSeq) return Promise.resolve(0);
    return fetch('/api/conversations/messages?cid=' + encodeURIComponent(CONV.cid) +
                 '&before=' + encodeURIComponent(CONV.firstSeq) + '&limit=' + CONV_WINDOW,
                 {headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || !data.messages || !data.messages.length) return 0;
        CONV.msgs = data.messages.concat(CONV.msgs);
        CONV.firstSeq = data.messages[0].seq;
        CONV.hasOlder = !!data.truncated;
        if (data.total != null) CONV.total = data.total;
        return data.messages.length;
      })
      .catch(function () { return 0; });
  }

  function setFilter(next) {
    CONV.filter = next;
    CONV.shown = PAGE;
    clearNewPill();
    paint({});
  }

  paint({});

  // ── Live tail ──────────────────────────────────────────────────────────────
  // A conversation being written to while it is open should fill in on its own.
  // The poll asks only for rows newer than the highest seq rendered, so the cost
  // is the new turns, not the transcript. Self-scheduling (next tick booked from
  // the END of the previous one) so a slow or restarting gateway cannot stack
  // requests or hot-loop.
  var pill = el('button', 'btn-sm conv-new-pill', '');
  pill.type = 'button';
  pill.hidden = true;
  pill.addEventListener('click', function () {
    pinToBottom();
    clearNewPill();
  });
  box.appendChild(pill);

  function clearNewPill() { CONV.pending = 0; pill.hidden = true; pill.textContent = ''; }
  function bumpNewPill(n) {
    CONV.pending = (CONV.pending || 0) + n;
    pill.textContent = CONV.pending + ' new message' + (CONV.pending === 1 ? '' : 's') +
                       ' — jump to latest';
    pill.hidden = false;
  }

  // An operator scrolling back to the bottom has dismissed the notice by hand.
  // The scroll event fires on .conv-panel-body, which OUTLIVES each render, so a
  // fresh listener per conversation would pile up and the older closures would
  // keep operating on a discarded pill. One handler, replaced on each render.
  if (CONV_SCROLL_HANDLER) scrollerOf().removeEventListener('scroll', CONV_SCROLL_HANDLER);
  CONV_SCROLL_HANDLER = function () {
    if (pill.hidden) return;
    if (atBottom(8)) clearNewPill();
  };
  scrollerOf().addEventListener('scroll', CONV_SCROLL_HANDLER, { passive: true });

  function mergeRows(fresh) {
    if (!fresh.length) return 0;
    var before = new Set(CONV.msgs.map(function (m) { return m.seq; }));
    var added = fresh.filter(function (m) { return !before.has(m.seq); });
    if (!added.length) return 0;
    CONV.msgs = CONV.msgs.concat(added);
    CONV.lastSeq = added[added.length - 1].seq;
    return added.length;
  }

  function appendFresh(added) {
    // Appending beats repainting: a repaint rebuilds 200+ nodes and throws away
    // any group the operator had expanded.
    var keep = atBottom();
    var top = scrollerOf().scrollTop;
    var tailAdded = added.filter(function (m) {
      if (CONV.filter === 'chat') return isChatRow(m);
      if (CONV.filter === 'all') return true;
      return (m.role || 'unknown') === CONV.filter;
    });
    // The boundary marker is position-dependent, so a plain append is only safe
    // when the live window did not just start. Recompute it over the whole tail
    // when a boundary is present; otherwise append the delta.
    if (boundaryIndex(CONV.msgs) > 0) {
      paint({ keepTop: keep ? null : top, append: keep });
      return tailAdded.length;
    }
    if (tailAdded.length) {
      appendGrouped(scroll, tailAdded);
      paintCount();
    }
    if (keep) pinToBottom();
    else { scrollerOf().scrollTop = top; }
    return tailAdded.length;
  }

  // The count line is rebuilt rather than patched: it carries up to three
  // fragments (count, "N in store", "showing N") and they drop in and out.
  function paintCount() {
    var rows = matched();
    count.textContent = '';
    count.appendChild(rep(rows.length,
      CONV.filter === 'all' ? 'messages' : filterLabel()));
    var bits = [];
    if (CONV.total > CONV.msgs.length) bits.push(CONV.total + ' in store');
    if (rows.length > CONV.shown) bits.push('showing ' + CONV.shown);
    if (bits.length) count.appendChild(el('span', 'muted', bits.join(' \u00b7 ')));
  }

  function convTailPoll() {
    var cid = CONV.cid;
    if (!cid || !document.body.contains(scroll)) return; // panel cleared/navigated
    var afterSeq = CONV.lastSeq || 0;
    fetch('/api/conversations/messages?cid=' + encodeURIComponent(cid) +
          '&after=' + encodeURIComponent(afterSeq) + '&limit=50',
          {headers: {'Accept': 'application/json'}})
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (data) {
        if (!data || CONV.cid !== cid) return; // cleared, or switched mid-flight
        var fresh = data.messages || [];
        // Read the pin state BEFORE the DOM grows: this is the decision the
        // operator's scroll position was making for us.
        var pinned = atBottom();
        // `total` is the store's count, not the number of rows loaded: the
        // header says "N in store · showing M", and taking the max against the
        // loaded window would print a count this conversation does not have.
        if (data.total != null) CONV.total = data.total;
        if (mergeRows(fresh)) {
          var shown = appendFresh(fresh);
          if (pinned) clearNewPill();
          else if (shown) bumpNewPill(shown);
          refreshAuditCount(data.total);
        }
        // `truncated` means a burst larger than one page: keep draining rather
        // than waiting a full interval with a backlog on screen.
        setTimeout(convTailPoll, data.truncated ? 0 : 3000);
      })
      .catch(function () { setTimeout(convTailPoll, 3000); });
  }

  // Keep the audit header's message count honest as turns land.
  function refreshAuditCount(total) {
    if (total == null) return;
    var line = document.querySelector('#convAudit .conv-audit-line');
    if (!line) return;
    var spans = line.querySelectorAll('span');
    // The audit line is fixed-order: profile | model | source | N messages | ...
    if (spans[3]) {
      spans[3].textContent = total + (total === 1 ? ' message' : ' messages');
    }
  }

  convTailPoll();
}

// ── Column 3: the conversation panel ─────────────────────────────────────────
// Desktop (>=1100px): a full-height lane that is ALWAYS visible — clicking a
// row swaps content, the lane never opens or closes. Mobile: the same panel
// is a slide-over sheet — a tap opens it over the table, backdrop/Close/
// Escape dismiss it. Fetched on demand — a transcript can be megabytes, and a
// page of 20 would carry all of it for rows nobody opened.

var CONV_DESKTOP = window.matchMedia('(min-width: 1100px)');
var CONV_EMPTY_HINT = 'Click a row in the table — the conversation opens here ' +
  'and stays until you pick another one.';
var convPanelEl = document.getElementById('convPanel');
var convBackdropEl = document.getElementById('convBackdrop');

// ── Pop-out ─────────────────────────────────────────────────────────────────
// The header's Pop out link opens /conversations/view?cid=… in a named window.
// One fixed window NAME, so clicking Pop out again reuses the same window
// instead of stacking a new one per conversation; the href carries the cid, so
// the window follows whatever the panel is showing.
var convPopoutEl = document.getElementById('convPanelPopout');

function convSetPopout(cid) {
  if (!convPopoutEl) return;
  convPopoutEl.href = '/conversations/view' + (cid ? '?cid=' + encodeURIComponent(cid) : '');
}

// A standalone window has no table and therefore no selection to change: the
// cid is the one it was opened with. Nothing else here applies.
var CONV_STANDALONE = document.body.classList.contains('conv-standalone');

function convPanelShow() {
  convPanelEl.classList.add('open');
  convBackdropEl.classList.add('open');
}

function convPanelHide() {
  convPanelEl.classList.remove('open');
  convBackdropEl.classList.remove('open');
}

function convPanelSetEmpty() {
  document.getElementById('convPanelTitle').textContent = 'Conversation';
  // Stop the tail poll: with no conversation on screen, a poll would keep
  // fetching turns nobody is looking at.
  CONV.cid = null;
  CONV.lastSeq = 0;
  var auditBox = document.getElementById('convAudit');
  var msgsBox = document.getElementById('convMessages');
  auditBox.textContent = CONV_EMPTY_HINT;
  msgsBox.textContent = '';
  document.querySelectorAll('.conv-row.active').forEach(function (r) {
    r.classList.remove('active');
    r.removeAttribute('aria-selected');
  });
}

function convPanelSetActive(cid, name) {
  document.getElementById('convPanelTitle').textContent = name || cid;
  document.querySelectorAll('.conv-row.active').forEach(function (r) {
    r.classList.remove('active');
    r.removeAttribute('aria-selected');
  });
  var row = document.querySelector('.conv-row[data-cid="' + cid + '"]');
  if (row) {
    row.classList.add('active');
    row.setAttribute('aria-selected', 'true');
  }
}

async function loadConversation(cid) {
  var auditBox = document.getElementById('convAudit');
  var msgsBox = document.getElementById('convMessages');
  // The tail poll keys off these: a stale cid or seq from the previous
  // conversation would either poll the wrong transcript or re-request rows the
  // new one does not have.
  CONV.cid = cid;
  CONV.lastSeq = 0;
  convSetPopout(cid);
  auditBox.textContent = '';
  auditBox.appendChild(el('span', 'muted', 'Loading…'));
  msgsBox.textContent = '';
  try {
    var a = await fetch('/api/conversations/audit?cid=' + encodeURIComponent(cid),
                        {headers: {'Accept': 'application/json'}});
    if (a.ok) renderAudit(auditBox, await a.json());
    else auditBox.textContent = 'Audit unavailable.';
  } catch (e) { auditBox.textContent = 'Audit unavailable.'; }
  try {
    var m = await fetch('/api/conversations/messages?cid=' + encodeURIComponent(cid) +
                        '&limit=' + CONV_WINDOW,
                        {headers: {'Accept': 'application/json'}});
    if (m.ok) {
      var data = await m.json();
      var rows = data.messages || [];
      CONV.lastSeq = rows.length ? rows[rows.length - 1].seq : 0;
      renderMessages(msgsBox, rows, data.truncated, data.total);
    } else {
      msgsBox.textContent = 'Messages unavailable.';
    }
  } catch (e) { msgsBox.textContent = 'Messages unavailable.'; }
}

// The whole ROW is the click target (plus Enter/Space on it, because it is a
// role=button): the per-row View button was a second target for the same
// action, and the button column was the widest thing a conversation name had
// to share width with.
document.querySelectorAll('.conv-row').forEach(function (row) {
  row.addEventListener('click', function () {
    var cid = row.getAttribute('data-cid');
    var name = row.getAttribute('data-name') || cid;
    convPanelSetActive(cid, name);
    convPanelShow();
    loadConversation(cid);
  });
  row.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Enter' && ev.key !== ' ') return;
    ev.preventDefault();
    row.click();
  });
});

// Close/Reset: on mobile it dismisses the sheet; on desktop (lane always
// visible) it resets the content to the empty-state hint. In the standalone
// pop-out window there is nothing to reset — Close closes the window.
document.getElementById('convPanelClose').addEventListener('click', function () {
  if (CONV_STANDALONE) { window.close(); return; }
  if (!CONV_DESKTOP.matches) convPanelHide();
  convPanelSetEmpty();
});
convBackdropEl.addEventListener('click', function () {
  convPanelHide();
  convPanelSetEmpty();
});
document.addEventListener('keydown', function (ev) {
  if (ev.key !== 'Escape' || CONV_DESKTOP.matches) return;
  convPanelHide();
  convPanelSetEmpty();
});

// ── Drag handle: file-explorer-style width splitter ──────────────────────────
// Pull the panel's left edge to resize; double-click resets. The width rides
// --conv-width on <body> so the desktop margin reservation follows it, and it
// persists in localStorage across visits.
var convResizer = document.getElementById('convResizer');
var CONV_MIN_W = 280;
var CONV_MAX_W = 760;

function convSetWidth(px, persist) {
  px = Math.max(CONV_MIN_W, Math.min(px, Math.min(window.innerWidth * 0.6, CONV_MAX_W)));
  document.body.style.setProperty('--conv-width', px + 'px');
  if (persist) {
    try { localStorage.setItem('conv-panel-width', String(px)); } catch (e) { /* private mode */ }
  }
}

(function convRestoreWidth() {
  var v = parseInt(localStorage.getItem('conv-panel-width') || '', 10);
  if (v) convSetWidth(v, false);
})();

// The standalone pop-out window has no splitter (its width IS the window), so
// every listener here is conditional. Without this guard the block throws on a
// null element and takes the bootstrap below it with it — the transcript would
// never load at all.
if (convResizer) {
  var convDragging = false;
  convResizer.addEventListener('pointerdown', function (e) {
    convDragging = true;
    convResizer.classList.add('dragging');
    convResizer.setPointerCapture(e.pointerId);
    document.body.classList.add('conv-resizing');
  });
  convResizer.addEventListener('pointermove', function (e) {
    if (!convDragging) return;
    convSetWidth(window.innerWidth - e.clientX, false);
  });
  convResizer.addEventListener('pointerup', function (e) {
    if (!convDragging) return;
    convDragging = false;
    convResizer.classList.remove('dragging');
    convResizer.releasePointerCapture(e.pointerId);
    document.body.classList.remove('conv-resizing');
    convSetWidth(window.innerWidth - e.clientX, true);
  });
  convResizer.addEventListener('dblclick', function () {
    document.body.style.removeProperty('--conv-width');
    try { localStorage.removeItem('conv-panel-width'); } catch (e) { /* private mode */ }
  });
}

// Keep the open-state honest across viewport flips: dropping to mobile hides
// the sheet (a drag-open lane must not land covering the table after a
// rotate/resize); growing to desktop re-shows it so the lane is never blank.
function convSyncOpenToViewport(mq) {
  if (mq.matches) convPanelShow();
  else convPanelHide();
}
CONV_DESKTOP.addEventListener('change', convSyncOpenToViewport);
// Belt and braces for the mobile-never-covers-the-table rule: if this page
// was restored from the back/forward cache (or any path left .open set), a
// mobile arrival must start closed — a fresh mobile load shows the TABLE, and
// the sheet only ever appears on a row tap. The desktop default (newest
// conversation on first paint) is unaffected: this early-out only fires when
// the class survived into a mobile document.
if (!CONV_DESKTOP.matches) convPanelHide();

// Default content: on desktop the newest conversation in the current filter
// loads on first paint so the lane is never an empty slab on arrival. On
// mobile the sheet stays closed until a row is tapped — covering the table on
// load would be a modal, and modal behaviour was rejected.
(function () {
  if (CONV_STANDALONE) {
    // Pop-out window: the cid came from the URL. No table, no selection, no
    // empty state — load it and stop the tail poll from fighting the close.
    var cid = new URLSearchParams(window.location.search).get('cid');
    if (cid) { loadConversation(cid); return; }
    convPanelSetEmpty();
    return;
  }
  if (!CONV_DESKTOP.matches) { convPanelSetEmpty(); return; }
  var first = document.querySelector('.conv-row');
  if (first) first.click();
  else convPanelSetEmpty();
})();
