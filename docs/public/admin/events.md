# Events

## Purpose
Create public event pages, manage registration windows, collect attendee data, and export lists straight from Django admin.

## Access
1. Sign in to `/admin`.
2. Open **Events › Events** (`/admin/events/event/`). The changelist shows upcoming and past events with attendee counts.

## Create a New Event
1. Click **Add event**.
2. Fill in the form (key sections):
   - **Titel & Innehåll**: what visitors see on the event page, with a toolbar for images and embeds.
   - **Glanseffekt på titeln**: tick to show the title with the gold shine on the home page event cards, in the `/events/` list and on the event page. The event's day in the home page calendar also gets the gold shine. Keep it for the events you want to highlight. The checkbox only appears on sites that have the effect styled.
   - **Date & time fields**: start/end timestamps plus signup open/close windows. Use the datetime picker in `YYYY-MM-DD HH:MM` form; keep members/others windows realistic.
   - **Anmälning**: uncheck if no signup is needed; the signup fields are then ignored. On some event templates this also removes the signup tab and panel, so the page works as a plain information page.
   - **Maximal antal deltagare**: `0` means unlimited.
   - **Avec**: allow partners; extra fields will display when the signup form contains `avec_…` inputs.
   - **Kräv inloggning för innehåll**: gate the event page behind member login.
   - **Passcode**: optional simple password visitors must enter before the signup form appears.
   - **Background image**: upload a background image. Large pictures are shrunk on save so their longest side is at most 1920 pixels, and keep their shape, so nothing is cut off. Portrait posters keep their full height of 1920 pixels. Location data (GPS) and other photo metadata are removed. Uploading a bigger original gains nothing. iPhone photos (HEIC) are accepted and stored as JPEG, and transparent logos keep their transparency.
   - **Bakgrundsbildens layout**: how the background image is shown on a normal event page:
     - **Fyll hela bakgrunden** (default) fills the whole screen behind the text. The picture keeps its proportions, so when its shape differs from the screen's, the edges are cropped. Keep important details near the middle.
     - **Visa bilden på sidorna** shows the whole picture, scaled down, to the left and right of the text on wide screens, and as a banner above the title on phones and narrow windows. The side pictures are always a little smaller than the event text box, so they stay small on events with very little text. Use it for posters where nothing may be cut off.
     - In both layouts, the page background takes on a darkened version of the picture's main colour instead of plain black. This happens automatically, with nothing to set.
     - Some event templates have their own backgrounds, and the setting does not apply there.
   - **Redirect Link**: skip the internal page entirely and send visitors to another URL like another student association's event page.
3. Publishing:
   - Set **Published time** to the date and time when the event should become visible.
   - Leave **Published time** empty to keep the event hidden. A future timestamp keeps it hidden until that time; a past timestamp publishes it immediately.
   - `Slug` can stay blank; it auto-fills from the title and becomes the URL path segment (`/events/<slug>/`), so keep it short, readable, and unique.
4. Save to create the event and unlock the inline sections described below.

![The sign-up settings on an event](images/event-signup.png)

*Anmälning turns sign-ups on. The fields under it set the seat limit and the two sign-up windows.*

![The sign-up deadline](images/event-deadline.png)

*Sign-ups close at this time. Leave the deadline realistic before you promote the event.*

## Customize the Signup Form

![The sign-up questions on an event](images/event-fields.png)

*Each question is a block. Add another Anmälningsfält adds one more.*

Each event can have dynamic questions managed inline:
1. Scroll to **Anmälningsfält**. Click a question's name, or focus it and press Enter or Space, to expand it.
2. Click **Lägg till ytterligare Anmälningsfält** for each question.
3. Fields:
   - **#**: ordering token. Values jump by 10 automatically so you can drag to reorder.
   - **Namn**: label shown to participants.
   - **Typ**: `Text`, `Multiple choice`, or `Kryssryta`.
   - **Krävd**: mark required answers.
   - **Öppen info**: include responses in the public attendee list.
   - **Alternativ** - the choices for a multiple-choice field, one input per option with **+ Lägg till alternativ** to add a row and `×` to remove one. An option cannot contain a comma. All options together, including the separators, must fit in 255 characters. Leave unused rows blank, and enter each option only once. Surrounding spaces are removed when saving. The row is hidden unless **Typ** is `Multiple choice`, and appears as soon as you change the select, including on rows you just added with "Add another".
   - **Göm för avec**: hide this field from partner signups.
4. Save the event to persist form fields.

## Manage Attendees

![The attendee list on an event](images/event-attendees.png)

*Each row is one registration. Open it to edit the answers.*

