"""Tests for the recruiting-toolkit additions. No network: the WAAS client is faked."""

import asyncio
import json
import os
from datetime import datetime, timezone

import pytest
import requests

os.environ.setdefault("WAAS_ACCESS_TOKEN", "test-token")

from src.waas import extras, server  # noqa: E402
from src.waas.auth import login_scopes  # noqa: E402


# ── helpers ──────────────────────────────────────────────────────────────


class FakeWaas:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.authenticated = True
        self.api_host = "https://api.example"

    def _resolve(self, method, endpoint, payload):
        self.calls.append((method, endpoint, payload))
        handler = self.routes.get((method, endpoint))
        if handler is None:
            resp = requests.Response()
            resp.status_code = 404
            resp._content = b'{"error":"not_found"}'
            raise requests.exceptions.HTTPError("404 Not Found", response=resp)
        return handler(payload) if callable(handler) else handler

    def get(self, endpoint, params=None):
        return self._resolve("GET", endpoint, params)

    def post(self, endpoint, data=None):
        return self._resolve("POST", endpoint, data)

    def put(self, endpoint, data=None):
        return self._resolve("PUT", endpoint, data)


def call(name, args):
    out = asyncio.run(server.handle_call_tool(name, args))
    text = out[0].text
    body = text.split("\n\n⚠️")[0]
    try:
        return json.loads(body)
    except ValueError:
        return text


@pytest.fixture
def fake(monkeypatch):
    def install(routes):
        f = FakeWaas(routes)
        monkeypatch.setattr(server, "waas", f)
        return f
    return install


@pytest.fixture(autouse=True)
def drafts_file(tmp_path, monkeypatch):
    monkeypatch.setenv("WAAS_DRAFTS_FILE", str(tmp_path / "drafts.json"))
    monkeypatch.setattr(server, "BLOCKED_TOOLS", frozenset())


# ── read-only mode ───────────────────────────────────────────────────────


def test_read_only_flag_and_env():
    assert extras.read_only_enabled(env={}, argv=["--read-only"])
    assert extras.read_only_enabled(env={"WAAS_READ_ONLY": "1"}, argv=[])
    assert not extras.read_only_enabled(env={"WAAS_READ_ONLY": "0"}, argv=[])


def test_read_only_allowlist_rejects_unknown_names():
    assert extras.read_only_allowlist({"WAAS_READ_ONLY_ALLOW": "candidate_note_create"}) == {"candidate_note_create"}
    with pytest.raises(ValueError):
        extras.read_only_allowlist({"WAAS_READ_ONLY_ALLOW": "candidate_show"})


def test_read_only_hides_and_refuses_write_tools(fake, monkeypatch):
    f = fake({})
    blocked = extras.blocked_tools(True, {"candidate_note_create"})
    monkeypatch.setattr(server, "BLOCKED_TOOLS", blocked)
    listed = {t.name for t in asyncio.run(server.handle_list_tools())}
    for name in ("candidate_message_send", "candidate_status_update", "pipeline_move", "draft_send", "draft_discard"):
        assert name not in listed
        assert call(name, {"short_id": "x"})["error"] == "read_only"
    assert "candidate_note_create" in listed and "draft_create" in listed and "pipeline_show" in listed
    assert f.calls == []


def test_every_write_tool_is_a_real_tool():
    names = {t.name for t in server.TOOLS}
    assert extras.WRITE_TOOLS <= names


def test_read_only_login_scopes():
    assert all(s.endswith(":read") for s in login_scopes(read_only=True))
    assert "waas:notes:manage" in login_scopes(read_only=True, allow_notes=True)
    assert "waas:messages:manage" in login_scopes()


# ── notes ────────────────────────────────────────────────────────────────

NOTES = {"items": [
    {"id": 1, "author": "A", "note": "old", "score": None, "created_at": "2026-12-01T10:00:00Z"},
    {"id": 2, "author": "A", "note": "new", "score": None, "created_at": "2026-12-10T10:00:00Z"},
]}


def test_notes_list_since(fake):
    fake({("GET", "/v1/candidates/abc/notes"): NOTES})
    assert [n["id"] for n in call("candidate_notes_list", {"short_id": "abc", "since": "2026-12-05"})["items"]] == [2]
    assert len(call("candidate_notes_list", {"short_id": "abc"})["items"]) == 2


def test_notes_list_bad_since(fake):
    fake({("GET", "/v1/candidates/abc/notes"): NOTES})
    assert "since must be" in call("candidate_notes_list", {"short_id": "abc", "since": "last tuesday"})


def test_note_create_returns_id_and_verifies(fake):
    stored = {"items": list(NOTES["items"])}

    def post(body):
        note = {"id": 3, "author": "R", "note": body["note"], "score": body.get("score"), "created_at": "2026-12-11T10:00:00Z"}
        stored["items"].append(note)
        return note

    f = fake({("POST", "/v1/candidates/abc/notes"): post, ("GET", "/v1/candidates/abc/notes"): lambda _: stored})
    out = call("candidate_note_create", {"short_id": "abc", "note": "2026-12-11: drafted screen invite", "score": 3})
    assert out["note_id"] == 3 and out["verified"] is True
    assert f.calls[0] == ("POST", "/v1/candidates/abc/notes", {"note": "2026-12-11: drafted screen invite", "score": 3})


def test_note_create_flags_unverified(fake):
    fake({("POST", "/v1/candidates/abc/notes"): {"id": 9, "note": "x"}, ("GET", "/v1/candidates/abc/notes"): NOTES})
    out = call("candidate_note_create", {"short_id": "abc", "note": "x"})
    assert out["verified"] is False and out["error"] == "note_not_verified"


