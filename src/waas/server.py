import asyncio
import json
import os
import sys
from typing import Any, Optional
from dotenv import load_dotenv
import requests

import mcp.types as types
from mcp.server import Server, NotificationOptions
from mcp.server.models import InitializationOptions
import mcp.server.stdio

from .auth import (
    load_credentials,
    save_credentials,
    is_expired,
    refresh_access_token,
)
from .config import get_client_id, get_token_host, get_api_host, get_host_header
from . import extras
from .extras import DraftStore


class WaasClient:
    """Handles WAAS API operations using OAuth2 Bearer tokens."""

    def __init__(self):
        self.api_host: str = ""
        self.access_token: str = ""
        self.refresh_token: str = ""
        self.client_id: str = ""
        self.client_secret: str = ""
        self.token_host: str = ""
        self.host_header: str = ""
        self.authenticated: bool = False

    def connect(self) -> bool:
        try:
            self.api_host = get_api_host()
            self.host_header = get_host_header()
            self.client_id = get_client_id()
            self.client_secret = os.getenv("WAAS_CLIENT_SECRET", "")
            self.token_host = get_token_host()

            # Priority: env vars > stored credentials
            env_token = os.getenv("WAAS_ACCESS_TOKEN", "")
            env_refresh = os.getenv("WAAS_REFRESH_TOKEN", "")

            if env_token:
                self.access_token = env_token
                self.refresh_token = env_refresh
                self.authenticated = True
                return True

            stored = load_credentials()
            if stored:
                self.access_token = stored.get("access_token", "")
                self.refresh_token = stored.get("refresh_token", "")
                self.client_id = self.client_id or stored.get("client_id", "")

                if is_expired(stored):
                    print("Stored token expired, refreshing...", flush=True)
                    if self._try_refresh():
                        self.authenticated = True
                        return True
                    print("Refresh failed. Run 'waas login' to re-authenticate.", flush=True)
                    return False
                else:
                    self.authenticated = True
                    return True

            print("Not authenticated. Run 'waas login' to get started.", flush=True)
            return False
        except Exception as e:
            print(f"WAAS connection failed: {str(e)}", flush=True)
            return False

    def _headers(self) -> dict:
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        if self.host_header:
            headers["Host"] = self.host_header
        return headers

    def _try_refresh(self) -> bool:
        if not self.refresh_token or not self.client_id:
            return False
        try:
            data = refresh_access_token(
                self.token_host, self.client_id, self.refresh_token, self.client_secret
            )
            self.access_token = data["access_token"]
            if data.get("refresh_token"):
                self.refresh_token = data["refresh_token"]
            # Persist refreshed tokens
            data["client_id"] = self.client_id
            save_credentials(data)
            return True
        except Exception:
            return False

    def get(self, endpoint: str, params: Optional[dict] = None) -> dict:
        url = f"{self.api_host}{endpoint}"
        resp = requests.get(url, headers=self._headers(), params=params)
        if resp.status_code == 401 and self._try_refresh():
            resp = requests.get(url, headers=self._headers(), params=params)
        resp.raise_for_status()
        return resp.json()

    def post(self, endpoint: str, data: Optional[dict] = None) -> dict:
        url = f"{self.api_host}{endpoint}"
        resp = requests.post(url, headers=self._headers(), json=data or {})
        if resp.status_code == 401 and self._try_refresh():
            resp = requests.post(url, headers=self._headers(), json=data or {})
        resp.raise_for_status()
        if resp.status_code == 204 or not resp.content:
            return {"status": "ok"}
        return resp.json()

    def post_multipart(self, endpoint: str, fields: dict, files: Optional[dict] = None) -> dict:
        url = f"{self.api_host}{endpoint}"
        headers = {"Authorization": f"Bearer {self.access_token}"}
        if self.host_header:
            headers["Host"] = self.host_header
        resp = requests.post(url, headers=headers, data=fields, files=files or {})
        if resp.status_code == 401 and self._try_refresh():
            headers["Authorization"] = f"Bearer {self.access_token}"
            resp = requests.post(url, headers=headers, data=fields, files=files or {})
        resp.raise_for_status()
        return resp.json()

    def put(self, endpoint: str, data: Optional[dict] = None) -> dict:
        url = f"{self.api_host}{endpoint}"
        resp = requests.put(url, headers=self._headers(), json=data or {})
        if resp.status_code == 401 and self._try_refresh():
            resp = requests.put(url, headers=self._headers(), json=data or {})
        resp.raise_for_status()
        if resp.status_code == 204 or not resp.content:
            return {"status": "ok"}
        return resp.json()


