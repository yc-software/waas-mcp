# Recruiting toolkit support

Additions for the founder recruiting toolkit (yc-software/recruiting, `founder-loops`), which runs this
server both in live sessions and in unattended loops. Everything below works against the existing
`/v1` API; the last section lists what still needs a Bookface change.

## Read-only mode

Unattended runs must not send, move or archive. Two layers, use both:

1. **Server refusal.** Start the server with `waas --read-only` or `WAAS_READ_ONLY=1`. Write tools are
   dropped from the tool list and refused if called (`{"error": "read_only"}`), before any request
   is made. Refused: `candidate_status_update`, `candidate_message_send`, `candidate_note_create`,
   `pipeline_move`, `candidate_create`, `job_create`, `job_update`, `draft_send`, `draft_discard`.
   Re-allow specific ones with `WAAS_READ_ONLY_ALLOW=candidate_note_create` (comma-separated;
   unknown names fail startup).
2. **Token scope.** `WAAS_PROFILE=readonly waas login --read-only --allow-notes` stores a second token
   in `~/.yc/waas-credentials-readonly.json` with only the `:read` scopes (plus `waas:notes:manage`
   with `--allow-notes`). Bookface then rejects sends, moves and archives with 403 whatever the
   client does. Point the unattended server at it with `WAAS_PROFILE=readonly`.

Example `.mcp.json` entry for the loops:

```json
"waas-readonly": {
  "command": "waas",
  "args": ["--read-only"],
  "env": { "WAAS_PROFILE": "readonly", "WAAS_READ_ONLY_ALLOW": "candidate_note_create" }
}
```

## New and changed tools

| Tool | What it does |
|---|---|
| `stage_changes(since, job_id?, include_hidden_jobs?)` | Candidates who entered their current stage after `since`, across all jobs. Latest move only (see limits). |
| `candidate_notes_list(short_id, since?)` | `since` keeps notes created after a timestamp or date. |
| `candidate_note_create(short_id, note, score?)` | Returns `note_id` and reads the notes back (`verified: true`); `note_not_verified` otherwise. |
| `candidate_status_update` | Reads the result back. If the archive reason or comment didn't stick, returns `archive_details_dropped` instead of success. |
| `candidate_batch` | Fills in private (company-created) candidates the batch endpoint omits, and lists `unavailable` ids. |
| `draft_create / draft_list / draft_discard / draft_send` | Held WaaS message drafts with stable ids. Stored locally (`~/.yc/waas-drafts.json` or `WAAS_DRAFTS_FILE`), not in WaaS. `draft_send` posts, confirms the message is in the thread, then removes the draft; a failed send keeps the draft. |
| Candidate 404s | Explain the known cause (see below) instead of a bare 404. |

`stage_changes` limits: Bookface keeps one placement row per candidate and overwrites it on each move,
so the board only knows the current stage and when it was entered. It can't tell you the from-stage,
intermediate moves, or archives (archived candidates leave the board), and re-placing a candidate in
the same stage counts as a change. Keep the snapshot diff for from→to until the backend exposes history.

## Needs a Bookface change (gitlab.com/yc-software/code)

1. **Stage-change history.** `WaasPipelineService.add_candidate_to_stage` overwrites the
   `Waas::JobsProfilePipelineStage` row and logs `JobsEvent::COMPANY_MOVE_CANDIDATE_STAGE` only when
   `acting_user:` is passed. `Api::V1::PipelineController#move` and `Waas::CandidateService#update!`
   (status `pipeline_stage`, also behind `hiring.update_candidate`) don't pass it, so API and agent
   moves leave no event. Needed: pass `acting_user: authenticated_user!` / `@user` at those call sites
   (and check `hiring.move_candidates` / `Waas::PipelineMoveService` and `PrivateProspectService`),
   and add `GET /v1/jobs/:job_id/pipeline/events?since=` (scope `waas:stages:read`) returning
   `JobsEvent`s for the company — stage moves (`detail` = stage name) plus archive / unarchive /
   shortlist events from `JobsProfileCompanyStatusStateUpdater#record_event_for_state_change` —
   each with candidate short_id, job_id, from/to stage, actor and timestamp. Recording the from-stage
   needs `log_stage_move` to store the previous stage name (it is known in `add_candidate_to_stage`
   before the update). A matching `hiring.list_stage_changes` agent tool would cover Bookface MCP.
2. **Candidates on the board that 404.** `Waas::CandidateService#find_candidate!` looks real-user
   profiles up through `JobsProfile.is_real_user.active.not_shadowbanned`, while
   `Waas::PipelineReadService` lists every placement. A candidate who deactivated or hid their profile
   after being placed (or is shadowbanned) shows on the board but fails show, status, messages and
   notes (all use `Api::V1::CandidateContext`). Seen on a live board: one of 25 placed candidates on a
   job returns "not found". Needed: when the visible lookup misses, fall back to a profile that has a
   `JobsProfileCompanyStatus` or placement for this company (the way the `WaasProspect` branch already
   does), at least for status, messages and notes.
3. **Private candidates in lookups.** `find_candidates` (`GET /v1/candidates?short_ids=`,
   `hiring.get_candidates`) excludes `WaasProspect` profiles by design, so a batch read silently drops
   company-created candidates. This server now falls back to single reads; the backend could include
   prospects that belong to the caller's company. (The pipeline board itself does include placed
   private candidates on current master.)
4. **Message drafts.** WaaS has no server-side draft: the Bookface inbox keeps drafts in browser
   `localStorage` (`messageDrafts.ts`). The closest server object is a scheduled `JobsMessage`
   (`WaasMessageSend.schedule!`, `delivery_pending`), which sends itself at `send_after`. Needed for
   drafts visible in the WaaS inbox: a held state (e.g. `JobsMessage` with no `send_after` and a
   `held` flag the delivery job skips) and `GET/POST /v1/candidates/:short_id/message_drafts`,
   `DELETE .../message_drafts/:id`, `POST .../message_drafts/:id/send`. Put create/list/delete under a
   new `waas:drafts:manage` scope and keep send under `waas:messages:manage`, so a read-only token
   can hold drafts but never send.
5. **Archive details dropped.** `JobsProfileCompanyStatusStateUpdater#update!` starts with
   `return status if status.state == new_state`, so setting or changing `archive_reason` /
   `archive_comment` on an already-archived candidate is a silent no-op (and `PUT /status` returns 200).
   Needed: when the state is unchanged and is `archived`, still save the archive details (or return
   422 so callers know). This server now detects the mismatch and reports it.
6. **Note ids.** Already returned: `POST /v1/candidates/:short_id/notes` responds 201 with the note's
   `id` (`Api::V1::CandidateNoteSerializer`). Notes have no server-side `since` filter; this server
   filters client-side, which is fine at current note volumes.
