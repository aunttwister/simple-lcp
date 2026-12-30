"""Harness-agnostic conversation identity.

A conversation id may arrive in a header any harness sends (``x-opencode-session``,
``x-session-id``, ``x-conversation-id``, ...), in a request-body session key, or
not at all — in which case LCP derives it from the message history so a
headerless client's transcript is still grouped across requests.
"""

import pytest

from src.api import conv_store


@pytest.fixture
def store(tmp_path, monkeypatch):
    db = tmp_path / "costs.db"
    monkeypatch.setenv("LCP_COSTS_DB", str(db))
    conv_store.ensure_store()
    return db


class TestSessionHeaders:
    @pytest.mark.parametrize("header", [
        "x-opencode-session", "x-session-id", "x-conversation-id",
        "x-lcp-session-id", "x-claude-code-session-id", "x-codex-session-id",
        "x-client-session-id", "session-id", "conversation-id",
    ])
    def test_recognized_header_names(self, header):
        assert conv_store.session_from_headers({header: "sess-abc"}) == "sess-abc"

    def test_case_insensitive_lookup(self):
        assert conv_store.session_from_headers({"X-Session-Id": "sess-1"}) == "sess-1"
        assert conv_store.session_from_headers({"X-Opencode-Session": "sess-2"}) == "sess-2"

    def test_explicit_lcp_header_wins_over_vendor_headers(self):
        assert conv_store.session_from_headers({
            "x-opencode-session": "vendor",
            "x-lcp-conversation-id": "explicit",
            "x-session-id": "generic",
        }) == "explicit"

    def test_opencode_header_wins_over_generic_session(self):
        assert conv_store.session_from_headers({
            "x-session-id": "omp-id",
            "x-opencode-session": "hermes-id",
        }) == "hermes-id"

    def test_blank_and_control_values_are_ignored(self):
        assert conv_store.session_from_headers({"x-session-id": "   "}) is None
        assert conv_store.session_from_headers({"x-session-id": "a\nb"}) is None
        assert conv_store.session_from_headers({"x-session-id": "x" * 201}) is None

    def test_unknown_headers_are_not_used(self):
        assert conv_store.session_from_headers({"x-request-id": "req-1"}) is None
        assert conv_store.session_from_headers({}) is None
        assert conv_store.session_from_headers(None) is None


class TestSessionBody:
    @pytest.mark.parametrize("key", ["conversation_id", "session_id", "thread_id"])
    def test_top_level_body_keys(self, key):
        assert conv_store.session_from_body({key: "body-1"}) == "body-1"

    @pytest.mark.parametrize("key", ["conversation_id", "session_id", "thread_id"])
    def test_metadata_body_keys(self, key):
        assert conv_store.session_from_body({"metadata": {key: "meta-1"}}) == "meta-1"

    def test_unrelated_fields_are_not_used(self):
        assert conv_store.session_from_body({"messages": [], "user": "u"}) is None


class TestResolveConversation:
    BODY = {"messages": [{"role": "user", "content": "hello"}]}

    def test_header_wins_over_body_and_messages(self, store):
        got = conv_store.resolve_conversation_id(
            {"x-session-id": "header-id"},
            body={"session_id": "body-id", **self.BODY},
            profile="l2",
        )
        assert got == "header-id"

    def test_body_key_wins_over_message_fallback(self, store):
        got = conv_store.resolve_conversation_id(
            {}, body={"conversation_id": "body-id", **self.BODY}, profile="l2")
        assert got == "body-id"

    def test_headerless_creates_then_reuses_auto_id(self, store):
        first = conv_store.resolve_conversation_id({}, body=self.BODY, profile="l2")
        assert first and first.startswith("auto-")
        conv_store.capture_request(first, self.BODY, reply="hi", profile="l2")

        followup = {"messages": self.BODY["messages"] + [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "next"},
        ]}
        second = conv_store.resolve_conversation_id({}, body=followup, profile="l2")
        assert second == first

    def test_auto_conversations_are_scoped_by_profile(self, store):
        first = conv_store.resolve_conversation_id({}, body=self.BODY, profile="l2")
        conv_store.capture_request(first, self.BODY, reply="hi", profile="l2")
        other = conv_store.resolve_conversation_id({}, body=self.BODY, profile="util")
        assert other != first

    def test_explicit_header_conversation_is_found_by_headerless_continuation(self, store):
        body = {"messages": [{"role": "user", "content": "start"}]}
        conv_store.capture_request("sess-x", body, reply="ok", profile="l2")
        followup = {"messages": body["messages"] + [
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "more"},
        ]}
        assert conv_store.resolve_conversation_id({}, body=followup, profile="l2") == "sess-x"

    def test_resolution_never_raises_on_garbage(self, store):
        assert conv_store.resolve_conversation_id(object(), body=object(), profile="l2") is None


# ── Phase 2: profile-scoped, unambiguous continuation evidence ───────────────


class TestProfileScopedUnambiguousContinuation:
    BODY = {"messages": [{"role": "user", "content": "hello"}]}

    def test_anchor_without_a_profile_does_not_match_a_scoped_request(self, store):
        first = conv_store.resolve_conversation_id({}, body=self.BODY, profile=None)
        conv_store.capture_request(first, self.BODY, reply="hi", profile=None)
        followup = {"messages": self.BODY["messages"] + [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "next"},
        ]}
        # A profile-scoped request must not inherit an unscoped conversation by
        # shared history alone.
        scoped = conv_store.resolve_conversation_id({}, body=followup, profile="l2")
        assert scoped != first

    def test_profile_anchor_does_not_match_an_unscoped_request(self, store):
        conv_store.capture_request("sess-l2", self.BODY, reply="hi", profile="l2")
        followup = {"messages": self.BODY["messages"] + [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "next"},
        ]}
        got = conv_store.resolve_conversation_id({}, body=followup, profile=None)
        assert got != "sess-l2"

    def test_ambiguous_continuation_opens_a_new_conversation(self, store):
        body = {"messages": [{"role": "user", "content": "same opening"}]}
        followup = {"messages": body["messages"] + [
            {"role": "assistant", "content": "same reply"},
            {"role": "user", "content": "next"},
        ]}
        conv_store.capture_request("dup-a", body, reply="same reply", profile="l2")
        conv_store.capture_request("dup-b", body, reply="same reply", profile="l2")
        got = conv_store.resolve_conversation_id({}, body=followup, profile="l2")
        assert got not in {"dup-a", "dup-b"}
        assert got.startswith("auto-")

    def test_stronger_evidence_wins_when_histories_differ(self, store):
        hello = {"messages": [{"role": "user", "content": "hello"}]}
        conv_store.capture_request("better-a", hello, reply="hi", profile="l2")
        conv_store.capture_request("better-b", hello, reply="bye", profile="l2")
        followup = {"messages": hello["messages"] + [
            {"role": "assistant", "content": "hi"},
            {"role": "user", "content": "more"},
        ]}
        assert conv_store.resolve_conversation_id(
            {}, body=followup, profile="l2") == "better-a"