# ---------------------------------------------------------------------------
# Server setup
# ---------------------------------------------------------------------------
server = Server("waas-mcp")
load_dotenv()

waas = WaasClient()
if not waas.connect():
    print("Failed to initialize WAAS connection", flush=True)

# Read-only mode: write tools are hidden from the tool list and refused if called anyway.
READ_ONLY = extras.read_only_enabled(argv=sys.argv[1:])
BLOCKED_TOOLS = extras.blocked_tools(READ_ONLY, extras.read_only_allowlist() if READ_ONLY else ())


# ---------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------

# Shared editable job-posting fields for job_create / job_update. The enum values
# mirror the app constants (JobsProfile::ROLES / *_TYPES / SCHOOL_YEAR_MINIMUMS and
# JobsCompanyJob::PAY_PERIODS / CURRENCIES / STATES) as of 2026-08-22. If they drift,
# re-dump: rails runner "puts JobsProfile::ROLES.to_json".
JOB_FIELD_PROPERTIES = {
    "title": {"type": "string", "description": "Job title. Must not contain an email address."},
    "description": {"type": "string", "description": "Job description. Must not contain an email address."},
    "state": {"type": "string", "enum": ["hidden", "visible"], "description": "hidden = draft (create default); visible = published to the public board."},
    "role": {"type": "string", "enum": ["eng", "design", "product", "science", "sales", "marketing", "support", "operations", "recruiting", "finance", "legal"]},
    "job_type": {"type": "string", "enum": ["fulltime", "cofounder", "intern", "contract"]},
    "eng_type": {"type": "array", "items": {"type": "string", "enum": ["android", "be", "data_sci", "devops", "embedded", "eng_mgmt", "fe", "fs", "ios", "ml", "qa", "robotics", "hw", "electrical", "mechanical", "bio", "chemical"]}, "description": "Engineering subtype(s). Required when role='eng'."},
    "design_type": {"type": "array", "items": {"type": "string", "enum": ["web", "mobile", "product", "ui_ux", "user_research", "brand_graphic", "illustration", "animation", "hardware", "ar_vr", "design_mgmt"]}, "description": "Design subtype(s). Required when role='design'."},
    "science_type": {"type": "array", "items": {"type": "string", "enum": ["bio", "biotech", "chem", "genetics", "health", "immuno", "lab", "onc", "pharma", "process", "research"]}, "description": "Science subtype(s). Required when role='science'."},
    "recruiting_type": {"type": "array", "items": {"type": "string", "enum": ["sourcer", "recruiter", "coordinator", "lead", "operations", "fullcycle", "manager"]}, "description": "Recruiting subtype(s). Required when role='recruiting'."},
    "min_experience": {"type": "integer", "description": "Minimum years of experience. Non-intern roles (UI offers 0, 1, 3, 6, 11; any non-negative integer works)."},
    "min_school_year": {"type": "string", "enum": ["any", "freshman", "sophomore", "junior", "senior"], "description": "Minimum school year. Interns only (job_type='intern')."},
    "remote": {"type": "string", "enum": ["yes", "no", "only"], "description": "yes = remote allowed; no = in-person (REQUIRES locations); only = remote only."},
    "us_work_authorization_required": {"type": "boolean", "description": "true = candidate must already be authorized to work in the US (no sponsorship); false = not required / sponsorship OK."},
    "locations": {"type": "array", "items": {"type": "string"}, "description": "Free-text office locations, e.g. 'San Francisco, CA, USA'. Required when remote='no'."},
    "salary_min": {"type": "integer", "description": "Minimum salary (integer, in `currency`)."},
    "salary_max": {"type": "integer", "description": "Maximum salary."},
    "equity_min": {"type": "number", "description": "Minimum equity as a percent, 0-100 (e.g. 0.5 means 0.5%)."},
    "equity_max": {"type": "number", "description": "Maximum equity percent."},
    "pay_period": {"type": "string", "enum": ["year", "month", "hour"], "description": "Salary period. Default 'year'."},
    "currency": {"type": "string", "enum": ["USD", "CAD", "INR", "EUR", "GBP"]},
    "interview_process": {"type": "string", "description": "Free-text description of the interview process."},
    "time_to_hire": {"type": "integer", "description": "Typical days from first contact to offer."},
    "skills": {"type": "array", "items": {"type": "string"}, "description": "Free-text skill names, resolved per-role and case-insensitively; names that don't match a skill for the role are dropped."},
}

