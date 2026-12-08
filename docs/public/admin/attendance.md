# Attendance

Attendance is an optional feature: the board of each association turns it on.
If you do not see **Närvaro** in your admin, your site does not use it.

## What it is for

The attendance list is the digital replacement for the paper list at a meeting.
The site gives the meeting a public page, and the people in the room check
themselves in and out with a short code. The code is shown on a page only the
attendance readers can open, and it rotates by itself. Nobody has to be checked
in by an editor and no paper has to be passed around.

The list records who was in the room. It is not the minutes, and it does not
replace them.

## Before the meeting: create the event

1. Open **Närvaro > Närvaroevenemang** and use the add button. The list shows
   each event's title, its status (**Inte startat**, **Pågår** or **Avslutat**),
   its start and end, and whether guests may check in. It opens on the newest
   event.
2. Fill in:
   - **Titel**: the name participants see.
   - **Beskrivning**: an optional line under the title.
   - **Slug**: the end of the web address, so `hostmote` makes
     `/attendance/hostmote/`. Use letters, digits, hyphens and underscores, and
     write `hostmote` rather than `höstmöte`.
   - **Starttid** and **Sluttid**: when the meeting begins and ends.
     **Sluttid** is optional. Without it the meeting stays on the public list
     for 24 hours after its start, and the event page prints "Slutar: -".
   - **Tillåt icke-medlemmar att delta**: off on a new meeting. Tick it if
     people without an account should be able to check in. A visitor without an
     account is sent to the login page while it is off.
   - **Kodens giltighetsperiod (sekunder)**: how long each code is shown before
     it rotates. 30 is the default. A longer period is easier to read from a
     distance, a shorter one is harder to pass on to somebody outside the room.
   - **Kodens genereringsnyckel**: the site fills in a random value. Leave it
     alone.
3. Save. The event page is at `/attendance/<slug>/` and its public list entry
   at `/attendance/`.

![The code link on a meeting](images/attendance-code.png)

*Visa möteskoden opens the page a meeting's readers use, with the current code.*

![The report link on a meeting](images/attendance-report.png)

*Rapport opens the record afterwards: attendance, peak, unique visitors and any polls.*

The form also holds three links, all opening in a new tab: **Öppna
incheckningen** for the participant page, **Visa möteskoden** for the overview
page, and **Visa ändringarna** for this meeting's change list.

## At the meeting: show the code

1. Open the event page and follow **Till översiktsvyn** near the top. Only a
   reader with the attendance permission sees that link.
2. The overview page shows the current code in large digits with a QR code
   under it, then who is present, then a feed of arrivals and departures. The
   code and the QR code rotate every **Kodens giltighetsperiod** seconds, and
   the page updates itself, so leave it on a screen or project it.

![The overview page](images/attendance-overview.png)

*The overview page shows the current code and the QR code. The headcount and the feed update as people check in.*
3. Read the code from the screen. It is only valid for its window, so anything
   written down is stale within seconds.

## How participants check in

- A member opens the event page, types the code, and presses **Gå in**. A phone
  camera can scan the QR code instead, which opens the same page with the code
  filled in. The member is recorded as themselves and the page then shows them
  as present.
- A visitor without an account types their name, then the code, and presses
  **Gå in**. The name is what the list keeps, and the browser remembers it for
  the next visit. Nothing about that is an account.
- Nobody can check in twice or check out when not present. The button that
  makes no sense is disabled, and the server refuses the action with a message
  rather than writing a row.
- A guest's name is shared between meetings, so two people who type the same
  name cannot be told apart. Ask guests for a name of their own, ideally first
  name and surname. Capitalisation and stray spaces do not make a new person;
  a different spelling does.

## The headcount

Both the event page and the overview page print how many people are present, as
in "Närvarande: 7". On the event page the number is a snapshot from when the
page was opened, so reload to refresh it. On the overview page it is live.

The headcount is context, not a turnout figure for a poll. It includes guests
and members who cannot vote, and people move in and out between votes. A
headcount higher than the number of voters does not by itself mean that somebody
has not voted. The poll rules are in the [Polls guide](polls.md).

