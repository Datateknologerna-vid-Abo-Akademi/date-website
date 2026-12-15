# Expenses Development Notes

The `expenses` app lets a member claim reimbursement for a purchase they made on the association's behalf, attach the receipts, and get a PDF that is a filled copy of the association's reimbursement form, which the treasurer signs in the admin and files. It is installed for the `date` variant only.

## What it is not

There is no payment integration and no accounting export. Approval records who decided, on which date and why; paying the money stays a manual bank transfer or cash handover, and the app only records the day it was paid. The signed PDF is the accounting record, so the app does not try to be one. It sends two mails: one to the board when a claim is submitted and one to the member when the board decides it.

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
- `status` (`pending`/`approved`/`rejected`), `reviewed_by` (`SET_NULL`, so deleting the reviewer keeps the decision), `reviewed_at` (labelled **Beslutsdatum**: the date the board decided, which the decision actions ask for, not the day somebody clicked) and `decision_note` (**Motivering**, shown to the member and required for a rejection).
- `signature` (`ExpenseSignature`, `PROTECT`), `signed_by` (`SET_NULL`) and `treasurer_signature_date`. Only the `sign` and `unsign` steps write these three, and they are read-only in the change form: a claim is signed by stamping it, not by editing a field.
- `paid_at` (**Betald**), the day the money was paid. It is a date rather than a fourth status on purpose: a paid claim is still the approved, signed claim its PDF shows, and `status` is one of the fingerprinted values in `pdf_state.RENDERED_FIELDS`, so a status change would mark every paid claim's signed PDF stale and force a rebuild that changes nothing on the page. A set `paid_at` is what moves a claim to the admin archive. Only the `pay` and `unpay` steps write it.
- `stage` folds `status`, `signature` and `paid_at` into the workflow stage (`pending`, `rejected`, `approved`, `signed`, `paid`), and `ExpenseClaim.in_stages(...)` is the same thing as a database filter. The admin's buttons read the first and its guarded updates filter on the second, so a button is never offered for a step its update would refuse; `TreasurerWorkflowTests` checks that the two agree for every stage.
- `pdf`, `pdf_generated_at` and `pdf_source_state`, written by the Celery task. `pdf_source_state` is a fingerprint of the claim values the file was drawn from, and `pdf_is_current` compares it with the claim: a document that no longer matches the record is not offered for download.

`ExpenseClaim.clean()` is the one place the IBAN is checked: for `bank` it rejects an empty value, validates the account with `schwifty`, and stores `IBAN.formatted`. The site form and the admin change form both run model validation, so the rule applies in both. A non-bank claim clears `bank_account`. Two database `CheckConstraint`s back the same rules: `amount > 0`, and a bank claim cannot have an empty account. It refuses a `paid_at` on an unsigned claim, backed by a third constraint (`paid_at IS NULL OR signature IS NOT NULL`), so the order decision, signing, payment holds in the database too. It also refuses to move a signed claim off `approved`, so a stamped claim cannot be turned into a rejected one without removing the signing first, and the admin change form makes the values a signed PDF was drawn from read-only while the signing is there (see Admin).

The model has `get_absolute_url()` (the member detail page), and `pdf_filename` is the download name, `kostnadsersattning-<pk>.pdf`.

`ExpenseReceipt` is one uploaded file. Its storage path is `expenses/receipts/<year>/<uuid>.<ext>`: the original name is never used, so a receipt cannot be guessed and a member's file name cannot leak into a URL. Only `jpg`, `jpeg`, `png`, `gif`, `webp` and `pdf` extensions are kept; anything else is dropped from the storage name. The model carries `FileExtensionValidator` and a size validator so an admin edit is checked too. `Meta.ordering` keeps receipts in upload order for the PDF.

`ExpenseSignature` is one signature image: a `name` that labels the row in the admin, the `image`, `scale` (**Storlek (%)**, 50–150, default 100), `is_active`, and the uploader and upload time. The storage path is `expenses/signatures/<uuid>.<ext>`. The image is capped at `MAX_SIGNATURE_BYTES` (2 MB) and `MAX_SIGNATURE_PIXELS` (20 megapixels), and `validate_signature_image` reads the content with Pillow, so a file that only pretends to be an image is refused at upload instead of leaving a signed document blank. `is_active` marks the row the signing action uses, and a partial `UniqueConstraint` (`condition=Q(is_active=True)`) allows exactly one active row. `save()` deactivates the previous active row in the same transaction, so renewing the signature for a new year is one save.