TOOLS = [
    # ── Applicants (company-scoped) ────────────────────────────────────
    types.Tool(
        name="applicant_list",
        description=(
            "List candidates who applied to your company's jobs on WAAS. "
            "Returns name, email, role, experience, location, work auth, positions, "
            "educations, applied_jobs, state, messaging timestamps. "
            "Ordered by applied_at descending (newest first). "
            "Use compact=true for triage — returns ~60% smaller payloads by trimming "
            "positions to top 2, educations to top 1, truncating looking_for, and "
            "dropping fields not needed for first-pass scanning."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": ["reviewing", "shortlisted", "screen", "interviewing", "offer", "archived"],
                    "description": "Filter by pipeline state. Default: excludes archived/spam.",
                },
                "needs_response": {
                    "type": "boolean",
                    "description": "Only applicants the company hasn't messaged (company_messaged_at is null).",
                },
                "job_id": {
                    "type": "integer",
                    "description": "Filter to applicants for a specific job. Discover job IDs from the applied_jobs array in results.",
                },
                "since": {
                    "type": "string",
                    "description": "ISO 8601 timestamp — only applicants who applied after this date.",
                },
                "cursor": {
                    "type": "string",
                    "description": "Pagination cursor from a previous response's next_cursor. Omit for the first page.",
                },
                "compact": {
                    "type": "boolean",
                    "description": "Return slim payloads for triage. Trims positions to top 2, educations to top 1, truncates looking_for to 200 chars, drops email/remote/github_url/last_active_at/role_type. ~60% smaller.",
                },
            },
        },
    ),

    # ── Candidates (any active profile) ────────────────────────────────
    types.Tool(
        name="candidate_show",
        description="Get a single WAAS candidate profile by short_id. Returns full profile with positions, educations, work auth.",
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id (from profile URL or applicant_list)."},
            },
            "required": ["short_id"],
        },
    ),
    types.Tool(
        name="candidate_batch",
        description="Look up multiple WAAS candidates by short_ids in one call (max 25).",
        inputSchema={
            "type": "object",
            "properties": {
                "short_ids": {"type": "string", "description": "Comma-separated short_ids (max 25)."},
            },
            "required": ["short_ids"],
        },
    ),

    # ── Candidate Status ───────────────────────────────────────────────
    types.Tool(
        name="candidate_status_show",
        description="Get pipeline status for a candidate — state, pipeline_stage, archive_reason, messaging timestamps.",
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
            },
            "required": ["short_id"],
        },
    ),
    types.Tool(
        name="candidate_status_update",
        description=(
            "Update a candidate's pipeline state. This is a WRITE operation. "
            "Valid states: reviewing, shortlisted, screen, interviewing, offer, archived. "
            "When archiving, provide archive_reason. The response is read back: if the API stored a "
            "different archive_reason/archive_comment than requested (it ignores them when the candidate "
            "is already archived), the tool returns an archive_details_dropped error instead of success."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
                "state": {
                    "type": "string",
                    "enum": ["reviewing", "shortlisted", "screen", "interviewing", "offer", "archived"],
                    "description": "New state.",
                },
                "archive_reason": {
                    "type": "string",
                    "enum": ["not_qualified", "team_fit", "might_consider_later", "turned_down_offer", "hired", "other"],
                    "description": "Required when state is 'archived'.",
                },
                "archive_comment": {"type": "string", "description": "Optional comment when archiving."},
                "pipeline_stage": {"type": "string", "description": "Pipeline stage name to move to."},
            },
            "required": ["short_id"],
        },
    ),

    # ── Messages ───────────────────────────────────────────────────────
    types.Tool(
        name="candidate_messages_list",
        description="List all messages between the company and a candidate.",
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
            },
            "required": ["short_id"],
        },
    ),
    types.Tool(
        name="candidate_message_send",
        description="Send a message to a candidate via WAAS. This is a WRITE operation.",
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
                "message": {"type": "string", "description": "Message text to send."},
            },
            "required": ["short_id", "message"],
        },
    ),

    # ── Notes ──────────────────────────────────────────────────────────
    types.Tool(
        name="candidate_notes_list",
        description=(
            "List internal notes on a candidate, oldest first. Each note has id, author, note, score, created_at. "
            "Pass since= to return only notes created after a timestamp."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
                "since": {"type": "string", "description": "ISO 8601 timestamp or YYYY-MM-DD (UTC). Only notes created after this."},
            },
            "required": ["short_id"],
        },
    ),
    types.Tool(
        name="candidate_note_create",
        description=(
            "Add an internal note to a candidate. This is a WRITE operation. Returns note_id and reads the "
            "notes back to confirm the note is stored (verified=true)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
                "note": {"type": "string", "description": "Note text."},
                "score": {"type": "integer", "minimum": 1, "maximum": 4, "description": "Optional verdict: 1 strong no, 2 no, 3 yes, 4 strong yes."},
            },
            "required": ["short_id", "note"],
        },
    ),

    # ── Held drafts (local) ────────────────────────────────────────────
    types.Tool(
        name="draft_create",
        description=(
            "Hold a WAAS message to a candidate as a draft without sending it. Returns a draft id. "
            "Drafts are stored locally (~/.yc/waas-drafts.json, or WAAS_DRAFTS_FILE), not in WAAS: the WAAS "
            "API has no draft object and they don't appear in the WAAS inbox. Allowed in read-only mode."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Candidate short_id."},
                "message": {"type": "string", "description": "Message text to hold."},
                "label": {"type": "string", "description": "Optional label, e.g. a package number or purpose."},
            },
            "required": ["short_id", "message"],
        },
    ),
    types.Tool(
        name="draft_list",
        description="List held WAAS message drafts, optionally for one candidate.",
        inputSchema={
            "type": "object",
            "properties": {
                "short_id": {"type": "string", "description": "Only drafts for this candidate."},
            },
        },
    ),
    types.Tool(
        name="draft_discard",
        description="Delete a held WAAS message draft without sending it. WRITE operation (refused in read-only mode).",
        inputSchema={
            "type": "object",
            "properties": {"draft_id": {"type": "string", "description": "Draft id from draft_create or draft_list."}},
            "required": ["draft_id"],
        },
    ),
    types.Tool(
        name="draft_send",
        description=(
            "Send a held draft to the candidate via WAAS, confirm it appears in the candidate's message thread, "
            "then remove the draft. WRITE operation (refused in read-only mode). Pass message to send edited text."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "draft_id": {"type": "string", "description": "Draft id from draft_create or draft_list."},
                "message": {"type": "string", "description": "Optional replacement text to send instead of the held text."},
            },
            "required": ["draft_id"],
        },
    ),

    # ── Pipeline ──────────────────────────────────────────────────────
    types.Tool(
        name="job_list",
        description=(
            "List your company's jobs on WAAS with their pipeline stages. "
            "Returns job id, title, state, and the ordered pipeline stages for each job."
        ),
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
    types.Tool(
        name="pipeline_show",
        description=(
            "Show the full pipeline board for a job — all stages with their candidates. "
            "Each stage lists candidates with short_id, name, entered_at, state, and needs_response flag."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "description": "Job ID (from job_list)"},
            },
            "required": ["job_id"],
        },
    ),
    types.Tool(
        name="stage_changes",
        description=(
            "Candidates who entered their current pipeline stage after `since`, across all your jobs or one job. "
            "Each entry: job_id, job_title, short_id, name, stage, entered_at, state. Built from the pipeline "
            "boards' entered_at, so it shows only each candidate's latest move: not the stage they came from, "
            "not intermediate moves, and not archives (archived candidates leave the board). Re-placing a "
            "candidate in the same stage also counts. Compare with a stored snapshot if you need the from-stage."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "ISO 8601 timestamp or YYYY-MM-DD (UTC)."},
                "job_id": {"type": "integer", "description": "Limit to one job. Default: every non-deleted job."},
                "include_hidden_jobs": {"type": "boolean", "description": "Also scan unpublished (hidden) jobs. Default true."},
            },
            "required": ["since"],
        },
    ),
    types.Tool(
        name="pipeline_move",
        description=(
            "Move one or more candidates to a pipeline stage for a job. "
            "This is a WRITE operation. Use job_list to discover valid stage names."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "job_id": {"type": "integer", "description": "Job ID (from job_list)"},
                "short_ids": {"type": "array", "items": {"type": "string"}, "description": "Candidate short_ids to move."},
                "stage_name": {"type": "string", "description": "Target pipeline stage name (e.g. 'Screen', 'Interview'). Use job_list to see valid stage names."},
            },
            "required": ["job_id", "short_ids", "stage_name"],
        },
    ),

    # ── Job postings (create / edit) ──────────────────────────────────
    types.Tool(
        name="job_show",
        description=(
            "Get one WAAS job posting by id — full editable detail (title, description, role, "
            "role_type, job_type, remote, us_work_authorization_required, comp, equity, skills, "
            "locations, etc.). Read this before job_update to see current values."
        ),
        inputSchema={
            "type": "object",
            "properties": {"job_id": {"type": "integer", "description": "Job ID (from job_list)."}},
            "required": ["job_id"],
        },
    ),
    types.Tool(
        name="job_create",
        description=(
            "Create a WAAS job posting. WRITE operation. Requires the waas:jobs:manage scope.\n"
            "Defaults to state='hidden' (draft) — set state='visible' to publish to the public board.\n"
            "A posting must be COMPLETE to save: title, description, role, the role's subtype, job_type, "
            "remote, us_work_authorization_required, seniority, and (for in-person roles) a location.\n"
            "- SUBTYPE depends on role: eng -> eng_type, design -> design_type, science -> science_type, "
            "recruiting -> recruiting_type (each required, >=1 value). The other roles "
            "(product, sales, marketing, support, operations, finance, legal) take NO subtype.\n"
            "- SENIORITY: min_experience (integer years) for non-intern job_types, OR min_school_year "
            "for job_type='intern'.\n"
            "- remote='no' (in-person) REQUIRES >=1 locations.\n"
            "- skills are free-text names resolved per-role; unmatched names are silently dropped — "
            "check the echoed 'skills' in the response to confirm what resolved."
        ),
        inputSchema={
            "type": "object",
            "properties": JOB_FIELD_PROPERTIES,
            "required": ["title", "description", "role", "job_type", "remote", "us_work_authorization_required"],
        },
    ),
    types.Tool(
        name="job_update",
        description=(
            "Edit an existing WAAS job posting. WRITE operation. Requires the waas:jobs:manage scope. "
            "Partial update — send only the fields you want to change. Same field rules as job_create. "
            "Set state='visible' to publish or 'hidden' to unpublish. Changing role re-scopes skills to "
            "the new role. Read job_show first to see current values."
        ),
        inputSchema={
            "type": "object",
            "properties": {"job_id": {"type": "integer", "description": "Job ID to edit (from job_list)."}, **JOB_FIELD_PROPERTIES},
            "required": ["job_id"],
        },
    ),

    # ── Candidate Upload ──────────────────────────────────────────────
    types.Tool(
        name="candidate_create",
        description=(
            "Add a new candidate to a job's pipeline with an optional resume. "
            "The candidate will only be visible to your company. "
            "This is a WRITE operation."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "first_name": {"type": "string", "description": "Candidate's first name."},
                "last_name": {"type": "string", "description": "Candidate's last name."},
                "email": {"type": "string", "description": "Candidate's email address."},
                "job_id": {"type": "integer", "description": "Job ID to add the candidate to (from job_list)."},
                "linkedin": {"type": "string", "description": "LinkedIn profile URL (optional)."},
                "stage_name": {"type": "string", "description": "Pipeline stage name (optional, defaults to first stage). Use job_list to see valid stage names."},
                "resume_path": {"type": "string", "description": "Local file path to a resume (PDF/DOC/DOCX) to upload (optional)."},
            },
            "required": ["first_name", "last_name", "email", "job_id"],
        },
    ),

    # ── Health Check ───────────────────────────────────────────────────
    types.Tool(
        name="health_check",
        description="Check if the WAAS API connection is healthy. Returns ok/expired/error.",
        inputSchema={
            "type": "object",
            "properties": {},
        },
    ),
]

