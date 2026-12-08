# Internal implementation notes

These notes are for people changing the code: models, settings, templates, the
deploy pipeline, and the operator runbooks. They are **not published**.

The public documentation site is built from `docs/public/` and serves the associations
that run the platform. Keep that tree free of implementation detail. If a
behaviour changes, update the matching note here and the editor-facing page in
`docs/public/admin/` when an editor would notice the change.

`docs/public/admin/` follows the same app names as the app directories, so
`docs/public/admin/events.md` is the editor guide and this file's neighbour
`events.md` is the implementation note for the same app.