A claim points at the signature it was signed with, and `PROTECT` keeps that row from being deleted while it is referenced. Rebuilding a signed PDF therefore draws the signature that was actually used, not the one that happens to be active today.

Claims are ordered newest first. Deleting a claim cascades to its receipts; `django_cleanup` removes the stored files with the rows.

The `0006` migration only adds columns. The rule that a paid claim is signed lives in `ExpenseClaim.clean()` and in the steps for this release; its database constraint is meant for the next one, because the previous release's "Ta bort signaturen" does not know `paid_at` and would hit the constraint on a paid claim during the blue-green overlap or after a rollback. That release has to handle the rows the overlap can leave behind, paid claims without a signature, before adding the constraint, or its migration fails on them. Until then such a claim cannot be saved in the change form (the workflow rules in `clean()` are raised as errors on the claim, not on a field, because the change form shows those fields read-only and Django turns an error on a missing field into a 500), and its **Ångra betalningen** button is the way out. `decision_note` and `scale` are NOT NULL, so they carry a `db_default` as well as a `default`: during a blue-green deploy the previous release still inserts rows without them, and the database default keeps those inserts working.

## Forms and upload limits

`expenses/forms.py` has one form, `ExpenseClaimForm`, and a multiple-file field:

- Up to `MAX_RECEIPTS` (10) files, at most `MAX_RECEIPT_BYTES` (10 MB) each and `MAX_TOTAL_BYTES` (30 MB) in total.
- Images are capped at `MAX_IMAGE_PIXELS` (40 megapixels, checked from the header before any decode) and PDFs at `MAX_PDF_PAGES` (50). Both keep a compressed file from expanding into a large allocation in the worker.
- The extension decides how a file is parsed and the parse decides whether it is accepted: images go through Pillow's `verify()`, PDFs through `pypdf` with the page tree forced so a truncated or password-protected file fails here rather than in the worker. The browser's `Content-Type` is not trusted; some devices send `application/octet-stream` for a good photo.
- Files are validated from the stream, not from a `read()` into memory. A 10 MB upload costs one stream, not a second copy.
- `MultipleFileInput` sets `allow_multiple_selected`, which Django honours in `FileInput.value_from_datadict`.

The view prefills `recipient_name` with the member's name on a GET. On a POST, claim and receipts are written in one `transaction.atomic`, and the PDF task is enqueued on commit with a local helper, so the worker cannot read a claim whose receipts are not committed yet. The helper logs and swallows a broker error: the claim is already committed, and a queue outage must not turn a saved submission into an error page. The admin action can rebuild the PDF later.

The same commit queues the board's mail (`expenses.emails.notify_board`) through `core.utils.send_email_task`, to `CONTENT_VARIABLES["ASSOCIATION_EMAIL"]` (`date@abo.fi` on DaTe); a variant without that address sends nothing. The body is `templates/common/expenses/email/new_claim.txt`: number, recipient, amount, payment method, submitter, description and a link to the admin change page built with `core.utils.site_base`. The IBAN and the receipts are deliberately left out of a shared mailbox; the link opens them behind the permission check. The mail is rendered in `settings.LANGUAGE_CODE` whatever language the member browsed in, because the board reads it. A broker error is logged and swallowed like the PDF one.

`ExpenseClaimForm` marks the controls it rejected with `aria-invalid`, points each one at its help and error block through `aria-describedby`, and starts the payment select on `Välj betalningsmetod` instead of the model's untranslated blank choice. A field error and a model validation error are treated the same way: the model raises one error carrying an error dict, so the form reads the keys of that dict and marks those controls. The stylesheet colours a control from the same `aria-invalid` attribute, so the border the member sees and the state a screen reader announces cannot drift.

The submit page hides the account number row until **Banköverföring** is chosen, with a few lines of script in the template. It only hides the field: it stays in the form, the model still requires it for a bank claim, and a browser without the script shows it exactly as before.

The amount is the exception to the plain widgets: `localize_money_field` gives it a localised `DecimalField` and a `MoneyInput`, a text input with `inputmode="decimal"`. The separator follows the active UI language: the Swedish and Finnish pages accept **25,50** and **25.50**, the English page takes the dot and refuses the comma, and a stored amount is shown back in the same format. The admin change form uses the same helper. The model's minimum message names its limit the way the Swedish page writes amounts (**0,01**), and the catalogs translate it.

