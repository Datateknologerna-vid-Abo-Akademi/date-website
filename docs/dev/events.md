# Events Development Notes

## Data Model Overview

- `Event` (`events/models.py`) drives everything: content, schedule, signup
  windows, capacity, avec support, optional captcha/passcode, parent-child
  relationships, and background images (`ImageField` or `PublicFileField`
  depending on storage). `background_image_layout` (`BackgroundImageLayout`:
  `full` or `sides`) picks how the generic detail page shows that picture; see
  "Background picture layouts" under Extending / Gotchas.
- `Event.title_shine` (default `False`, with a `db_default` for blue-green
  deploys) adds the `title-shine` class to the title on the homepage event
  cards, the `/events/` list, the detail page, the arsfest page and the
  passcode page. Only DaTe styles the class, so `EventAdmin.get_fields` drops
  the field unless `TITLE_SHINE_ENABLED` is on; the admin builds its form from
  those fields, so the event forms carry no gate of their own and saving with
  the flag off leaves a ticked event's value alone.
- `EventRegistrationForm` defines dynamic signup fields. `choice_number`
  controls ordering (auto-incremented by tens). The admin edits multiple-choice
  questions as one input per option; `get_choices()` reads the options for the
  public form and billing. The form field rejects commas in individual options
  and joins them for the existing 255-character `choice_list` text field.
- `EventAttendees` persists registrations, including arbitrary `preferences`
  stored as `JSONField`. `attendee_nr` increments by 10 to keep admin-ordering
  drag handles stable. `Event.attendee_nr_counter` atomically reserves those
  numbers per storage event. `original_event` enables cloned/child events,
  while `avec_for` links partner signups.

## Core Logic

- `Event.make_registration_form()` dynamically builds a `forms.BaseForm`
  subclass per event based on `EventRegistrationForm`. That form is used by
  `EventDetailView` to render the signup.
- Publication is controlled by `published_time`: `NULL` means hidden, a future
  timestamp means scheduled, and a past timestamp means public. Use
  `Event.objects.published()` for public-facing event lists, feeds, and detail
  lookups.
