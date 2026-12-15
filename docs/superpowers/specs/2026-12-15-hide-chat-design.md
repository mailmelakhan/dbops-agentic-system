# Delete (hide) a chat — short design

**Why:** users can't remove old chats from the sidebar. The operator chose to hide them, not erase them, for now.

**Goal:** any user can delete one of their own chats from the Chat page's sidebar. It disappears for them. The rows stay in the database.

**Non-goals:**
- Erasing data.
- An admin view of hidden chats (they can be read in the database).
- Undo.
- Bulk delete.

**Approaches:**
1. **Hide with a `deleted_at` column (chosen by the operator).**
2. Erase the chat's messages, runs and events (no migration, but the data is gone).

**Design:**
- **Database:** migration `0006` adds a nullable `conversations.deleted_at`, and `schema.py` matches it.
- **API:** `DELETE /conversations/{id}` sets `deleted_at` and returns 204. Errors:
  - 404 `not_found` when the chat isn't the caller's, or is already hidden.
  - 409 `run_active` while a reply is still being written. The user stops it first.
- **Hidden chats act as gone:** they're left out of `GET /conversations`. Their messages, runs and new runs return 404, as they would for someone else's chat.
- **What stays:** change requests and audit entries are untouched. They don't depend on the chat.
- **Mock backend and contract:** the mock backend implements the same endpoint, and `contracts/agent-api.yaml` documents it.
- **Frontend:**
  - A 🗑 button beside each chat in the sidebar opens a small "Delete this chat?" confirm.
  - Deleting the open chat switches to the user's most recent remaining chat, or to an empty Chat page.
  - Errors show as warnings, in the same style as the page's other errors.
