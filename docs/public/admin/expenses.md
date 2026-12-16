# Expenses

Expenses is an optional feature: the board of each association turns it on. If you do not see it in your admin, your site does not use it.

Members can ask the association to reimburse a purchase through **Kostnadsersättningar** on the website. The board gets an email for each new claim and decides on it at its meeting; the treasurer (a member of the **skattmästare** group) records that decision in the admin, and the member gets an email with it. The treasurer then signs the claim there, downloads the finished PDF and marks it paid once the money is sent. The app does not move money by itself.

## What the member does

1. Opens **Kostnadsersättningar** from their own member page (or a menu link, if the site has one) and chooses **Skicka in ny kostnadsersättning**. Any logged-in member can submit; the board's decision is the check.
2. Fills in the recipient (usually their own name, the person who should receive the payment), what the purchase was for, the amount in euros (25,50 with a decimal comma on the Swedish and Finnish pages, 25.50 with a dot on the English page) and how they want to be paid. The account number field appears when **Banköverföring** is chosen; the form checks the IBAN and stores it formatted.
3. Attaches the receipts. Up to ten files, at most 10 MB each and 30 MB in total; JPEG, PNG, GIF, WebP and PDF are accepted. The form rejects a file that is not a real image or PDF, so a mistyped extension is caught immediately. The description can be at most 2000 characters. The claim's PDF also has to fit in the board's email (15 MB): pictures are shrunk automatically and always fit, but large PDF receipts, such as big scans, can be too much. The form then says how large the PDF receipts are, how much fits, and asks the member to make them smaller or send the receipts as pictures.
4. Submits. The claim gets the status **Väntar** and the PDF is generated in the background. Within seconds, the association's address (date@abo.fi on DaTe) gets an email with the claim's number, recipient, amount, payment method and description, the whole claim attached as a PDF (the form, the account number and every receipt) and a link to it in the admin, which opens for the treasurer and superusers only. The email carries the PDF: if it cannot be sent, it is tried again over half an hour, and only if that keeps failing does the board get the email without it, saying the form is in the admin. Because the attachment holds the member's account number, keep the mails within the board and delete them when they are no longer needed.

The member sees only their own claims, receipts and status, and so does a board member on the website: the board reviews claims from the email, and the treasurer opens them in the admin. When the board's decision is recorded, the member gets an email with the decision, its date and the reason. On the claim page they read the same: a rejected claim shows the board's reason at the top, an approved one says it will be paid, and a paid one shows the day it was paid. They never see the generated PDF; it goes to the board by email and to the treasurer in the admin.

## What the treasurer does

The claims are under **Expenses → Expense claims** in the admin sidebar, and only the treasurer sees them (see the last notes below). The list opens on the unpaid claims. A paid claim is archived: the **Betalda** tab over the list shows the archive and **Alla** shows everything (in the classic admin, the **Arkiv** filter on the right does the same). The list shows the recipient, amount, payment method, status, who submitted it, the submission time, whether the PDF is up to date (a cross while a rebuild is waiting or could not start), whether the claim is signed, the day it was paid and, under **Nästa steg**, the button for whatever the claim is waiting for. Search by recipient, description or member; filter by status and payment method, and use **Signering** to show only the claims that are still unsigned when it is time to sign; use the date tree to narrow by submission date.

Opening a claim shows every field the member submitted, a read-only list of the receipts and the signing, if the claim has one. **Öppna kvitto** opens a receipt in a new tab. Receipts cannot be added or removed in the admin: the signed PDF was built from them. The PDF link sits in the form when the file exists; if it does not, the page says the PDF is not generated yet.

### Upload the signature once

The signature image is uploaded once, and again only when the money responsible changes. It lives under **Expenses → Skattmästarens signatur**:

