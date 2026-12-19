"""The two emails a claim sends: to the board when it arrives, to the member when it is decided.

The board's mail is sent by its own task once the claim is committed, with the
claim's form attached, and is tried again when it fails; the member's is
queued after the decision is committed. Both are written in the site's default
language, and neither ever rolls back the claim or the decision it reports.
"""

import logging

from django.conf import settings
from django.core.mail import EmailMessage
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.formats import number_format

# Lazy, so a subject is translated inside the override below, not in the request's language.
from django.utils.translation import gettext_lazy as _

from core.utils import send_email_task, site_base

logger = logging.getLogger("date")


def _render(subject, template, claim, context) -> tuple[str, str]:
    """The mail's subject and body, in the site's language whoever triggered it."""
    with translation.override(settings.LANGUAGE_CODE):
        amount = number_format(claim.amount, 2)
        body = render_to_string(template, {"claim": claim, "amount": amount, **context})
        return str(subject) % {"pk": claim.pk, "amount": amount}, body


def _send(recipient, subject, template, context, what, claim) -> None:
    # `context` is a function so the links are built inside the try as well: a
    # site with the expenses pages switched off has no claim page to link to,
    # and that must cost the mail, not the decision or the rest of a bulk step.
    try:
        subject, body = _render(subject, template, claim, context())
        send_email_task.delay(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])
    except Exception:
        logger.exception("Could not queue the %s for expense claim %s", what, claim.pk)


def notify_board(claim, base_url, document=None) -> None:
    """Mail the board a new claim with its form attached.

    It goes to the association's own address, where the board reviews claims.
    The attached PDF is the whole claim, receipts and account number included,
    so the board decides from its mailbox while the admin stays the
    treasurer's. The submission check (`forms.mailed_pdf_bytes`) keeps the form
    small enough for a mail; a failure raises, for the task to try again. Only
    the task's last resort passes no `document`, and the mail then says the
    form is in the admin.
    """
    recipient = getattr(settings, "CONTENT_VARIABLES", {}).get("ASSOCIATION_EMAIL")
    if not recipient:
        return
    member = claim.submitted_by
    subject, body = _render(
        _("Ny kostnadsersättning #%(pk)s: %(amount)s EUR"),
        "expenses/email/new_claim.txt",
        claim,
        {
            "submitter": (member.get_full_name().strip() or member.username) if member else "",
            "admin_url": base_url + reverse("admin:expenses_expenseclaim_change", args=[claim.pk]),
            "attached": document is not None,
        },
    )
    # Sent from the worker, so the file does not travel through the broker.
    EmailMessage(
        subject,
        body,
        settings.DEFAULT_FROM_EMAIL,
        [recipient],
        attachments=[(f"kostnadsersattning-{claim.pk}.pdf", document, "application/pdf")]
        if document is not None
        else [],
    ).send()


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
