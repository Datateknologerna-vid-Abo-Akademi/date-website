# History and contributors of DaTe Website 2.0 (2018-2026)

DaTe Website 2.0 (`date-website`) began in September 2018 as a Django rewrite of the public website and member tooling for Datateknologerna vid Åbo Akademi rf. Over eight years of volunteer work, it grew from a single-association site into a shared codebase powering seven student association websites in Turku: Datateknologerna (DaTe), Kemistklubben (KK), Biologica (Biocum), Pulterit, SF-klubben (SF), Impuls, and Humanistiska föreningen (HF).

This repository is being retired in favor of [`date-platform`](https://github.com/Datateknologerna-vid-Abo-Akademi/date-platform), a fresh rewrite designed from the start as a multi-association platform. It is called `date-platform` rather than DaTe 3.0 because its scope has grown beyond a single association's website.

Although the implementation has been rewritten, `date-platform` carries forward years of work done here. The event registration rules, reserve lists, avec linking, Finnish bank billing, membership types, archive permissions, alumni flows, and association customizations all came out of real use and volunteer maintenance on DaTe 2.0.

## Technical leadership ("Kernel")

The original site predates any formal team lead role. Once the platform matured, three people held the official development team lead position ("Kernel"), covering development leadership, server administration, deployments, and ongoing support for the associations:

1. **André Nordström** (`@andreedd`, 2022-2023)
2. **Jesse Aspnäs** (`@jaspnas`, 2024-2025)
3. **Theo Wilenius** (`@theoabw`, 2026-2027)

## Contributors by era

### 2018-2019: Foundation

Three developers built the initial Django project before the Kernel role existed. Much of the early styling and authentication was later replaced, while the core models for members, news, events, and archives stayed recognizable throughout the site's life.

- **Otto Söderholm** (`@osoderholm`) created the repository in September 2018 and built the project foundation, custom member model, groups, early `abo.fi` / LDAP login work, and subscription models.
- **Otto Siikasmaa** (`@siikasmaa`) built the news app, the original event registration system with customizable fields, the iCalendar feed, early Docker setup, and the first automated tests.
- **Jimmy Fagerholm** (`@Faagerholm`) created the media and document archive, shaped the early responsive frontend, and later refactored event registration onto Django Channels WebSockets and Redis for live attendee updates.

### 2020-2022: Growth and the first sister associations

During these years the site grew into a full association toolkit, and Kemistklubben and Biologica began sharing the codebase.

- **André Nordström** (`@andreedd`), the first Kernel (2022-2023), led development and operations through this period. He redesigned the frontend (including the Bootstrap overhaul) and built the calendar, ads, Instagram integration, event reserve lists, polls, S3 media storage and gallery redesign, digital membership certificates, CTF, exam archive, functionaries, annual ball pages, and early KK / Lucia support.
- **Daniel Nordström** (`@nDny`) built static pages and dynamic navigation, added email/username login and local fixture tooling, implemented commodore annual ball signups, and created the initial alumni registration flow.
- **William Nylund** (`@WilliamNylund`) built event avec registration and export, added unique signup email validation and GDPR signup updates, and introduced album visibility rules for freshmen.
- **Joar Sabel** (`@JoarSabel`) added the supporting-member certificate page and improved archive access rules and gallery ordering.
- **oj_lappi** (`@oj-lappi`) added automatic event slugs and fixed event signup validation edge cases.
- **hmartola** (`@hmartola`) added news pagination, adjusted header layout, and helped with the S3 media update.
- **Wiljam Tschernij** (`@wi-tscher`) cleaned up early event migrations and added Docker setup notes.
- **Jakob Nordman** (`@JaNord`) scaffolded the initial static pages module.

### 2023-2025: Multi-association architecture and automation

Maintaining separate branches for partner associations had grown unsustainable. The codebase was reorganized around a shared core, paired with automated image builds, asynchronous email, event billing, and internationalization.

- **Jesse Aspnäs** (`@jaspnas`), Kernel for 2024-2025, restructured the codebase into a shared multi-association architecture and built the CI, Valkey, Celery email, and multi-architecture Docker build pipelines. He also built event billing with Finnish reference numbers, dynamic membership types, linked child events, captcha and harassment notifications, the alumni portal rework, and later contributions including `uv` Docker builds, non-prefixed i18n routing, HEIC support, Open Graph metadata, and passkeys.
- **Kenneth Andersson** (`@keanderss`) ported and maintained Kemistklubben's templates and UI on the shared codebase, fixed duplicate form submissions on refresh, and improved calendar, CTF, and local dev defaults.
- **Mirek Kudinoff** (`@MirruK`) replaced and improved the homepage calendar widget, repaired the test suite, added event admin tooling and confirmation resend scripts, and led the internationalization system for static copy and translated database models.
- **nic0r** (`@nic0r`) built and maintained the Österbottniska Nationen (ÖN / ÖN100) styling, templates, and billing email updates.
- **Niklas Nygård** (`@Nyygard`) updated external link handling and contributed navbar, news, and KK / Baal template fixes.
- **Mixu78** (`@Mixu78`) improved the live attendee list, added JavaScript translation routing, and co-authored the digital meeting attendance system.
- **Jonathan** (`@joandste`) fixed PDF viewer bugs, added direct redirects, and added collection validation.
- **Anton Backman** (`@KuRR221`) updated Biologica's styling, naming, and navigation on the Biocum branch.
- **Max Tulus** (`@Endorias`) fixed membership type display and event capacity banners.
- **AntonNasman** (`@AntonNasman`) updated KK homepage logos and Baal templates.
- **Akseli Forma** (`@akforma`) added membership expiry dates and static page image support.
- **vsjostro** (`@vsjostro`) contributed to the 2023 annual ball page and its interactive additions.
- **Wilma Karv** (`@wabadobo`) wrote the event-merging management script.
- **Irene** (`@Irrogant`) fixed spelling issues and added translation tags.

### 2026: Kubernetes, seven associations, and the final chapter

In its final year, the project expanded from three active association sites to seven, moved deployments to Kubernetes and Helm, upgraded to Django 6, and added several new administrative modules.

- **Theo Wilenius** (`@theoabw`), contributing since late 2023 (CKEditor 5, publications, cookie banner, Biocum compatibility), became Kernel for 2026-2027. His work covered the Kubernetes Helm chart, monitoring, CI linting, Django 6, and Unfold admin; generalized routing and CSS to onboard Pulterit, SF, Impuls, and HF; and added 2FA, GitHub OAuth, direct S3 uploads, Klotterplanket, room booking, meeting attendance, GDPR commands, expense claims, scoped MCP / OAuth 2.1 access, and the association handbook.
- **Max Ruotsalainen** (`@MaxTheMan-1216`) built and customized designs and features across Pulterit, Impuls, SF, and DaTe (including Pulterit's theme and functionaries, Impuls feedback forms and Instagram slider, shared footer icons, and event background layouts) and implemented the expense claim treasurer workflow.
- **Robin Kontinen** (`@rkonti`) fixed tutor functionary handling and added SF's TikTok footer link.
- **Lilja Sundwall** (`@brilliany`) wrote the initial room booking implementation.
- **Tom80Pasta** (`@Tom80Pasta`) fixed login support for longer email addresses.

## Selected milestones

| Period | Milestone |
| --- | --- |
| 2018-09 | Initial commit ([`bdc7e6be`](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/commit/bdc7e6be)) |
| 2020-02 | Real-time WebSocket event registration ([#50](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/50)) |
| 2020-03 | Static pages and dynamic navigation ([#69](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/69)) |
| 2020-11 | Polls ([#134](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/134)) and KK Lucia ([#142](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/142)) |
| 2021-04 to 2021-07 | S3 storage ([#168](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/168)) and gallery redesign ([#176](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/176)) |
| 2022-01 to 2022-10 | Bootstrap redesign ([#207](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/207)), avec registration ([#220](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/220)), membership certificates ([#231](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/231)), CTF ([`d811a9b0`](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/commit/d811a9b0)), and exam archive ([`b6d8fad5`](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/commit/b6d8fad5)) |
| 2023-05 to 2024-04 | Alumni portal ([#327](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/327)), functionaries ([#412](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/412)), Celery mail ([#433](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/433)), and shared multi-association restructure ([#540](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/540)) |
| 2025-01 to 2025-09 | Event billing ([#692](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/692)), dynamic membership types ([#734](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/734)), and linked child events ([#768](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/768)) |
| 2026-04 | Internationalization ([#526](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/526), [#850](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/850)), Django 6 ([#863](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/863)), `uv` multi-stage builds ([#865](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/865)), and Kubernetes Helm chart ([#888](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/888)) |
| 2026-04 to 2026-12 | Expansion to seven associations ([#824](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/824), [#942](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/942), [#999](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/999), [#1274](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/1274)), room booking ([#946](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/946)), meeting attendance ([#943](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/943)), expense claims ([#947](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/947), [#1285](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/1285)), passkeys ([#1206](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/1206)), and association manual ([#1279](https://github.com/Datateknologerna-vid-Abo-Akademi/date-website/pull/1279)) |

## Beyond the Git log

A few production maintenance commits were made under shared organizational credentials (`date@abo.fi`), and much of the work around the site never produced a commit: server operations, testing, translations, design feedback, issue reports, and day-to-day administration across DaTe, KK, Biologica, Pulterit, SF, Impuls, HF, and ÖN.

Thanks to everyone who built, maintained, and tested DaTe 2.0 over the years.
