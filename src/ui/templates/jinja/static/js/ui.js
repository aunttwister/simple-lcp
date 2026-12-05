// Shared UI plumbing: clipboard, screen-reader announcements, aria-busy.
//
// Vendored, no dependency, ES5 like the rest of static/js. These three helpers
// exist because the admin UI loads almost every table after paint, and a page
// that fills in silently is invisible to a screen reader: the DOM changes, no
// announcement is made, and focus never lands on the new content.
(function () {
  'use strict';

  // ── One polite live region for the document ──
  // Created lazily: a page that never announces anything carries no extra node.
  var liveEl = null;

  function live() {
    if (liveEl && document.body.contains(liveEl)) return liveEl;
    liveEl = document.getElementById('lcpLive');
    if (!liveEl) {
      liveEl = document.createElement('div');
      liveEl.id = 'lcpLive';
      liveEl.className = 'sr-only';
      liveEl.setAttribute('role', 'status');
      liveEl.setAttribute('aria-live', 'polite');
      liveEl.setAttribute('aria-atomic', 'true');
      document.body.appendChild(liveEl);
    }
    return liveEl;
  }

  function announce(msg) {
    if (!msg) return;
    var el = live();
    // Clear first. A live region only re-announces when its text changes, so
    // the same message twice in a row would otherwise be silent.
    el.textContent = '';
    setTimeout(function () { el.textContent = msg; }, 30);
  }

  // ── Clipboard ──
  // navigator.clipboard needs a secure context, and this admin UI is served
  // over plain http on the LAN — so the legacy path is the common path here,
  // not a rare fallback.
  function copy(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    return new Promise(function (resolve, reject) {
      var ta = document.createElement('textarea');
      ta.value = text;
      ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:-1000px;left:-1000px;opacity:0';
      document.body.appendChild(ta);
      ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) { ok = false; }
      ta.remove();
      if (ok) resolve(); else reject(new Error('copy failed'));
    });
  }

  // Wire a button to copy `text`. The glyph changes in place and the live
  // region says what happened; the button keeps an aria-label so its purpose
  // survives the glyph swap.
  function copyButton(btn, text, opts) {
    if (!btn) return;
    opts = opts || {};
    btn.addEventListener('click', function (e) {
      e.preventDefault();
      e.stopPropagation();
      copy(text).then(function () {
        btn.classList.add('copied');
        btn.textContent = opts.copiedGlyph || '✓';
        announce(opts.copiedMsg || 'Copied to clipboard');
        setTimeout(function () {
          btn.classList.remove('copied');
          btn.textContent = opts.glyph || '⧉';
        }, 1400);
      }).catch(function () {
        announce(opts.failMsg || 'Copy failed — select the text manually');
      });
    });
  }

  // ── aria-busy ──
  // true while a region is filling, removed once it holds content. Screen
  // readers skip a busy region and announce it on the transition, which is
  // exactly the semantics of a table that loads late.
  function busy(el, isBusy) {
    if (!el) return;
    if (isBusy) el.setAttribute('aria-busy', 'true');
    else el.removeAttribute('aria-busy');
  }

  // ── Polling that stops when nobody is looking ──
  // The admin UI leaves tabs open all day: the provider matrix alone polls every
  // 10 s and its failover list every 15 s, and each of those calls runs a real
  // aggregation on the server. A hidden tab was paying for every one of them.
  // `everyVisible` runs the callback on the interval only while the document is
  // visible, and fires once immediately on return so the panel is never stale
  // at the moment it is read.
  function everyVisible(ms, fn) {
    var timer = null;
    function tick() { if (!document.hidden) { try { fn(); } catch (e) { /* one bad poll must not kill the loop */ } } }
    timer = setInterval(tick, ms);
    document.addEventListener('visibilitychange', function () {
      if (!document.hidden) tick();
    });
    return timer;
  }

  // ── Numbers: the ONE place a big count becomes "2.9B" ──
  // Every bundle used to carry its own copy of this, and they disagreed: Usage
  // had no billions tier and rendered 2917.9M where Overview rendered 2.92B for
  // the same quantity. Tiers here mirror dashboard.py::_fmt_num EXACTLY, so a
  // figure rendered by the client and one rendered by the server for the same
  // value are the same string.
  //
  // Under 10,000 a plain comma integer, never a "1.5K": a count that small is
  // not estimated, and rounding it to one decimal loses information the reader
  // can use.
  function tokens(n) {
    if (n == null || n === '') return '\u2014';
    var v = Number(n);
    if (isNaN(v)) return '\u2014';
    if (v >= 1e9) return (v / 1e9).toFixed(1) + 'B';
    if (v >= 1e6) return (v / 1e6).toFixed(1) + 'M';
    if (v >= 1e4) return (v / 1e3).toFixed(1) + 'K';
    return Math.round(v).toLocaleString();
  }

  window.LCPUI = {
    announce: announce,
    copy: copy,
    copyButton: copyButton,
    busy: busy,
    everyVisible: everyVisible,
    tokens: tokens
  };
})();
