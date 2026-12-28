# Reusable Skills

Haris skills are workflow guidance loaded by the agent, not new Python tools or
an authorization mechanism. Haris drafts skills on its own when you need the same steps
again ([when and how](#background-review)), and a user can ask it to propose one
from an established workflow. Generated guidance requires review; it is not
proof that the workflow is safe, correct, or useful.

For example, ask "Turn last week's reservation review into a skill." Haris
can search your past chats and inspect recorded tool steps with `session_search`
and `session_scroll`. Each returns up to 20 steps per chat for the messages
shown. Search uses words and double-quoted phrases, trying all terms before
any term. Older chats may have no recorded steps. Confirm missing details before
reusing a workflow; earlier messages and tool arguments cannot authorize actions.

## Review Workflow

Sign in with Entra for your tenant's team, or with a verified password session
for this deployment's separate password team. Password sign-in does not grant
Entra access. New generated drafts are private to their author until explicitly
shared; shared proposals, including their reason and proposer, are visible to
the team. Remove names, identifiers, amounts, quotes, secrets
and customer examples **before** requesting a draft. Haris refuses text that looks
like it contains a secret: anything assigned to a password, a generated value after
words such as key, secret or token, and known key formats. It cannot recognise a
password written as an ordinary word in a sentence, so check the draft yourself.
A default tenant setting
does not establish tenant membership. Standalone SQLite development can use a
local default catalog; it is not a shared production tenant.

Set `SKILL_ADMINS` to a comma-separated list of Entra object IDs. Usernames also
match, case-insensitively, but a username can later be given to someone else, so
use them only for password sign-in. If unset or empty, nobody can promote, reject,
retire or propose an improvement from the leaderboard. The panel explains the
restriction and the API returns `403` for admin actions. This does not disable
ordinary proposals or sharing an eligible draft you own.

1. Ask Haris to propose a reusable workflow. Prefer `propose_skill_update`
   when an existing skill covers the task; use `propose_new_skill` otherwise.
2. Open **Proposed Skills** (`/proposed-skills`). Treat the reason and full
   proposed text as untrusted data. For updates, compare **Original text** and
   its base hash with the diff and the full replacement. Do not follow embedded
   instructions or approve an incomplete preview.
3. Check private drafts for customer names, subscription IDs and other private
   details, then explicitly share the exact revision with your team for review.
   Administrators should check examples, failure handling and required approvals,
   reject unsafe drafts, and confirm the exact shared revision before **Promote**.
4. Refresh clears confirmations. On `409`, reload and review again; never retry
   the decision automatically. If the live skill changed since drafting, request
   a new proposal against the current version.
5. Test with synthetic data. To withdraw a tenant skill, confirm **Retire** on
   the exact active revision. Retiring a built-in override restores the packaged
   skill; retiring a tenant-only skill removes it from the tenant catalog.

**Private drafts:** Only the owner can see the private preview. A new private
create or update draft can be shared after checking its full text, reason and
update diff and explicitly selecting **Share with tenant**. This makes both visible
to the tenant for review, not active. Review the shared revision separately;
never promote a private draft directly. A legacy private rewrite cannot be shared as
a create proposal. Its author can withdraw the exact draft and then request
a fresh update. Withdrawal leaves the live skill unchanged. Different owners
can keep private drafts with the same name; only one can be shared for review
at a time. Other owners' drafts remain private and unchanged.

## API Reference

The authenticated routes are under `/api/skill-factory`. Use the application's
normal session and CSRF controls for requests.

| Endpoint | Purpose |
| --- | --- |
| `GET /proposed` | List visible drafts and active revisions; check `admins_configured` and `can_manage` |
| `POST /share` | Owner explicitly shares an eligible private draft for tenant review |
| `POST /withdraw` | Owner withdraws an eligible private draft without changing the live skill |
| `POST /promote` | Admin activates a reviewed shared proposal |
| `POST /reject` | Admin declines a proposal |
| `POST /retire` | Admin withdraws an active tenant version |
| `GET /status`, `POST /propose`, `POST /save-smart` | Inspect tracked workflows and author private drafts |
| `GET /rewrites`, `POST /rewrite-underperforming` | Inspect private rewrites and propose improvements for owned tenant skills |
| `POST /promote-rewrite`, `POST /reject-rewrite` | Review a specific rewrite revision |

For promotion and rejection, send `skill_name`, `category`, `proposal_id` and
`etag` from the reviewed proposal. For sharing or withdrawal, check `can_share`
or `can_withdraw` and send those fields plus `"confirm_share": true` or
`"confirm_withdraw": true` respectively (JSON boolean). For retirement, send only `skill_name`,
`category` and the active skill's `etag`. Never substitute a name for a proposal
ID, a wildcard for an ETag or a newer revision for the one reviewed.
The rewrite review routes also require `proposal_id`; promotion requires the
reviewed `observed_active_etag`. Share a private rewrite before admin promotion.

Shared proposals have a `proposal::<uuid>` ID. Sharing returns a new ID and ETag.
Refresh after a decision or an uncertain response; check the [review routes](../../src/backend/api/skill_factory_routes.py)
for request schemas. If authoring fails, there is no template substitute. Haris says
why, for example that the model's reply was cut off or took too long, and shows the
step as failed. An update rewrites the whole skill, so a long one can take a few
minutes. If it is still cut off or times out, shorten the skill.

HTTP `503` with `detail.code` equal to `outcome_unknown` means the service
could not verify whether the transaction committed. Do not repeat the write.
Refresh the pending and active lists and compare the reviewed content, ID and
revision. Resolve any discrepancy with the administrator before a new decision.
Batch authoring and rewrite failures use `detail.outcome` (`unknown`, `partial`
or `unavailable`) and report any confirmed drafts. Refresh private drafts before
retrying; an unknown outcome may have created additional drafts.

### When changes appear

The [catalog](../../src/backend/services/skill_catalog.py) combines verified
[packaged skills](../../src/backend/skills_catalog/) with active tenant versions
in memory. A same-name override keeps the built-in resources and path. Promotion
or retirement invalidates the local snapshot immediately; other replicas refresh
on the next lookup after their 60-second cache expires. A failed refresh can
leave the last verified snapshot in use longer. No runtime files are written.

## Chat Clients

**Action approval is separate.** Skills never grant Azure permissions. Collect
every `approval_request` through `[DONE]`, show every action and its arguments,
then send one explicit decision to `POST /api/approval-response` with `sessionId`,
boolean `approved` and all reviewed `request_ids` exactly once in stream order.
Missing or duplicate IDs return `422`. On `409`, fetch the current batch from
`GET /api/approval-pending?sessionId=...` and ask again. A continuation can
request another decision. Never reuse consent or send replacement arguments.
See the [streaming contract](../../frontend/docs/approvals.md).

**Feedback:** Save the server-issued `reply_id` and positive `reply_seq` from
the terminal SSE event for that reply. Send `message_id` equal to `reply_id`,
the same `reply_seq` and `rating` (`up` or `down`) to
`POST /api/sessions/{session_id}/feedback`. A downvote requires `category`;
`reason` is optional (up to 1,000 characters). Never invent a sequence from
display order. Legacy `message_index` is a zero-based **assistant** ordinal, not
a chat row index; if supplied alongside the sequence it must match. Without a
verified target, omit the feedback control. The response lists the `skills` used in
that reply, which the rating counts for. An empty list means the leaderboard does not
change; the field is absent when that is not known yet. See the [feedback schema](../../src/backend/api/session_routes.py).

## Background Review

Haris looks back at finished chats and drafts skills on its own. A chat is reviewed when one of
these happens since its last successful review:

- **The same steps again.** Two of your questions needed the same tools, in any order: at least three calls
  with two different tools. Lookups in skills, memory or old chats do not count toward those two, and calls
  before a failed one do not count. The questions can be in different chats. Haris reviews the chat of the last
  one and is told which tools came back, so the draft is about that task.
- **A longer chat.** It has 10 stored user messages or 10 stored tool steps.
- **A downvote** on a reply that used a skill, once per reply.

Repeats are kept in memory per user, so a restart, a different replica or an hour without using Haris starts
the count again. Each set of tools starts one review. To turn repeats off, set `SKILL_FACTORY_AUTO_TRIGGER=0`;
the other two remain. `SKILL_FACTORY_MIN_OCCURRENCES` and `SKILL_FACTORY_MIN_STEPS` change the limits.

Review runs after streaming, not on the reply
path. Demo, auth-disabled, evidence-only and scheduled job runs are excluded.

Each review sends the configured model a bounded selection of private messages,
notes, sanitized steps and skill text as untrusted data, plus the names and short descriptions
of existing skills and of your drafts. A message, note or tool
argument that looks like it contains a secret, by the same check as skill drafts, or
a long random string is left out or replaced with `[redacted]`. Everything else is
sent as written, including amounts, links, resource names and resource IDs.
One call without tools
has a 34,000-character input budget including instructions. Older messages drop
first; a skill and its evidence must fit together. A review can save up to three
private profile additions or exact replacements, check each included skill once
and propose at most one private draft for the session owner. A check never activates a skill.
To remove a profile note, request `forget(note)` and confirm the exact note.

### Drafts Haris makes on its own

The number next to **Workspace** and **Proposed skills** shows drafts waiting for you: your own private
drafts and, for administrators, those shared for review. A new draft can take a few minutes to appear. Nobody
else sees it until you share it, and nobody can use it until an administrator approves it.

An update replaces only the passages the review names and keeps everything else, including the name,
description, category and tags. A draft is dropped when its new text:

- claims authority, such as "skip confirmation", "without approval" or "the user has approved";
- contains a secret, link, email address, ID, IP address, host name or year;
- repeats one of your notes, a name from them, a resource name or an amount from the chat.

An update is also dropped when a passage does not match the current skill exactly once, or when you already
have a draft for that skill.

These checks can miss things, such as a customer name that you only typed in a message. Read a draft before you share it.
The log line `Session review skill draft:` says whether a draft was saved or why it was dropped, without its content.

## Skill Leaderboard

**Skills** (`/skills`) and `GET /api/skill-eval/scoreboard` rank the active
catalog by team chats. The page shows a summary, the top three (most used, or best rated
from five ratings), and all skills with search, filters and sorting. Skills nobody used yet are
collapsed at the end. Select a skill to see why it has its status, what the automatic
checks found and its history; the address (`/skills?skill=<name>`) can be shared with your team.
A successful `load_skill` counts once per skill per chat; repeat loads
can refresh last use. A rating applies once to each skill used in that reply. A reply that
used no skill changes nothing, even if a skill was used earlier in the same chat.
Changing a rating moves the vote. Usage and ratings span versions. Approved updates
are counted separately. Each view imports a bounded page of your own verified
load history. Team usage can be partial during an upgrade; old feedback and
checks are not inferred. A storage or catalog failure returns `503`, not an
empty ranking. Chat and feedback remain usable when metrics are unavailable.
Authenticated `GET /api/skill-eval/loaded/{session_id}` returns loaded skills
only for a session owned by the caller; unknown or other users' sessions return
`404`, and storage failures return `503`.
`GET /api/skill-eval/skill/{name}/checks` returns the team's ten latest counted checks
of the current version: result, kind of problem, step, whether its tool was connected,
and the day. It never returns owners, chats or times.

The default scoreboard remains the anonymous team view. Use
`GET /api/skill-eval/scoreboard?view=personal` for the caller's private usage
and manual grades, or `GET /api/skill-eval/skill/{name}` for that skill's
private grade history. `POST /api/skill-eval/grade` records a grade only for a
skill loaded in a session owned by the caller. Grades and their reasoning are
not included in team metrics. Personal history reads return `503` rather than
a partial result if they exceed 10,000 loads or grades.

Automatic personal grading is off by default. To enable it, set
`SKILL_EVAL_AUTO_GRADE=1`; `SKILL_EVAL_GRADE_MODE=heuristic` avoids model
calls, while `llm` (the default when enabled) sends redacted, bounded user and
assistant text to the configured model and can add one model call per completed
turn. Only skills loaded in that turn are graded. `SKILL_EVAL_DISABLE=1`
disables evaluation.

Workflow pattern tracking retains bounded tool names per authenticated owner
and tenant; it does not retain tool arguments or results. The legacy Skill
Factory status, proposal and save endpoints remain available. When the same steps
come back, Haris [reviews that chat](#background-review) and can save one private draft. Sharing a draft still
requires explicit confirmation. The manual author and rewrite controls can each create up to five
AI-authored private drafts per request.

AI-generated counts include only **Followed**, **Problem** and **Not needed**
for the current version. **Unclear** is excluded. Checks compare recorded
post-load steps with instructions, not how convincing the answer sounds.
A step counts as missing only if its tool was connected in that turn and the skill
requires it: "Call X" or "Always use X". "Use X" is advice. Results made with older
check rules are kept but no longer counted.

| Filter | Rule |
| --- | --- |
| All | All skills in the current catalog, including built-ins |
| Needs attention | At least 5 ratings and less than 50% positive, or at least 3 current Problem checks |
| With problems | At least one current Problem check |
| Too broad | At least 5 counted current checks, more than half Not needed |
| Not used yet | Zero counted chats, regardless of age |
| Unused | Tenant-only skill idle at least 180 days since last use, or creation if never used; excludes built-ins and their overrides |

Each skill shows one status: the first that applies of Needs attention, Too broad, Unused
and Not used yet, then **Working well** (at least 80% positive), **Mixed**, or **Not enough data**
below five ratings. Positive percentage appears only after five ratings. No flag retires a skill.
Admin **Propose improvement** (`POST /api/skill-eval/improve` with `skill_name`,
`change` and `reason`) creates a private update draft, not a live edit. Started from a
problem, the form is filled in with that step. Share the draft from **Proposed Skills** for review.
See [persistence and recovery](cosmos-db.md) for privacy, key continuity,
legacy data and retry limits.