## The change log

The event page shows **Närvaroändringar** to attendance readers: time, person,
and whether they arrived or left. It is a snapshot, so reload it. The full list
for one meeting is under **Visa ändringarna** in the admin, and the report below
holds the whole record.

Change rows can be edited and deleted, but presence is read from the newest row,
so a correction changes who counts as present. Treat a manual edit as a last
resort. The report shows the rows as they stand, not what they used to be.

## After the meeting: the report

**Rapport** on the meetings list opens a report for one meeting. Nothing in it
is stored; it is calculated each time from the check-in rows.

It shows four numbers:

- **Närvarande vid slutet** or **Närvarande vid sista ändringen**: how many were
  in the room. A meeting with an end time is read at that end; one without an
  end is read after the last recorded change.
- **Som mest närvarande**: the largest headcount at any moment.
- **Unika deltagare**: how many different people checked in at least once.
- **Ändringsrader**: how many check-ins and check-outs were recorded.

Under the numbers, **Tidslinje** lists the whole log oldest first, which is the
order to read it in when writing the minutes. Every poll attached to the meeting
is printed under that, with its choices, votes and share.

Two buttons download the report: **Ladda ner tidslinjen som CSV** and **Ladda
ner omröstningarna som CSV**. Both open in Excel and are named after the
meeting.

To keep a paper copy, print the page with Ctrl+P (Cmd+P on a Mac). The printout
leaves out the admin around the report.

## Guests in the admin

**Närvaro > Icke-medlemmar** lists every guest name, with how many change rows
carry it and a search box. A guest row is created the first time the name is
used on the public form, so you do not add guests by hand. You can correct a
name and nothing else. Deleting a guest row would take every change recorded
under that name with it, including past meetings, so it is not offered.

## Deleting events and members

- Deleting a meeting deletes its attendance changes. Guest names stay, because
  they are shared between meetings.
- A meeting with a poll that requires presence cannot be deleted until the
  **Närvarokrav** link on the poll is removed. Removing it returns that poll to
  ordinary voting, so do it only when that is intended.
- Deleting a member deletes their attendance rows too. Export the history first
  if it has to be kept.

## Who can see what

- Reading the code, the QR code, the names and the change log needs the
  attendance permission. Being staff is not enough. Grant it under
  **Autentisering och auktorisering > Grupper** to the groups that should read a
  meeting's attendance.
- The report and its two downloads are admin pages, so they ask for staff access
  as well as the attendance permission. A member with the permission but without
  staff access sees the overview page and the log, not the report.
- The polls on the report are a separate permission. Somebody who may not view
  poll questions sees a line saying the polls are hidden.
- Correcting a guest name needs the two permissions on the guest model, view and
  change, granted to the board group.

## If something goes wrong

**"Fel kod" over the code box.**
- The code rotated while the participant was reading it. A code keeps working
  through the next period, so a few seconds slow is fine; older is not. Read the
  current code from the overview page.
- Or they used another meeting's code. Every meeting has its own.

**"För många felaktiga koder. Försök igen om N sekunder."**
- Five wrong codes from one browser, so it is locked out for a minute. Nothing
  was recorded. Wait and try the current code. Another browser or a private
  window starts fresh.

**"Du kan inte gå in i ett evenemang var du redan är närvarande".**
- They are already checked in, usually from pressing the button twice. Reload
  the page and they show as present.
- A guest can also hit it by typing a name that is already checked in.

**"Du kan inte gå ut ur ett evenemang var du inte är närvarande".**
- They have not checked in, or already checked out. Reload and press **Gå in**.

**A meeting is missing from the public list.**
- Its **Sluttid** has passed, or it has none and started more than 24 hours ago.
  The event page and the QR code still work, so people with the link can check
  in. If the page itself is gone, the event was deleted.

**The overview page stops updating.**
- Reload it and read the fresh code. If it keeps happening, tell whoever
  operates your site, and reload whenever somebody needs a code.

**A participant has no account and cannot check in.**
- Tick **Tillåt icke-medlemmar att delta** and save. The switch is off on a new
  meeting. Nothing needs to be created for them in the admin.
