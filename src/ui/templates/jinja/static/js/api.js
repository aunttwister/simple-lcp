// Shared fetch helper — used by all pages.
// Returns a Promise that resolves to parsed JSON.
//
// GET responses are memoised for 2 s, which is the span of one page build.
// Several panels read the same resource on load — the provider matrix reads
// /api/providers from loadProviderHealth(), the chain editor and the model
// registry view each read it again — so one page view made three or four
// identical round trips and parsed the same body three or four times. Any
// non-GET call clears the whole memo, so a save is always followed by fresh
// reads, and a rejected GET un-memoises itself so one transient failure cannot
// stick for the page's lifetime.
var _apiMemo = Object.create(null);
var _apiMemoTtlMs = 2000;

function api(method, url, body) {
  var opts = { method: method, headers: { 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);

  if (method !== 'GET') {
    _apiMemo = Object.create(null);
  } else if (_apiMemo[url] && (Date.now() - _apiMemo[url].at) < _apiMemoTtlMs) {
    return _apiMemo[url].promise;
  }

  var p = fetch(url, opts).then(function (r) { return r.json(); });
  if (method === 'GET') {
    _apiMemo[url] = { at: Date.now(), promise: p };
    p.catch(function () { delete _apiMemo[url]; });
  }
  return p;
}
