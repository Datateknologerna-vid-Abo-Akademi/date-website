"""The two emails a claim sends: to the board when it arrives, to the member when it is decided.

Both are queued after the change is committed and both are written in the site's
default language. A mail that cannot be built or queued is logged and dropped:
it never rolls back the claim or the decision it reports.
"""

import logging

from django.conf import settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.formats import number_format

# Lazy, so a subject is translated inside the override below, not in the request's language.
from django.utils.translation import gettext_lazy as _

from core.utils import send_email_task, site_base

logger = logging.getLogger("date")


def _send(recipient, subject, template, context, what, claim) -> None:
    # `context` is a function so the links are built inside the try as well: a
    # site with the expenses pages switched off has no claim page to link to,
    # and that must cost the mail, not the decision or the rest of a bulk step.
    try:
        with translation.override(settings.LANGUAGE_CODE):
            body = render_to_string(template, {"claim": claim, "amount": number_format(claim.amount, 2), **context()})
            subject = str(subject) % {"pk": claim.pk, "amount": number_format(claim.amount, 2)}
        send_email_task.delay(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])
    except Exception:
        logger.exception("Could not queue the %s for expense claim %s", what, claim.pk)


def notify_board(request, claim) -> None:
    """Tell the board a claim is waiting.

    It goes to the association's own address, where the board reviews claims,
    and carries what is needed to put the claim on the agenda. The IBAN and the
    receipts stay out of a shared mailbox: the link opens them in the admin.
    """
    recipient = getattr(settings, "CONTENT_VARIABLES", {}).get("ASSOCIATION_EMAIL")
    if not recipient:
        return
    _send(
        recipient,
        _("Ny kostnadsersättning #%(pk)s: %(amount)s EUR"),
        "expenses/email/new_claim.txt",
        lambda: {
            "submitter": request.user.get_full_name().strip() or request.user.username,
            "admin_url": site_base(request) + reverse("admin:expenses_expenseclaim_change", args=[claim.pk]),
        },
        "board notification",
        claim,
    )


def notify_member(request, claim) -> None:
    """Tell the member who submitted the claim what the board decided, and why."""
    member = claim.submitted_by
    if member is None or not member.email:
        return
    approved = claim.status == claim.STATUS_APPROVED
    _send(
        member.email,
        _("Din kostnadsersättning #%(pk)s har godkänts")
        if approved
        else _("Din kostnadsersättning #%(pk)s har nekats"),
        "expenses/email/decision.txt",
        lambda: {"approved": approved, "url": site_base(request) + reverse("expenses:detail", args=[claim.pk])},
        "decision notification",
        claim,
    )