# Route tool calls to endpoints
TOOL_ROUTES = {
    "applicant_list":           ("GET",  "/v1/applicants"),
    "candidate_show":           ("GET",  "/v1/candidates/{short_id}"),
    "candidate_batch":          ("GET",  "/v1/candidates"),
    "candidate_status_show":    ("GET",  "/v1/candidates/{short_id}/status"),
    "candidate_status_update":  ("PUT",  "/v1/candidates/{short_id}/status"),
    "candidate_messages_list":  ("GET",  "/v1/candidates/{short_id}/messages"),
    "candidate_message_send":   ("POST", "/v1/candidates/{short_id}/messages"),
    "candidate_notes_list":     ("GET",  "/v1/candidates/{short_id}/notes"),
    "candidate_note_create":    ("POST", "/v1/candidates/{short_id}/notes"),
    "job_list":                 ("GET",  "/v1/jobs"),
    "job_show":                 ("GET",  "/v1/jobs/{job_id}"),
    "job_create":               ("POST", "/v1/jobs"),
    "job_update":               ("PUT",  "/v1/jobs/{job_id}"),
    "pipeline_show":            ("GET",  "/v1/jobs/{job_id}/pipeline"),
    "pipeline_move":            ("POST", "/v1/jobs/{job_id}/pipeline/move"),
}

