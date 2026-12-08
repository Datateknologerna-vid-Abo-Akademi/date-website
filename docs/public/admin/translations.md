# Translations

## Purpose

Use this guide when your site offers more than one language. It covers the language tabs on content, which fields are translated, and how to check the result.

## When translation is available

Editing in several languages is a per-association choice. When the board has turned it on:

- visitors can switch language on the public site, and the address stays the same
- the admin shows a language switcher
- the pages that support translation show language tabs or extra fields

When it is off, the site and the admin are Swedish only. Ask the board which languages your association offers; Swedish is the source version either way.

## Which Content Is Translated

Typical translated content in admin includes:

- CTF titles and descriptions
- event titles and event content
- news titles, category names, and article content
- poll questions and choices
- functionary-role titles
- static-page navigation category names and dropdown-link titles

Some labels and proper names intentionally stay the same in every language. When in doubt about a name or a term, ask the board or the content owner.

## Editing Translated Content in Admin

1. Open the relevant model in `/admin`.
2. If your site offers more than one language, look for language tabs or grouped fields.

![The language tabs on a news post](images/news-languages.png)

*Each language has its own tab. Swedish is the source; fill a translation only when the text should differ.*
3. Treat Swedish as the source version unless the content team has explicitly decided otherwise.
4. Fill in the non-Swedish language fields only for content that should actually vary by language.
5. Save and preview the public page in at least one translated locale.

Navigation links are edited as separate expanded forms under their navigation category. Use the language tabs on each link title before moving to the next link.

Common field patterns:

- `title` plus language-specific variants
- `content` plus language-specific variants
- category or navigation names translated per language

Translated content lists show a compact language coverage count, such as `sv: 2/2; en: 1/2`. A language is complete only when every translated field for that item has a value.

## Previewing the Result

After editing translated content:

1. Open the public page in Swedish.
2. Use the site language switcher to move to one of the other languages offered by the active association.
3. Confirm that:
   - the translated title/content appears
   - internal navigation still points to the same page in the selected language
   - untranslated proper names remain intentionally unchanged

The page URL normally stays unchanged while you switch languages. Confirm the visible copy changes even though the path remains the same.

## Navigation and Static Links

For Static Pages and navigation links:

- keep internal links as relative paths when possible, for example `/pages/foretagssamarbete/`
- absolute external links should stay absolute
- translated link labels can change by language, but the target path often stays the same logical page

If a stored internal link looks correct in Swedish but lands in the wrong language after a switch, tell whoever operates your site.

## Good habits

- Keep shared UI labels consistent across the whole site.
- Avoid translating association names, branded labels and special terms unless the association has chosen a translated version.
- Do not rename slugs casually after a page or article has been published, because older links may break.
- If only Swedish content is ready, it is better to leave other language fields intentionally blank than to add misleading filler text.

## When to ask for help

Ask the board or whoever operates your site if:

- translated tabs do not appear in admin when you expect them to
- a field that should be translated only exists once
- changing the language switcher leads to the wrong page
- a page shows stale wording even after content was updated and saved
- the URL or slug structure needs to change
