# Alumni

Alumni is an optional feature: the board of each association turns it on. If you do not see it in your admin, your site does not use it.

## Purpose
Handle registrations and contact updates for the association's alumni. Submissions are stored in a Google Sheet and notification emails go to the recipients the board has chosen.

## Daily Workflow

![The recipient list](images/alumni-add.png)

*The recipient list decides who hears about a new signup.*

1. Share the public signup form at `/alumni/signup/` with prospective alumni.
2. Monitor your inbox for two types of messages:
   - **New member** confirmations, sent to the recipients the board has configured.
   - **Update requests** containing a token link that members use to edit their details.
3. Signups are also written to the association's alumni Google Sheet, usually on the `members` worksheet. Use the sheet to process membership fees and status.

## Managing Update Tokens
1. Alumni who want to update their data visit `/alumni/update/` and enter their email plus captcha.
2. The system emails them a time-limited link containing a token.
3. After the form is submitted, the link stops working on its own. Nothing is needed from you unless the email bounces.

## Troubleshooting
- **Duplicate email**: if someone gets "Email already registered", ask them to use the update flow instead of the signup form.
- **Token expired**: tokens last 24 hours. Direct the alumni back to `/alumni/update/` to request a fresh email.
- **Captcha failing**: ensure Cloudflare Turnstile keys are valid in the environment; otherwise the form will keep reloading.

## Data Exports
- All data lives in Google Sheets. Filter by the `audit_log` worksheet to review historical actions (CREATE/UPDATE) if you need to audit changes.
