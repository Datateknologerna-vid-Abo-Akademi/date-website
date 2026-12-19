# Agent Access (MCP) Development Notes

`agentaccess` exposes a Model Context Protocol (MCP) endpoint at `/mcp` on each association deployment so staff members can delegate admin tasks to AI agents without sharing passwords, session cookies, or service-account privileges.

Every token belongs to one `members.Member`. On every request the server reloads that member from the database and evaluates Django model and `ModelAdmin` permissions at call time, so an agent can never exceed what its owner can do in `/admin`.

## Step 0 Bridge Decision

Before implementing `agentaccess`, we evaluated `django-admin-fastmcp` (0.5.0) against the project requirements:

- `django-admin-fastmcp` 0.5.0 pins `fastmcp<4,>=3.4`, which targets the 2025 MCP revisions rather than the `mcp` v2 SDK's `2026-07-28` stateless revision.
- It does not provide per-token app scopes, personal access tokens with hashed prefix lookup, per-token pseudonymous handles, or personal-data allowlists.

Decision: **write a focused admin bridge directly inside `agentaccess`** on top of the standard layers:

- `mcp>=2,<3` (`mcp.server.lowlevel.server.Server` + `StreamableHTTPSessionManager`) for protocol handling (`2026-07-28` and 2025-era compatibility from the same `/mcp` endpoint).
- `django-oauth-toolkit>=3.4,<4` for OAuth 2.1 (RFC 8414, RFC 9728, CIMD, DCR, RFC 8707 resource indicators, RFC 9207 `iss`, PKCE S256, hashed token storage).
- Django's registered `admin.site` (`FixedLanguageAdminSite`, compatible with both stock admin and Unfold) for permissions, forms, validation, cascade deletion checks, and `LogEntry` history.

No third-party admin bridge code was vendored.

## Architecture

- **`core/asgi.py`**: initializes Django through `core.routing`, then mounts `agentaccess.mcp_server.MCPASGIApplication` at `/mcp` (no trailing slash). Because `/mcp` sits outside Django middleware, it never accepts session cookies or CSRF-driven browser requests.
- **`agentaccess/mcp_server.py`**:
  - Enforces `MCP_ENABLED` (returns `404` when off), `POST`-only (`405 Allow: POST`), request body cap (`MCP_MAX_REQUEST_BODY_BYTES`, default 256 KB -> `413`), Bearer-only auth (`401` with RFC 9728 `WWW-Authenticate`), per-token rate limiting (`MCP_RATE_LIMIT_PER_MINUTE`, default 60/min -> `429`), and step-up `403 insufficient_scope` with the missing scope in `WWW-Authenticate`.
  - Configures `TransportSecuritySettings` from `MCP_RESOURCE_URL`, `ALLOWED_HOSTS`, and `CSRF_TRUSTED_ORIGINS`.
  - Records a successful tool call in the same transaction as its writes and Django admin history. The audit summary keeps metadata, not submitted text or search terms. The address comes from the server, or from a valid `CF-Connecting-IP` only when `TRUST_CLOUDFLARE_CLIENT_IP` is enabled and the origin is reachable only through Cloudflare.
  - Declares the `tools` capability only (`on_list_tools` and `on_call_tool`); resources, prompts, sampling, and subscriptions are excluded.
  - Serves stateless JSON responses for both `2026-07-28` (`server/discover`, `MCP-Protocol-Version`, `Mcp-Method`, `Mcp-Name`, no `Mcp-Session-Id`) and 2025-era (`initialize`) clients.