1. Choose **Lägg till skattmästarens signatur**.
2. Fill in **Namn** so the years can be told apart in the admin, for example "Skattmästare 2026". The name is not printed on the claim.
3. Attach **Signaturbild**: PNG, JPEG or WebP, at most 2 MB. The image is placed on the **Skattmästarens underskrift** line of the PDF exactly as uploaded, margins included, so crop it tight around the signature first: a scan with wide margins comes out as a small mark above the line. A PNG with a transparent background looks best.
4. Leave **Aktiv** unticked for now and save.
5. Click **Förhandsgranska på blanketten**. It opens the claim form with sample values, signed with this image, exactly as a real claim will print. If the signature is too small or too large, change **Storlek (%)** (50–150, 100 fills the signature line), save and preview again.
6. When it looks right, tick **Aktiv** and save.

Only one signature can be active at a time, so ticking **Aktiv** on the new one deactivates the old one in the same save. The old rows stay: a claim that was signed with last year's signature still shows that signature if its PDF is rebuilt later. A signature that a claim was signed with cannot be deleted, re-uploaded or resized, only deactivated: its image and size are part of the claims it signed. When the picture itself has to change, add a new signature row, activate it, remove the signing from the affected claims and sign them again.

### The steps: decide, sign, pay

Every claim goes through the same steps in the same order: the board decides and the treasurer records it, the treasurer signs, the treasurer marks it paid. Only the treasurer and superusers see these buttons. The list's **Nästa steg** column shows the button for the step each claim is waiting for:

| The claim is | **Nästa steg** shows |
|---|---|
| **Väntar** | **Godkänn** and **Neka** |
| **Godkänd** and not signed | **Signera** |
| signed and not paid | **Markera betald** |
| **Nekad**, or paid | nothing |

The same buttons are at the top of a claim's own page, under **Åtgärder**, so you can decide while you look at the receipts. A button opens a short page for that one claim; **Avbryt** goes back without changing anything, and after saving you land where you clicked, with the list's filters kept. Every step is written to the claim's **Historik**.

To make the same step for several claims at once, for example signing everything a meeting approved, tick them in the list and choose the step from the action menu: **Godkänn valda utlägg**, **Neka valda utlägg**, **Stämpla skattmästarens signatur** or **Markera valda som betalda**. The same page opens and lists every selected claim. A claim that is not waiting for that step is skipped, and the message above the list says how many, so a second click never changes a claim twice.

**Status**, **Beslutsdatum**, **Behandlad av**, the signing and **Betald** are read-only on a claim's page: only the steps change them, so a decision, a signing or a payment is always recorded whole.

#### Decide

**Godkänn** and **Neka** ask for:

- **Beslutsdatum**: the day the board decided, for example the meeting date. It is prefilled with today; change it when you record a decision from an earlier meeting. It is printed on the form, separately from the date you sign, and it cannot be in the future.
- **Motivering**: what the member reads in the email and on their claim page. It is required when rejecting, so the member knows what to fix, and optional when approving.

The claim becomes **Godkänd** or **Nekad** with you as the reviewer, the PDF is rebuilt so its **Beslutsdatum** is filled in before the signing, and the member gets the email. The **Motivering** can be corrected later on the claim's page; a claim that is still **Väntar** has no reason to edit, and a rejected claim cannot be left without one. Deciding pays nothing: pay approved claims the way the member asked (cash or bank transfer to the stored IBAN).

#### Sign

Signing is the treasurer's own confirmation on top of the board's decision, so it is a separate step and it only works on a claim that is **Godkänd**. **Signera** shows which signature will be used and asks you to confirm. The claim is then recorded as signed with the active signature, today's date and you as the signer, and the PDF is rebuilt in the background. The download stays closed until that rebuild has run: a stored file from before the signing does not show the signature, so the claim page says the PDF is not up to date instead of offering the download.

The generated PDF is a filled copy of the printed reimbursement form, so a signed claim files the same way as a hand-filled one:

