"""Background work for events.

The change and cancel link is mailed from here rather than from the request
that asks for it. The lookup that decides whether an address has a signup is a
database query, and doing it in the request would make a registered address
slower to answer than an unregistered one, which is enough to learn who is on an
event. Queuing the same task either way keeps the two paths identical.
"""

import logging

from celery import shared_task
from django.conf import settings
from django.utils.translation import override

from core.utils import send_email_task

from .models import Event
from .signup_management import find_registrations, render_management_mail

logger = logging.getLogger('date')


@shared_task
def send_signup_management_email(event_id, email, base_url, language=None):
    """Mail one signed link per signup this address holds on the event.

    ``base_url`` and ``language`` are taken from the request that asked for the
    link, because the worker has neither: the link has to name the instance the
    visitor is using, and the mail has to be in the language they read.
    """
    event = Event.objects.filter(pk=event_id).select_related('parent').first()
    if event is None:
        return
    with override(language):
        for attendee in find_registrations(event, email):
            _queue(event, attendee, base_url)


def queue_signup_management_email(event, email, base_url, language):
    """Queue the task above for any address, registered or not.

    This is called for every accepted submission, which is what keeps the page
    from answering faster for one kind of address than the other. A broker
    failure is logged rather than raised because the visitor is told to check an
    inbox either way, and an error page only for that case would say something
    the answer is built not to say.
    """
    try:
        send_signup_management_email.delay(event.pk, email, base_url, language)
    except Exception:
        logger.warning('Could not queue a signup management mail for event %s', event.pk, exc_info=True)


def _queue(event, attendee, base_url):
    subject, body, html = render_management_mail(base_url, event, attendee)
    try:
        send_email_task.delay(
            subject,
            body,
            settings.DEFAULT_FROM_EMAIL,
            [attendee.email],
            html_message=html,
        )
    except Exception:
        # A broker error is logged rather than raised: nobody is waiting on this
        # response any more, and the visitor was told to check an inbox either
        # way, whether or not the address is registered.
        logger.warning('Could not queue a signup management mail for %s', attendee.email, exc_info=True)
