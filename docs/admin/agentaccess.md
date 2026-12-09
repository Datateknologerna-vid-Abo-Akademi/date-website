# Agent Access (MCP) Admin Guide

## Purpose

Agent Access lets staff members connect AI assistants (such as Claude Code, Cursor, or claude.ai) to the association's website at `/mcp`. An agent always acts under your own account and is checked against your current Django admin permissions on every call — it can never do more than you can do in `/admin`.

If your account is deactivated, removed from a staff group, or loses a model permission, any active agent token stops working on its very next request.

## Minting a Personal Access Token

Use personal access tokens for CLI and desktop clients (such as Claude Code or Cursor) that accept an `Authorization: Bearer ...` header:

1. Sign in to the website. If your account has two-factor authentication (TOTP or passkey), your session must be 2FA-verified — the same requirement as `/admin`.
2. Open your profile (`/members/info/`) and select **Agentåtkomst (MCP)** (`/members/agent-access/`).
3. Enter a descriptive **Name** (for example `Claude Code`), choose an expiry between 1 and 365 days (default: 10 days), and tick only the scopes the task needs. Only scopes you can grant are shown:
   - `read:<app>` — view records in that app.
   - `write:<app>` — create and edit records in that app. **Write never implies delete.**
   - `delete:<app>` — delete records in that app.
4. Click **Skapa nyckel** and copy the token immediately. It is shown in the response to creating it and cannot be retrieved later.

## Connecting via OAuth (Hosted Connectors)

Hosted clients (such as claude.ai custom connectors) connect through OAuth 2.1:

1. Point the client at `https://<your-site>/mcp`.
2. You are redirected to the site's consent screen (`/o/authorize/`), which groups the requested scopes you can grant by app. If you cannot grant any of them, you can only cancel.
3. Untick any scopes you do not want to grant before clicking **Godkänn**.
4. You can revoke connected OAuth clients from `/members/agent-access/` or in Django admin under **OAuth2 Provider**. A connection stays on your profile while it can refresh, even after its access token expires.

## Personal Data & Handle Mapping

To avoid sending names, email addresses, phone numbers, addresses, IBANs, or receipts to external model providers:

- **Harassment, feedback, and alumni** expose no tools at all (neither read nor write).
- **Member, billing, expense, attendance, booking, and event attendee** tools return only coarse, allowlisted fields and replace people with per-token pseudonymous handles such as `m_7c3f9a2b41de`.
- The same member gets a different handle on every token so transcripts from separate sessions cannot be linked.
- **Note:** Pseudonymization reduces what leaves the site, but it is not anonymization — pseudonymized records are still sent to your agent's model provider.
- To see which member a handle refers to, open **Handle-mappning** (`/members/agent-access/handles/`) and search for the handle. Only the token owner and superusers can view handle mappings. You see the identity only if you can currently view that member in Django admin.
- Member writes are limited to activating and deactivating a member by handle (`member_activate` / `member_deactivate`, requiring `write:members`).

## Publishing HTML Content

An agent holding `write:staticpages` or `write:news` can create and edit HTML pages with the same trust the Django admin gives a human editor. Changes appear on the public website immediately after the tool succeeds. Give write scopes only for the apps you are actively editing, review changes on the site or in admin history, and revoke temporary tokens when done.

## Audit Log & Admin History

- Every tool call, denied request, token creation, and token revocation is recorded in **System › Agent Audit Log** (`/admin/agentaccess/agentauditlog/`). The log is read-only and filterable by member, token, app, action, and outcome. The audit log records metadata about tool calls, not the contents of searches or submitted text.
- Every write also creates a standard Django admin `LogEntry` attributed to your account with the client name in the change message, so agent edits appear in each object's **History** page alongside human edits.
- Staff tokens can also be revoked centrally in **System › Agent Tokens** (`/admin/agentaccess/personaltoken/`).
