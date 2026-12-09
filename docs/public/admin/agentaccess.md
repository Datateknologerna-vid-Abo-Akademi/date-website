# Agent access

Agent access is switched on per association. If **Agentåtkomst (MCP)** is
missing from your profile page, your site does not use it.

## Purpose

Agent access lets staff connect an AI assistant (for example Claude Code,
Cursor, or claude.ai) to the site. The assistant acts as you: every call is
checked against your current permissions in the admin, and it can never do more
than you can do there. If your account is deactivated, removed from a staff
group, or loses a permission, its next request fails.

## Create a personal key

Use a personal key for a client that accepts a bearer token, such as a command
line or desktop client.

1. Sign in and open your profile at `/members/info/`. If your account has
   two-factor authentication, the session must be verified, as for the admin.
2. Open **Agentåtkomst (MCP)** at `/members/agent-access/`.
3. Enter a name, such as `Claude Code`, choose an expiry between 1 and 365 days
   (10 by default), and tick only the scopes the task needs.
4. Press **Skapa nyckel** and copy the key at once. It is shown only in the
   response to creating it and cannot be retrieved later.

![The agent access page](images/agent-access.png)

*The page shows the MCP endpoint and the key form. Name and expiry are all the
key needs; the scopes are below.*

![The scopes table](images/agent-scopes.png)

*Scopes are grouped by app. A scope appears only if you hold it in the admin,
and write never includes delete.*

A scope has the shape `read:<app>`, `write:<app>` or `delete:<app>`. If a scope
you need is missing, you do not hold that permission in the admin. Ask the
board for the permission rather than a broader key.

## Connect a hosted client with OAuth

Hosted clients, such as claude.ai custom connectors, connect with OAuth 2.1:

1. Point the client at `https://<your-site>/mcp`.
2. The site asks you to approve the client at `/o/authorize/`. The screen
   groups the scopes the client asks for by app. Untick anything you do not
   want to grant, then press **Godkänn**. If you cannot grant any of them, the
   only option is **Avbryt**.
3. Revoke a client from `/members/agent-access/` or under **OAuth2 Provider** in
   the admin. A connection stays on your profile while it can refresh, even
   after its access token expires.

![The consent screen](images/agent-consent.png)

*The consent screen groups requested scopes by app. This client asked for read
and write on news.*

## What the agent sees

Names, email addresses, phone numbers, addresses, IBANs and receipts are not
sent to the model provider as they are:

- Harassment, feedback and alumni expose no tools at all, neither read nor
  write.
- Member, billing, expense, attendance, booking and event attendee tools return
  only coarse allowed fields and replace people with a per-key handle such as
  `m_7c3f9a2b41de`.
- The same member gets a different handle for every key, so transcripts from
  separate sessions cannot be linked.
- Pseudonymization reduces what leaves the site; it is not anonymization. The
  pseudonymized records still go to the model provider your assistant uses.
- To resolve a handle, open **Handle-mappning** at
  `/members/agent-access/handles/` and search for it. Only the key owner and
  superusers can open the page, and you see the member only if you can view
  that member in the admin.
- Member writes are limited to activating and deactivating a member by handle
  (`member_activate` and `member_deactivate`, which need `write:members`).

## Writing content

An assistant with `write:staticpages` or `write:news` can create and edit HTML
pages with the same trust the admin gives a human editor. Changes are live as
soon as the tool call succeeds. Give write scopes only for the apps you are
working in, review the result on the site or in the object's history, and
revoke temporary keys when you are done.

## Audit

- Every tool call, refused request, key creation and revocation is recorded in
  **System › Agent Audit Log** (`/admin/agentaccess/agentauditlog/`). The log is
  read-only and can be filtered by member, key, app, action and outcome. It
  records metadata about calls, not the contents of a search or a submitted
  text.
- Every write also adds a normal admin history entry on the object, attributed
  to your account with the client name, so agent edits sit beside human edits.
- Staff keys can be revoked centrally under **System › Agent Tokens**
  (`/admin/agentaccess/personaltoken/`).

## If a key does not work

- **The key was lost.** It is shown once. Revoke it and create a new one.
- **A scope cannot be granted.** Your admin permissions do not include it.
  Ask the board for the permission.
- **Every call fails at once.** Your account was probably deactivated or
  removed from a staff group. A new key will not help until that is fixed.
