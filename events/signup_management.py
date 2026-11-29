"""Change and cancel links for event signups.

The public event page links to a page that asks for the address the signup used
and always answers the same way, whether or not that address is registered.
Only a matching signup gets a mail, and the mail carries a signed link that
opens the signup itself. The token names the event and the attendee, and it
stops working at the event's management deadline, so a forwarded mail cannot
outlive the window to change or cancel.

Opening the link changes nothing: the page shows what is stored, and the owner
has to submit the form. That keeps mail link scanners and shared inboxes from
editing or cancelling a signup by merely fetching the URL.
"""

import hashlib
import logging

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.db import transaction
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from core.utils import send_email_task, site_base
from events.models import EventAttendees

logger = logging.getLogger('date')

MANAGE_TOKEN_SALT = 'events.signup-management'  # noqa: S105 (signing salt, not a secret)

# The request form is the only public place that causes a mail, so it is the
# only one a stranger can use to fill an inbox. The limits are per address, per
# session and a coarse site-wide ceiling. There is no per-IP limit because the
# site sits behind a proxy, where the request's address is the proxy's and a
# tight shared cap would throttle the whole association.
MANAGE_REQUEST_WINDOW_SECONDS = 60 * 60
MANAGE_REQUEST_EMAIL_LIMIT = 3
MANAGE_REQUEST_SESSION_LIMIT = 5
# A client that drops its cookies gets a fresh session counter every time, so a
# coarse site-wide ceiling backs the per-session one up. It is high enough that
# ordinary use never reaches it and only stops a scripted run from spraying
# mail at many addresses in one hour.
MANAGE_REQUEST_GLOBAL_LIMIT = 150
MANAGE_RATE_LIMIT_PREFIX = 'event-signup-management'


def normalised_email(email):
    return (email or '').strip().lower()


def find_registration(event, email):
    """The signup this address is registered with on the event, if any."""
    email = normalised_email(email)
    if not email:
        return None
    return event.get_manageable_registrations().filter(email__iexact=email).order_by('attendee_nr').first()


def make_manage_token(event, attendee):
    """A signed handle for one signup, valid until the event stops accepting changes."""
    payload = {
        'event': event.pk,
        'attendee': attendee.pk,
        'expires': int(event.registration_management_deadline().timestamp()),
    }
    return signing.dumps(payload, salt=MANAGE_TOKEN_SALT)


def read_manage_token(token):
    """Return ``(event_id, attendee_id)`` for a live token, or None.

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
    expires = payload.get('expires')
    if not all(isinstance(value, int) for value in (event_id, attendee_id, expires)):
        return None
    if timezone.now().timestamp() > expires:
        return None
    return event_id, attendee_id


def manage_url(request, event, attendee):
    path = reverse('events:signup_manage', args=[event.slug, make_manage_token(event, attendee)])
    return site_base(request) + path


def send_manage_email(request, event, attendee):
    """Mail the signed link to the address on the signup."""
    content_variables = getattr(settings, 'CONTENT_VARIABLES', {})
    context = {
        'event': event,
        'attendee': attendee,
        'event_date': event.event_date_start,
        'manage_url': manage_url(request, event, attendee),
        'deadline': event.registration_management_deadline(),
        'site_url': site_base(request) + '/',
        'association_name': content_variables.get('ASSOCIATION_NAME_FULL')
        or content_variables.get('ASSOCIATION_NAME', ''),
        'association_email': content_variables.get('ASSOCIATION_EMAIL', ''),
    }
    subject = _('Ändra eller avanmäl din anmälan: %(event)s') % {'event': event.title}
    body = render_to_string('events/emails/signup_management.txt', context)
    html = render_to_string('events/emails/signup_management.html', context)
    # Queued on commit, and a broker error is logged rather than raised: the
    # visitor is about to be told to check an inbox, and the alternative is an
    # error page for a request that revealed nothing either way.
    transaction.on_commit(lambda: _queue(subject, body, html, attendee.email))


def _queue(subject, body, html, recipient):
    try:
        send_email_task.delay(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            [recipient],
            html_message=html,
        )
    except Exception:
        logger.warning('Could not queue a signup management mail for %s', recipient, exc_info=True)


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


def manage_request_global_rate_limited():
    """Count one submission and report whether the site-wide ceiling is hit.

    This runs before Turnstile so junk submissions are still bounded and pay
    for a siteverify call, but it is the only counter a failed verification
    consumes. The per-address and per-session budgets are only spent by a
    verified submission, so failed captchas cannot lock a real participant out
    of their own link.
    """
    return _hit_rate_limit('global', 'site', MANAGE_REQUEST_GLOBAL_LIMIT)


def manage_request_is_rate_limited(request, event, email):
    """Count a verified submission against its address and session."""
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
    return email_limited or session_limited


def get_avec_for(attendee):
    """The partner signup that belongs to ``attendee``, if it signed one up."""
    if attendee.avec_for_id:
        return None
    return EventAttendees.objects.filter(avec_for=attendee).order_by('attendee_nr').first()
