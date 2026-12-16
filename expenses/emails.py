"""The two emails a claim sends: to the board when it arrives, to the member when it is decided.

The board's mail is sent by its own task once the claim is committed, with the
claim's form attached; the member's is queued after the decision is committed. Both are
written in the site's default language. A mail that cannot be built or sent is
logged and dropped: it never rolls back the claim or the decision it reports.
"""

import logging
from smtplib import SMTPDataError, SMTPResponseException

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

# Mail servers refuse messages over about 25 MB, and an attachment grows by a
# third on the way. A larger form stays out of the mail, which then says so; a
# server with a lower limit refuses it, and the mail goes again without it.
MAX_ATTACHED_PDF_BYTES = 15 * 1024 * 1024


def _send(recipient, subject, template, context, what, claim, attachments=None) -> Exception | None:
    """Render and send or queue one mail; return the error that stopped it, if any."""
    # `context` is a function so the links are built inside the try as well: a
    # site with the expenses pages switched off has no claim page to link to,
    # and that must cost the mail, not the decision or the rest of a bulk step.
    try:
        with translation.override(settings.LANGUAGE_CODE):
            body = render_to_string(template, {"claim": claim, "amount": number_format(claim.amount, 2), **context()})
            subject = str(subject) % {"pk": claim.pk, "amount": number_format(claim.amount, 2)}
        if attachments is None:
            send_email_task.delay(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient])
        else:
            # Already in a worker: send from here, so the file does not travel
            # through the broker and a refused mail raises for the caller.
            EmailMessage(subject, body, settings.DEFAULT_FROM_EMAIL, [recipient], attachments=list(attachments)).send()
    except Exception as error:
        logger.exception("Could not send the %s for expense claim %s", what, claim.pk)
        return error
    return None


def _refused(error) -> bool:
    """Whether the mail server turned the message itself down.

    552 is a size limit, said at MAIL FROM by a server that announces SIZE or
    after DATA, and any refusal after DATA answers the content. A dropped
    connection can come after the server has delivered the mail, so it is not
    a reason to send it again.
    """
    return isinstance(error, SMTPDataError) or (isinstance(error, SMTPResponseException) and error.smtp_code == 552)


def notify_board(claim, base_url, document=None) -> None:
    """Tell the board a claim is waiting, with the claim's form attached.

    It goes to the association's own address, where the board reviews claims.
    The attached PDF is the whole claim, receipts and account number included,
    so the board can decide from its mailbox while the admin stays the
    treasurer's. A form that failed to build (`document` is None), is too large
    for a mail or is refused by the mail server is left out, and the mail says
    where to find it.
    """
    recipient = getattr(settings, "CONTENT_VARIABLES", {}).get("ASSOCIATION_EMAIL")
    if not recipient:
        return

    def send(attachments) -> Exception | None:
        def context():
            member = claim.submitted_by
            return {
                "submitter": (member.get_full_name().strip() or member.username) if member else "",
                "admin_url": base_url + reverse("admin:expenses_expenseclaim_change", args=[claim.pk]),
                "attached": bool(attachments),
            }

        return _send(
            recipient,
            _("Ny kostnadsersättning #%(pk)s: %(amount)s EUR"),
            "expenses/email/new_claim.txt",
            context,
            "board notification",
            claim,
            attachments=attachments,
        )

    if document is not None and len(document) <= MAX_ATTACHED_PDF_BYTES:
        error = send(((f"kostnadsersattning-{claim.pk}.pdf", document, "application/pdf"),))
        if not _refused(error):
            return
    send(())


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
