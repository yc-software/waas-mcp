"""Pure helpers for the recruiting-toolkit additions: read-only policy, time filters,
stage-change derivation, archive verification and the local held-draft store.

Kept free of MCP and HTTP so they can be unit-tested without a WAAS token.
"""

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Read-only mode
# ---------------------------------------------------------------------------

# Tools that change WAAS data or send something to a candidate. draft_send sends;
# draft_discard deletes a held draft, which unattended runs must not do either.
WRITE_TOOLS = frozenset({
    "candidate_status_update",
    "candidate_message_send",
    "candidate_note_create",
    "pipeline_move",
    "candidate_create",
    "job_create",
    "job_update",
    "draft_send",
    "draft_discard",
})

TRUTHY = {"1", "true", "yes", "on"}


def read_only_enabled(env: Optional[dict] = None, argv: Optional[list] = None) -> bool:
    env = os.environ if env is None else env
    argv = argv or []
    return "--read-only" in argv or str(env.get("WAAS_READ_ONLY", "")).strip().lower() in TRUTHY


def read_only_allowlist(env: Optional[dict] = None) -> frozenset:
    """Write tools explicitly re-allowed in read-only mode, e.g. WAAS_READ_ONLY_ALLOW=candidate_note_create."""
    env = os.environ if env is None else env
    raw = env.get("WAAS_READ_ONLY_ALLOW", "")
    names = {n.strip() for n in raw.split(",") if n.strip()}
    unknown = names - WRITE_TOOLS
    if unknown:
        raise ValueError(f"WAAS_READ_ONLY_ALLOW names tools that aren't write tools: {', '.join(sorted(unknown))}")
    return frozenset(names)


def blocked_tools(read_only: bool, allow: Iterable[str]) -> frozenset:
    if not read_only:
        return frozenset()
    return WRITE_TOOLS - set(allow)


def read_only_refusal(name: str) -> dict:
    return {
        "error": "read_only",
        "tool": name,
        "message": (
            f"{name} is disabled: this waas server runs in read-only mode (WAAS_READ_ONLY=1 or --read-only). "
            "Nothing was sent or changed. Hold the action for a live session."
        ),
    }


# ---------------------------------------------------------------------------
# Time handling
# ---------------------------------------------------------------------------


def parse_time(value: Any) -> Optional[datetime]:
    """Parse an ISO 8601 timestamp or date (YYYY-MM-DD) into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z") or text.endswith("z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def require_since(value: Any) -> Optional[datetime]:
    try:
        return parse_time(value)
    except ValueError:
        raise ValueError(f"since must be an ISO 8601 timestamp or YYYY-MM-DD date, got {value!r}")


def filter_since(items: list, since: Optional[datetime], field: str = "created_at") -> list:
    if since is None:
        return list(items)
    out = []
    for item in items:
        ts = parse_time(item.get(field)) if isinstance(item, dict) else None
        if ts is not None and ts > since:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# Stage changes
# ---------------------------------------------------------------------------


def stage_changes_from_pipeline(pipeline: dict, since: Optional[datetime]) -> list:
    """Candidates whose current placement on a job board was entered after `since`.

    The API keeps one placement row per candidate and overwrites it on every move, so
    this sees the latest move only: the stage the candidate is in now and when they
    entered it. Intermediate moves, and archives (archived candidates leave the board),
    are not visible here. The virtual Applied stage is skipped: its timestamp is the
    application time, not a move.
    """
    job = pipeline.get("job") or {}
    changes = []
    for stage in pipeline.get("stages", []):
        if stage.get("id") is None and stage.get("name") == "Applied":
            continue
        for cand in stage.get("candidates", []):
            entered = parse_time(cand.get("entered_at")) if cand.get("entered_at") else None
            if entered is None:
                continue
            if since is not None and entered <= since:
                continue
            changes.append({
                "job_id": job.get("id"),
                "job_title": job.get("title"),
                "short_id": cand.get("short_id"),
                "name": cand.get("name"),
                "stage": stage.get("name"),
                "stage_index": stage.get("stage_index"),
                "entered_at": cand.get("entered_at"),
                "state": cand.get("state"),
                "needs_response": cand.get("needs_response"),
            })
    changes.sort(key=lambda c: c["entered_at"])
    return changes


# ---------------------------------------------------------------------------
# Archive verification
# ---------------------------------------------------------------------------


def archive_mismatch(requested: dict, response: dict) -> Optional[dict]:
    """Return a description of archive fields the API silently dropped, or None."""
    dropped = {}
    for field in ("archive_reason", "archive_comment"):
        want = requested.get(field)
        if want in (None, ""):
            continue
        got = response.get(field)
        if (got or "") != want:
            dropped[field] = {"requested": want, "stored": got}
    return dropped or None


# ---------------------------------------------------------------------------
# Local held drafts
# ---------------------------------------------------------------------------


def drafts_path() -> Path:
    custom = os.getenv("WAAS_DRAFTS_FILE")
    if custom:
        return Path(custom).expanduser()
    return Path.home() / ".yc" / "waas-drafts.json"


class DraftStore:
    """Held WAAS message drafts, stored locally.

    The WAAS API has no server-side draft object (the Bookface inbox keeps drafts in
    browser localStorage), so drafts live in a JSON file next to the WAAS credentials.
    They are not visible in the WAAS UI.
    """

    def __init__(self, path: Optional[Path] = None):
        self.path = path or drafts_path()

    def _load(self) -> list:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text() or "[]")
        return data if isinstance(data, list) else data.get("drafts", [])

    def _save(self, drafts: list) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".waas-drafts-")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(drafts, fh, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except Exception:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def create(self, short_id: str, message: str, label: Optional[str] = None, now: Optional[datetime] = None) -> dict:
        if not short_id or not message or not message.strip():
            raise ValueError("short_id and a non-empty message are required")
        now = now or datetime.now(timezone.utc)
        draft = {
            "id": uuid.uuid4().hex[:12],
            "short_id": short_id,
            "message": message,
            "label": label,
            "created_at": now.isoformat().replace("+00:00", "Z"),
        }
        drafts = self._load()
        drafts.append(draft)
        self._save(drafts)
        return draft

    def list(self, short_id: Optional[str] = None) -> list:
        drafts = self._load()
        if short_id:
            drafts = [d for d in drafts if d.get("short_id") == short_id]
        return drafts

    def get(self, draft_id: str) -> Optional[dict]:
        return next((d for d in self._load() if d.get("id") == draft_id), None)

    def discard(self, draft_id: str) -> Optional[dict]:
        drafts = self._load()
        kept = [d for d in drafts if d.get("id") != draft_id]
        if len(kept) == len(drafts):
            return None
        self._save(kept)
        return next(d for d in drafts if d.get("id") == draft_id)
