# Developer notes

These notes are for people changing the code: models, settings, templates, the
deploy pipeline, and the operator runbooks. They are left out of the published
site, not hidden: this repository is public, so treat every file here as public.
Do not put credentials, member data or anything else sensitive in them.

The public documentation site is built from `docs/public/` and serves the associations
that run the platform. Keep that tree free of implementation detail. If a
behaviour changes, update the matching note here and the editor-facing page in
`docs/public/admin/` when an editor would notice the change.

`docs/public/admin/` follows the same app names as the app directories, so
`docs/public/admin/events.md` is the editor guide and this file's neighbour
`events.md` is the implementation note for the same app.

## Published screenshots

The images under `docs/public/admin/images/` are captured from a local instance
loaded with the demo fixtures, so no real member, editor or booker appears in
them. Keep it that way when replacing one.

Capture the admin at 1440 pixels wide with the Unfold theme on, crop to the
control the guide describes, and outline that control with a single red box. Put
the explanation in the text under the image, not in the image.