- Capacity: `Event.event_is_full()` (defined elsewhere in the model) reports
  when the limit is hit. Child events delegate to their parent for attendee
  counts. Only **child** events hard-block signups once full
  (`events/registration.py::_ensure_capacity`); a full **parent/standalone**
  event keeps its signup form open and lets registrations overflow past
  `sign_up_max_participants`, showing a "you'll be added to the reserve list"
  message instead. There is no dedicated reserve-list tracking (no separate
  status/flag on overflow attendees, no promotion when someone cancels). It is
  just uncapped overflow signup, restored 2026-08 to match pre-refactor (PR
  #939) behavior after that PR's capacity change turned out to be an unwanted
  regression rather than a bug fix.
- Sign-up windows rely on helper methods (`registration_is_open_members`,
  `registration_is_open_others`, etc.) comparing now to the configured
  datetimes.
- Passcode flow: if `passcode` is set, `EventDetailView` stores the successful
  passphrase in `request.session['passcode_status']`. Until matched, the
  template `events/event_passcode.html` is rendered.
- Captcha integration uses `core.utils.validate_captcha` and expects Cloudflare
  Turnstile responses in `cf-turnstile-response`.
- Websocket notifications: `ws_send(slug, form, public_info)` broadcasts new
  registrations (except during tests). The slug is derived from the parent event
  if present. The client (`static/common/core/js/live-attendee-list.js`)
  auto-reconnects with capped exponential backoff (1s doubling to 30s, reset
  only after a connection has stayed open) after a close or error, so worker
  recycling, deploys and network blips do not leave the live list stale.
  Broadcasts received while disconnected are not replayed and the row counter
  is local, so the list can show gaps after a longer outage until the page is
  reloaded.
- Billing hook: when `settings.EXPERIMENTAL_FEATURES` contains `event_billing`,
  `billing.handlers.handle_event_billing()` runs after a successful signup to
  generate invoices or send confirmations.
- Concurrency: `register_event_signup` runs in a transaction. It refreshes the
  event row from the database (the caller's object may be stale) and only takes
  the capacity row lock (`select_for_update`) for a child event with
  `sign_up_max_participants > 0`. Unlimited parent/standalone events skip that
  lock. The storage event reserves one attendee number, or two for an avec
  signup, using one atomic `UPDATE ... RETURNING` against
  `Event.attendee_nr_counter`. Concurrent signups briefly serialize on that
  counter update without racing, rescanning attendees, or retrying the complete
  signup transaction. The update takes the greater of the persisted counter
  and the current attendee maximum, so existing rows, explicit admin/import
  numbers, and old pods during a rolling deployment cannot leave it behind.
  The selected base is rounded down to a step-10 boundary before advancing,
  which keeps legacy/manual non-step-10 values out of the admin reorder band.
  `attendee_nr` is a positive 64-bit integer rather than a smallint, removing
  the old ~3276-signup ceiling caused by step-10 allocation. The
  `unique_attendee_nr_per_event` constraint remains the final integrity guard.
  Duplicate emails are still caught by the unique constraint on `(event, email)` and surfaced as a friendly error. Residual race: an event changed
  from unlimited to capacity-limited between the fresh read and insert is
  accepted as a consistency boundary; avoid changing capacity mode while
  registrations are active if strict atomicity is required. PostgreSQL
  concurrency coverage lives in `events.tests.AttendeeNrConcurrencyTests`.
  Migration `0026` widens the attendee column and can briefly lock writes to
  `events_eventattendees`; deploy it during a low-traffic window.
- Duplicate-email validation (`Event.validate_unique_email`) uses an indexed
  `exists()` query, not a full attendee scan (the scan became a bottleneck at
  scale on the shared postgres; measured on qa 2026-08-30).

## Change and Cancel Links

- Every published event with signups gets a link at the bottom of the signup
  area: `/events/<slug>/change/` (`events:signup_manage_request`). It is shown
  while `Event.registration_management_is_open()` holds, and both pages enforce
  the same condition server-side.
- The page asks for the address used at signup and always answers the same way:
  a mail has been sent if the address belongs to a signup. The view does no
  lookup at all: it queues `events.tasks.send_signup_management_email` for every
  accepted submission, matching or not, and the task decides who gets a mail. A
  lookup in the view would make a registered address answer slower than an
  unregistered one, which is enough to learn who is on an event (most tellingly
  for the anonymous signups), so the two paths are made identical instead. Every
  address is redirected to `?sent=1`.
- The mail carries a signed link (`django.core.signing`, salt
  `events.signup-management`) with the event id, the attendee id, the address
  and an expiry. The address is part of the payload so a link mailed to an
  address that an admin has since corrected stops working: the person that mail
  reached is no longer the identity on the row. The expiry is part of the signed
  payload rather than `max_age` on the signature, so a link sent early works
  until the deadline instead of a fixed time after it was issued. The link is
  `/events/<slug>/change/<token>/` (`events:signup_manage`). Opening it changes
  nothing: the page only shows the stored signup, and the owner has to submit
  the form. A tampered, expired, foreign or stale token gets a 410 page. The
  expiry is fixed when the mail is sent, so extending a deadline afterwards does
  not extend an already mailed link; the participant can request a new one.
- The link is built from `request.build_absolute_uri()`, not from
  `CONTENT_VARIABLES['SITE_URL']`: the chart sets `USE_X_FORWARDED_HOST` and
  `TRUST_X_FORWARDED_PROTO`, so the request names the association's domain in
  production and the instance's own address on QA or a laptop, which is the only
  way the mailed link can be followed there. The address and the request's
  language are captured at request time and handed to the task, because the
  worker has neither.
- The window rules live on the model so the template, both views and the token
  agree. `registration_change_deadline()` is the earlier of
  `sign_up_deadline` and `event_date_end`, and a missing signup deadline uses
  the event end. `registration_cancel_deadline()` returns `None` when
  `sign_up_cancelling` is off, and otherwise honours
  `min(sign_up_cancelling_deadline, event_date_end)` so an event that orders
  catering can close cancellation before signup closes; with no deadline of its
  own it falls back to the change deadline. Both `sign_up_cancelling` and
  `sign_up_cancelling_deadline` start empty (migrations `0030` and `0031`), so
  an event that never opted in allows no cancellation and one that opts in
  without a date follows the signup deadline. The admin forms leave the date
  blank for the same reason; a prefilled timestamp would close cancellation the
  moment the switch was ticked. `registration_management_deadline()` is the
  later of the two windows and becomes the token expiry, which lets a signup
  still be cancelled after changes have closed.
- The manage page edits name, anonymous flag and the current answers. The
  address is the identity the link was mailed to and is not editable for either
  signup of a pair: changing it means cancelling and signing up again within the
  window, and the partner's address is what their own link is bound to.
  `update_event_registration()` never writes an address, so a page opened before
  an admin corrected or cleared one cannot put the old value back. The form's
  own control is posted as `signup_action`, a name reserved in
  `EventRegistrationForm.RESERVED_NAMES`, so an answer to a question called
  `action` cannot be read as the cancel button. Answers whose question was
  deleted stay in `preferences` instead of being dropped. A question whose
  stored select answer is no longer among the options keeps it as an extra
  option, and an optional select gets an empty choice, so neither a rename nor a
  save of something else can move or invent the answer (and the billing price
  that follows it). Answers are only required where the signup form required
  them: the partner's were all optional there, so an unanswered one must not
  block a name change. A primary signup with a partner edits the partner's name,
  anonymous flag and answers too; a partner only edits itself. Cancelling
  deletes the row and the partner that row registered, and a partner can cancel
  only itself. The `avec_for` foreign key cascades, so an admin deleting a
  primary cannot leave a partner row behind that would be treated as a primary
  everywhere else, and `EventAttendeesInlineFormSet._should_delete_form()` also
  marks the partner for deletion in the same submission so the cascade cannot
  remove a row the formset is still about to save. Cancellation is refused when
  the signup has an `EventInvoice`, because deleting the row cascades into the
  bill: the page explains it and names the board's address, and the board
  cancels in admin after deciding what happens to the invoice. A cancellation
  that goes through deletes the `EventAttendees` row, so anything else that
  cascades from it goes with it, and the `date` log records it because nothing
  else does. Nothing notifies the next reserve on the waiting list.
- The request form is the only public surface that causes mail. Every counter is
  spent only after Turnstile has accepted the submission, so a failed
  verification cannot use up a real participant's budget or close the page for
  everyone. It is rate limited in the cache by hashed event id (150 per hour, a
  ceiling for clients that drop their cookies), by the visitor's own address
  (5 per hour, only when the deployment trusts `CF-Connecting-IP`, because
  `REMOTE_ADDR` behind Cloudflare is the proxy), by hashed event and address
  (3 per hour) and by session (5 per hour). The ceiling is per event so one
  event's traffic cannot close another event's page. `client_ip()` returns no
  address unless `TRUST_CLOUDFLARE_CLIENT_IP` is on, which is the deployment
  saying that nothing reaches the origin without passing through Cloudflare and
  the chart sets by default; without it there is no visitor address to count.
  Turnstile is validated on every submission when `TURNSTILE_SECRET_KEY` is
  set, independent of the event's
  `captcha` flag, because this form sits outside the signup form. With no
  secret configured there is no verification to separate junk from a
  participant, so the event ceiling is the only thing bounding a script and one
  event's page can be closed for an hour; configure Turnstile for a public
  event. The counters also do nothing under the development dummy cache
  (`CACHES` when `DEVELOP` is on), as with every other cache-backed limit.
- The live attendee list is not told about changes or cancellations, only about
  new signups, so other viewers see the edited name or the removed row after a
  reload.
- `render_management_mail()` renders
  `templates/common/events/emails/signup_management.txt` and `.html` inside the
  task, which then queues `send_email_task`. A broker failure in either step is
  logged rather than raised, so the visitor still gets the generic answer
  instead of an error page.
- Gates: the event must be published, have `sign_up` set and no
  `redirect_link`. `members_only` redirects to login exactly as the signup page
  does. A passcode is not asked for again; the signed link is the credential.
  Child-event signups are stored on the parent but belong to the child page:
  `Event.get_manageable_registrations()` keeps a parent's lookup to rows with
  `original_event` set to the parent or to nothing (legacy and admin rows), and
  a child keeps the `original_event` filter it already had. Without that, a
  parent's change page would mail links for waiting-list signups and save the
  parent's questions into the child's row. A partner is matched on
  `original_event` too (`get_avec_for()` and `EventAttendees.clean()`), because
  two children of one parent share the same attendee rows and a partner written
  for one would otherwise be edited with the other's questions and cancelled
  with its signup.
- Rollout notes for the release that introduces this: migration `0030` clears
  the switch, but an old pod still serving can create an event with it on until
  the old replicas are gone, so check events created during the rollout. The
  mail task is new, so an old worker that receives it before it is replaced
  discards it; a participant who gets no mail in that window can ask again.


## Admin Customizations

- `EventAdmin` swaps between `EventCreationForm` and `EventEditForm`, injecting
  `request.user` so the `author`/`modified_time` fields update correctly.
- Inline classes `EventRegistrationFormInline` and `EventAttendeesFormInline`
  leverage `admin_ordering`. Attendee inline fields vary depending on
  `sign_up_avec` and whether the event has children. The attendee inline uses
  `EventAttendeesInlineFormSet`, which pre-shifts the formset's `attendee_nr`
  values into a non-conflicting band before saving so a drag-and-drop reorder
  can never violate `unique_attendee_nr_per_event` mid-save (the sortable JS
  writes the final numbers in original row order, which would otherwise
  collide). Rows created by concurrent signups after the admin page loaded are
  not part of the formset and are never shifted: they keep the number the
  signup flow allocated and showed. A stale form row that claims one of those
  numbers is renumbered from `Event.attendee_nr_counter` (and logged as a
  warning) instead of failing the save, so an admin saving during a signup
  rush cannot 500.
- The attendee inline is the slowest admin page when an event has many
  signups, so keep its related lookups bounded. `avec_for` uses
  `EventScopedAutocompleteSelect`; the widget puts `event_id` in the
  autocomplete URL and `EventAttendeesAdmin.get_search_results` filters on it,
  so the field only offers attendees of the event being edited. A plain select
  made every row query the attendee table and render every attendee as an
  option (O(n²) on large events). The inline queryset also uses
  `select_related('original_event')` for the readonly column on parent events.
  If another FK is added to the inline, use autocomplete or a raw id field and
  scope it the same way.
- Unfold displays attendees and registration questions as collapsible blocks.
  Each title is a disclosure button whose `aria-expanded` state follows Alpine.
  Expanding it with a click, Enter or Space gives the answers or choices the
  full width. Drag, change and delete controls remain separate. Stock admin keeps
  both as tables, with the attendee change link in its own `Ändra` column.
- The attendee inline uses Unfold's paginated inline formset (50 rows per page)
  when `USE_UNFOLD` is on; stock admin still renders every row. Its scoped
  template keeps the management form inside the pagination response target, so
  navigating to a partial last page replaces both rows and form counts. Native
  Unfold drag ranks are mapped back to that page's original attendee-number
  slots, preserving gaps, legacy numbers, and every off-page attendee. When the
  page changed in the database between the load and the save (a signup arrived,
  a row was removed), the ranks no longer describe those slots, so a drag is
  rejected with a reload prompt instead of being applied; an edit without a
  drag still saves. The formset's
  band shift and restore writes use `bulk_update`, so a reorder is a bounded
  number of UPDATE statements instead of one per row. `EventAttendees.time_registered`
  and `Event.event_date_start` have concurrent index migrations for the
  changelist ordering and date hierarchy.
- Custom admin action `delete_participants` prompts for confirmation before
  removing attendee rows.
- `EventAnswersWidget` (`events/widgets.py`) renders `EventAttendees.preferences`
  as one control per `EventRegistrationForm` row instead of a JSON textarea:
  text input for text questions, a select for multiple choice, and Ja/Nej for
  checkbox questions. Answers whose question was renamed or deleted are still
  shown, as orphan rows, so they are not silently dropped. The inline builds the
  question list per request (and per child event, because child signups store
  their answers on the parent attendee row) and the standalone attendee admin
  resolves questions from the attendee's `original_event` or `event`.
- Extra admin URL `/list/` renders `events/list.html` for an event, showing
  the registration answers.
- `static/common/events/js/admin_registration_inline.js` shows the choices only
  for multiple-choice questions in both themes. A delegated `change` listener
  handles type changes, and `formset:added` initializes newly cloned rows.
  `choice_list_widget.js` uses the cloned count input's name to address new
  options, since stock Django renumbers form elements but not custom data
  attributes.
- New or modified registration question names must be non-empty, unique per
  event, and must not collide with built-in signup or avec fields.
  Multiple-choice options are trimmed and must contain at least one unique
  value. Unchanged legacy configurations remain editable so unrelated event
  updates are not blocked. These checks run server-side in both admin themes.
- Child registrations are stored on the parent event, but `get_registrations()`
  filters them by `original_event`. This prevents sibling attendee data from
  appearing in public or printable lists.
- The printable registration list requires both event and attendee view
  permissions. The participant deletion action separately requires attendee
  delete permission.
- Admin and model-form validation requires avec links to point to another
  attendee in the same event. Direct ORM writes must call `full_clean()` if they
  modify this relation.

## Forms

- Creation/Edit forms override `save()` to enforce slug uniqueness
  (`slugify_max`), normalize signup settings when `sign_up` is false, and stamp
  modified times.
- `PasscodeForm` is a simple `forms.Form` used when `passcode` is required.
- `SignupManagementRequestForm` asks for the address on the change page.
  `EventAttendeeChangeForm` builds the editable part of one signup from the
  event's registration questions and, for a primary signup, the partner's name,
  anonymous flag and answers. It asks for no address at all, since the address
  is the identity neither the owner nor the primary can rewrite, and it skips
  the terms input that the original signup already accepted.

## Views & Routing

- `IndexView` lists upcoming and past events separately.
- `EventDetailView` handles GET (render + optional redirect link) and POST
  (passcode validation + signup). On success it redirects back to the detail
  page with anchor fragments for certain event types (Årsfest, etc.). Template
  overrides can be triggered by event title or slug for special layouts.
- `EventSignupManageRequestView` (`/events/<slug>/change/`) sends the change
  and cancel link, and `EventSignupManageView`
  (`/events/<slug>/change/<token>/`) shows, updates or cancels one signup. See
  "Change and Cancel Links".
- `events/api.py::upcoming_events` (`GET /api/events/upcoming/`, route name
  `api:events:upcoming`) is a public, unauthenticated JSON endpoint listing
  published events with `event_date_end` in the future. It is wired in from
  `events/api_urls.py` via `core.urls.common.API_ROUTES['events']`. The
  shared `/api/` root is assembled automatically in `build_urlpatterns()`
  from whichever `API_ROUTES` keys were also requested from `ROUTES`, so an
  association that leaves `'events'` out of its route list gets neither the
  HTML routes nor `events.api_urls` imported — no separate toggle to
  remember. See the comment above `API_ROUTES` in `core/urls/common.py`
  before adding another app's API. It excludes `members_only` events
  (matching `EventDetailView._requires_member_login`) and passcode-protected
  events (matching the passcode gate in `EventDetailView.get`/
  `handle_passcode`) — anonymous visitors cannot view either kind of detail
  page in full, so both are left out of this public listing too. Each entry
  has `id`, `title`, `slug`, an absolute `url`, ISO-8601
  `event_date_start`/`event_date_end`, `content` (raw CKEditor HTML, unlike
  the `.ics` feed which strips tags), an absolute `image`
  (`background_image_url`), and `redirect_link`. The top-level response also
  has `truncated`: `events` is capped at `MAX_RESULTS` (200) and ordered by
  `(event_date_start, id)` for a stable order, and `truncated` is `true`
  when more events exist beyond that cap. `title`/
  `content` follow the site's cookie-based language by default (see
  `date/middleware.py`; `Accept-Language` is ignored); pass `?lang=` to pick
  a language explicitly instead, e.g. for machine clients that do not carry
  the `django_language` cookie. Responses carry a 60s public `Cache-Control`
  header plus `Vary: Cookie`, since the body depends on the language cookie.
  There is no per-request auth or CSRF requirement since it is read-only and
  public.

## Websocket Layer

- `events/consumers.py` and `websocket_utils.py` push attendee updates via
  channels. Ensure the slug used in `ws_send` matches the subscription on the
  front end.

## Extending / Gotchas

- Background picture layouts: `templates/common/events/detail.html` renders the
  picture as `<img>` elements styled by `static/common/events/css/background.css`,
  which it links only when the event has a picture. It is a separate sheet because
  `pulterit` and `sf` replace `events/css/detail.css`, so rules there would not reach
  them. `full` puts a `position: fixed` image with `object-fit: cover` inside an
  absolutely positioned layer with `clip-path: inset(0)`, so the picture is sized
  against the viewport on every device and clipped to the page wrapper instead of
  painting over the footer. The old inline `background-size: cover` was sized
  against the whole page on phones (where `background-attachment: fixed` is off),
  which zoomed the picture far past the screen. `sides` shows the picture as a
  banner above the title below 1200px. From 1200px it shows two sticky copies in
  the gaps beside the 800px `.container-size` text column (not `container-md`,
  which is far wider than the visible text). Each picture is capped to stay slightly
  smaller than the event card. Each column is at most 90% of the text column wide and
  as tall as the card, because `.content`'s margins collapse through
  `.container-size`. The picture box is at most the column's height and is inset by
  1.5rem of padding, so on a short event the side pictures are small by design.
  Because the box never outgrows its column, sticky positioning always has room to
  work. Layering relies on positioning and DOM order, not `z-index`.
- Background tint: `Event.background_image_color` (`#rrggbb`, not editable) holds the
  picture's dominant colour. `events.images` finds it by reducing a
  64px thumbnail to 5 colours and taking the largest cluster, skipping transparent
  pixels. When it is set, the template adds `event-bg--tinted` and an inline
  `--event-bg-color`, and the stylesheet paints the page background with that colour
  mixed 75/25 with black. Without a colour, no background is set, so the page keeps
  its own. Pictures stored before the field existed are filled in by
  `manage.py backfill_event_background_colors` (see `operations.md`). Only the generic detail page honours the field: the baal,
  wappmiddag, kk100 and Årsfest templates keep their own background CSS.
  The column has a `db_default` as well as a `default`, so the previous release
  can still insert events into the shared database during a blue-green deploy.
- Background picture uploads: `Event.save()` passes a newly assigned `image` or
  `s3_image` (an uncommitted `FieldFile`) to
  `events.images.process_background_image`. That reads the file once and returns a
  copy shrunk to at most 1920 pixels on its long edge, keeping its shape, together
  with its dominant colour. The limit is the long edge rather than a 1920x1080
  box so portrait posters keep enough height for the sides layout and the phone
  banner (an A4 poster is stored at 1357x1920). It never crops or enlarges. Every picture is first normalised
  to RGB, RGBA, L or LA. Wide greyscale is scaled rather than converted, because
  Pillow's `convert()` clips values above 255 to white. 16-bit pictures are scaled
  from 0-65535, and 32-bit pictures that go beyond that are scaled by their
  brightest pixel. Palette or colour-key transparency becomes an alpha channel.
  The EXIF orientation is applied before resizing, because re-encoding drops all
  EXIF data (GPS position included) and phone photos would otherwise end up
  sideways. JPEG, PNG and WebP keep their format. A lossless WebP stays lossless,
  detected from its `VP8L` chunk because Pillow does not report it. Other still
  formats become PNG when they have transparency and JPEG otherwise. The ICC
  colour profile (iPhone photos are Display P3) is kept unless the colour space
  changed, for example CMYK to RGB. HEIC/HEIF is readable because
  `EventsConfig.ready()` registers `pillow_heif`; `gallery` does the same, but not
  every association installs it. A JPEG, PNG or WebP that already fits and has no
  EXIF or XMP metadata is stored byte for byte; one that carries metadata is
  re-encoded even when it fits, because that is what removes a GPS position.
  Animated GIF, PNG and WebP files, and unreadable files (including libheif
  decode failures, which `pillow_heif` raises as `RuntimeError`), are stored as
  uploaded, so an animated WebP or PNG keeps any metadata it has. Pillow's `is_animated` only means "more than one frame",
  so other multi-frame files (phone JPEGs with an embedded second picture, which
  open as MPO, multi-page TIFFs, multi-image HEIFs) are processed from their first
  frame. Pictures that are already stored are never reprocessed.
- Tint bookkeeping: `background_image_color` always describes the picture the page
  shows, which is `image` before `s3_image`, as in `background_image_url`. A new
  upload to the field that is not shown leaves the colour alone. When the shown
  picture changes without an upload (for example `image` is cleared and an older
  `s3_image` takes over), `save()` compares against the stored row and reads the
  colour from storage. Clearing both pictures clears the colour. A
  `save(update_fields=[...])` that includes a picture field also saves
  `background_image_color`, and only the picture fields it lists are processed;
  for the colour, a picture field it leaves out counts with the value the
  database holds, so a pending upload that is not saved cannot decide the tint.
  A call without picture fields skips the processing.
  Assign the file to the field (as forms do) rather than calling
  `event.image.save(name, content)`. That writes the file to storage immediately,
  so `save()` sees an already-stored file and neither resizes it nor reads its
  colour.
- Association capabilities: `REGISTRATION_TERMS_ENABLED` (date) adds the terms
  checkbox to registration forms and the admin field;
  `KK_EVENT_TEMPLATES_ENABLED` (kk) adds the kk event-template choices to the
  admin forms. Defaults live in `core/settings/common.py`; enable them per
  association in its settings module rather than adding `PROJECT_NAME` checks.
- The Årsfest layout lives in `templates/common/events/arsfest_base.html`, and an
  association overrides only the block that differs: `arsfest_logo`,
  `arsfest_heading_block` (the whole `h1`), `arsfest_heading` (its text),
  `arsfest_shell_classes`, `arsfest_content_classes`, `arsfest_header_extra`,
  `arsfest_main_tab_class`, `arsfest_background_style`, `arsfest_scripts`,
  `arsfest_signup_tab` and `arsfest_attendee_tab`. `templates/common/events/arsfest.html`
  is a one-line `{% raw %}{% extends %}{% endraw %}` of that base, and every association file is now a
  short override: date keeps its mascot, its edition number and its click easter
  eggs, pulterit and biocum keep their own logo and background, sf adds a
  stylesheet. The easter eggs belong to DaTe alone, because they load DaTe's audio
  and overwrite the heading, so no other association fills `arsfest_scripts`.
  `templates/impuls/events/arsfest.html` exists only to stop Impuls inheriting
  DaTe's page, since Impuls' template path includes `templates/date`.
  A template that only fills blocks is exempt from the near-copy ratchet, because it
  has no page body of its own to have been copied. Dropping a registration tab needs no override:
  which tabs appear follows the event. Adding a tab means adding a link whose `data-nav`
  and `#/` hash carry the key, plus a `.ball-content` panel carrying that key as its
  `id`: both the click handler and the hash navigation select the panel by id, and fall
  back to the main panel when no id matches.
- The Årsfest tabs follow the event rather than the layout: the Anmälan tab and the
  sign-up panel render only while the event has `sign_up` set, and the Anmälda tab
  only while `Event.show_attendee_tab` holds, which means the list is shown for that
  event and the event either takes sign-ups or already holds registrations. An event
  with sign-up off and no registrations is therefore a plain information page with no
  registration tabs, while an event that takes sign-ups offers the Anmälda tab for as
  long as its attendee list is shown.
  DaTe, Biocum and Pulterit render their own standalone copies of the page and apply
  the same conditions; Baal, KK100 and Wappmiddag still carry unconditional tabs, and
  Tomtejakt renders its registration sections without a tab row.
- The tabs are presentation only. The sign-up POST is accepted whenever the event has
  `sign_up` set and its registration window is open, whether or not a tab points at
  the form, and hiding a tab never disables registration.
- Any changes to registration fields must keep `Event.make_registration_form()`
  in sync. Use `get_choices()` to parse the stored choices.
- When altering attendee serialization, update both the model and the JS that
  renders real-time updates.
- Parent/child events rely on consistent `parent` assignments; deleting a parent
  cascades to children and could orphan registrations.
