# Members

This page covers the member register: new signups, membership types, the
subscription payments behind them, and the few account tools a board needs.

## How membership reaches the register

Most people register themselves at `/members/signup/`. A new signup lands in the
register as inactive: check the details, confirm the payment or the decision,
and activate the row. Use **Add member** only when you truly need to create an
account for somebody else.

Every association sets up its own membership types and prices, so the names and
amounts on your site are the ones your board created. A type carries an access
profile (**Behörighetsprofil**), and the rest of the site reads it to decide what a
member may do: see an archive, vote in a poll, and so on.

## Review a new signup

1. Open **Members > Members**.
2. Filter on **Active** to find the rows waiting for review.
3. Open a member and check the name, contact details, membership type and the
   payment behind it.
4. Use the **Activate** action on the list to let the member sign in.

![The add member button](images/members-add.png)

*Add member creates an account for somebody else. Most members sign up themselves.*

Deactivate a member instead of deleting when you only mean to take away access.
Deleting erases the account and the history attached to it, and it cannot be
undone.

## Edit a member

- Contact details, membership type and groups are all on the member's page.
- A password is never shown to you. Send the member to **Forgot password** on
  the login page instead, which uses the site's own reset form.
- Staff access comes from group membership, not from a switch on the member. If
  somebody needs access to a new section, add them to the right group.
- The treasurer's group, **skattmästare**, which opens the expense claims, can
  only be given or removed by a superuser; other editors do not see it.
- Superusers and the treasurer can only be edited by a superuser (their email,
  password, GitHub login and two-factor included). Other editors see their page
  read-only, and the bulk actions skip them.
- Some sites gate the picture and exam archives behind a separate duty or pass,
  and show a checkbox for it on the member page. Tick it when the member has
  completed that duty; until then the archive stays closed for them.
- Deleting a member also deletes the rows that belong to them: payments, votes,
  signups, authored content and expense claims. Deactivate when you only want to
  revoke access. A member who has expense claims can only be deleted by a
  superuser, or by an editor who may delete members and is also in
  **skattmästare**.

![The membership type on a member page](images/member-type.png)

*The membership type decides the member's access and the price of the membership.*

## Two-factor authentication and passkeys

Members can protect their account with an authenticator app, a passkey or backup
tokens from their profile page. A passkey sign-in counts as two-factor
verification, including for the admin.

- The member page shows the member's authenticator apps, passkeys and backup
  tokens, with when they were created and last used.
- You can delete an authenticator app or a backup token. A passkey can only be
  removed by the member, or by turning two-factor authentication off.
- **Inaktivera 2FA** in the actions menu removes every second factor for the
  selected members. Use it when somebody has lost their devices and is locked
  out. Verify the person's identity first: it is the recovery path for a lost
  second factor.
- Every use of **Inaktivera 2FA** is logged with your account and the members it
  affected.

## Subscription products and payments

1. **Subscriptions** describe what a membership costs: a name, a price, how
   often it renews, and whether it ever expires.
2. **Subscription payments** record money that arrived. Pick the member, the
   subscription, the payment date and the amount; the expiry date is calculated
   from the subscription.
3. The list filters separate expired payments from active ones, which is the
   quickest way to see who has paid this year.

## Functionary roles

Yearly roles and who held them are managed in the functionaries app. See the
[Functionaries guide](functionaries.md).

## GDPR requests

![The GDPR button in the member list](images/members-gdpr.png)

*The GDPR button in the member list opens the export and erasure pages.*

Export and erasure live behind the **GDPR** button in the member list. Both
pages are superuser-only, so ask the person with superuser access if you need
one.

- **Export data (JSON)**: enter an email address and download what the site
  holds for that person. Harassment reports are handled separately and are not
  in the file.
- **Förhandsgranska radering**: shows what would be anonymized or deleted,
  without changing anything.
- **Bekräfta och radera data**: applies the erasure. The member row and the
  attendee rows are anonymized, and CTF guesses, two-factor devices and alumni
  tokens are deleted.

Confirm who is asking before you touch anything, review the export for other
people's data, send it only to the requester, and delete your working copy
afterwards. Erasure is final, so take the preview first and agree it with the
board.

## Pages the members see

- `/members/login/`: sign in.
- `/members/signup/`: the signup form, if your association has it open.
- `/members/info/`: the member's own profile.
- `/members/agent-access/`: personal keys and connected AI assistants, for staff.
- `/members/functionaries/`: the public list of functionaries.

## Tips

- Changing a member's type changes their access in other apps, because those
  apps read the access profile behind the type.
- To work with a mailing list, export the member list as CSV and open it in a
  spreadsheet.
