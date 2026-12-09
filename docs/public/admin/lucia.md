# Lucia

Lucia is an optional feature: only some associations run it. If you do not see it in your admin, your site does not use it.

## Purpose
Showcase Lucia candidates, their bios, and the related poll links during the annual election. Everything is managed in one place, **Lucia** in the admin.

## Access
1. Log in to `/admin`.
2. Open **Lucia › Lucian** (`/admin/lucia/candidate/`). Each row corresponds to one candidate card.

## Add or Edit a Candidate

![The Lucia list](images/lucia-add.png)

*Add Lucia opens a new candidate card. The list shows each candidate and whether it is published.*

1. Click **Add lucia** (or choose an existing entry).
2. Populate the fields:
   - **Bild URL**: paste a publicly accessible image URL (square images look best).
   - **Titel**: candidate name and class year if desired.
   - **Innehåll**: bio text (with the usual text editor).
   - **Publiceras**: timestamp when the candidate should become visible. Leave empty to keep the entry hidden, or pick a future time to schedule publication; a past time publishes immediately.
   - **Slug**: lowercase identifier for detail URLs (`/lucia/<slug>/`). Must be unique.
   - **Poll URL**: link to the external poll (usually a Google Form or internal Polls view).
3. Click **Save**. Published candidates appear automatically on `/lucia/` and `/lucia/<slug>/`.

Only published candidates are listed. A hidden or future-dated entry answers 404 on its detail URL, so a link shared before the publish time stays dead until **Publiceras** passes. Check the spelling of a shared URL: a slug that does not exist also answers 404.

## Publishing Workflow Tips
- Draft entries with **Publiceras** left empty until copy and images are approved.
- Reuse the previous year’s entry by duplicating it (use the **Save as new** button) and then updating text/URLs.
- The list page orders candidates by creation order; use consistent naming if you want a particular display order.
