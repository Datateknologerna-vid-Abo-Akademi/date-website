# Template System & Association Overrides

## How Templates Are Loaded

The project supports multiple site variants selected by `PROJECT_NAME`. Each variant has its own settings file under `core/settings/<variant>.py`, which builds the Django `TEMPLATES` `DIRS` list with the shared helpers in `core/settings/common.py`:

```python
# Variant with no inherited templates (date, kk, pulterit):
TEMPLATES = build_templates('date')

# Variant inheriting another variant's templates (biocum, sf, impuls, hf):
TEMPLATES = build_templates('biocum', parent_variants=('date',))
```

`build_templates(variant, parent_variants=())` puts the variant's own
directory **first**, then the inherited parents, then the shared common
dirs, so Django finds association templates before falling back to
`templates/common`. Use the helpers when adding a variant; do not
construct `TEMPLATES` by hand. Static dirs are built the same way with
`build_static_dirs(variant)`; note that static dirs do **not** inherit
parent variants.

## Override Pattern

Association templates **extend** the common equivalents using the same logical path:

{% raw %}
```
templates/<association>/core/footer.html  →  {% extends "core/footer.html" %}
                                                               ↓
                                             templates/common/core/footer.html
```
{% endraw %}

Django resolves the path in `{% raw %}{% extends %}{% endraw %}` by skipping the file currently being loaded (avoiding infinite recursion) and finding the next match — the common version.

