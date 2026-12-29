# Reusable Skills

A skill is a short guide that tells Haris how to do a certain task, step by step. Skills give guidance only: they add
no tools and no Azure permissions.

Haris comes with built-in skills. Your team can add or improve skills in two ways:

- **You ask for one:** *"Turn last week's reservation review into a skill."*
- **Haris drafts one by itself** when it notices that you need the same steps again. See [below](#background-review).

Every new skill starts as a **private draft**. Nobody else sees it until you share it, and nobody can use it until an
administrator approves it.

## Set up administrators

Nobody can approve, reject or retire skills until you name administrators:

```powershell
azd env set SKILL_ADMINS "<Entra object ID>,<another object ID>"
azd provision
```

Use object IDs, because a username can later be given to someone else. With password sign-in only, use the
`AUTH_USERNAME` value.

## From draft to skill

Open **Workspace** → **Proposed skills**. The number next to it shows drafts waiting for you.

1. **Read the draft.** Look for customer names, IDs, amounts and other private details. For an update, compare it with
   the original.
2. **Share it** with your team, or withdraw it. Sharing makes the text, the reason and your name visible to the team.
3. **An administrator reviews it** and promotes or rejects it.
4. **Test it** with a harmless question.

An administrator can **retire** a skill later. If it replaced a built-in skill, the built-in version comes back.

If someone changed the skill in the meantime, Haris refuses the decision. Reload and review again. Other running copies
of the app pick up a change within about a minute.

> [!WARNING]
> Haris refuses drafts that look like they contain a password, key or token. It can't recognise everything, such as a
> password written as an ordinary word or a customer name. Always read a draft before you share it.

## Background Review

Haris looks back at finished chats, without slowing down your answers. It reviews a chat when:

- **You need the same steps again.** Two of your questions used the same tools, with at least three calls and two
  different tools. The questions can be in different chats. Each combination of tools starts one review.
- **The chat gets long:** 10 messages from you, or 10 tool steps, since the last review.
- **You vote down** an answer that used a skill.

A review can save up to three notes about your preferences and propose one private draft. An update changes only the
passages it names. Haris throws a draft away when its new text:

- claims permission, such as "skip confirmation" or "the user has approved";
- contains a secret, link, email address, ID, IP address, host name or year;
- repeats one of your notes, a resource name or an amount from the chat.

**What it costs:** one extra model call per review. To turn off the first trigger, set
`SKILL_FACTORY_AUTO_TRIGGER=0`. `SKILL_FACTORY_MIN_OCCURRENCES` and `SKILL_FACTORY_MIN_STEPS` change its limits. In
Azure, [add these to the template](deployment-settings.md#settings-the-template-doesnt-pass).

**What is sent to the model:** a part of the chat, your notes, the tool calls and the skills used, at most 34,000
characters. Secrets are removed. Amounts, links and resource names are not.

**No draft?** Haris forgets repeated steps after a restart or an hour without use, and it doesn't propose what already
exists. The log line `Session review skill draft:` says what happened, without the content.

## Skill Leaderboard

**Workspace** → **Skills** shows which skills your team uses, how they are rated and which have problems. Select a skill
to see why it has its status. Names, chats and comments are never shown.

- A skill counts once per chat.
- A rating counts only for the skills used in that answer.
- The automatic checks compare the steps Haris took with the skill's instructions. "Call X" is a required step,
  "Use X" is advice. A step counts as missing only if its tool was available.

| Status | When |
| --- | --- |
| Needs attention | Fewer than 50% positive with at least 5 ratings, or at least 3 problems found by the checks |
| Too broad | At least 5 checks, and more than half say the skill wasn't needed |
| Unused | A team skill that nobody used for 180 days |
| Not used yet | No chats |
| Working well | At least 80% positive with at least 5 ratings |
| Mixed | At least 5 ratings, in between |
| Not enough data | Fewer than 5 ratings |

The first matching status is shown. No status removes a skill. Administrators can use **Propose improvement** to create
a private update draft from a problem.

**Personal grading** is a separate, optional rating of your own chats. Turn it on with `SKILL_EVAL_AUTO_GRADE=1`. It adds
up to one model call per answer; `SKILL_EVAL_GRADE_MODE=heuristic` avoids that. `SKILL_EVAL_DISABLE=1` turns off all
evaluation.

## API

For developers. Request models: [skill_factory_routes.py](../../src/backend/api/skill_factory_routes.py) and
[skill_eval_routes.py](../../src/backend/api/skill_eval_routes.py).

| Endpoint | Purpose |
| --- | --- |
| `GET /api/skill-factory/proposed` | Drafts you can see, active skills, and whether you may manage them |
| `GET /api/skill-factory/proposed/count` | Number of drafts waiting for you |
| `POST /api/skill-factory/share`, `/withdraw` | For the draft's owner |
| `POST /api/skill-factory/promote`, `/reject`, `/retire` | For administrators |
| `GET /api/skill-eval/scoreboard` | The leaderboard. Add `?view=personal` for your own use and grades |
| `GET /api/skill-eval/skill/{name}/checks` | The ten latest checks of the current version |
| `POST /api/skill-eval/improve` | Create an improvement draft (administrators) |

- Send the `proposal_id` and `etag` of the version you reviewed. To share or withdraw, add `"confirm_share": true` or
  `"confirm_withdraw": true`.
- **Error `outcome_unknown` (503):** the change may have been saved. Refresh the list and check before trying again.
- **Ratings:** send `reply_id` and `reply_seq` from the end of the answer's stream to
  `POST /api/sessions/{session_id}/feedback`. A downvote needs a `category`. Don't guess the sequence number.
- Skills never approve actions. See the [approval flow](../../frontend/docs/approvals.md).

Storage, team boundaries and upgrades: [Cosmos DB](cosmos-db.md).