WRITE_TOOLS = extras.WRITE_TOOLS

NOT_FOUND_HINT = (
    "WAAS returns 404 for some candidates that are on your pipeline board: profiles that are no longer "
    "active (deactivated or hidden by the candidate) or are shadowbanned fail the candidate lookup that "
    "show, status, messages and notes all share. This needs a backend fix; until then, use the candidate's "
    "pipeline_show entry and WAAS web UI."
)


def _compact_applicant(item: dict) -> dict:
    """Trim an applicant item to triage-relevant fields only."""
    c = item.get("candidate", {})
    positions = c.get("positions", [])
    educations = c.get("educations", [])
    looking_for = c.get("looking_for") or ""
    if len(looking_for) > 200:
        looking_for = looking_for[:200] + "..."

    return {
        "candidate": {
            "short_id": c.get("short_id"),
            "name": c.get("name"),
            "location": c.get("location"),
            "role": c.get("role"),
            "experience": c.get("experience"),
            "us_authorized": c.get("us_authorized"),
            "us_visa_sponsorship": c.get("us_visa_sponsorship"),
            "short_phrase": c.get("short_phrase"),
            "looking_for": looking_for,
            "linkedin_url": c.get("linkedin_url"),
            "profile_url": c.get("profile_url"),
            "positions": [
                {"title": p.get("title"), "company": p.get("company"), "current": p.get("is_current", False)}
                for p in positions[:2]
            ],
            "educations": [
                {"school": e.get("school"), "degree": e.get("degree"), "field": e.get("field_of_study")}
                for e in educations[:1]
            ],
        },
        "state": item.get("state"),
        "applied_at": item.get("applied_at"),
        "applied_jobs": item.get("applied_jobs"),
        "company_messaged_at": item.get("company_messaged_at"),
    }


