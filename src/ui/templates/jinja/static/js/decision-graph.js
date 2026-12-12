// Decision-graph renderer (CUR-105).
//
// Renders ONE request's routing chain — the reconstructed attempt sequence the
// server builds from `requests` + `failover_events` + `routing_decisions` — as a
// left-to-right chain of nodes and labelled edges, with a time axis along the
// bottom. A CSS-only toggle flips between the graph and the raw JSON payload
// (accessibility / debuggability): no JS handlers, so the logtable module can
// inject and cache the returned HTML without re-wiring events.
//
// Node colours: green = served, amber = fallback (served after a hand-off),
// red = failed. Edge labels are the server's operator-facing gloss of the move
// reason (budget block / rate limit / empty stream / …); the raw reason stays
// in the JSON view.
//
// Exposes `window.LCPDecisionGraph = {render: render}` — loaded with `defer`
// beside logtable.js, so it is defined before the traffic page mounts.
(function () {
  'use strict';

  var NODE_W = 150;
  var NODE_H = 56;
  var GAP = 64;      // horizontal room for the edge arrow + its reason label
  var TOP = 34;      // space above the node row for edge labels
  var AXIS_Y = TOP + NODE_H + 30;
  var H = AXIS_Y + 24;

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
    });
  }

  function clock(ts) {
    // Stored ISO with microseconds + offset; render the bare HH:MM:SS tick.
    var s = String(ts || '').replace('T', ' ').replace(/\.\d+/, '')
      .replace(/(\+00:00|Z)$/, '');
    return s.slice(11, 19) || s || '—';
  }

  function clip(s, n) {
    s = String(s || '');
    return s.length > n ? s.slice(0, n - 1) + '…' : s;
  }

  function statusLabel(s) {
    return {'served': 'served', 'fallback': 'fallback', 'failed': 'failed'}[s] || s;
  }

  function nodeCenter(i) {
    return i * (NODE_W + GAP) + NODE_W / 2;
  }

  function nodeRect(i) {
    return i * (NODE_W + GAP);
  }

  function render(payload) {
    payload = payload || {};
    if (!payload.available) {
      return '<div class="dg dg-unavailable"><span class="muted">' +
        esc(payload.error || 'No decision graph for this request.') +
        '</span></div>';
    }

    var nodes = payload.nodes || [];
    var edges = payload.edges || [];
    var rid = String(payload.request_id == null ? 'r' : payload.request_id);
    var width = Math.max(nodes.length * (NODE_W + GAP) - GAP, NODE_W);

    var svg = ['<svg class="dg-svg" width="' + width + '" height="' + H +
      '" viewBox="0 0 ' + width + ' ' + H +
      '" role="img" aria-label="Routing chain for request ' + rid + '">'];

    svg.push('<defs><marker id="dg-arrow-' + rid + '" viewBox="0 0 10 10" ' +
      'refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">' +
      '<path d="M0,0 L10,5 L0,10 z" class="dg-arrowhead"></path></marker></defs>');

    var midY = TOP + NODE_H / 2;

    // Edges first, so they sit under the nodes.
    for (var i = 0; i < edges.length; i++) {
      var e = edges[i];
      var x1 = nodeRect(e.from) + NODE_W;
      var x2 = nodeRect(e.to);
      var midX = (x1 + x2) / 2;
      svg.push('<line class="dg-edge" x1="' + x1 + '" y1="' + midY +
        '" x2="' + (x2 - 6) + '" y2="' + midY +
        '" marker-end="url(#dg-arrow-' + rid + ')"></line>');
      svg.push('<text class="dg-edge-label" x="' + midX + '" y="' + (TOP - 10) +
        '" text-anchor="middle">' + esc(clip(e.label, 26)) + '</text>');
    }

    // Nodes.
    for (var k = 0; k < nodes.length; k++) {
      var n = nodes[k];
      var x = nodeRect(k);
      svg.push('<g class="dg-node dg-node--' + esc(n.status) + '">');
      svg.push('<rect x="' + x + '" y="' + TOP + '" width="' + NODE_W +
        '" height="' + NODE_H + '" rx="8"></rect>');
      svg.push('<text class="dg-provider" x="' + nodeCenter(k) + '" y="' +
        (TOP + 24) + '" text-anchor="middle">' + esc(clip(n.provider, 24)) + '</text>');
      svg.push('<text class="dg-model" x="' + nodeCenter(k) + '" y="' +
        (TOP + 42) + '" text-anchor="middle">' + esc(clip(n.model || '—', 24)) + '</text>');
      svg.push('<text class="dg-status" x="' + nodeCenter(k) + '" y="' +
        (TOP + NODE_H + 12) + '" text-anchor="middle">' + esc(statusLabel(n.status)) + '</text>');
      svg.push('</g>');
    }

    // Time axis.
    svg.push('<line class="dg-axis" x1="0" y1="' + AXIS_Y +
      '" x2="' + width + '" y2="' + AXIS_Y + '"></line>');
    for (var t = 0; t < nodes.length; t++) {
      var cx = nodeCenter(t);
      svg.push('<line class="dg-axis-tick" x1="' + cx + '" y1="' + (AXIS_Y - 4) +
        '" x2="' + cx + '" y2="' + (AXIS_Y + 4) + '"></line>');
      svg.push('<text class="dg-axis-label" x="' + cx + '" y="' + (AXIS_Y + 16) +
        '" text-anchor="middle">' + esc(clock(nodes[t].ts)) + '</text>');
    }
    svg.push('</svg>');

    var req = payload.request || {};
    var summary = nodes.length + ' attempt' + (nodes.length === 1 ? '' : 's');
    if (req.provider) {
      summary += ' · ended on ' + esc(req.provider) + (req.model ? '/' + esc(req.model) : '');
    }
    if (req.success) {
      summary += ' · <span class="dg-sum-ok">ok</span>';
    } else {
      summary += ' · <span class="dg-sum-err">' + esc(req.error_type || 'failed') + '</span>';
    }

    // CSS-only Graph / Raw JSON toggle: the radios are siblings of both panels,
    // so `:checked ~` switches which one is shown. Unique per request_id so two
    // expanded rows never share a radio group.
    return '<div class="dg">' +
      '<div class="dg-head"><span class="dg-sum">' + summary + '</span></div>' +
      '<input type="radio" class="dg-radio dg-radio-graph" id="dgv-g-' + rid +
        '" name="dgv-' + rid + '" value="graph" checked>' +
      '<input type="radio" class="dg-radio dg-radio-raw" id="dgv-r-' + rid +
        '" name="dgv-' + rid + '" value="raw">' +
      '<div class="dg-tabs">' +
        '<label class="dg-tab dg-tab-graph" for="dgv-g-' + rid + '">Graph</label>' +
        '<label class="dg-tab dg-tab-raw" for="dgv-r-' + rid + '">Raw JSON</label>' +
      '</div>' +
      '<div class="dg-panel dg-graph">' + svg.join('') + '</div>' +
      '<div class="dg-panel dg-raw"><pre class="dg-raw-pre">' +
        esc(JSON.stringify(payload, null, 2)) + '</pre></div>' +
      '</div>';
  }

  window.LCPDecisionGraph = {render: render};
})();
