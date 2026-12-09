# Getting started

This page is for the first day you edit your association's website. It covers
signing in, what the editing screens are, and publishing your first news post.
Every other guide in this manual assumes you have read this page.

You do not need to install anything. The editor is a web page in your browser.

The screenshots in this manual come from a demo association site. A red box
marks the control to use, and an arrow points out a button that is easy to
miss.

## 1. Get an account

Your association's website has its own accounts, so a login for one association
does not work on another association's site.

Ask the board, or whoever is responsible for the website, to create an account
for you. Ask them at the same time to put you in the group that matches your
role, because the group decides which sections you can see and change. A board
member, a treasurer and a photographer normally need different access.

If a section described in this manual is missing from your screen, you most
likely lack the permission for it. Ask the board rather than trying to work
around it.

## 2. Sign in

1. Open your association's site and add `/admin` to the address, for example
   `https://www.example.org/admin`.
2. Enter your username and password.
3. If you set up two-factor authentication, enter the code from your
   authenticator app, or approve the sign-in with your passkey.

![The sign-in page](admin/images/admin-login.png)

*The sign-in page. Adding `/admin` to your site's address takes you here.*

Two-factor authentication is optional but recommended, especially for board
members. If you lose your phone, the board can turn two-factor authentication
off for your account so you can sign in again.

## 3. Find your way around the admin

The admin is the private editing side of the site. Visitors never see it.

- **The sidebar** lists the sections you may use: News, Events, Members, and so
  on. Your association turns some of them on and may not have others.
- **A list page** shows every row of one kind, for example all news posts.
  Search is at the top, filters are on the right, and the add button is at the
  top right.
- **An edit form** holds one post, event or member. Fields are grouped into
  sections, and the save buttons are at the bottom.
- **Inline tables** sit at the bottom of some forms, for example attendee lists
  and sign-up questions. They save together with the form around them, so press
  Save once, at the bottom of the page.

![The admin front page](admin/images/admin-home.png)

*The admin front page. The sidebar lists the sections you may use, and the page
shows the same sections as cards.*

Nothing you do is final. You can open any row again and change it, and most
content can be hidden again without deleting it.

## 4. Publish your first news post

1. In the sidebar, open **News > Posts** and press **Add post**.
2. Give it a title, and write the body in the large text box. The toolbar adds
   bold text, links, lists and images.
3. Pick a category if your association uses them.
4. Fill in **Published time** with the date and time the post should appear. This
   field is explained below.
5. Leave **Slug** empty. It fills in from the title and becomes the end of the
   web address.
6. Press **Save**.
7. Open the news page of the public site and check that the post looks right.
   If it does not, open the post again and fix it.

![The publication time field on a news post](admin/images/news-publication.png)

*Set when the post appears. Leaving it empty keeps the post hidden.*

## 5. Fields you meet on almost every page

| Field | What it does |
| --- | --- |
| **Published time** | The date and time the content becomes visible. Empty keeps it hidden. A future date waits until then. A past date shows it immediately. |
| **Slug** | The last part of the web address. It fills in from the title and is best left alone. Changing it later breaks links people have saved. |
| **Save** | Stores your changes and returns to the list. Nothing is visible to visitors before you save. |
| **Save and continue editing** | Stores your changes and keeps the form open. |

Uploaded images are shrunk to a sensible size automatically on most pages, so
you can upload a photo straight from a phone. Photos in a gallery and a few
other places keep their shape and lose their location data.

## 6. When something goes wrong

| What you see | What to do |
| --- | --- |
| "You do not have permission" | Your group does not include this section. Ask the board. |
| A public page shows "404" or "Page not found" | The content is not published yet, or the address changed. Open the row in the admin and check **Published time**. |
| An upload stops or fails | Try again with a smaller file, or on a stable connection. Very large files and dropped connections are the usual causes. |
| A list is slow and long | Use search and the filters on the right. |
| Anything else | Note the address, the time and what you clicked, and send it to whoever operates your site. |

Do not delete content to fix a problem. Hide it instead by clearing
**Published time**, and ask first.

## 7. Words used in this manual

| Word | Meaning |
| --- | --- |
| Admin | The private editing site at `/admin`. |
| Changelist | The list page for one kind of content. |
| Inline | A table of related rows inside a form, such as attendees on an event. |
| Slug | The readable part of a web address, for example `valborg-2027`. |
| Text editor | The large text box with a toolbar, used for article and page text. |
| Group | A set of permissions. Your group decides what you can change. |
| Superuser | An account that can do everything, including permissions. |
| Passkey | A sign-in method that uses your phone or laptop instead of a password. |
| 2FA | Two-factor authentication: password plus a code or a passkey. |

## Where to go next

- [All guides](index.md)
- [News](admin/news.md), for the full set of fields on a post
- [Events](admin/events.md), for sign-ups and attendee lists
- [Static pages](admin/staticpages.md), for pages and the menu