def _compact_response(response: dict) -> dict:
    """Apply compact transformation to an applicant_list response."""
    items = response.get("items", [])
    return {
        "items": [_compact_applicant(item) for item in items],
        "next_cursor": response.get("next_cursor"),
    }


@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [t for t in TOOLS if t.name not in BLOCKED_TOOLS]


def _text(payload: Any) -> list[types.TextContent]:
    text = payload if isinstance(payload, str) else json.dumps(payload, indent=2)
    return [types.TextContent(type="text", text=text)]


def _http_error_text(endpoint: str, e: requests.exceptions.HTTPError) -> str:
    body = ""
    status = None
    if e.response is not None:
        status = e.response.status_code
        try:
            body = e.response.text
        except Exception:
            pass
    text = f"WAAS API error on {endpoint}: {e}\n{body}"
    if status == 404 and "/v1/candidates/" in endpoint:
        text += "\n\n" + NOT_FOUND_HINT
    return text


def _items(response: Any) -> list:
    if isinstance(response, list):
        return response
    if isinstance(response, dict):
        return response.get("items", [])
    return []


# ---------------------------------------------------------------------------
# Custom handlers (tools that do more than one API call or none)
# ---------------------------------------------------------------------------


def _notes_list(args: dict) -> Any:
    since = extras.require_since(args.get("since"))
    response = waas.get(f"/v1/candidates/{args['short_id']}/notes")
    items = _items(response)
    if since is None:
        return response
    return {"items": extras.filter_since(items, since), "since": since.isoformat().replace("+00:00", "Z")}


def _note_create(args: dict) -> Any:
    short_id = args["short_id"]
    body = {"note": args["note"]}
    if args.get("score") is not None:
        body["score"] = args["score"]
    created = waas.post(f"/v1/candidates/{short_id}/notes", data=body)
    note_id = created.get("id") if isinstance(created, dict) else None
    stored = [n for n in _items(waas.get(f"/v1/candidates/{short_id}/notes")) if note_id is not None and n.get("id") == note_id]
    verified = bool(stored) and (stored[0].get("note") or "") == args["note"]
    result = {"note_id": note_id, "verified": verified, "note": stored[0] if stored else created}
    if not verified:
        result["error"] = "note_not_verified"
        result["message"] = "The note was posted but reading the notes back did not find it with the same text. Check before retrying, to avoid a duplicate."
    return result


def _status_update(args: dict) -> Any:
    short_id = args.pop("short_id")
    endpoint = f"/v1/candidates/{short_id}/status"
    wants_archive_details = any(args.get(f) for f in ("archive_reason", "archive_comment"))
    before = waas.get(endpoint) if wants_archive_details else None
    response = waas.put(endpoint, data=args)
    dropped = extras.archive_mismatch(args, response if isinstance(response, dict) else {})
    if dropped:
        was_archived = isinstance(before, dict) and before.get("state") == "archived"
        cause = (
            "The candidate was already archived, and WAAS skips the whole update (reason and comment included) "
            "when the state doesn't change." if was_archived else
            "WAAS did not store them."
        )
        return {
            "error": "archive_details_dropped",
            "message": f"Status update returned, but the archive details were not saved. {cause} "
                       "Record the reason in a candidate note (candidate_note_create) instead.",
            "dropped": dropped,
            "status": response,
        }
    return response


