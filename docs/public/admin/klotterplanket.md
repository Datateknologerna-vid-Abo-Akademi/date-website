# Klotterplanket

Klotterplanket is an optional feature: it is an anonymous message board on the
public site. If you do not see it in your admin, your site does not use it.

## How it works

- Anyone can post a message under a pseudonym, and it appears on
  `/klotterplanket/` as soon as the captcha passes.
- There is no account behind a message, and nothing is reviewed before it
  appears.
- A message is at most 1000 characters. The board shows the newest hundred.

## Moderating

![The message list](images/klotter-row.png)

*Each message is a row. Open one to read it in full and delete it.*

1. Open the messages in the admin, newest first. Each row shows the pseudonym,
   the start of the message and the time.
2. Open a message to read all of it.
3. Delete the messages that break your house rules. You can add a message from
   here as well, but there is rarely a reason to: messages come from the public
   form.

## Tips

- Delete a message rather than editing it. Editing somebody's anonymous message
  is a bad look.
- If the board wants to review messages before they appear, that is a change to
  the code, not a setting. Ask whoever operates your site.
