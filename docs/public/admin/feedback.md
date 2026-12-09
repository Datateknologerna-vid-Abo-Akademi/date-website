# Feedback

The feedback form at `/forms/` takes a message, an optional email address and an
acceptance of the terms. It is separate from the harassment report form, which
has its own page and its own recipients.

## Read the submissions

1. Open **Social & Ads > Feedback**.
2. Each row is one submission: the message, at most 1500 characters, and the
   email address if the visitor gave one.
3. The notification email links to the submission in the admin. The link only
   opens for an account that is staff and has the feedback permission, so a
   recipient without it gets a permission error from the mail. Add them to the
   right group instead.

## Recipients

1. Open **Social & Ads > Feedback Recipients**.
2. Add or remove email addresses.
3. Every recipient is mailed when a submission is saved. With no recipients, a
   submission is still saved and no mail is sent, so check the list if nobody
   seems to get anything.

## The introduction text

![The introduction text field](images/feedback-text.png)

*The introduction is shown above the form at `/forms/`. On a single-language site the field is Introduktionstext [sv]; with more languages each has its own tab.*

1. Open **Social & Ads > Feedback Settings**.
2. Edit the text shown above the form. When your site has more than one
   language, each language has its own tab.
3. Save.

There is one settings row for the whole site, and the admin will not let you add
or delete another. If the text does not change on the public page, check that
you edited the Swedish text, which is what the page shows on a single-language
site.

## Get the form onto the site

Nothing links to `/forms/` by itself. Add a **Static URL** entry under a
navigation category, or a link from a static page, so visitors can find the
form. See [Static pages](staticpages.md).

## Tips

- There is one feedback form for the whole site. It always has the same fields;
  you cannot add fields or create more than one form from the admin.
- The visitor must accept the terms before an email address is accepted. The
  consent is checked when the form is sent and is not stored with the
  submission.
- If spam becomes a problem, ask whoever operates your site to confirm the
  captcha keys are configured.