def _stage_changes(args: dict) -> Any:
    since = extras.require_since(args.get("since"))
    if since is None:
        raise ValueError("since is required")
    if args.get("job_id"):
        job_ids = [args["job_id"]]
    else:
        include_hidden = args.get("include_hidden_jobs", True)
        jobs = _items(waas.get("/v1/jobs"))
        job_ids = [j["id"] for j in jobs if include_hidden or j.get("state") != "hidden"]
    changes, errors = [], []
    for job_id in job_ids:
        try:
            changes.extend(extras.stage_changes_from_pipeline(waas.get(f"/v1/jobs/{job_id}/pipeline"), since))
        except requests.exceptions.HTTPError as e:
            errors.append({"job_id": job_id, "error": str(e)})
    changes.sort(key=lambda c: c["entered_at"])
    result = {"since": since.isoformat().replace("+00:00", "Z"), "jobs_scanned": len(job_ids), "changes": changes}
    if errors:
        result["errors"] = errors
    return result


def _candidate_batch(args: dict) -> Any:
    """The batch endpoint omits private (company-created) candidates by design; fill them in one by one."""
    raw = args.get("short_ids", "")
    wanted = [s.strip() for s in (raw if isinstance(raw, list) else str(raw).split(",")) if s.strip()][:25]
    response = waas.get("/v1/candidates", params={"short_ids": ",".join(wanted)})
    items = _items(response)
    found = {c.get("short_id") for c in items}
    unavailable = []
    for short_id in wanted:
        if short_id in found:
            continue
        try:
            items.append(waas.get(f"/v1/candidates/{short_id}"))
        except requests.exceptions.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                unavailable.append(short_id)
            else:
                raise
    result = {"items": items, "next_cursor": None}
    if unavailable:
        result["unavailable"] = unavailable
        result["unavailable_note"] = NOT_FOUND_HINT
    return result


def _draft_create(args: dict) -> Any:
    return {"draft": DraftStore().create(args["short_id"], args["message"], args.get("label")), "sent": False}


def _draft_list(args: dict) -> Any:
    return {"items": DraftStore().list(args.get("short_id"))}


def _draft_discard(args: dict) -> Any:
    removed = DraftStore().discard(args["draft_id"])
    if removed is None:
        return {"error": "draft_not_found", "draft_id": args["draft_id"]}
    return {"discarded": removed}


def _draft_send(args: dict) -> Any:
    store = DraftStore()
    draft = store.get(args["draft_id"])
    if draft is None:
        return {"error": "draft_not_found", "draft_id": args["draft_id"]}
    text = args.get("message") or draft["message"]
    short_id = draft["short_id"]
    sent = waas.post(f"/v1/candidates/{short_id}/messages", data={"message": text})
    message_id = sent.get("id") if isinstance(sent, dict) else None
    thread = _items(waas.get(f"/v1/candidates/{short_id}/messages"))
    verified = any(m.get("id") == message_id for m in thread) if message_id is not None else False
    store.discard(draft["id"])
    return {"sent": True, "verified_in_thread": verified, "message": sent, "draft_id": draft["id"]}


CUSTOM_HANDLERS = {
    "candidate_notes_list": _notes_list,
    "candidate_note_create": _note_create,
    "candidate_status_update": _status_update,
    "candidate_batch": _candidate_batch,
    "stage_changes": _stage_changes,
    "draft_create": _draft_create,
    "draft_list": _draft_list,
    "draft_discard": _draft_discard,
    "draft_send": _draft_send,
}

LOCAL_TOOLS = {"draft_create", "draft_list", "draft_discard"}


