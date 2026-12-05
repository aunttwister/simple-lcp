// Lightweight top-bar gateway status indicator.
// Uses /health + /api/in-progress (sub-millisecond local reads) instead of
// triggering four cost-plugin cache fetches on every page navigation.
(function () {
  'use strict';

  var pill = document.getElementById('gwStatusPill');
  var dot = document.getElementById('gwStatusDot');
  var healthEl = document.getElementById('gwStatusHealth');
  var liveEl = document.getElementById('gwStatusLive');
  if (!pill || !dot || !healthEl) return;

  // A hidden tab does not need to know the gateway is healthy. This poll ran
  // unconditionally every 15 s in every open tab, so ten tabs left behind in
  // the morning were 40 requests a minute forever, each of which runs the
  // provider-health aggregation. Skipping while hidden and refreshing the
  // moment the tab is shown keeps the pill equally current the only time it is
  // read.
  function refreshGatewayPill() {
    if (document.hidden) return;
    Promise.all([
      fetch('/health').then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; }),
      fetch('/api/in-progress').then(function (r) { return r.ok ? r.json() : null; }).catch(function () { return null; })
    ]).then(function (res) {
      var h = res[0];
      var ip = res[1];

      if (!h) {
        dot.className = 'gw-dot err';
        healthEl.textContent = 'Offline';
        if (liveEl) liveEl.textContent = '—';
        return;
      }

      var provs = h.providers || {};
      var dead = 0, degraded = 0, total = 0;
      Object.keys(provs).forEach(function (k) {
        var st = provs[k];
        var s = (typeof st === 'string') ? st : (st && st.status) || 'healthy';
        total++;
        if (s === 'dead') dead++;
        else if (s === 'degraded') degraded++;
      });

      if (dead > 0) {
        dot.className = 'gw-dot err';
        healthEl.textContent = dead + ' dead';
      } else if (degraded > 0) {
        dot.className = 'gw-dot warn';
        healthEl.textContent = degraded + ' degraded';
      } else {
        dot.className = 'gw-dot ok';
        healthEl.textContent = 'Healthy';
      }

      var active = (ip && typeof ip.count === 'number') ? ip.count : 0;
      if (liveEl) {
        liveEl.textContent = active + ' active';
      }
      pill.title = total
        ? ('Gateway ok · ' + total + ' provider pairs (' + degraded + ' degraded, ' + dead + ' dead) · ' + active + ' in-flight')
        : ('Gateway ok · ' + active + ' in-flight');
    });
  }

  refreshGatewayPill();
  LCPUI.everyVisible(15000, refreshGatewayPill);
  // Returning to a tab must not wait up to 15 s for the next tick.
  document.addEventListener('visibilitychange', function () {
    if (!document.hidden) refreshGatewayPill();
  });
})();
