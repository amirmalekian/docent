# ✨ Features

- [Chat with the assistant](#-chat-with-the-assistant)
- [Personal DMs](#-personal-dms)
- [Scheduled channel posts](#-scheduled-channel-posts)
- [Rules that apply everywhere](#-rules-that-apply-everywhere)
- [MCP tools](#-mcp-tools)
- [Notifier internals](#-notifier-internals)
- [GitLab load](#-gitlab-load)

## 💬 Chat with the assistant

DM the bot, or @mention it in an allowed channel. It replies in the language you write in.

| Ask | Tool behind it |
|---|---|
| "What can I ask about?" | `my_projects` |
| "My reviews" / "anything for me?" | `pending_reviews(mine=true)`: MRs waiting for you, with waiting time, SLA and estimated minutes |
| "What's waiting for review?" / "…for @bob?" | `pending_reviews` |
| "Which MRs are past SLA?" | `sla_breaches` |
| "Which hotfixes still need their post-merge review?" | `hotfix_followups` |
| "Summarize group/repo!42" | `mr_overview`: what it does, where to start reading, where the risk is, lane check |
| "Does !42 touch the payment flow?" / "What changed in `x.py`?" | `mr_diff`, `mr_overview` |
| "What did reviewers say on !42?" | `mr_discussions` |
| "Is group/repo!42 ready for review?" / "What's blocking this merge request?" | `mr_readiness` |
| "Rewrite this review comment kindly: …" | none (text only) |

Slash commands: `/help`, `/whoami`, `/new` (fresh conversation), `/stop`. Everything else is locked, so nobody can
re-enable a tool or switch the model from chat.

It **cannot** approve, merge, label, assign or comment, and it has no shell, files or web access.

## 🔔 Personal DMs

Sent only to people in `access`, and only about their projects. They're short and quiet on purpose, and
written from plain-code templates. The only AI text is the 🤖 summary line.

| When | DM |
|---|---|
| ~1 min after a **review request** or **assignment** | Who asked, a 🤖 2–3 sentence summary (what it changes, where the risk is), then: `+added −removed in N files`, estimated review minutes, pipeline status, lane and first-review deadline in working hours, and a lane warning if one applies. If GitLab omitted part of the diff, or Docent cut it short for the summary, the DM says so (naming which) and the summary is told not to claim those changes were reviewed. |
| ~1 min after an MR **leaves draft** | Same, to its pending reviewers and assignees (not the author) |
| ~1 min after your MR is **approved** | One line |
| ~1 min after a **push resets your approval** | One line to each approver whose approval was reset. Needs *Remove all approvals when commits are added* in the project settings. |
| ~1 min after a **comment** on your MR, a **reply** in your thread, or your thread being **resolved** | One line: who, and which MR. **Never the comment text.** Bots are ignored. At most one per person per MR every 15 minutes (comments and replies share a window; resolves have their own). |
| **Workdays 09:00** | One digest: MRs waiting for your review, plus MRs assigned to you that someone else opened. Oldest first, with waiting time, SLA status and minutes. Nothing is sent if nothing is waiting. |
| **Workdays 11:00 / 15:00** | One nudge per MR when it passes its first-review SLA. Never repeated, and skipped if the morning digest already showed it. |

Example review-request DM:

```text
👀 @alice wants your eyes on this one
Add price lookup cache · my-group/backend!42

> 🤖 Adds a Redis cache in front of the price lookup and a migration for the new TTL column.
> The risk is in the invalidation path when prices change mid-checkout.

📏 +184 −12 in 6 files · ⏱️ ~10 min review · 🟢 pipeline success
🏷️ no lane yet (counts as lane::standard) · ⏳ first review due Tue 14:00 (8h SLA)
⚠️ Heads-up: touches sensitive paths: db/migrations/0042_ttl.sql, so maybe lane::sensitive?

💬 Want the 30-second version? Just say "summarize my-group/backend!42"
```

Reply in the DM (*"summarize my-group/backend!42"*) and the assistant answers.

## 📣 Scheduled channel posts

When `chat.homeChat` is set, these are posted there for the `access.scheduled` projects, on workdays:
morning digest 09:00, hotfix follow-up 10:00, SLA nudge 11:00 and 15:00. Nothing is posted when there's nothing to report.
See [`agent/jobs.sh`](../agent/jobs.sh).

## 📏 Rules that apply everywhere

- **Drafts are never waiting for review.** They get no review-request or assignment DM, and they're left out of the digest, the SLA nudges and "my reviews". The DM comes when the MR is marked ready.
- **Ball in your court.** An MR you already commented on (or requested changes on) drops off your list until the author answers by commenting, pushing commits or resolving your thread. "My reviews" and the digest both use this rule.
- **One DM per person per MR per poll.** Someone made reviewer and assignee at once gets one DM.
- **Working hours.** SLAs and waiting times count only working hours on workdays, in your timezone ([configuration](configuration.md#deployment-settings)).
- **A missed slot still runs.** If the notifier was down at 09:00, the digest goes out later the same working day. Each slot runs once.
- **No per-person judgement.** Pending reviews are a to-do list, not a performance metric. Nothing ranks or compares people.

## 🛠️ MCP tools

All tools are read-only (`readOnlyHint: true`) and scoped to the caller's projects.

| Tool | Returns |
|---|---|
| `my_projects` | Projects the caller may ask about |
| `pending_reviews(mine, reviewer)` | Open, non-draft MRs waiting for review, with facts, SLA and estimates |
| `sla_breaches` | Open MRs past their first-review SLA with no review action |
| `hotfix_followups` | Merged hotfixes (last 30 days) missing their post-merge review label |
| `mr_overview(project, iid)` | Metadata, description, files with per-file diff status, review status, approvals, SLA and the lane check; `diff_completeness` says whether all diff content was available |
| `mr_diff(project, iid, path)` | Unified diff with `diff_completeness` and per-file statuses; collapsed, too-large or missing content is a placeholder, and huge diffs are marked truncated |
| `mr_discussions(project, iid)` | Human comments, oldest first |
| `mr_readiness(project, iid)` | Structured review and merge readiness with blockers, warnings, notes and data completeness |

docent-mcp also serves `/events` and `/waiting` for the notifier. These are **not** MCP tools, so the model can't call them.

## ✅ Merge request readiness

`mr_readiness(project, iid)` answers whether an MR is **ready for review** and whether it is **ready to merge**,
as two separate decisions. It reads the MR, its latest pipeline, mergeability/conflicts, approvals, reviewer states
(`/reviewers`), discussions and changed files from GitLab. All decisions, counts and blockers are computed in
ordinary Python; the LLM only explains the returned report.

- **Review readiness** is `not_ready` for closed/merged MRs and drafts, `unknown` if GitLab did not report whether
  the MR is a draft, and `ready` otherwise. A reviewer requesting changes blocks merge readiness, not review readiness.
- **Merge readiness** is `not_ready` if there are merge conflicts, a failed/running/pending/canceled pipeline,
  insufficient approvals, unresolved discussions, a reviewer who requested changes (even when GitLab still reports
  `mergeable`, as on GitLab Free), GitLab reports another blocking merge status, or the MR is not open or is a draft.
  It is `unknown` when any check is unavailable or incomplete, and `ready` only when every check is positively
  satisfied.
- `blockers` are reasons the MR is not ready to merge; `warnings` are missing or unknown evidence that makes merge
  readiness `unknown`; `notes` are informational (e.g. a project without CI when GitLab reports `mergeable`).
- Unsupported or unavailable data is explicit: approvals `not_configured` (GitLab Community Edition omits
  `approvals_required`; a 404 from the endpoint stays a warning), `partial` or `unavailable`; reviewer states
  `partial` or `unavailable`; pipeline `unknown` or `no_pipeline`; mergeability/conflicts `unknown` or partial;
  discussions/changes `partial` or `unavailable`. `data_completeness` lists the incomplete sources. Missing
  information is never treated as passing.
- On GitLab Community Edition, approvals are legitimately `not_configured` (reason `not_supported`): that is a note,
  not missing data, and GitLab's `mergeable` status remains authoritative.
- GitLab's own reasons are surfaced when available: `detailed_merge_status` is shown even when another blocker
  exists (as its own blocker or as evidence on the matching blocker), and a failed pipeline carries `yaml_errors`
  and `detailed_status` text when GitLab provides them. Temporary merge states (`checking`, `unchecked`,
  `preparing`, `approvals_syncing`) are treated as checking, not as blockers.
- Discussions count GitLab discussion threads, not every comment. Only resolvable notes that are not resolved make a
  thread unresolved; ordinary comments, system notes and resolved threads do not.
- Changed-file signals include added/modified/deleted counts, sensitive paths, migration indicators and test-related
  paths. They are informational and do not claim that tests are missing.
- Discussions and diffs paginate through the same bounded client as the rest of docent-mcp (100 per page, at most 10
  pages): more pages mark the source `partial`; invalid pagination or a failed page marks it `unavailable`, never
  silently truncated. Only the caller's authorized projects are queried, and every GitLab request is a `GET`.

## 🗃️ Notifier internals

The notifier keeps its state in three Postgres tables, created on start:

| Table | Purpose |
|---|---|
| `docent_notifier_cursor` | Where the last poll ended, so deploys and restarts leave no gap |
| `docent_notifier_runs` | Which reminder slots (digest, SLA) already ran each day |
| `docent_notifications` | The outbox: one row per DM. Deduplicates, retries a failed DM on each poll for ~20 minutes, and serves as the audit trail. `last_error` says why a DM failed. Rows older than 90 days are deleted. |

`/events` returns one bounded time window (at most an hour) per call and `until` is the end of that window. A
cursor older than 24 hours first fast-forwards past expired events; events older than 24 hours are recorded as
`stale` and never DM'd. The notifier catches up window by window, committing the queued outbox rows and the cursor
together for each window, so a failure resumes from the last completed window without losing eligible events.
Transient failures return a retryable `503` without `until`; the cursor stays put and the next poll retries.
A single MR or project whose GitLab listing exceeds 1,000 items is skipped and reported in `incomplete` (and logged)
instead of failing the rest. Each poll runs `collect`, `remind` and `deliver` independently, so a failure in one
step cannot block the others; network calls (GitLab `/events`, `/waiting`, LLM summaries and chat delivery) run
outside database transactions.

```sql
select recipient, kind, ref, sent_at, attempts, last_error
from docent_notifications order by created_at desc limit 20;
```

## 📈 GitLab load

GitLab calls grow with activity, not with the number of repositories:

| What | GitLab calls |
|---|---|
| Notifier, each minute | 1 MR list per allowed project + 1 per allowed MR touched in the last ~3 minutes (+1 `/discussions` read for a new thread reply or resolved thread) |
| "My reviews" | 1 MR list per allowed project + ~3 per MR waiting for that person |
| Digest and SLA nudge | 1 per person, role and allowed project + ~3 per open MR, in parallel (`GITLAB_CONCURRENCY`, default 8). 50 repos with 150 MRs take seconds. |
| MR readiness | 1 MR + 1 `/reviewers` + 1 `/approvals` + paginated `/discussions` and `/diffs` (at most 10 pages of 100 each per list) |

Every call retries 429 and 5xx responses up to 3 times. Listings are fetched page by page (100 per page); there is
no silent truncation. If a listing would need more than 10 pages (1,000 items), the client raises
`IncompletePaginationError`. Per-MR and per-project listings handle it at that boundary: the affected MR or project
is skipped (or the DM is sent without its brief), logged, and listed in `incomplete`, while the rest continue.
Only the caller's allowed projects are ever listed (no instance-wide MR query), so unrelated projects cannot break
these endpoints. A failed page on the notifier's `/events` returns a retryable `503` and the notifier does not
advance its cursor; readiness marks the affected source `unavailable` instead. If a system note mentions review,
assign or approve but its wording isn't recognised, docent-mcp logs
`unrecognised system note`. A GitLab upgrade that changes the wording then shows up in the logs instead of the DMs
silently stopping.
