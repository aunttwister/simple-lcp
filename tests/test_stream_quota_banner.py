"""A streamed quota banner must trip the breaker even when it does not lead the
stream.

The operator's report — "Individual quota reached" surfacing as the agent's own
reply, with no failover — was a stream whose FIRST chunk was a preamble (role
delta), so the chain's first-chunk peek passed it clean, the handler was already
writing SSE to the client, and the banner arrived as content. Nothing can
unsend those bytes; the fix is an end-of-stream audit that trips the breaker so
the NEXT request fails over before the provider is touched.
"""

from src.api.cost_plugins.base import streamed_quota_banner
from src.api.request_pipeline import _monitored_stream


class _GeminiPlugin:
    """Minimal stand-in: only ``embedded_quota_markers`` matters here."""

    def embedded_quota_markers(self):
        return ("individual quota reached", "quota reached")


class _NoMarkerPlugin:
    def embedded_quota_markers(self):
        return ()


class _FakeBreaker:
    def __init__(self):
        self.failures = []

    def record_failure(self, provider, base_url, profile, error_type=None,
                       error_reason=None):
        self.failures.append((provider, profile, error_type, error_reason))


def _sse(*contents):
    frames = []
    for c in contents:
        frames.append('data: {"choices":[{"delta":{"role":"assistant"}}]}\n\n'
                      if c is None else
                      'data: {"choices":[{"delta":{"content":%s}}]}\n\n'
                      % __import__("json").dumps(c))
    frames.append("data: [DONE]\n\n")
    return "".join(frames).encode()


def test_banner_only_stream_is_detected():
    data = _sse("⚠ Individual quota reached. Please upgrade your subscription "
                "to increase your limits. Resets in 34m26s.")
    assert streamed_quota_banner(_GeminiPlugin(), data)


def test_banner_after_a_preamble_chunk_is_detected():
    """The whole-answer view, not per-frame: preamble + banner = banner."""
    data = _sse(None, "⚠ Individual quota reached. Resets in 5m.")
    assert streamed_quota_banner(_GeminiPlugin(), data)


def test_long_answer_mentioning_quota_is_not_a_banner():
    body = ("Here is how quota systems work. " * 40)
    assert not streamed_quota_banner(_GeminiPlugin(), _sse(body))


def test_provider_without_markers_is_never_audited():
    data = _sse("Individual quota reached.")
    assert streamed_quota_banner(_NoMarkerPlugin(), data) is None
    assert streamed_quota_banner(None, data) is None


def test_monitored_stream_records_failure_on_exhaustion():
    cb = _FakeBreaker()
    chunks = iter([_sse(None), _sse("⚠ Individual quota reached. Resets in 5m.")])
    out = list(_monitored_stream(chunks, None, _GeminiPlugin(), "gemini-sub",
                                 "", "l2", cb))
    assert len(out) == 2                       # delivery untouched
    assert len(cb.failures) == 1
    provider, profile, err_type, reason = cb.failures[0]
    assert (provider, profile, err_type) == ("gemini-sub", "l2", "ProviderCreditsError")
    assert "Individual quota reached" in reason


def test_clean_stream_records_no_failure():
    cb = _FakeBreaker()
    chunks = iter([_sse("Hello"), _sse(" there")])
    assert list(_monitored_stream(chunks, None, _GeminiPlugin(), "gemini-sub",
                                  "", "l2", cb)) == [_sse("Hello"), _sse(" there")]
    assert cb.failures == []


def test_monitored_stream_audits_on_close_midstream():
    """A client that disconnects still leaves the breaker wiser."""
    cb = _FakeBreaker()
    done = b"data: [DONE]\n\n"
    gen = _monitored_stream(iter([_sse(None), _sse("⚠ Individual quota reached."), done]),
                            None, _GeminiPlugin(), "gemini-sub", "", "l2", cb)
    next(gen)   # preamble
    next(gen)   # the banner — the client got this far before vanishing
    gen.close() # [DONE] never consumed
    assert len(cb.failures) == 1