- **`agentaccess/auth.py`**: verifies both `PersonalToken` (`mcp_<prefix>.<secret>`, SHA-256 digest lookup) and `oauth2_provider.AccessToken` (SHA-256 `token_checksum` lookup + strict RFC 8707 audience match against `MCP_RESOURCE_URL`). Reloads the owning `Member` on every call and rejects inactive or non-staff users immediately.
- **`agentaccess/scopes.py`**: dynamically exposes `read:<app>`, `write:<app>`, and `delete:<app>` for installed local apps registered in `admin.site`, excluding infrastructure apps (`admin`, `auth`, `sessions`, `oauth2_provider`, `otp_*`, `agentaccess`, etc.) and sensitive apps (`harassment`, `feedback`, `alumni`). `write` never implies `delete`. Booking and Expenses are excluded when their app capability is off. Personal token creation only offers and accepts scopes backed by at least one tool the member is currently allowed to use. New personal tokens default to 10 days and can be set to last 1 to 365 days.
- **`agentaccess/admin_bridge.py` & `agentaccess/bridge/`**:
  - `admin_bridge.py` provides the execution dispatcher and public facade over focused submodules: `bridge/common.py` (synthetic `HttpRequest` with freshly loaded `Member` and in-memory message sink, write allowlists, form/permission helpers), `bridge/schemas.py` (tool catalog & JSON schemas), `bridge/reads.py` (cursor pagination & safe search), `bridge/writes.py` (`ModelAdmin` form saves & curated handlers), and `bridge/deletes.py` (cascade permission/scope checks).
  - Generic reads: `<app>_<model>_list` (cursor pagination capped at 50) and `<app>_<model>_get`, starting from `ModelAdmin.get_queryset(request)` and checking `has_view_permission(request, obj)`. A model needs an explicit read policy to have read tools. Output fields and search fields are allowlisted separately.
  - Generic writes/deletes: `<app>_<model>_create`, `_update`, `_delete` are available only for reviewed, non-personal-data models whose `ModelAdmin` has no inlines. Writes intersect a field allowlist with the actual admin form and report persisted changes. Deletes require delete scope in each affected app and reject excluded, personal, or unreviewed cascade targets. A cascade that also edits related rows requires their write scope.
  - Curated tools:
    - `staticpages_staticpage_create` and `staticpages_staticpage_update` by `slug`, accepting `title_<lang>` and `content_<lang>` for enabled languages plus `members_only`.
    - `member_activate` and `member_deactivate` by pseudonymous handle (behind `write:members`), invoking `UserAdmin.activate_user` / `UserAdmin.deactivate_user`.
  - Every tool declares `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`) and an `outputSchema`, returning structured content and stable error codes (`permission_denied`, `insufficient_scope`, `validation_failed`, `not_found`, `rate_limited`).
  - No tool accepts a member or user ID as an argument; writes attribute `LogEntry` to the token owner with the client name in the change message.
- **`agentaccess/privacy.py`, `agentaccess/privacy_policy.py`, & `agentaccess/handles.py`**:
  - `privacy_policy.py` holds the reviewed model/field/search allowlists and audit argument sanitizer; `handles.py` derives and records per-token HMAC handles; `privacy.py` implements per-model serializers and re-exports the policy/handle API.
  - Personal-data models (`members.member`, `members.subscriptionpayment`, `billing.eventinvoice`, `expenses.expenseclaim`, `expenses.expensesignature`, `attendance.attendancechange`, `attendance.nonmemberattendee`, `events.eventattendees`, `booking.booking`, `functionaries.functionary`, `ctf.guess`) are serialized through strict field allowlists with no generic write/delete tools.
  - Member references are replaced with per-token pseudonymous handles (`m_<12 hex>` from `HMAC-SHA256(key=token.handle_key, message="<app>.<model>:<pk>")`).
  - Every emitted handle is stored in `TokenHandleMapping`. The token owner or a superuser can look it up on `/members/agent-access/handles/`. The page reveals a member identity only when the viewer currently has permission to view that member in Django admin.
  - `harassment`, `feedback`, and `alumni` expose no tools at all.