This means:
- `templates/common/` defines the base structure and all available `{% raw %}{% block %}{% endraw %}` slots.
- `templates/<association>/` overrides only the blocks it needs; everything else falls through to the common template.
- Associations can also layer another association's templates before common templates. For example, Impuls uses `templates/impuls`, then `templates/date`, then `templates/common` so it can reuse the DaTe homepage layout while overriding only Impuls branding and copy.
- In a layered variant, `{% raw %}{% extends %}{% endraw %}` resolves to the parent variant's override when one exists, so blocks DaTe fills are inherited too. `templates/date/core/footer.html` puts the DaTe-only AA partner badge in `footer_right`; `templates/biocum/core/footer.html` empties that block again, and Impuls replaces it. `templates/sf/core/footer.html` does not extend the common footer at all (it is a standalone footer with no `footer_right` block), so SF replaces the whole footer. Check biocum, impuls, sf and hf when adding content to a `templates/date/` override.
- Every association except DaTe shows the "Website developed and maintained by DaTe" credit with the DaTe logo: its `extra_footer` includes the shared `core/partials/date_credit.html` (SF's standalone footer has the same block). The logo is white, so a site with a light footer recolours it in CSS, as Pulterit does with `.footer-credit-link img { filter: invert(1); }`; the link colour and hover glow are per-site `.footer-credit-link` rules in each `core/css/base.css`. `date/tests.py` checks that the credit is on every footer except DaTe's.

## Adding New Block Slots

If an association template needs to inject content into an area that has no block slot yet, **the slot must be added to the common template** — even as an empty block:

```django
{% raw %}
{# templates/common/core/some_template.html #}
{% block my_new_slot %}{% endblock %}
{% endraw %}
```

The association template then fills it:

```django
{% raw %}
{# templates/<association>/core/some_template.html #}
{% block my_new_slot %}
  ...association-specific content...
{% endblock %}
{% endraw %}
```

Adding an empty block to the common template is safe: associations that don't override it render nothing, so existing variants are unaffected.

**You cannot inject content into the middle of a parent template's HTML from a child template** — only into defined `{% raw %}{% block %}{% endraw %}` slots. A block defined in a child template that has no corresponding slot in the parent is a no-op; the content is silently discarded.

## Shared Components, Not Copies

A component that several associations render belongs in `templates/common/`, even
when each association already carries its own working copy. The copies are what
drift: the homepage event list existed as five copies, two of them byte
identical, and every difference any of them carried was a handful of lines.

Put the whole component in the shared template, with a block for each piece that
really differs, and give an association that differs a short file that extends
it:

{% raw %}
```
templates/common/date/components/events.html   the component, and a block per icon
templates/sf/date/components/events.html       {% extends %} plus four block overrides
```
{% endraw %}

The association file then holds only its difference, so a change to the shared
structure reaches every association at once and a reviewer can see the whole
per-association delta in one screen. The same rule covers the seasonal event
pages: `templates/common/events/arsfest_base.html` is the shared page, and the
association files should be overrides of it rather than standalone copies.

Two things that are not blocks:

- A fragment repeated **within one template** (the same row, badge or icon drawn
  twice) is a `{% raw %}{% partialdef %}{% endraw %}` with `{% raw %}{% partial %}{% endraw %}`,
  which Django 6 provides natively. The partial renders nothing where it is
  defined unless it is declared `inline`.
- A single fragment that a view or an htmx endpoint should return on its own is
  loaded by name with the `template.html#partial` syntax, so one template can
  serve both the full page and the fragment.

Before adding a template under `templates/<association>/`, check whether the
same path already exists for another association. Two association copies of one
component are almost always one shared component plus two overrides, and
`templates/` should not gain a third.

`core/tests/test_template_duplication.py` enforces that. It compares the copies of
every logical path across the six associations and the shared tree, and fails when
two copies of 15 lines or more are 70 percent alike, unless the pair is frozen in
`core/tests/template_near_copy_baseline.json` with a reason. A frozen pair that
gets closer also fails, and so does a baseline entry whose copies have since
diverged, so the frozen set stays honest. Regenerate it with
`uv run python -m core.tests.test_template_duplication --write-baseline` after a
deliberate exception, and add the reason to the `REASONS` mapping in the test.

## Association Webfonts

The shared head keeps the preconnect hints and the font stylesheet in separate slots, `{% raw %}{% block preconnect_head %}{% endraw %}` and `{% raw %}{% block font_links %}{% endraw %}`, so an association with its own pairing overrides those blocks rather than adding a second set of links beside the existing ones:

```django
{% raw %}
{# templates/<association>/core/base.html #}
{% block preconnect_head %}
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
{% endblock %}
{% block font_links %}
  <link href="https://fonts.googleapis.com/css2?family=...&display=swap" rel="stylesheet">
{% endblock %}
{% endraw %}
```

`templates/hf/core/base.html` is the worked example: it swaps in Sansita for headings and Nunito Sans for everything else, which is the pairing the association's own website uses. Also set the matching `font-family` in the variant's `static/<association>/core/css/base.css`; a family that is loaded but never referenced, or referenced but never loaded, falls back to a system font without any error.

## Footer Social Icons

Each association lists its footer buttons in `CONTENT_VARIABLES["SOCIAL_BUTTONS"]` as `[icon, url]` pairs; an entry with a blank URL is skipped. The shared footer (`templates/common/core/footer.html`, `footer_social_buttons` block) picks the icon for each entry:

1. If the template `core/svg/social/<icon>.svg` resolves through the configured template search path, it is included inline. The `social_icon_template` tag in `date/templatetags/social_icons.py` asks Django's template loader for that path, so the whole search path is used and not just the shared directory.
2. Otherwise the entry renders as the Line Awesome icon-font class `fab <icon>`, e.g. `fa-facebook-f`.

So platforms Line Awesome covers keep using `fa-*` names, and a platform it lacks needs one SVG file to work for every association:

- Add `templates/common/core/svg/social/<name>.svg`. Name it with lowercase letters, digits and hyphens only (anything else is ignored). Give the `<svg>` a `viewBox`, `height="1em"`, `fill="currentColor"`, `focusable="false"` and `style="vertical-align: -0.125em"` so it sizes, colors and aligns like the font icons beside it without any CSS, and keep the icon's license comment.
- Give the `<svg>` `role="img"` and an `aria-label` with the platform's name spelled the way the brand writes it (`aria-label="TikTok"`). The button takes its accessible name from the icon, so this is the label screen readers announce; the file name can't carry it because it has to stay lowercase.
- Add `["<name>", "<url>"]` to the association's `SOCIAL_BUTTONS`.

To give one association a different icon, put a file at the same path in its own template directory (`templates/<association>/core/svg/social/<name>.svg`); the search order finds it before the shared file. A variant that layers another variant's templates (impuls, biocum and hf layer `date`) or an app's `templates/` directory can supply or override an icon the same way.

Shared icons so far: `tiktok`, `linktree` (Font Awesome Free 7.3.1, CC BY 4.0). `sf` renders its own complete footer and does not use this lookup: `templates/sf/core/footer.html` has one branch per platform (instagram, facebook, x, linkedin, tiktok), so a new platform for sf needs a branch added there. Its `tiktok` branch includes the shared `tiktok.svg`.

## Social Preview Tags

A link shared to Facebook, WhatsApp, LinkedIn or X is previewed from the Open Graph and Twitter Card tags in the page head. They come from the `{% raw %}{% block og_meta %}{% endraw %}` in `templates/common/core/base.html`, so every association and every page gets them without a template change; the default is the association name, `og:type` `website` and a `summary` card.

A public detail page that knows its own title, teaser and image overrides the block. `events/arsfest_base.html`, `events/detail.html`, `events/baal_detail.html`, `events/kk100_detail.html`, `events/tomtejakt.html`, `events/wappmiddag.html`, `news/article.html`, `staticpages/staticpage.html` and `publications/viewer.html` do this. An association override of those paths inherits the tags, so do not copy the block into `templates/<association>/`. Pages behind a sign-in or a password (archive, exam bank, polls, CTF, lucia) keep the defaults on purpose.

An override emits the same shared part as the default: `og:site_name` with the association name, `og:type`, a canonical `og:url` built from the request path without the query string, and the Twitter card type. On top of that it carries the page's own `og:title`, `og:description` and, when the page has one, `og:image` with alt text. A page without an image keeps the `summary` card rather than advertising a broken image.

The block relies on two filters in `date/templatetags/og_tags.py`:

- `plaintext_truncate:<length>` strips the editor HTML out of a body field and cuts it to a description length; 160 characters is what the platforms show.
- `absolute_uri:request` makes a file URL absolute. Storage that serves files from S3 or a CDN already returns an absolute URL, and prefixing the request host to that URL would point at a page on this site instead of at the file.

## Shared CSS And Element Selectors

An association's stylesheets are loaded on every page of that association, and a selector that matches a bare HTML element therefore reaches parts of the page it was not written for. Two rules are enforced:

- Scope header rules to the header nav, e.g. `nav.navbar { ... }`. `core/tests/test_static_css.py` fails on any unscoped `nav` selector under `static/`: a `nav` type selector must be qualified immediately by a class, id or attribute, because an ancestor alone such as `.content nav` can still contain a pagination nav.
- Link `static/common/core/css/pagination.css` from every site shell and keep its rules under django-tables2's `.table-container` wrapper, so the news, publications and gallery paginations keep their own styling. The guard test fails on a `templates/**/core/base.html` that neither links the sheet nor extends the common shell, and `date/tests.py` renders every association's shell and asserts the link is present.

The rest of the contract, including why element selectors are the trap, the palette tokens, load order, `!important`, breakpoints, `z-index` and JavaScript hooks, is in [Shared CSS & Association Overrides](css.md).