# ── archive verification ─────────────────────────────────────────────────


def test_archive_details_saved(fake):
    ok = {"state": "archived", "archive_reason": "not_qualified", "archive_comment": "no frontend"}
    fake({("GET", "/v1/candidates/abc/status"): {"state": "reviewing"}, ("PUT", "/v1/candidates/abc/status"): ok})
    out = call("candidate_status_update", {"short_id": "abc", "state": "archived", "archive_reason": "not_qualified", "archive_comment": "no frontend"})
    assert out == ok


def test_archive_details_dropped_when_already_archived(fake):
    fake({
        ("GET", "/v1/candidates/abc/status"): {"state": "archived", "archive_reason": None},
        ("PUT", "/v1/candidates/abc/status"): {"state": "archived", "archive_reason": None, "archive_comment": None},
    })
    out = call("candidate_status_update", {"short_id": "abc", "state": "archived", "archive_reason": "team_fit"})
    assert out["error"] == "archive_details_dropped"
    assert out["dropped"] == {"archive_reason": {"requested": "team_fit", "stored": None}}
    assert "already archived" in out["message"]


def test_status_update_without_archive_skips_preread(fake):
    f = fake({("PUT", "/v1/candidates/abc/status"): {"state": "screen", "pipeline_stage": "Screen"}})
    call("candidate_status_update", {"short_id": "abc", "state": "screen", "pipeline_stage": "Screen"})
    assert [c[0] for c in f.calls] == ["PUT"]


# ── stage changes ────────────────────────────────────────────────────────

PIPELINE = {
    "job": {"id": 7, "title": "Product Engineer"},
    "stages": [
        {"id": None, "name": "Applied", "stage_index": -1, "candidates": [
            {"short_id": "app", "name": "Applicant", "entered_at": "2026-12-10T00:00:00Z", "state": "reviewing"}]},
        {"id": 1, "name": "In Review", "stage_index": 0, "candidates": [
            {"short_id": "old", "name": "Old", "entered_at": "2026-11-01T00:00:00Z", "state": "reviewing"}]},
        {"id": 2, "name": "Screen", "stage_index": 2, "candidates": [
            {"short_id": "new", "name": "New", "entered_at": "2026-12-10T12:00:00Z", "state": "screen"}]},
    ],
}


def test_stage_changes_from_pipeline_skips_applied_and_old():
    since = datetime(2026, 12, 9, tzinfo=timezone.utc)
    changes = extras.stage_changes_from_pipeline(PIPELINE, since)
    assert [(c["short_id"], c["stage"], c["job_id"]) for c in changes] == [("new", "Screen", 7)]


def test_stage_changes_all_jobs(fake):
    f = fake({
        ("GET", "/v1/jobs"): {"items": [{"id": 7, "state": "visible"}, {"id": 8, "state": "hidden"}]},
        ("GET", "/v1/jobs/7/pipeline"): PIPELINE,
        ("GET", "/v1/jobs/8/pipeline"): {"job": {"id": 8, "title": "Hidden"}, "stages": []},
    })
    out = call("stage_changes", {"since": "2026-12-09T00:00:00Z"})
    assert out["jobs_scanned"] == 2 and [c["short_id"] for c in out["changes"]] == ["new"]
    out = call("stage_changes", {"since": "2026-12-09", "include_hidden_jobs": False})
    assert out["jobs_scanned"] == 1


# ── candidate lookups ────────────────────────────────────────────────────


def test_candidate_batch_fills_private_candidates_and_reports_missing(fake):
    fake({
        ("GET", "/v1/candidates"): {"items": [{"short_id": "pub"}], "next_cursor": None},
        ("GET", "/v1/candidates/priv"): {"short_id": "priv", "name": "Private"},
    })
    out = call("candidate_batch", {"short_ids": "pub, priv,gone"})
    assert [c["short_id"] for c in out["items"]] == ["pub", "priv"]
    assert out["unavailable"] == ["gone"]


def test_candidate_not_found_explains(fake):
    fake({})
    text = call("candidate_show", {"short_id": "gone"})
    assert "404" in text and "backend fix" in text


# ── drafts ───────────────────────────────────────────────────────────────


def test_draft_lifecycle_and_send(fake):
    thread = {"items": []}

    def send(body):
        msg = {"id": 55, "message": body["message"], "from_candidate": False}
        thread["items"].append(msg)
        return msg

    f = fake({("POST", "/v1/candidates/abc/messages"): send, ("GET", "/v1/candidates/abc/messages"): lambda _: thread})
    d1 = call("draft_create", {"short_id": "abc", "message": "Hi there", "label": "pkg 3"})["draft"]
    d2 = call("draft_create", {"short_id": "xyz", "message": "Other"})["draft"]
    assert [d["id"] for d in call("draft_list", {"short_id": "abc"})["items"]] == [d1["id"]]
    assert f.calls == []  # drafting never touches WAAS

    assert call("draft_discard", {"draft_id": d2["id"]})["discarded"]["id"] == d2["id"]
    out = call("draft_send", {"draft_id": d1["id"], "message": "Hi there, edited"})
    assert out["sent"] and out["verified_in_thread"]
    assert f.calls[0] == ("POST", "/v1/candidates/abc/messages", {"message": "Hi there, edited"})
    assert call("draft_list", {})["items"] == []
    assert call("draft_send", {"draft_id": d1["id"]})["error"] == "draft_not_found"


def test_draft_kept_when_send_fails(fake):
    fake({})
    d = call("draft_create", {"short_id": "abc", "message": "Hi"})["draft"]
    assert "404" in call("draft_send", {"draft_id": d["id"]})
    assert len(call("draft_list", {})["items"]) == 1
