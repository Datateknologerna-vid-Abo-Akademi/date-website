import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from django.test import SimpleTestCase

from core.urls.common import build_urlpatterns

COMMON_PREFIXES = ["healthz/", "readyz/"]
# Every current variant requests 'events', which has an API_ROUTES entry, so
# the shared api/ root is assembled right before the trailing group in all of
# them. See core.urls.common.build_urlpatterns.
API_PREFIXES = ["api/"]
TRAILING_PREFIXES = ["members/webauthn/", "members/agent-access/", "", "set_lang/", "jsi18n/", "_uploads/sign/"]

EXPECTED_PREFIXES = {
    "date": [
        *COMMON_PREFIXES,
        "",
        "lunch/",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "ctf/",
        "admin/",
        "ckeditor5/",
        "publications/",
        "alumni/",
        "attendance/",
        "expenses/",
        "booking/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "kk": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "lucia/",
        "admin/",
        "ckeditor5/",
        "publications/",
        "alumni/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "biocum": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "admin/",
        "ckeditor5/",
        "publications/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "pulterit": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "admin/",
        "ckeditor5/",
        "publications/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "sf": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "admin/",
        "ckeditor5/",
        "publications/",
        "klotterplanket/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "impuls": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "admin/",
        "ckeditor5/",
        "publications/",
        "alumni/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
    "hf": [
        *COMMON_PREFIXES,
        "",
        "news/",
        "members/",
        "members/two-factor/",
        "archive/",
        "events/",
        "pages/",
        "forms/",
        "ads/",
        "social/",
        "polls/",
        "admin/",
        "ckeditor5/",
        "publications/",
        *API_PREFIXES,
        *TRAILING_PREFIXES,
    ],
}

EXPECTED_URL_NAMES = {
    "date": [
        "news:index",
        "lunch",
        "archive:years",
        "ctf:index",
        "publications:pdf_list",
        "alumni:alumni_signup",
        "attendance-index",
        "expenses:list",
        "booking:index",
        "api:events:upcoming",
    ],
    "kk": ["news:index", "lucia:index", "publications:pdf_list", "alumni:alumni_signup", "api:events:upcoming"],
    "biocum": ["news:index", "archive:years", "publications:pdf_list", "api:events:upcoming"],
    "pulterit": ["news:index", "archive:exams", "publications:pdf_list", "api:events:upcoming"],
    "sf": ["news:index", "archive:years", "publications:pdf_list", "klotterplanket:index", "api:events:upcoming"],
    "impuls": [
        "news:index",
        "archive:years",
        "publications:pdf_list",
        "alumni:alumni_signup",
        "api:events:upcoming",
    ],
    "hf": ["news:index", "archive:years", "publications:pdf_list", "api:events:upcoming"],
}

FORBIDDEN_URL_NAMES = {
    "kk": ["booking:index", "expenses:list"],
    "biocum": ["booking:index", "expenses:list", "lunch"],
    "pulterit": ["archive:years", "booking:index", "expenses:list", "lunch"],
    "sf": ["booking:index", "expenses:list"],
    "impuls": ["booking:index", "expenses:list"],
    "hf": [
        "booking:index",
        "expenses:list",
        "lunch",
        "ctf:index",
        "attendance-index",
        "alumni:alumni_signup",
        "klotterplanket:index",
    ],
}

CODE = """
import importlib
import os
import sys

from django.urls import NoReverseMatch, reverse

variant = sys.argv[1]
os.environ["PROJECT_NAME"] = variant
os.environ["DJANGO_SETTINGS_MODULE"] = f"core.settings.{variant}"
os.environ["DATE_DEBUG"] = "0"
import django

django.setup()

module = importlib.import_module(f"core.urls.{variant}")
expected_paths = sys.argv[2].split(",")
actual_paths = [str(p.pattern) for p in module.urlpatterns]
if actual_paths != expected_paths:
    print(f"EXPECTED {expected_paths}")
    print(f"ACTUAL {actual_paths}")
    raise SystemExit(1)

for name in sys.argv[3].split(","):
    try:
        reverse(name, urlconf=module)
    except NoReverseMatch:
        print(f"MISSING URL {name}")
        raise SystemExit(1)

for name in filter(None, sys.argv[4].split(",")):
    try:
        reverse(name, urlconf=module)
    except NoReverseMatch:
        continue
    print(f"UNEXPECTED URL {name}")
    raise SystemExit(1)
print("OK")
"""


class VariantRouteParityTests(SimpleTestCase):
    """Each variant must expose its complete route inventory and named URLs.

    Runs in a fresh process so the variant's own INSTALLED_APPS are active.
    """

    def _run_variant(self, variant: str) -> tuple[str, subprocess.CompletedProcess[str]]:
        """Check one variant in its own process and return the result."""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                CODE,
                variant,
                ",".join(EXPECTED_PREFIXES[variant]),
                ",".join(EXPECTED_URL_NAMES[variant]),
                ",".join(FORBIDDEN_URL_NAMES.get(variant, [])),
            ],
            capture_output=True,
            text=True,
            # BOOKING_ENABLED is dropped so the inventory describes each
            # settings module's default instead of the developer's .env.
            env={
                **{k: v for k, v in os.environ.items() if k != "BOOKING_ENABLED"},
                "PROJECT_NAME": variant,
            },
        )
        return variant, result

    def test_variant_route_parity(self):
        # Every variant pays a full Django import in its own process, so run
        # the checks concurrently: seven of them back to back dominated the
        # whole suite (about 50s of a 110s run).
        with ThreadPoolExecutor(max_workers=len(EXPECTED_PREFIXES)) as pool:
            results = list(pool.map(self._run_variant, EXPECTED_PREFIXES))
        for variant, result in results:
            with self.subTest(variant=variant):
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class ApiRootCompositionTests(SimpleTestCase):
    """The shared /api/ root only appears for routes with an API_ROUTES
    entry that were also requested, so leaving a capability's key out of
    build_urlpatterns(...) removes its API surface too, with no separate
    toggle to remember and no import of the disabled app's api_urls module.
    """

    def test_api_root_present_when_events_requested(self):
        patterns = build_urlpatterns('index', 'events')
        self.assertIn("api/", [str(p.pattern) for p in patterns])

    def test_api_root_absent_when_events_not_requested(self):
        patterns = build_urlpatterns('index')
        self.assertNotIn("api/", [str(p.pattern) for p in patterns])


class BookingCapabilityRouteTests(SimpleTestCase):
    """BOOKING_ENABLED decides whether the date URLconf mounts the booking
    routes, so the capability can be turned off on a release without changing
    the installed app list. core/urls/date.py reads the setting at import time,
    which is why this runs in a fresh process like the parity test above.
    """

    def test_disabling_the_capability_removes_the_routes(self):
        prefixes = [p for p in EXPECTED_PREFIXES["date"] if p != "booking/"]
        names = [n for n in EXPECTED_URL_NAMES["date"] if n != "booking:index"]

        result = subprocess.run(
            [
                sys.executable,
                "-c",
                CODE,
                "date",
                ",".join(prefixes),
                ",".join(names),
                "booking:index",
            ],
            capture_output=True,
            text=True,
            env={**os.environ, "PROJECT_NAME": "date", "BOOKING_ENABLED": "0"},
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