Every label, help text and message on the page is a `gettext` string, so the form follows the active site language. The catalogs carry all three UI languages (`sv`, `en`, `fi`), and the English and Finnish renderings are covered by a test. The printed PDF is separate: it stays Swedish unless the association sets `EXPENSES_PDF_TEXT`.

The signature is uploaded through the admin, so its checks live on the model as validators rather than in a site form.

## Views and access

All views use `@login_required`. `LOGIN_URL` is `members:login`.

- `expense_list` shows every signed-in member their own claims, board included. The board reviews claims from the notification mail and the admin, so the site tab never lists another member's claim, bank account or receipts.
- `expense_create` is the submission form and redirects to the new claim's detail page with a success message.
- `expense_detail` returns the claim only to the member who submitted it. Anyone else gets a 404, not a 403: the URL should not confirm that another member's claim exists. The page shows the decision: a rejected claim opens with the board's **Motivering**, an approved one says it will be paid, a paid one gives the payment date, and the decision date and decider are listed with the claim. Because of this the admin sets `view_on_site = False`.
- `receipt_file` serves one receipt to the claim's owner or such a reader, and sets `Cache-Control: private, no-store`. It always streams through Django (`FileResponse`) and never redirects to the storage URL. On S3 that costs one download through the web process, but the private bucket's URL is either unsigned or a one-hour presigned link depending on `AWS_S3_PRIVATE_CUSTOM_DOMAIN`, and neither is a guarantee a replayed link has to respect.
- `receipt_file` and `download_pdf` keep serving a reader with the claim permission, because the admin's receipt and PDF links point at them.
- `download_pdf` needs the claim permission and returns the generated PDF as an attachment named `kostnadsersattning-<pk>.pdf`, but only while `pdf_is_current` is true. A claim that was signed or edited after the file was built has a stale document: the view answers 404 instead of handing out a PDF that disagrees with the record, and the admin says the PDF is not up to date. Members do not see the generated PDF; it is the treasurer's working copy.
- `signature_image` needs `expenses.view_expensesignature` or `expenses.change_expensesignature` and streams the stored signature, so the admin preview works against private storage without a storage URL. It sets the same `Cache-Control` header as the other file views.
- `signature_preview` needs the same permission and returns, inline, the claim form signed with that signature: `tasks.build_signature_preview` runs the real `_build_document` on an unsaved sample claim with no receipts, so the preview cannot drift from the printed layout. Nothing is stored, so trying a size costs nothing, and the treasurer can check it before ticking **Aktiv**.

The views check permissions with `has_perm`, not `is_staff`, and use the same permissions as the admin and the sidebar group. A change permission counts as read access, as it does in `core/admin_ui.py`: otherwise the admin would render a receipt or PDF link that answers 404 for a change-only reader. On DaTe the staff groups also include the photographer and the vote counters, and being staff must not by itself read a member's bank account, receipts or the treasurer's signature. A member's own claim is readable without any expenses permission.

A missing file in storage produces a 404 on the three file views and a log line under the `date` logger.

## The PDF task

`expenses/tasks.py` defines `generate_expense_pdf(expense_id)`, a Celery task discovered through `app.autodiscover_tasks()`. It runs once when a claim is submitted, again from the admin action "Generera PDF på nytt", when the admin saves a changed claim, after the decision actions, and after the claim is signed or its signing is removed.

Two builds for one claim can overlap, for example when a signature is stamped right after another was removed, and the build that finishes last is not necessarily the one that rendered the current record. The task takes the claim's values before it renders (the fields in `expenses/pdf_state.py`) and, when the document is ready, opens a short row lock and compares them with the row again. Only a build whose values still match replaces the pointer; a build that lost the race deletes its own upload and leaves the file to the build queued for the newer state. The lock covers the pointer swap, not the rendering or the receipt reads, so a worker never holds a transaction open for the whole job. A failed row update also deletes the just-uploaded object, so a private PDF is not left orphaned by an error.

The digest of the rendered values is stored with the file. `ExpenseClaim.pdf_is_current` compares it with the claim, which is what keeps a document that a later signing or edit has outdated from being offered as the current one.

The document is a filled copy of the association's printed reimbursement form, built with ReportLab on A4:

1. The mark the form carries: `settings.EXPENSES_FORM_LOGO`, which defaults to `core/images/expense-form-logo.png` and resolves through the static file finders to the variant's own file, with the association's `EVENT_TEMPLATE_LOGO` as the fallback. Its visible pixels, not the transparent padding in the asset, are aligned to the right content margin, and the association name is fitted into the room left of it. A name that cannot shrink below `NAME_MIN_SIZE` without touching the mark takes the room from the mark instead, at a lower bound of `LOGO_MIN_WIDTH`; a mark with no room left is skipped rather than drawn over the name. A name or title too long for the page shrinks with `_fit_size`, and a mark that cannot be read is logged and skipped.
2. The form's four fields: `Mottagare`, `Vad`, `Summa` with the euro sign and a decimal comma, and `Ersättning` with a ticked box for cash or for the bank account.
3. `Beslutsdatum`, from `reviewed_at`.
4. `Skattmästarens underskrift`, with the claim's signature image on the rule, and `Datum` from `treasurer_signature_date`.
5. The image receipts, flowed onto as many pages as they need. Each is scaled to the content width and never enlarged past its own pixel size, so a short receipt shares its page with the next one and a full-page photo starts a new one. A phone photo is turned upright from its EXIF orientation before it is drawn: the pixels are stored sideways with the tag that says which way is up, and reportlab would otherwise draw it on its side. The picture is also decoded at open time, not when the page is drawn, so a truncated file that passes the form's header check costs a stand-in page instead of aborting the build. PDF receipts are appended afterwards with `pypdf` with their own pages unchanged. `PdfWriter` keeps every page until it writes the merged document, so the finished set is assembled in memory once, and `writer.write()` then produces the output buffer as a second full copy; receipts are read one file at a time, which keeps the peak at those two copies rather than one per receipt. A digital receipt from a shop therefore arrives as the shop sent it, after the photo pages.

The layout is pinned by the constants at the top of the module, which are the positions measured from the association's Word form: A4 with a 2.54 cm `MARGIN`, the bundled Liberation Serif, the mark's box at `LOGO_BOTTOM`, right-aligned by its visible pixels and fitted against the name with `HEADER_GAP`, the title baselines, `FIRST_ROW_BASELINE` with a 43.05 pt `ROW_PITCH`, the `CHECKBOX_*` boxes and the `DECISION_GAP`, `SIGNATURE_GAP` and `DATE_GAP` rows. The date row is deliberately further from the signature rule than the Word file measured, because at the measured gap the two rows read as one line. A generated page therefore lines up with a hand-filled one.

The two faces are `expenses/fonts/LiberationSerif-Regular.ttf` and `-Bold.ttf`, registered at import and embedded in the PDF with their widths. This is not cosmetic: reportlab's standard Times only names a face, without a font program or a `/Widths` array, so every viewer supplies its own metrics. A viewer whose fallback is a wider serif advances the glyphs further than the generator measured, and the name runs into the mark, the labels run over their rules and the euro sign runs into the amount. Liberation Serif is metric-compatible with the Times New Roman of the Word form, so embedding it keeps both the hand-filled alignment and the same page in every viewer. The font files are under the SIL Open Font License, kept beside them in `expenses/fonts/LICENSE.txt`.

The signature image is drawn as uploaded, inside `SIGNATURE_WIDTH` by `SIGNATURE_HEIGHT` times the signature's `scale` (a wide signature at a large size stops at the right margin), anchored to the bottom left of its rule with the aspect ratio kept, from the signature the claim was signed with rather than the active one. An unsigned claim draws the same form with the signing rows blank, so a signed PDF is the paper form with the signing filled in. A claim that carries a signature must have that image on the rule: a signature whose stored file cannot be read fails the build instead of storing a document with a blank signature line, and the claim keeps its previous file only until a rebuild succeeds. A signed claim is therefore never represented by a PDF that does not show the signature.

The form's note asking the filler to insert the receipt picture is not printed: the system attaches the receipts itself. A long `description` wraps in the value column and continues on a new page without repeating its label, and a line break in the value is kept as a line break. A page break starts reportlab with its default font again, so the continuation is explicitly re-set to the form's Liberation Serif 14 before it is drawn; otherwise the wrapped width and the drawn width would disagree. A row label that a variant makes too long through `EXPENSES_PDF_TEXT` is shrunk with `_fit_size` until it stays left of its value column or its rule, so a longer word cannot push the layout off the page. A token wider than the column, such as a URL, is broken to fit instead of running past the right edge, and the `Ersättning` row wraps a long account number the same way. The `Summa` and `Ersättning` rows and the decision block move to a fresh page rather than being drawn into the bottom margin or split, so a long description cannot cost the page its amount or IBAN. An image receipt that cannot be read is marked on the page with its receipt number, and a PDF receipt that cannot be appended gets a readable stand-in page instead of a blank one; both failures are logged. A new PDF is stored and its database reference committed before the previous object is deleted, so a failed regeneration leaves the working copy in place. Text is sanitised to cp1252, the repertoire the printed form has always used, so the euro sign and the Swedish letters print and anything outside it becomes `?` instead of raising.

