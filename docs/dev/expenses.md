# Expenses Development Notes

The `expenses` app lets a member claim reimbursement for a purchase they made on the association's behalf, attach the receipts, and get a PDF that is a filled copy of the association's reimbursement form, which the treasurer signs in the admin and files. It is installed for the `date` variant only.

## What it is not

There is no payment integration, no accounting export and no email notification. Approval records who decided and when; paying the money stays a manual bank transfer or cash handover. The signed PDF is the accounting record, so the app does not try to be one.

## Wiring

- `core/settings/date.py` lists `expenses` in its `get_installed_apps([...])` call, and sets `EXPENSES_ENABLED = env('EXPENSES_ENABLED', bool, True)`. No other variant does either.
- `EXPENSES_ENABLED` defaults to `False` in `core/settings/common.py`, beside `BOOKING_ENABLED`. `core/urls/date.py` mounts the `expenses` route key only when the flag is on, so a release can hide the public pages without changing the installed app list.
- `core/urls/common.py` has the `expenses` route key, mounted at `expenses/`.
- `core/tests/test_url_route_parity.py` pins the `expenses/` prefix and the `expenses:list` URL name for `date`, and lists `expenses:list` as forbidden for every other variant. Extend those lists when another variant adopts the app.

## Enabling the app for another association

The app is not tied to DaTe in its code. Another association turns it on with settings and one static file, then the same views, admin and PDF work for it:

1. Add `EXPENSES_ENABLED = True` to the variant's settings module, and add `'expenses'` to its `get_installed_apps([...])` list.
2. Add the `'expenses'` key to that variant's `build_urlpatterns(...)` list (or mount it conditionally like `core/urls/date.py` does with the flag).
3. Add the form mark at `static/<variant>/core/images/expense-form-logo.png`, or set `EXPENSES_FORM_LOGO` to another static path. Without either, the PDF falls back to the association's `CONTENT_VARIABLES["EVENT_TEMPLATE_LOGO"]`, so a new association gets its own mark before anyone draws the form asset.
4. Override `EXPENSES_PDF_TEXT` if the association's form uses other words. It is a dict merged over the DaTe defaults in `expenses/tasks.py`; `title`, `recipient`, `description`, `amount`, `payment`, `cash`, `bank`, `decision_date`, `signature` and `date` can each be replaced. A Finnish form, for example:

   ```python
   EXPENSES_PDF_TEXT = {
       "title": "KULUKORVAUS",
       "recipient": "Saaja",
       "description": "Mitä",
       "amount": "Summa",
       "payment": "Korvaus",
       "cash": "Käteinen",
       "bank": "Pankki, tilinumero:",
       "decision_date": "Päätöspäivä:",
       "signature": "Rahastonhoitajan allekirjoitus:",
       "date": "Päivä:",
   }
   ```

5. Move `expenses:list` from the forbidden list to the expected list for that variant in `core/tests/test_url_route_parity.py`.
6. Run `manage.py migrate` with that `PROJECT_NAME`, grant the staff group the `expenses` permissions, and add the navigation entry to `/expenses/`.

The app's own UI strings are already translated in `sv`, `en` and `fi`; a different role title in the admin wording needs a catalog override. The PDF layout is DaTe's form: the wording is configurable, but a form with different rows or column positions would need the geometry constants in `expenses/tasks.py` changed, not just the text.

## Data model

`ExpenseClaim` is one submitted claim:

- `recipient_name` (prefilled with the member's name, with a help text saying it is usually their own name and that it is the person who receives the payment), `description`, `amount` (EUR, two decimals, `MinValueValidator(0.01)`), `payment_method` (`cash`/`bank`) and `bank_account` (IBAN).
- `submitted_by` (`members.Member`, `on_delete=CASCADE`) and `submitted_at`. The cascade matches `members.SubscriptionPayment`: the app holds operational claims, while the signed PDF is what survives outside the database.
- `status` (`pending`/`approved`/`rejected`), `reviewed_by` (`SET_NULL`, so deleting the reviewer keeps the decision) and `reviewed_at`.
- `signature` (`ExpenseSignature`, `PROTECT`), `signed_by` (`SET_NULL`) and `treasurer_signature_date`. Only the signing admin action writes these three, and they are read-only in the change form: a claim is signed by stamping it, not by editing a field.
- `pdf` and `pdf_generated_at`, written by the Celery task.

`ExpenseClaim.clean()` is the one place the IBAN is checked: for `bank` it rejects an empty value, validates the account with `schwifty`, and stores `IBAN.formatted`. The site form and the admin change form both run model validation, so the rule applies in both. A non-bank claim clears `bank_account`. Two database `CheckConstraint`s back the same rules: `amount > 0`, and a bank claim cannot have an empty account. It also refuses to move a signed claim off `approved`, so a stamped claim cannot be turned into a rejected one without removing the signing first.

The model has `get_absolute_url()` (the member detail page), and `pdf_filename` is the download name, `kostnadsersattning-<pk>.pdf`.

`ExpenseReceipt` is one uploaded file. Its storage path is `expenses/receipts/<year>/<uuid>.<ext>`: the original name is never used, so a receipt cannot be guessed and a member's file name cannot leak into a URL. Only `jpg`, `jpeg`, `png`, `gif`, `webp` and `pdf` extensions are kept; anything else is dropped from the storage name. The model carries `FileExtensionValidator` and a size validator so an admin edit is checked too. `Meta.ordering` keeps receipts in upload order for the PDF.

`ExpenseSignature` is one signature image: a `name` that labels the row in the admin, the `image`, `is_active`, and the uploader and upload time. The storage path is `expenses/signatures/<uuid>.<ext>`. The image is capped at `MAX_SIGNATURE_BYTES` (2 MB) and `MAX_SIGNATURE_PIXELS` (20 megapixels), and `validate_signature_image` reads the content with Pillow, so a file that only pretends to be an image is refused at upload instead of leaving a signed document blank. `is_active` marks the row the signing action uses, and a partial `UniqueConstraint` (`condition=Q(is_active=True)`) allows exactly one active row. `save()` deactivates the previous active row in the same transaction, so renewing the signature for a new year is one save.

A claim points at the signature it was signed with, and `PROTECT` keeps that row from being deleted while it is referenced. Rebuilding a signed PDF therefore draws the signature that was actually used, not the one that happens to be active today.

Claims are ordered newest first. Deleting a claim cascades to its receipts; `django_cleanup` removes the stored files with the rows.

## Forms and upload limits

`expenses/forms.py` has one form, `ExpenseClaimForm`, and a multiple-file field:

- Up to `MAX_RECEIPTS` (10) files, at most `MAX_RECEIPT_BYTES` (10 MB) each and `MAX_TOTAL_BYTES` (30 MB) in total.
- Images are capped at `MAX_IMAGE_PIXELS` (40 megapixels, checked from the header before any decode) and PDFs at `MAX_PDF_PAGES` (50). Both keep a compressed file from expanding into a large allocation in the worker.
- The extension decides how a file is parsed and the parse decides whether it is accepted: images go through Pillow's `verify()`, PDFs through `pypdf` with the page tree forced so a truncated or password-protected file fails here rather than in the worker. The browser's `Content-Type` is not trusted; some devices send `application/octet-stream` for a good photo.
- Files are validated from the stream, not from a `read()` into memory. A 10 MB upload costs one stream, not a second copy.
- `MultipleFileInput` sets `allow_multiple_selected`, which Django honours in `FileInput.value_from_datadict`.

The view prefills `recipient_name` with the member's name on a GET. On a POST, claim and receipts are written in one `transaction.atomic`, and the PDF task is enqueued on commit with a local helper, so the worker cannot read a claim whose receipts are not committed yet. The helper logs and swallows a broker error: the claim is already committed, and a queue outage must not turn a saved submission into an error page. The admin action can rebuild the PDF later.

`ExpenseClaimForm` marks the controls it rejected with `aria-invalid`, points each one at its help and error block through `aria-describedby`, and starts the payment select on `Välj betalningsmetod` instead of the model's untranslated blank choice. The stylesheet colours a control from the same `aria-invalid` attribute, so the border the member sees and the state a screen reader announces cannot drift.

The submit page hides the account number row until **Banköverföring** is chosen, with a few lines of script in the template. It only hides the field: it stays in the form, the model still requires it for a bank claim, and a browser without the script shows it exactly as before.

The amount is the exception to the plain widgets: `localize_money_field` gives it a localised `DecimalField` and a `MoneyInput`, a text input with `inputmode="decimal"`. A member can type **25,50** or **25.50** and the field shows a stored amount back as **25,50**; the admin change form uses the same helper. The model's minimum message names its limit as **0,01**, so the rejected value and the message use one separator.

Every label, help text and message on the page is a `gettext` string, so the form follows the active site language. The catalogs carry all three UI languages (`sv`, `en`, `fi`), and the English and Finnish renderings are covered by a test. The printed PDF is separate: it stays Swedish unless the association sets `EXPENSES_PDF_TEXT`.

The signature is uploaded through the admin, so its checks live on the model as validators rather than in a site form.

## Views and access

All views use `@login_required`. `LOGIN_URL` is `members:login`.

- `expense_list` shows a member their own claims and staff every claim. The template shows the submitted-by column only to staff (`is_staff` in context).
- `expense_create` is the submission form and redirects to the new claim's detail page with a success message.
- `expense_detail` returns the claim only to its owner or to staff. Anyone else gets a 404, not a 403: the URL should not confirm that another member's claim exists.
- `receipt_file` serves one receipt to the claim's owner or staff, and sets `Cache-Control: private, no-store`. It always streams through Django (`FileResponse`) and never redirects to the storage URL. On S3 that costs one download through the web process, but the private bucket's URL is either unsigned or a one-hour presigned link depending on `AWS_S3_PRIVATE_CUSTOM_DOMAIN`, and neither is a guarantee a replayed link has to respect.
- `download_pdf` is staff-only and returns the generated PDF as an attachment named `kostnadsersattning-<pk>.pdf`. Members do not see the generated PDF; it is the treasurer's working copy.
- `signature_image` is staff-only and streams the stored signature, so the admin preview works against private storage without a storage URL. It sets the same `Cache-Control` header as the other file views.

A missing file in storage produces a 404 on the three file views and a log line under the `date` logger.

## The PDF task

`expenses/tasks.py` defines `generate_expense_pdf(expense_id)`, a Celery task discovered through `app.autodiscover_tasks()`. It runs once when a claim is submitted, again from the admin action "Generera PDF på nytt", and after the claim is signed or its signing is removed.

The document is a filled copy of the association's printed reimbursement form, built with ReportLab on A4:

1. The mark the form carries: `settings.EXPENSES_FORM_LOGO`, which defaults to `core/images/expense-form-logo.png` and resolves through the static file finders to the variant's own file, with the association's `EVENT_TEMPLATE_LOGO` as the fallback. It is drawn behind the title block at the form's own place, with `ASSOCIATION_NAME_FULL` and the title beside it. A name or title too long for the page shrinks with `_fit_size`, and a mark that cannot be read is logged and skipped.
2. The form's four fields: `Mottagare`, `Vad`, `Summa` with the euro sign and a decimal comma, and `Ersättning` with a ticked box for cash or for the bank account.
3. `Beslutsdatum`, from `reviewed_at`.
4. `Skattmästarens underskrift`, with the claim's signature image on the rule, and `Datum` from `treasurer_signature_date`.
5. The image receipts, flowed onto as many pages as they need. Each is scaled to the content width and never enlarged past its own pixel size, so a short receipt shares its page with the next one and a full-page photo starts a new one. PDF receipts are appended afterwards with `pypdf` with their own pages unchanged, one at a time, so the whole set is never held in memory together. A digital receipt from a shop therefore arrives as the shop sent it, after the photo pages.

The layout is pinned by the constants at the top of the module, which are the positions measured from the association's Word form: A4 with a 2.54 cm `MARGIN`, Times, the mark at `LOGO_LEFT` and `LOGO_BOTTOM`, the title baselines, `FIRST_ROW_BASELINE` with a 43.05 pt `ROW_PITCH`, the `CHECKBOX_*` boxes and the `DECISION_GAP`, `SIGNATURE_GAP` and `DATE_GAP` rows. A generated page therefore lines up with a hand-filled one. The signature image is drawn inside `SIGNATURE_WIDTH` by `SIGNATURE_HEIGHT`, anchored to the bottom left of its rule with the aspect ratio kept, from the signature the claim was signed with rather than the active one. An unsigned claim draws the same form with the signing rows blank, so a signed PDF is the paper form with the signing filled in. A signature whose stored file cannot be read is logged and skipped: a storage problem costs the signature, not the document.

The form's note asking the filler to insert the receipt picture is not printed: the system attaches the receipts itself. A long `description` wraps in the value column and continues on a new page without repeating its label, and the decision block moves to a fresh page rather than splitting when it would not fit. An image receipt that cannot be read is marked on the page with its receipt number, and a PDF receipt that cannot be appended gets a readable stand-in page instead of a blank one; both failures are logged. A new PDF is stored and its database reference committed before the previous object is deleted, so a failed regeneration leaves the working copy in place. Text is sanitised to cp1252, the encoding behind reportlab's built-in fonts, so the euro sign and the Swedish letters print and anything outside it becomes `?` instead of raising.

The PDF text is deliberately fixed, not translated: it is the paper form the treasurer signs, and it is generated by a worker with no request language. The DaTe wording lives in `PDF_TEXT` in `expenses/tasks.py`, and `settings.EXPENSES_PDF_TEXT` replaces any label for an association whose form reads differently; the web UI around it is fully translated.

## Admin

`ExpenseClaimAdmin` uses `core.admin_base.ModelAdmin` to pick up Unfold when enabled. The read-only receipt inline uses `CompactTabularInline` to omit the repeated row title in Unfold. Each row links to the authenticated receipt view. The inline refuses both adds and deletes because the signed PDF was built from exactly those files. The admin has no add permission: a claim is submitted from the site, and the add form could not set the read-only `submitted_by`.

The two decision actions update only the claims still `pending`, with `queryset.update(...)`, set `reviewed_by` to the acting staff member and `reviewed_at` to `timezone.localdate()`, and report how many rows were skipped because a decision already existed. Deciding does not sign anything. A `Signering` filter narrows the list to signed or unsigned claims, so the signing run starts from the claims that still need it.

"Stämpla skattmästarens signatur" writes `signature`, `signed_by` and `treasurer_signature_date` on the selected claims and queues their rebuild, so the record and the image arrive together. Claims that already have a signature, or that are not approved, are skipped and counted. If the rebuild cannot be queued, the three fields are put back: a claim is signed when its PDF shows the signature. "Ta bort signaturen" clears the three fields and rebuilds the PDF, and it restores them if the rebuild cannot be queued, so the record and the file do not drift apart. "Generera PDF på nytt" queues one task per selected claim and reports a per-claim enqueue failure instead of returning a 500 after some tasks were queued.

`ExpenseSignatureAdmin` is the upload surface. `save_model` records the uploader on create, and the read-only preview renders the image through `expenses:signature-image`. It refuses to delete a row that a claim was signed with. `ExpenseSignatureForm` skips the one-active constraint check for a row that is being activated: `save()` meets the constraint by deactivating the previous row, and validating it against the pre-save state would refuse every renewal.

The image field uses `core.admin_widgets.SafeAdminFileWidget`, the same upload widget the gallery, publications and exam bank admins use. With Unfold on, that is Unfold's own file widget, so the field has the same border, file row and upload and download buttons as the other apps instead of a bare browser file input, and a stored file whose URL cannot resolve does not break the page. The authenticated preview stays a separate read-only field because the image lives in private storage.

The editor-facing workflow is in `docs/admin/expenses.md`.

## Templates and static files

- `templates/common/expenses/list.html`, `create.html` and `detail.html`.
- `templates/common/expenses/partials/status_badge.html` is shared by the list and the detail page so the status labels and badge colours cannot drift.
- `static/common/expenses/css/expenses.css` carries the receipt thumbnail, the border on a rejected control and the table text colour. The table selector is a class (`.expenses-table`), not an id, and the sheet follows the shared-CSS rules in `docs/dev/css.md`.
- `static/date/core/images/expense-form-logo.png` is the mark the claim PDF carries, the same one the association's printed form uses. It is deliberately not named `headerlogo.png`: that path would override the logo on every date page.

Receipts are rendered inline only for images; PDF receipts are a link. Both go through `expenses:receipt`, never a storage URL.

## Translations

Swedish is the source language, and every user-facing string has `sv`, `en` and `fi` entries in `locale/*/LC_MESSAGES/django.po`. The admin sidebar has an **Expenses** group with **Expense claims** for a reader holding `expenses.view_expenseclaim` and **Skattmästarens signatur** for one holding `expenses.view_expensesignature`; like the other app groups in `core/admin_ui.py`, each link drops out when its permission or URL name does not resolve, so the group is absent on an association that does not install the app.

After changing strings, run the commands in `docs/dev/translations.md` and `uv run python scripts/validate_translations.py`. The entries for this app were added to the catalogs by hand because regenerating them rewrapped the whole file; a future `makemessages` run is still the rule for new strings.

## Tests

```bash
uv run python manage.py test expenses
```

Through the Docker helper, after `source env.sh`:

```bash
date-test expenses
```

Both run with `core.settings.test` (in-memory SQLite, compiled translations). `expenses/tests.py` covers the model rules and the check constraints, the form's file limits and content checks, every view's access rule and status code, the create flow including the on-commit task enqueue, the PDF task against image and PDF receipts including how many share a page, the form's labels and dates on the claim page, the one-active signature rule and the signature image checks, the stamped PDF (the image and the signing date, and an old signature surviving a rotation), the admin actions including their rollback when a rebuild cannot be queued, the signing filter, the invalid-control markup on the site form, and the rule that a signed claim cannot leave the approved status. Routing is covered by `core/tests/test_url_route_parity.py`.

## Finding the page

The page is not placed in a code-managed menu. Like `/attendance/`, the link belongs to the editor-managed navigation: add a Static Page Nav or Static URL entry pointing at `/expenses/`, and it disappears again when an editor removes it.

## Known limits

- A member can submit any number of claims and there is no rate limit. The form caps files and bytes, not submissions.
- The claim list is paginated at `CLAIMS_PER_PAGE` (50).
- There is no notification email to the treasurer and no reminder; the admin is the place to watch.
- A claim's `submitted_by` cascades, so deleting a member deletes their claims and receipt files. Export the signed PDFs first if a deletion request has to keep the financial record.
- The PDF is generated once and not regenerated when a receipt is added through the admin. Receipts cannot be added or removed in the admin, so the only path to a new receipt is a new claim; the action exists for a manual regeneration after a storage or rendering problem, and it keeps the signing.
- The treasurer is not modelled as a role. Whoever holds `expenses.change_expenseclaim` can stamp an approved claim with the active signature, and whoever holds the signature permissions can upload it, so the association's groups decide who signs.
- The uploaded signature is a picture, not a cryptographic signature. Anyone who can open the preview can copy it, and a stamp proves only that a staff account applied it; `signed_by` is the only record of who did.
- Removing a signing rewrites the record and the PDF. Django's admin log records which claims the action touched, but the app keeps no separate audit trail of a stamp that was removed.
- The form is one page plus the receipts. A description long enough to need a second page pushes the decision and signature rows there, which reads unlike the paper form but keeps every field.
- In a `DEBUG` deployment Django serves `MEDIA_ROOT` under `MEDIA_URL`, so a receipt's or signature's UUID path is reachable without the login check. That is local development only; production does not serve private media that way, and the file views stream through Django regardless.