1. Use the **Deltagare** inline table to review or edit registrations. Columns include order number, name, email, anonymous flag, and timestamps. The **Svar** column shows one input per registration question, so answers are edited as normal values (text, choice or Ja/Nej).
2. If a registration question was deleted or renamed after people signed up, its old answer still appears in the row and is marked as no longer matching a field, so it is not lost.
3. Each inline row has a change link to the participant's own admin page, which shows the same answer fields without the rest of the event.
4. If **Avec** is active or the event has child instances, extra columns ("Avec till", "Ursprungligt evenemang") appear automatically. **Avec till** is a search box: type a name to find an attendee of the same event instead of scrolling a long dropdown.
5. To export a pretty list, click **Deltagarlista** in the main event row; this opens a printable view of the answers collected for that event.
6. Bulk deletion: select events in the changelist → choose **Delete all attendees for selected events**. You will get a confirmation screen before anything is removed.
7. Question names must be unique within an event. Names used by standard signup fields, such as `email`, `user`, and avec fields, are rejected to prevent invalid registrations.
8. On some event templates the **Anmälda** tab follows the list itself: it appears while the event is recent enough to show the list and either takes sign-ups or already holds registrations. Registrations you enter by hand therefore keep the tab, even on an event whose sign-up is turned off.

**Large events:** the Deltagare table shows 50 attendees per page in the admin. Use the page links below the table to move between pages; saving only changes the rows on the current page. **Avec till** and answers remain editable per row. Drag reordering only exchanges the existing order numbers on the current page, leaving attendees on other pages unchanged. Save newly added attendees before dragging rows. Save before changing pages; unsaved edits on the previous page are not retained. If someone signs up while you are reordering, saving asks you to reload instead of applying the drag; edit without dragging, or reload and drag again.

## Change and Cancel Links
Participants can change or cancel their own signup from the link in the signup area of the event page (`/events/<slug>/change/`). They enter the address they signed up with and receive a mail with a personal link. The page answers the same way whether or not the address is registered, so it cannot be used to check who is coming.
- Changes follow **Anmälningen stängs** and stop at the event's end date.
- Cancelling is off unless **Avanmälning** is ticked, and it is off on every event that existed before this feature. Ticking it turns it on for that event; set **Avanmälningen stängs** at the same time. The deadline is honoured as set, so it can close before signup does (catering ordered on Wednesday, signup open until Thursday), and it is still bounded by the event's end date. Leave it blank to make cancellation follow **Anmälningen stängs**.
- The change page is protected with Turnstile when the site has it configured, and repeated requests are throttled per event, per address and per browser session, all counted only after the verification passes. Only people who ask for a link get mail, but this still adds mail volume, so check the mail provider before promoting the link on a large event. Without Turnstile configured, a script can use up an event's hourly budget and close its change page for the rest of the hour.
- A participant can change their name, anonymous flag and answers, but not the address. The same holds for an avec: the primary cannot rewrite the avec's address either. To change an address, cancel and sign up again while the window is open; correcting the stored address in admin makes the link in the old mail stop working, and that person asks for a new one.
- A signup that brought an avec edits the avec's name, anonymous flag and answers too. Cancelling the primary signup also removes the avec; an avec can cancel only themselves, and a cancellation they make is written to the server log. Deleting a primary attendee in admin also removes its avec, because an avec cannot stand on its own, including when the same save edits the avec. A partner can only be linked to a signup of the same event, not to a signup of a sibling child event.
- If billing is enabled for the event, a participant whose signup has an invoice cannot cancel it themselves: the page tells them to contact the board instead. Cancel it in admin after deciding what happens to the invoice, because deleting the signup also deletes the invoice. Changing an answer does not update an existing invoice and never re-issues one, so correct the invoice in admin when a change affects the price.
- Once neither changing nor cancelling is possible, the link disappears from the event page and previously mailed links stop working.

## Handling Waiting Lists / Child Events
- The **Parent** dropdown lets you chain events together. Registrations for child events roll up to the parent so attendee numbers stay consistent.

## When Billing Is Enabled
- If the Billing app is configured for an event, invoices are created automatically when participants sign up. Coordinate due dates and price selectors with the billing team.

## What visitors see

![A normal event page](images/event-public.png)

*A normal event page: the description, the sign-up deadline and the form visitors fill in.*

## Tips for successful signups
- Always set the two sign-up windows and the deadline; leaving the defaults (current timestamp) might close the form immediately.
- If you tick **Avanmälning**, set `Avanmälningen stängs` at the same time, or leave it blank so cancellation follows **Anmälningen stängs**. A value in the past means participants cannot cancel at all.
- Use the **Captcha** checkbox for high-demand events to reduce spam.
- Before promoting the signup link, view the event page in an incognito window to confirm visibility, passcodes, and registration form behavior.