@server.call_tool()
async def handle_call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    NOT_AUTHENTICATED_MSG = "Not authenticated. Run 'waas login' in your terminal to get started."

    if name in BLOCKED_TOOLS:
        return _text(extras.read_only_refusal(name))

    if name in LOCAL_TOOLS:
        try:
            return _text(CUSTOM_HANDLERS[name](dict(arguments or {})))
        except Exception as e:
            return _text(f"Error in {name}: {e}")

    # Health check
    if name == "health_check":
        if not waas.authenticated:
            return [types.TextContent(type="text", text=f"WAAS_API: {NOT_AUTHENTICATED_MSG}")]
        try:
            waas.get("/v1/applicants")
            host = waas.api_host.replace("https://", "").replace("http://", "")
            return [types.TextContent(type="text", text=f"WAAS_API: ok ({host})")]
        except requests.exceptions.HTTPError as e:
            host = waas.api_host.replace("https://", "").replace("http://", "")
            if e.response is not None and e.response.status_code == 401:
                return [types.TextContent(type="text", text=f"WAAS_API: expired — run 'waas login' to re-authenticate ({host})")]
            return [types.TextContent(type="text", text=f"WAAS_API: error ({e}) ({host})")]
        except Exception as e:
            return [types.TextContent(type="text", text=f"WAAS_API: error ({e})")]

    if not waas.authenticated:
        return [types.TextContent(type="text", text=NOT_AUTHENTICATED_MSG)]

    handler = CUSTOM_HANDLERS.get(name)
    if handler:
        try:
            result = handler(dict(arguments or {}))
            text = json.dumps(result, indent=2)
            if name in WRITE_TOOLS and not (isinstance(result, dict) and result.get("error")):
                text += "\n\n⚠️ This was a WRITE operation — data has been modified."
            return _text(text)
        except requests.exceptions.HTTPError as e:
            url = e.request.url if e.request is not None else name
            return _text(_http_error_text(url, e))
        except Exception as e:
            return _text(f"Error in {name}: {e}")

    # candidate_create — custom handler for multipart file upload
    if name == "candidate_create":
        try:
            args = dict(arguments) if arguments else {}
            fields = {
                "first_name": args["first_name"],
                "last_name": args["last_name"],
                "email": args["email"],
                "job_id": str(args["job_id"]),
            }
            if args.get("linkedin"):
                fields["linkedin"] = args["linkedin"]
            if args.get("stage_name"):
                fields["stage_name"] = args["stage_name"]

            files = None
            resume_path = args.get("resume_path")
            if resume_path:
                import mimetypes
                from pathlib import Path
                path = Path(resume_path).expanduser()
                if not path.exists():
                    return [types.TextContent(type="text", text=f"Resume file not found: {resume_path}")]
                content_type = mimetypes.guess_type(str(path))[0] or "application/pdf"
                files = {"resume": (path.name, open(path, "rb"), content_type)}

            response = waas.post_multipart("/v1/prospects", fields=fields, files=files)
            result = json.dumps(response, indent=2)
            result += "\n\n⚠️ This was a WRITE operation — candidate has been created."
            return [types.TextContent(type="text", text=result)]
        except requests.exceptions.HTTPError as e:
            error_body = ""
            if e.response is not None:
                try:
                    error_body = e.response.text
                except Exception:
                    pass
            return [types.TextContent(type="text", text=f"WAAS API error: {e}\n{error_body}")]
        except Exception as e:
            return [types.TextContent(type="text", text=f"Error creating candidate: {e}")]

    route = TOOL_ROUTES.get(name)
    if not route:
        return [types.TextContent(type="text", text=f"Unknown tool: {name}")]

    method, endpoint_template = route

    try:
        # Extract path params (short_id, job_id)
        args = dict(arguments) if arguments else {}
        short_id = args.pop("short_id", None)
        job_id = args.pop("job_id", None)
        format_kwargs = {}
        if short_id:
            format_kwargs["short_id"] = short_id
        if job_id:
            format_kwargs["job_id"] = job_id
        endpoint = endpoint_template.format(**format_kwargs) if format_kwargs else endpoint_template

        # Extract client-side params before sending to API
        compact = args.pop("compact", False)

        if method == "GET":
            response = waas.get(endpoint, params=args if args else None)
        elif method == "POST":
            response = waas.post(endpoint, data=args if args else None)
        elif method == "PUT":
            response = waas.put(endpoint, data=args if args else None)
        else:
            return [types.TextContent(type="text", text=f"Unsupported method: {method}")]

        # Apply compact transformation for applicant_list
        if compact and name == "applicant_list":
            response = _compact_response(response)

        result = json.dumps(response, indent=2)

        if name in WRITE_TOOLS:
            result += "\n\n⚠️ This was a WRITE operation — data has been modified."

        return [types.TextContent(type="text", text=result)]

    except requests.exceptions.HTTPError as e:
        return _text(_http_error_text(endpoint, e))
    except Exception as e:
        return [types.TextContent(type="text", text=f"Error calling {endpoint}: {e}")]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
async def run():
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="waas",
                server_version="0.1.0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


if __name__ == "__main__":
    asyncio.run(run())