- **`agentaccess/oauth.py` & `agentaccess/oauth_urls.py`**:
  - Mounts RFC 8414 metadata at `/.well-known/oauth-authorization-server`, RFC 9728 metadata at `/.well-known/oauth-protected-resource` (and `/mcp`), and OAuth endpoints under `/o/` (`authorize/`, `token/`, `revoke_token/`, `register/`).
  - Enforces RFC 9700 security settings (`PKCE_REQUIRED=True`, S256 only, hashed token storage, RFC 9207 `iss`, refresh token rotation with reuse protection, HTTPS redirect URIs with localhost loopback support).
  - `AgentAuthorizationView` enforces staff + verified 2FA session (matching `FixedLanguageAdminSite.has_permission`), displays the intersection of requested and grantable scopes by app, and requires a CSRF-protected consent submission tied to that authorization request. Approval only accepts scopes originally offered that the member can still grant. The initial code exchange also rejects stale permissions. Token, revocation, and client registration endpoints retain the OAuth toolkit's protocol checks and do not require a browser CSRF token.
  - `AgentOAuth2Validator` binds every authorization code, access token, and refresh token strictly to `MCP_RESOURCE_URL`. Explicit resource indicators must match the configured resource; requests cannot substitute another resource for an existing grant.
- **`agentaccess/oauth_admin.py`**: Unfold-compatible admin classes for `django-oauth-toolkit` models, compatible with `FixedLanguageAdminSite` under both `USE_UNFOLD=False` and `USE_UNFOLD=True`. Only a superuser may add or change OAuth applications and credentials (`_SuperuserEditsOnly`); others with the model permissions may still view and revoke them. A token's `user`, `token_checksum` and `scope` are plain form fields, and the bridge acts as the token's user, so editing them would let an editor act as the treasurer or a superuser.

## HTML Publishing Trust Model

A token granted `write:staticpages` or `write:news` can create or update HTML content with the same trust the Django admin grants a human editor. Changes go live on the public site immediately upon save. Grant write scopes only when needed, review `AgentAuditLog` and Django admin history after agent edits, and revoke tokens promptly when a task is finished.

## Configuration & Deployment

Environment variables (see `.env.example` and `.env.prod.example`):

- `MCP_ENABLED`: defaults to `False` (feature ships dark; `/mcp`, `/.well-known/oauth-*`, `/o/*`, and `/members/agent-access/` all return `404`).
- `MCP_RESOURCE_URL`: explicit canonical endpoint URL, e.g. `https://datateknologerna.org/mcp` (no trailing slash). Required when `MCP_ENABLED=True` (enforced by Django system checks `agentaccess.E001`-`E003`). Never derived blindly from the `Host` header in production. Each association site runs its own issuer and resource URL so tokens are never valid across sites.
- `MCP_RATE_LIMIT_PER_MINUTE`: defaults to `60` requests per minute per token.
- `MCP_MAX_REQUEST_BODY_BYTES`: defaults to `262144` (256 KB).

Reverse proxy requirements:

- **`nginx.conf`**: dedicated `location = /mcp` with `proxy_buffering off`, `proxy_read_timeout 300s`, `proxy_send_timeout 300s`, and `client_max_body_size 256k`.
- **Helm chart (`charts/date-website/`)**: configure `django.mcp.enabled`, `django.mcp.resourceUrl`, `django.mcp.rateLimitPerMinute`, and `ingress.mcp.proxyReadTimeoutSeconds`. When enabled alongside `ingress.enabled`, the chart renders a dedicated `<release>-mcp` Ingress for `/mcp` with buffering disabled and the configured read timeout.

## Testing & Verification

Run the test suite and linters:

```bash
date-test agentaccess
date-manage check
python scripts/validate_translations.py
uv run ruff check .
uv run ruff format --check .
uv run djlint --check templates/
uv run mypy .
```

Manual smoke-test checklist before enabling on a live association site:

1. **Personal token (Claude Code / Cursor)**: mint a scoped token in `/members/agent-access/`, configure `https://<host>/mcp` with `Authorization: Bearer <token>`, verify `tools/list` and a `staticpages` edit, and confirm the entry appears in admin history and `AgentAuditLog`.
2. **OAuth 2.1 custom connector (claude.ai)**: connect to `https://<host>/mcp`, verify RFC 9728 + RFC 8414 discovery, CIMD or DCR registration, consent screen scope reduction, and step-up `403 insufficient_scope` behavior.
3. **2025-era MCP client**: verify a client sending `initialize` with `MCP-Protocol-Version: 2025-06-18` connects and lists tools on the same `/mcp` endpoint.
