# Expenses

Expenses is an optional feature: the board of each association turns it on. If you do not see it in your admin, your site does not use it.

Members can ask the association to reimburse a purchase through **Kostnadsersättningar** on the website. The board gets an email for each new claim, records its decision in the admin, the treasurer signs it there and downloads the finished PDF, and marks it paid once the money is sent. The app does not move money by itself.

## What the member does

1. Opens **Kostnadsersättningar** and chooses **Skicka in ny kostnadsersättning**.
2. Fills in the recipient (usually their own name, the person who should receive the payment), what the purchase was for, the amount in euros (25,50 with a decimal comma on the Swedish and Finnish pages, 25.50 with a dot on the English page) and how they want to be paid. The account number field appears when **Banköverföring** is chosen; the form checks the IBAN and stores it formatted.
3. Attaches the receipts. Up to ten files, at most 10 MB each and 30 MB in total; JPEG, PNG, GIF, WebP and PDF are accepted. The form rejects a file that is not a real image or PDF, so a mistyped extension is caught immediately.
4. Submits. The claim gets the status **Väntar**, the PDF is generated in the background, and the association's address (date@abo.fi on DaTe) gets an email with the claim's number, recipient, amount, payment method, description and a link to it in the admin. The account number and the receipts are not in the email; open the link to see them.

The member sees only their own claims, receipts and status, and so does a board member on the website: the board reviews claims from the email and the admin. On the claim page the member reads the decision: a rejected claim shows the board's reason at the top, an approved one says it will be paid, and a paid one shows the day it was paid. They never see the generated PDF; that copy belongs to the treasurer.

## What the treasurer does

The claims are under **Expenses → Expense claims** in the admin sidebar. The list opens on the unpaid claims: a paid claim is archived, and **Arkiv → Betalda** shows the archive (**Alla** shows everything). The list shows the recipient, amount, payment method, status, who submitted it, the submission time, whether the PDF is ready, whether the claim is signed and the day it was paid. Search by recipient, description or member; filter by status and payment method, and use **Signering** to show only the claims that are still unsigned when it is time to sign; use the date tree to narrow by submission date.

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

### Approve, then sign

A claim stays **Väntar** until the board records a decision. The decision is only made through the actions below, so the **Status**, **Beslutsdatum** and **Behandlad av** fields are read-only on a claim's page.

The two decision actions work on the checkboxes in the list. Choosing one opens a page that lists the selected claims and asks:

- **Beslutsdatum**: the day the board decided, for example the meeting date. It is prefilled with today; change it when you record a decision from an earlier meeting. It is printed on the form, separately from the date you sign, and it cannot be in the future.
- **Motivering**: what the member reads on their claim page. It is required when rejecting, so the member knows what to fix, and optional when approving.

Then:

- **Godkänn valda utlägg** marks the selected claims **Godkänd** and records you as the reviewer with that date.
- **Neka valda utlägg** does the same with **Nekad**.

They only touch claims that are still **Väntar**; a claim that already has a decision is left alone, and the message under the table says how many were skipped, so a second click cannot overwrite the first decision. To change a decision, select the claim and run **Återställ valda till Väntar**: it clears the status, the decision date, the decider and the reason, and then you decide again. A signed claim is not reset; remove the signing first. **Avbryt** goes back to the list without changing anything.

Neither sends the member an email or pays anything: the member sees the decision and the reason on the website. The PDF is rebuilt after the decision, so its **Beslutsdatum** is filled in before the signing. The **Motivering** can be corrected on the claim's page; a rejected claim cannot be left without one. Pay approved claims the way the member asked (cash or bank transfer to the stored IBAN).

Signing is the treasurer's own confirmation on top of the board's decision, so it is a separate step and it only works on a claim that is **Godkänd**:

1. Select the approved claims in the list.
2. Choose **Stämpla skattmästarens signatur**.
3. The claim is recorded as signed with the active signature, today's date and you as the signer, and the PDF is rebuilt in the background. The download stays closed until that rebuild has run: a stored file from before the signing does not show the signature, so the claim page says the PDF is not up to date instead of offering the download.

The generated PDF is a filled copy of the printed reimbursement form, so a signed claim files the same way as a hand-filled one:

- **Mottagare**, **Vad** and **Summa** in euro, with a decimal comma, come from the member's claim,
- **Ersättning** has the box ticked for cash or for the bank account the member gave,
- **Beslutsdatum** is the date the claim was approved,
- **Skattmästarens underskrift** carries the uploaded signature, and **Datum** the day it was signed,
- the image receipts follow in upload order, as many per page as fit, and a digital receipt attached as a PDF is appended with its own pages, unchanged.

No PDF tool is involved, and the claim can be downloaded as soon as the rebuild has run. A signing, a removed signing or a corrected claim always leaves the previous file behind the record for a moment, and the page and the admin say so instead of offering a document that no longer matches. The **Signerad** column shows which claims are signed; the claim page shows the exact signature, the signer and the date.

A claim that already has a signature is skipped, so running the action twice cannot restamp it. **Ta bort signaturen** removes a signing and rebuilds the PDF without it, for example when the wrong signature image was active; the claim can then be edited and signed again. A signed claim is read-only: the recipient, description, amount, payment method, account number and decision are locked while the signature is there, so a rebuilt PDF cannot put the treasurer's signature under values the treasurer never saw.

**Generera PDF på nytt** queues a new PDF for the selected claims, for example after a rendering problem. A rebuilt file keeps the signature the claim was signed with. The old file is replaced only after the new one is stored, and a build that finishes after the claim changed leaves the file to the build for the newer values, so a downloaded PDF always matches the claim. If the signature image itself cannot be read, the rebuild fails on purpose instead of producing a claim with a blank signature line: upload or activate a working signature, remove the signing from the affected claims and sign them again. The page says so if a task could not be queued.

Download the PDF and keep it with the accounting material. **Skattmästarens signeringsdatum** is written by the signing action; it is not edited by hand.

### Mark it paid

When the money has been sent, select the claims and choose **Markera valda som betalda**. The page asks for **Betald**, the day it was paid (today by default). Only claims that are approved and signed are marked; anything else is skipped and counted, so the order is always decide, sign, pay. A paid claim leaves the default list and is in the archive (**Arkiv → Betalda**), the member sees it as **Betald**, and the PDF stays as it is. If you marked the wrong claim, open it and clear **Betald**. **Ta bort signaturen** skips a paid claim: clear **Betald** first.

## Notes

- A claim can only be created from the website, not from the admin. There is no add button, because a claim belongs to the member who submitted it.
- Receipts are read-only in the admin. A wrong or missing receipt means asking the member to submit a new claim.
- Deleting a member also deletes their claims and the stored receipt and PDF files. Export a signed PDF first if the financial record has to survive.
- Reading the claims and the signature needs the expense permissions, and a member never sees either one. Being staff is not enough by itself, so grant the permissions under **Autentisering och auktorisering > Grupper** to the group that handles the claims, usually the treasurer.
- The PDF is Swedish and fixed in layout, a filled copy of the form the treasurer files; the rest of the site can be viewed in English while the paper form stays the same.
