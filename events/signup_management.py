"""Change and cancel links for event signups.

The public event page links to a page that asks for the address the signup used
and always answers the same way, whether or not that address is registered.
Only a matching signup gets a mail, and the mail carries a signed link that
opens the signup itself. The token names the event, the attendee and the
address, and it stops working at the event's management deadline, so a
forwarded mail cannot outlive the window to change or cancel, and a corrected
address leaves the mail sent to the old one dead.

Opening the link changes nothing: the page shows what is stored, and the owner
has to submit the form. That keeps mail link scanners and shared inboxes from
editing or cancelling a signup by merely fetching the URL.

The lookup that decides whether a mail goes out happens in the queued task, not
where the request is answered, so a registered and an unregistered address take
the same path through the request and its response time says nothing about who
is signed up.
"""

import hashlib
import ipaddress
import logging

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from events.models import EventAttendees

logger = logging.getLogger('date')

MANAGE_TOKEN_SALT = 'events.signup-management'  # noqa: S105 (signing salt, not a secret)

# The request page is the only public place that causes a mail, so it is the
# only one a stranger can use to fill an inbox. The limits are per event, per
# visitor address (when the deployment trusts Cloudflare's header), per email
# address and per session. REMOTE_ADDR is the proxy, so it is only usable as the
# visitor's address when Cloudflare's header says so; see client_ip().
MANAGE_REQUEST_WINDOW_SECONDS = 60 * 60
MANAGE_REQUEST_EVENT_LIMIT = 150
MANAGE_REQUEST_IP_LIMIT = 5
MANAGE_REQUEST_EMAIL_LIMIT = 3
MANAGE_REQUEST_SESSION_LIMIT = 5
# A client that drops its cookies gets a fresh session counter every time, so
# the per-address and event ceilings back it up. The event ceiling is per event
# rather than site-wide so a run against one event cannot lock the page for
# every other event, and it is high enough that ordinary use never reaches it.
MANAGE_RATE_LIMIT_PREFIX = 'event-signup-management'


def client_ip(request):
    """The visitor's own address, when this deployment vouches for it.

    The sites sit behind the Cloudflare proxy, so `REMOTE_ADDR` is the proxy and
    a cap keyed on it would throttle the whole association. Cloudflare
    overwrites `CF-Connecting-IP` with the address it saw, which makes it the
    visitor's address rather than the client's claim, but only while nothing can
    reach the origin without passing through Cloudflare. The deployment states
    that with `TRUST_CLOUDFLARE_CLIENT_IP`, and until it does there is no
    address worth counting.
    """
    if not getattr(settings, 'TRUST_CLOUDFLARE_CLIENT_IP', False):
        return None
    value = request.headers.get('CF-Connecting-IP', '').strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def normalised_email(email):
    return (email or '').strip().lower()


def find_registrations(event, email):
    """Every signup this address holds on the event.

    Addresses are unique per event but only compared exactly, so two rows can
    differ in letter case alone. Each of them is a signup the address owns and
    each gets its own link.
    """
    email = normalised_email(email)
    if not email:
        return []
    return list(event.get_manageable_registrations().filter(email__iexact=email).order_by('attendee_nr'))


def make_manage_token(event, attendee):
    """A signed handle for one signup, valid until the event stops accepting changes."""
    payload = {
        'event': event.pk,
        'attendee': attendee.pk,
        # The address the mail goes to is what makes the row this person's. It
        # is part of the signature so a link mailed before an admin corrected
        # the address stops working instead of keeping access to the row.
        'email': normalised_email(attendee.email),
        'expires': int(event.registration_management_deadline().timestamp()),
    }
    return signing.dumps(payload, salt=MANAGE_TOKEN_SALT)


def read_manage_token(token):
    """Return ``(event_id, attendee_id, email)`` for a live token, or None.

    The expiry is part of the signed payload rather than a ``max_age`` on the
    signature, so a link sent weeks before the deadline keeps working right up
    to it instead of expiring a fixed time after it was issued.
    """
    try:
        payload = signing.loads(token, salt=MANAGE_TOKEN_SALT)
    except signing.BadSignature:
        return None
    if not isinstance(payload, dict):
        return None
    event_id = payload.get('event')
    attendee_id = payload.get('attendee')
    email = payload.get('email')
    expires = payload.get('expires')
    if not all(isinstance(value, int) for value in (event_id, attendee_id, expires)):
        return None
    if not isinstance(email, str):
        return None
    if timezone.now().timestamp() > expires:
        return None
    return event_id, attendee_id, email


