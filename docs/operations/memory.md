# How Memory Works

Haris keeps short notes about you and your Azure setup, and uses them in later chats. You can see and change them on the
**Memory** page. The notes are private to you within your tenant.

## Two kinds of notes

| Tab | Who writes them | When |
|---|---|---|
| **User notes** | You, or the session review | You add them with **Add entry**. The session review adds them in the background (see below). |
| **Agent notes** | Haris, during a chat | When Haris finds a fact worth keeping, such as your default subscription or a mistake it shouldn't repeat. It doesn't mention this in the chat, and it skips notes that are almost the same as one it already has. |

Haris can't write User notes during a chat. It only writes Agent notes.

### Session review

The session review reads your chat in the background and saves what it learns about how you work, such as preferred
charts or currency. It runs when a chat gets long, when you need the same steps again, or when you vote down an answer
that used a skill. See [Background Review](reusable-skills.md#background-review) for the exact triggers and cost.

Each run adds or replaces at most 3 User notes. These notes come back in later chats without anyone approving them, so
the review doesn't save notes that contain links or brackets, or that mention approvals, permissions, running or
deploying things, deleting, instructions, secrets or passwords.

The review only skips notes that are exactly the same as one you already have. If two notes say nearly the same thing,
delete one.

## How Haris uses notes

Haris treats notes as background about you, not as instructions. Each tab has a limit of 2,000 characters. When a tab
has more, the newest notes are used and older ones are cut off.

## Change or delete notes

On the **Memory** page you can add, edit and delete notes, or clear a tab. The change applies from your next message.

You can also ask Haris to forget a note in a chat. Haris then asks you to approve the deletion first, for either tab.

> [!CAUTION]
> When you edit or delete a note, Haris finds it by its first 40 characters. If two notes contain the same text, the
> newest one changes. Before you edit or delete a note, make sure no other note contains that text.

Deleting a note doesn't delete chats that mention it, or backups.

## Related

- [Reusable skills](reusable-skills.md): how the same review also proposes skills.
- [Memory test plan](../development/memory-test-plan.md): how to check notes, search and user separation.
- [Cosmos DB](cosmos-db.md): where notes are stored.
