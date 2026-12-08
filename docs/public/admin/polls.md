# Polls

Polls run quick votes and questionnaires for members. Each poll has a question,
a set of choices, and an optional rule for who may answer.

## Create a poll

1. Open **Polls > Questions** and press **Add question**.
2. Fill in:
   - **Fråga**: the question, shown at `/polls/<id>/`.
   - **Valmöjligheter**: who may vote.
     - *Vem som helst* is open to everyone.
     - *Endast medlemmar* asks the visitor to sign in.
     - *Ordinarie medlemmar* is limited to ordinary members.
     - *Endast röstberättigade* is limited to members with an active
       subscription.
     - A membership type can carry a profile without voting rights. Members with
       such a type are excluded from the last two options, but can still answer
       polls that are open to members.
   - **Flerval**: allow more than one answer. **Antal flerval som krävs** forces
     exactly that many picks.
   - **Publiceras**: when the poll becomes visible. Empty keeps it hidden, a
     future time schedules it, a past time shows it now.
   - **Visa resultat**: show the result page at `/polls/<id>/results/`.
   - **Avsluta röstande**: close the poll to new votes.
3. Save to add the choices.

![The audience setting on a poll](images/poll-audience.png)

*Who may vote. The restricted options leave out members without voting rights.*

![The publication time on a poll](images/poll-publish.png)

*Set when the poll appears. Empty keeps it hidden.*

## Add answer choices

![The choices table](images/poll-choices.png)

*Each option is a row. Add another Val adds one more.*

1. In the **Choices** table at the bottom of the poll, press **Add another
   Choice** for each option.
2. Type the visible text. When your site has more than one language, each
   language has its own field.
3. Save once all choices are there.

## Restrict a poll to a meeting

Some associations install the Attendance app, which lets a poll accept votes
only from members who are in the room of a meeting. If your site has it, the
poll page shows a **Närvarokrav** section under the choices, on the add page as
well as on a saved poll. Pick a meeting and save.

- A member who is in the room votes normally.
- A member who is not in the room is told so, and gets a button to that
  meeting's check-in page that returns them to the poll afterwards.
- A visitor who is not signed in is told to sign in, and comes back to the poll
  after signing in.
- A poll belongs to at most one meeting. Remove the **Närvarokrav** link only
  when the poll should follow the ordinary **Valmöjligheter** rules again.
- A meeting cannot be deleted while a poll is attached to it.
- Somebody who checks in and never checks out still counts as present, so close
  the poll with **Avsluta röstande** when the vote is over.
- Without the Attendance app no meeting section appears at all.

## While the vote runs

- The **Röstare** table lists the members who have voted. It is read-only so a
  vote cannot be added or removed by accident; only a superuser may delete a
  row.
- On a poll attached to a meeting, two read-only lines show the current
  headcount in the room and how many members have voted. They are read when the
  page loads, so reload to see them change.
- The headcount is context, not a turnout figure. It includes guests and members
  who cannot vote, and people move in and out between votes.

## After the vote

The meeting report lists each attached poll with its choices, votes and share,
and can be downloaded as CSV (see [Attendance](attendance.md)). A poll without a
meeting keeps its own result page.

## What visitors see

![A poll on the site](images/poll-public.png)

*A poll on the site: the question, the choices and the vote button.*

## Tips

- Keep polls short. A long explanation belongs on the page that links to it.
- To end a vote, tick **Avsluta röstande** rather than clearing **Publiceras**,
  so the poll stays readable while no new votes arrive.
- Test an important poll with an account that matches the restriction before you
  announce it.