The PDF text is deliberately fixed, not translated: it is the paper form the treasurer signs, and it is generated by a worker with no request language. The DaTe wording lives in `PDF_TEXT` in `expenses/tasks.py`, and `settings.EXPENSES_PDF_TEXT` replaces any label for an association whose form reads differently; the web UI around it is fully translated.

## Admin

`ExpenseClaimAdmin` uses `core.admin_base.ModelAdmin` to pick up Unfold when enabled. The read-only receipt inline uses `CompactTabularInline` to omit the repeated row title in Unfold. Each row links to the authenticated receipt view. The inline refuses both adds and deletes because the signed PDF was built from exactly those files. The admin has no add permission: a claim is submitted from the site, and the add form could not set the read-only `submitted_by`.

The decision (`status`, `reviewed_by`, `reviewed_at`) is read-only in the change form for every claim. It is made, and undone, only through the steps described below, which write the date, the decider and the reason together: editing one of them in the change form could leave the reason or the date of an earlier decision under a new one. A signed claim is read-only in the change form as well. `get_readonly_fields` adds the other values the PDF is drawn from (`recipient_name`, `description`, `amount`, `payment_method`, `bank_account`) while the claim carries a signature, so a rebuilt PDF cannot put the treasurer's signature under values the treasurer never saw. Corrections take the same route as a correction to the stamped paper: remove the signing, edit, sign again. A form without changes writes nothing. When something did change, `save_model` writes only the fields the form owns (`obj.save(update_fields=form.changed_data)`) and queues the rebuild on commit. Saving the whole instance would write back the signing and PDF columns that a concurrent signing or rebuild changed while the form was open, silently undoing it.

`decision_note` is read-only while a claim is pending, because a reason written there would show on the member's page as the reason for a decision that does not exist; the decision step asks for it. Afterwards it stays editable so a reason can be corrected, and `ExpenseClaimAdminForm.clean_decision_note` refuses to blank it on a rejected claim. `paid_at` is read-only: the `pay` and `unpay` steps write it. `save_model` queues a rebuild only when a field in `RENDERED_FIELDS` changed, and the note is not on the PDF.