- **Mottagare**, **Vad** and **Summa** in euro, with a decimal comma, come from the member's claim,
- **Ersättning** has the box ticked for cash or for the bank account the member gave,
- **Beslutsdatum** is the date the claim was approved,
- **Skattmästarens underskrift** carries the uploaded signature, and **Datum** the day it was signed,
- the image receipts follow in upload order, as many per page as fit, and a digital receipt attached as a PDF is appended with its own pages, unchanged.

No PDF tool is involved, and the claim can be downloaded as soon as the rebuild has run. A signing, a removed signing or a corrected claim always leaves the previous file behind the record for a moment, and the page and the admin say so instead of offering a document that no longer matches. The **Signerad** column shows which claims are signed; the claim page shows the exact signature, the signer and the date.

#### Mark it paid

When the money has been sent, **Markera betald** asks for **Betald**, the day it was paid (today by default). Only a signed claim can be paid. A paid claim leaves the default list and is in the archive (the **Betalda** tab); the message after paying links to it. The member sees it as **Betald**, and the PDF stays as it is.

#### Undo a step

The undo buttons are only on a claim's own page, in red, and each one asks you to confirm first:

- **Återställ till Väntar**, on a decided claim that is not signed, removes the decision, its date and the reason, so the board can decide again. The member gets an email when the new decision is made.
- **Ta bort signaturen**, on a signed claim that is not paid, removes the signing and rebuilds the PDF without it, for example when the wrong signature image was active.
- **Ångra betalningen**, on a paid claim, removes the payment date and brings the claim back from the archive.

Undo them in the reverse order: to change the decision on a signed claim, remove the signature and then reset it; to correct a paid claim, undo the payment and remove the signature first. A signed claim is read-only for the same reason: the recipient, description, amount, payment method and account number are locked while the signature is there, so a rebuilt PDF cannot put the treasurer's signature under values the treasurer never saw.

#### Rebuild the PDF

**Generera PDF på nytt** in the action menu queues a new PDF for the selected claims, for example after a rendering problem. A rebuilt file keeps the signature the claim was signed with. The old file is replaced only after the new one is stored, and a build that finishes after the claim changed leaves the file to the build for the newer values, so a downloaded PDF always matches the claim. If the signature image itself cannot be read, the rebuild fails on purpose instead of producing a claim with a blank signature line: upload or activate a working signature, remove the signing from the affected claims and sign them again. The page says so if a task could not be queued. A step whose rebuild could not start, a signing for example, still counts: the claim keeps its new stage, the old file is not offered for download and the **PDF** column shows a cross until this action succeeds for it. The warning names those claims and links to a list of just them, so you can select them all and run it.

Download the PDF and keep it with the accounting material.

## Notes

- A claim can only be created from the website, not from the admin. There is no add button, because a claim belongs to the member who submitted it.
- Receipts are read-only in the admin. A wrong or missing receipt means asking the member to submit a new claim.
- Only the treasurer or a superuser can delete a claim, signed and paid ones included.
- Deleting a member, for example after a board decision when they leave the association, also deletes their claims and the stored receipt and PDF files. When the member has claims, it takes a superuser, or a member editor who is also in **skattmästare**; other editors are told they lack the permission for expense claims. Put the signed PDFs in the bookkeeping first, because the site keeps no copy.
- In the admin, everything about the claims (the list, the receipts, the PDFs and the signature) is the treasurer's: a member of the **skattmästare** group. Superusers also see it. Being staff or holding expense permissions through another group gives nothing. The board reads each new claim's PDF in the association's mailbox.
- Only a superuser can put someone in **skattmästare** or take them out, on the member's page under **Grupper**; other editors do not see the group. Do it when the treasurer changes.
- If a claim is signed while you have its page open, saving that page tells you so instead of saving; reload it and make the change again.
- The PDF is Swedish and fixed in layout, a filled copy of the form the treasurer files; the rest of the site can be viewed in English while the paper form stays the same.