def request_base_url(request):
    """The address this instance is served from, without a trailing slash.

    The address the visitor reached, not a settings value shared by every
    deployment: behind the ingress the forwarded host is trusted
    (`USE_X_FORWARDED_HOST` and `TRUST_X_FORWARDED_PROTO` are on by default in
    the chart), so production names the association's own domain and a QA
    deployment or a laptop names itself, which is the only way the link can be
    followed there.
    """
    return request.build_absolute_uri('/').rstrip('/')


def manage_url(base_url, event, attendee):
    path = reverse('events:signup_manage', args=[event.slug, make_manage_token(event, attendee)])
    return base_url + path


def render_management_mail(base_url, event, attendee):
    """The subject and both bodies of the mail that carries the signed link."""
    content_variables = getattr(settings, 'CONTENT_VARIABLES', {})
    context = {
        'event': event,
        'attendee': attendee,
        'event_date': event.event_date_start,
        'manage_url': manage_url(base_url, event, attendee),
        'deadline': event.registration_management_deadline(),
        'site_url': base_url + '/',
        'association_name': content_variables.get('ASSOCIATION_NAME_FULL')
        or content_variables.get('ASSOCIATION_NAME', ''),
        'association_email': content_variables.get('ASSOCIATION_EMAIL', ''),
    }
    subject = _('Ändra eller avanmäl din anmälan: %(event)s') % {'event': event.title}
    body = render_to_string('events/emails/signup_management.txt', context)
    html = render_to_string('events/emails/signup_management.html', context)
    return subject, body, html


def _rate_limit_key(scope, value):
    window = int(timezone.now().timestamp()) // MANAGE_REQUEST_WINDOW_SECONDS
    digest = hashlib.sha256(value.encode()).hexdigest()[:32]
    return f'{MANAGE_RATE_LIMIT_PREFIX}:{scope}:{digest}:{window}'


def _hit_rate_limit(scope, value, limit):
    """Count one request and report whether it went over ``limit``."""
    key = _rate_limit_key(scope, value)
    if cache.add(key, 1, MANAGE_REQUEST_WINDOW_SECONDS):
        return False
    try:
        count = cache.incr(key)
    except ValueError:
        # The window turned over between the add and the increment, or the
        # backend dropped the key. Start counting again instead of failing.
        cache.set(key, 1, MANAGE_REQUEST_WINDOW_SECONDS)
        return False
    return count > limit


def manage_request_is_rate_limited(request, event, email):
    """Count one verified submission against the event, address and session.

    Every counter is spent only after Turnstile has accepted the submission, so
    a script cannot lock the page for everybody by sending junk: a failed
    verification costs a siteverify call and nothing else. The event ceiling is
    the backstop for clients that drop their cookies, and it is keyed per event
    so one event's traffic cannot close another's page. The visitor's own
    address is counted when the deployment trusts Cloudflare's header; without
    that, only the address, the session and the event ceiling remain.
    """
    if _hit_rate_limit('event', str(event.pk), MANAGE_REQUEST_EVENT_LIMIT):
        return True
    ip = client_ip(request)
    ip_limited = bool(ip) and _hit_rate_limit('ip', ip, MANAGE_REQUEST_IP_LIMIT)
    email_limited = _hit_rate_limit('email', f'{event.pk}:{normalised_email(email)}', MANAGE_REQUEST_EMAIL_LIMIT)
    session_key = request.session.session_key
    if session_key:
        session_limited = _hit_rate_limit('session', session_key, MANAGE_REQUEST_SESSION_LIMIT)
    else:
        # Mark the session so the response sets a cookie and later verified
        # submissions can be counted against it. Only a verified submission
        # reaches this, so a junk request cannot create a session row.
        request.session['event_signup_manage'] = True
        session_limited = False
    return ip_limited or email_limited or session_limited


def get_avec_for(attendee):
    """The partner signup that belongs to ``attendee``, if it signed one up.

    Every signup of a child event is stored on the parent, so the storage event
    cannot tell two children apart: a partner written for a sibling event on the
    same parent would look like this signup's partner. Asking for the same
    ``original_event`` keeps the page on the questions that this signup answered
    and keeps a cancellation from removing a signup of another event.
    """
    if attendee.avec_for_id:
        return None
    return (
        EventAttendees.objects.filter(avec_for=attendee, original_event=attendee.original_event)
        .order_by('attendee_nr')
        .first()
    )