Every change of stage is a step in the `STEPS` table in `expenses/admin.py`: `approve` and `reject` (pending to decided, with `DecisionForm`), `sign` (approved to signed, with the active signature and today's date), `pay` (signed to paid, with `PaymentForm`), and the undo steps `reset` (decided and unsigned to pending, clearing the decider, the date and the reason), `unsign` (signed and unpaid to approved) and `unpay` (paid to signed). `_move` makes a step as one `update()` filtered on the stages it starts from, so a claim another admin moved after the page was drawn is counted as skipped instead of being overwritten, and it writes each move to the claim's history with `log_change`. `sign` and `unsign` queue the PDF at once and put the three signing fields back if that fails, because a claim is signed when its PDF shows the signature. `approve`, `reject` and `reset` queue the rebuild on commit, because the printed form carries the decision date, and `approve` and `reject` also mail the member on commit through `expenses.emails.notify_member`: the decision, its date, the reason and a link to the claim page, in `settings.LANGUAGE_CODE`, and nothing when the member has no address. `pay` and `unpay` change nothing on the PDF.

Steps start from three places. The list has a **Nästa steg** column, added in `get_list_display` only for a user with the change permission, with the forward steps the row's stage allows. The change page has an **Åtgärder** field (`next_steps`) with the same buttons plus the undo steps, which are deliberately not in the list, so no undo is one click from it. Each button opens `step_view` (`<pk>/step/<name>/`), which checks the change permission, redirects with a warning when the claim has already left the step's start stage, and otherwise shows the confirmation page: the step's date and reason, or what an undo removes. Its `next` parameter brings the admin back to the list with its filters and is checked with `url_has_allowed_host_and_scheme`. The action menu keeps the four forward steps for several claims at once (`mark_approved`, `mark_rejected`, `stamp_signature`, `mark_paid`) through the same page, which then posts the action and the selection back with `apply` set, plus "Generera PDF på nytt", which queues one task per claim and reports a per-claim enqueue failure instead of returning a 500 after some tasks were queued. The dates are native date inputs posting ISO, so the fields name `%Y-%m-%d` as their input format (the Finnish formats would not accept it), and a date after today is refused.

`ArchiveFilter` (**Arkiv**) is the archive: its default choice, relabelled **Obetalda** from Django's "All", hides the claims with a `paid_at`, **Betalda** shows only them and **Alla** shows both. A `Signering` filter narrows the list to signed or unsigned claims.

Admin links to the site views are resolved through a helper that returns `None` when the route is not mounted. With `EXPENSES_ENABLED=False` the site routes are gone while the admin still holds the claims, and the claim and signature change pages then show the link labels as text instead of raising `NoReverseMatch`. The PDF link is withheld while `pdf_is_current` is false, because the stored file then belongs to an older state of the claim.

`ExpenseSignatureAdmin` is the upload surface. `save_model` records the uploader on create, the read-only preview renders the image through `expenses:signature-image`, and **På blanketten** links `expenses:signature-preview` once the row is saved. `scale` becomes read-only together with the image once a claim has been signed with the row, so a rebuilt old PDF draws the signature at the size it was signed with. It refuses to delete a row that a claim was signed with, and `get_fields` removes the `image` field from a row that a claim was signed with: a claim points at the row and the renderer reads its current image, so a replacement would rewrite signatures on claims signed under the old one. Replacing the picture means uploading a new signature row. A reader without change permission gets the same treatment, which also keeps the stock read-only `FileField` from rendering the private file's storage URL. `ExpenseSignatureForm` skips the one-active constraint check for a row that is being activated: `save()` meets the constraint by deactivating the previous row, and validating it against the pre-save state would refuse every renewal.

The image field uses `expenses.admin.PrivateSignatureWidget`, a `core.admin_widgets.SafeAdminFileWidget` whose `is_initial` is false. With Unfold on, that is Unfold's own file widget, so the field has the same border and upload control as the other apps instead of a bare browser file input, and a stored file whose URL cannot resolve does not break the page. It never renders the stored file's URL: the image lives in private storage, where that URL is either unsigned or a presigned S3 link that outlives the permission check, so the field shows only the upload control and the authenticated preview beside it is what displays the current signature.

The editor-facing workflow is in `docs/public/admin/expenses.md`.

## Templates and static files

- `templates/common/expenses/list.html`, `create.html` and `detail.html`. All three render in the site's standard page card (`container-md min-vh-100 container-margin-top`, then `container-size`, then `content`), the same structure and padding the booking and members pages use.
- The claim list is wider than the shared 800px page column: `.expenses-page` raises that column's `max-width` on the list only, because the row carries eight columns. It still renders the same card, and the table works down the breakpoints: the row number and recipient drop below `sm`, the payment method below `md`, the submitted date and submitter below `lg`, and the currency suffix and cell padding shrink so a phone shows the description, amount, status and **Visa** without a sideways scroll. The sheet does not add a breakpoint to the frozen set in `docs/dev/css.md`; it reuses the existing `max-width: 767.98px` one.
- `templates/common/expenses/partials/status_badge.html` is shared by the list and the detail page so the status labels and badge colours cannot drift. A paid claim shows **Betald** whatever its status.
- `templates/common/expenses/email/new_claim.txt` is the board's mail and `decision.txt` the member's; both use `{% autoescape off %}` because they are plain text, and `expenses/emails.py` renders and queues them.
- `templates/common/admin/expenses/expenseclaim/action_form.html` is the confirmation page every step shares, for one claim from its button or for several from the action menu. Its form takes Unfold's input classes through `_admin_input_attrs`, because a form the app renders itself does not get them from Unfold's widgets.
- `static/common/expenses/css/expenses.css` carries the receipt thumbnail, the rejected control's border, the table text colour and the pager. The list paginates itself, so `.expenses-pagination` repeats the look of the shared table pagination, which `core/css/pagination.css` scopes to django-tables2's `.table-container`. Bootstrap's form text and `.text-danger` are tuned for a white page, so the help and error text read `--helpText` and `--warning` from the association palette; every token is read with a literal fallback. The table selector is a class (`.expenses-table`), not an id, and the sheet follows the shared-CSS rules in `docs/dev/css.md`.
- On a receipt image the sheet carries `.expenses-receipts` as well as `.expenses-receipt-thumb`, because the shared `.content img` rule caps every image in a card and outranks a bare class. Without the extra class the thumbnail grows to the 35vh content cap.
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

Both run with `core.settings.test` (in-memory SQLite, compiled translations). `expenses/tests.py` covers the model rules and the check constraints, the form's file limits and content checks, every view's access rule and status code (including a staff-group member without the permission, a change-only reader, and a reader with the claim permission but not the signature one), the create flow including the on-commit task enqueue, the PDF task against image and PDF receipts including how many share a page, the form's labels and dates on the claim page, the wrapping, the page flow and the font of a long description, the label width guard, the EXIF orientation of a receipt, a receipt that cannot be decoded, the stale-build guard and the upload cleanup around it, the PDF fingerprint and the stale-download rule, the one-active signature rule and the signature image checks, the stamped PDF (the image and the signing date, and an old signature surviving a rotation), a missing signature failing the build, the admin steps including their rollback when a rebuild cannot be queued, the save that keeps a concurrent signing, the change form leaving the decision alone, the read-only signed claim and the rebuilds after an edit or a decision, the used signature image being locked, the signature page not exposing the storage URL in either the edit or the view-only rendering, the pages rendering with the capability off including the view-on-site shortcut, the signing filter, the invalid-control markup on the site form including a model-level error, and the rule that a signed claim cannot leave the approved status. `TreasurerWorkflowTests` covers the decision page (asked first, the board's date recorded, a reason required for a rejection, no future date), the payment step and its signed-only rule in the model, a payment leaving the PDF fingerprint alone, the archive filter, a paid claim keeping its signature, a note-only edit not rebuilding, the signature size being drawn and locked once used, the preview and its permission, what the member reads on a rejected and a paid claim, the board mail (content without the IBAN, Swedish whatever the member's language, nothing without an address), the stages and their database filter, the buttons each stage gets in the list and on the claim page, the step page (permission, return to the list, no redirect to another site, a stale button), the history entry, undoing a payment, the reason and the paid date in the change form, and the member's mail (content, one per claim, none without an address or for a reset). Routing is covered by `core/tests/test_url_route_parity.py`.

## Finding the page

The page is not placed in a code-managed menu. Like `/attendance/`, the link belongs to the editor-managed navigation: add a Static Page Nav or Static URL entry pointing at `/expenses/`, and it disappears again when an editor removes it.

## Known limits

- A member can submit any number of claims and there is no rate limit. The form caps files and bytes, not submissions.
- The claim list is paginated at `CLAIMS_PER_PAGE` (50).
- The board gets one mail per new claim and no reminder. The member gets a mail when the claim is decided, not when it is signed or paid; the claim page shows those.
- A claim's `submitted_by` cascades, so deleting a member deletes their claims and receipt files. Export the signed PDFs first if a deletion request has to keep the financial record.
- A PDF that no longer matches its claim stays in private storage until a rebuild replaces it, and cannot be downloaded in the meantime. If the rebuild cannot succeed, for example because the signature row's file is gone, the old object is never served as the claim's current document.
- The PDF is generated once and not regenerated when a receipt is added through the admin. Receipts cannot be added or removed in the admin, so the only path to a new receipt is a new claim; the action exists for a manual regeneration after a storage or rendering problem, and it keeps the signing.
- The treasurer is not modelled as a role. Whoever holds `expenses.change_expenseclaim` can stamp an approved claim with the active signature, and whoever holds the signature permissions can upload it, so the association's groups decide who signs.
- The uploaded signature is a picture, not a cryptographic signature. Anyone who can open the preview can copy it, and a stamp proves only that a staff account applied it; `signed_by` is the only record of who did.
- Removing a signing rewrites the record and the PDF. Django's admin log records which claims the action touched, but the app keeps no separate audit trail of a stamp that was removed.
- The form is one page plus the receipts. A description long enough to need a second page pushes the decision and signature rows there, which reads unlike the paper form but keeps every field.
- In a `DEBUG` deployment Django serves `MEDIA_ROOT` under `MEDIA_URL`, so a receipt's or signature's UUID path is reachable without the login check. That is local development only; production does not serve private media that way, and the file views stream through Django regardless.
