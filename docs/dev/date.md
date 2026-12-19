# Site Shell (date app) Development Notes

## Responsibilities
- `date/views.py:index` composes the landing page context. It fetches:
  - Upcoming events (`Event` objects where `event_date_end >= now`) plus the last 31 days for calendar dots.
  - Latest three un-categorized news posts.
  - Albins Angels spotlight (news posts in that category within 10 days).
  - Ad banners (`AdUrl`) and Instagram embeds (`instagram.IgUrl`).
- Anonymous homepages cache the whole context (pickled model instances) for 300 seconds. The key carries the project, a fingerprint of the cached models' fields (`_homepage_schema()`), the language, and a version that every Event/Post/AdUrl/IgUrl save bumps. The fingerprint keeps blue-green releases with different model fields off each other's entries, because an instance pickled without a new field would cost a deferred-field query on every access.
- Also provides the homepage-template selection logic, language switching endpoint, and custom 404/500 handlers.
- `date/admin.py:LogEntryAdmin` is the read-only admin log. A non-superuser sees only the entries for models they may view or change, because each entry stores `str(obj)` (an expense claim's recipient and amount, for one).

## Homepage Variants
- `get_homepage_template_name()` returns the standard `date/start.html` template for most sites.
- With `APRIL_HOMEPAGE_ENABLED=True` (kk), it occasionally serves `date/april_start.html` on April 1st.
- kk and impuls include the shared Instagram slider (`date/components/instagram.html`, see `docs/dev/instagram.md`); impuls shows it in place of the partners section.
- sf, kk, biocum and hf group the events calendar, the Annat panel and the partner logos into one right-hand column, wrapped in `.sidebar-container` in their `date/start.html` and placed by a `sidebar` grid area in their `static/<association>/date/css/homepage.css`. On date, impuls and pulterit those sections are separate grid areas, so the partners render as a full-width band below the news column.
- hf drops the joke block from `templates/hf/date/components/extras.html`. The shared script in `templates/date/date/components/scripts.html` only fetches a joke when `#joke-string` is on the page, so no other variant is affected.
- `templates/hf/date/components/partners.html` keeps the partner logos but drops the call-to-action link, as sf does.
- The hf footer inlines the same `templates/hf/svg/logo.svg` artwork above the association name and colours it through `.footer-logo`, so there is one copy of the mark and no second file to regenerate. It also fills `extra_footer` with the shared `core/partials/date_credit.html`, styled by `.footer-credit-link` in `static/hf/core/css/base.css`.
- Keep variant-specific homepage behavior here rather than scattering date checks through templates.

## Lunch Widget
- DaTe's homepage right column embeds the official lunchmenu.fi student lunch widget below the booking card and above "Annat". The partial is `templates/common/date/components/lunch.html`; its `lunch` CSS grid area sits between `bookings` and `extras` on desktop and after the news card on mobile (`static/date/date/css/homepage.css`). Biologica and Pulterit include the same partial from their own homepage templates, each with a `lunch` grid area in its homepage sheet: Biologica under the events sidebar, Pulterit under the events card.
- `date/templatetags/lunch.py` provides the `{% raw %}{% lunch_widget count=... heading=... wrapper_class=... %}{% endraw %}` tag. It renders `templates/common/date/components/lunch_widget.html`, returns no markup when `LUNCH_ENABLED` is off, and uses the active language when it is `sv`, `en`, or `fi`, falling back to `sv`.
- The widget appears only on the homepage. DaTe's old `/lunch/` URL redirects to the same student lunch list on lunchmenu.fi as the widget's fallback link, even when the widget is disabled, so bookmarks and existing navigation links still work. Biologica and Pulterit do not mount `/lunch/`.
- Settings: `LUNCH_ENABLED` (off in `core/settings/common.py`, on for DaTe, Biologica and Pulterit), `LUNCH_CITY` (`turku`, used when no coordinates are set), `LUNCH_LAT`/`LUNCH_LNG` (the search origin. DaTe, Biocum, kk, impuls and sf carry their kansli coordinates and Pulterit carries Kåren's; set the env vars to override, or set the settings to `None` to use the city), `LUNCH_COUNT` (3, the sidebar count), `LUNCH_ACCENT` (`#3a80c3` shared default; DaTe uses `#7a6012`, the deep link gold, Biocum `#49796b` and Pulterit `#6d6d69`, their own link colours).
- Pulterit shows Kåren alone: its settings point the search origin at Kåren (Hämeenkatu 22) and set `LUNCH_COUNT=1`, so the widget's single nearest student restaurant is Kåren. The student widget has no restaurant filter, and the venue widget that does have one would show the price everyone pays instead of the student price.
- Set the values in the site's release environment, for example Helm `extraEnv`; the association settings carry the coordinates, so the shared `.env.example` leaves them unset:

  ```dotenv
  LUNCH_ENABLED="True"
  LUNCH_CITY="turku"
  LUNCH_COUNT=3
  LUNCH_ACCENT="#3a80c3"
  # Override the association's coordinates if needed:
  # LUNCH_LAT="60.4565176"
  # LUNCH_LNG="22.2796885"
  ```

- Other associations opt in by setting `LUNCH_ENABLED=true` and including `date/components/lunch.html` on their homepage. The embed keeps the box's markup until it draws, so the box's own link is what shows while the widget loads and what stays when the script can't run.
- The box's link follows the embed's own snippet: one anchor to the student lunch list of `LUNCH_CITY` for today, in the page's language, labelled with lunchmenu.fi's own wording (`Lunch i Åbo` in Swedish, `Lunch in Turku` in English, `Lounas Turku` in Finnish). `date/lunch.py` keeps those paths and labels in `CITY_PAGES`; add a city there before pointing `LUNCH_CITY` at it, otherwise the link falls back to `https://lunchmenu.fi/`.

## Calendar Data Structure
- `format_calendar_events()` converts the event queryset into a `dict["YYYY-MM-DD"] = [event, ...]` used by the front-end calendar widget. Each date maps to a list because several events can share a day; each event includes `link`, `eventFullDate`, `eventTitle`, and `titleShine`. The calendar JS builds the popup HTML and the `modifier` itself: `calendar-eventday`, plus `calendar-eventday--shine` when any event that day has `title_shine` ticked (DaTe's `homepage.css` gives that day the deep gold gradient and a sweep on hover or keyboard focus).

## Language Handling
- `set_language(request)` reads `POST["lang"]`, normalizes it through `date.language_utils.resolve_language()`, stores the choice in Django's language cookie, and redirects back to the referrer.
- If the referrer points to an internal page, `date.language_utils.strip_language_prefix()` rewrites the path back to the canonical unprefixed URL before redirecting.
- `date/middleware.py` contains the project-specific language middleware:
  - `LanguageStateMiddleware` restores the previous translation state after each request.
  - `LangMiddleware` activates the language resolved from the cookie, then Swedish by default, while ignoring URL path prefixes.
  - `USE_ACCEPT_LANGUAGE_HEADER=True` allows browser language detection before falling back to Swedish.
- Shared URL configuration uses canonical unprefixed public routes such as `/`, `/news/`, and `/events/` even when `ENABLE_LANGUAGE_FEATURES=True`.

## Error Views
- `handler404`/`handler500` render templates in `templates/core/` to avoid exposing stack traces in production.

## Middleware Notes
- `HTCPCPMiddleware` serves the custom `418` page for coffee-themed easter-egg routes.

## Extending
- If more widgets are added to the home page, keep the aggregation work inside `index()` minimal; heavy data should be fetched via dedicated services or cached.
- Consider moving the calendar formatting to a serializer to simplify testing.
- When changing language-aware redirects, test both direct unprefixed URL visits and redirects from the language switcher.
- Add tests in `date/tests.py` for homepage context selection, language switching, and calendar formatting behavior.
