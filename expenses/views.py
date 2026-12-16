import logging
from mimetypes import guess_type

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext as _

from core.utils import site_base

from .forms import ExpenseClaimForm
from .models import ExpenseClaim, ExpenseReceipt, ExpenseSignature
from .tasks import build_signature_preview, generate_expense_pdf, notify_board_of_claim

logger = logging.getLogger("date")

CLAIMS_PER_PAGE = 50

# The permission that reads every claim, the same one the admin and the sidebar
# group require. `is_staff` is deliberately not used: on DaTe the staff groups
# include the photographer and the vote counters, who should not be able to read
# a member's bank account, receipts or the treasurer's signature.
VIEW_CLAIM_PERMISSION = "expenses.view_expenseclaim"
CHANGE_CLAIM_PERMISSION = "expenses.change_expenseclaim"
VIEW_SIGNATURE_PERMISSION = "expenses.view_expensesignature"
CHANGE_SIGNATURE_PERMISSION = "expenses.change_expensesignature"


def _claim_queryset():
    return ExpenseClaim.objects.select_related("submitted_by", "reviewed_by")


def _can_review(user):
    # The admin and the sidebar treat the change permission as read access too
    # (core.admin_ui), so the site follows the same rule. Otherwise the admin
    # renders a receipt or PDF link that answers 404 for a change-only reader.
    return user.has_perm(VIEW_CLAIM_PERMISSION) or user.has_perm(CHANGE_CLAIM_PERMISSION)


def _can_read_signature(user):
    return user.has_perm(VIEW_SIGNATURE_PERMISSION) or user.has_perm(CHANGE_SIGNATURE_PERMISSION)


def _enqueue(task, claim_id, *args):
    """Queue a claim's task without letting a broker outage fail the submission."""
    try:
        task.delay(claim_id, *args)
    except Exception:
        # The claim and its receipts are already committed. A lost PDF build can
        # be redone with the admin action and a lost board mail costs only the
        # mail; neither may show the member an error page for a saved claim.
        logger.exception("Could not queue %s for expense claim %s", task.name, claim_id)


@login_required
def expense_list(request):
    # The site is the member's own view, board members included: the board
    # reviews claims from the notification mail, and the treasurer's role works
    # them in the admin.
    claims = _claim_queryset().filter(submitted_by=request.user)
    page = Paginator(claims, CLAIMS_PER_PAGE).get_page(request.GET.get("page"))
    return render(request, "expenses/list.html", {"claims": page})


@login_required
def expense_create(request):
    if request.method == "POST":
        form = ExpenseClaimForm(request.POST, request.FILES)
        if form.is_valid():
            with transaction.atomic():
                claim = form.save(commit=False)
                claim.submitted_by = request.user
                claim.save()
                for uploaded in form.cleaned_data["receipts"]:
                    ExpenseReceipt.objects.create(claim=claim, file=uploaded)
                # The worker would otherwise race the transaction and read a
                # claim whose receipts are not committed yet.
                base_url = site_base(request)
                transaction.on_commit(lambda: _enqueue(generate_expense_pdf, claim.pk))
                transaction.on_commit(lambda: _enqueue(notify_board_of_claim, claim.pk, base_url))
            messages.success(request, _("Kostnadsersättningen har skickats in."))
            return redirect("expenses:detail", pk=claim.pk)
    else:
        # Member.get_full_name() returns a lone space when neither name is set.
        default_recipient = request.user.get_full_name().strip() or request.user.username
        form = ExpenseClaimForm(initial={"recipient_name": default_recipient})
    return render(request, "expenses/create.html", {"form": form})


@login_required
def expense_detail(request, pk):
    # Only the member who submitted it. The 404 rather than a 403 does not
    # confirm that somebody else's claim exists.
    claim = get_object_or_404(_claim_queryset(), pk=pk, submitted_by=request.user)
    return render(request, "expenses/detail.html", {"claim": claim})


@login_required
def receipt_file(request, pk):
    receipt = get_object_or_404(ExpenseReceipt.objects.select_related("claim"), pk=pk)
    claim = receipt.claim
    if claim.submitted_by_id != request.user.pk and not _can_review(request.user):
        raise Http404
    content_type = guess_type(receipt.file.name)[0] or "application/octet-stream"
    try:
        response = FileResponse(receipt.file.open("rb"), content_type=content_type)
    except FileNotFoundError:
        logger.warning("Receipt file missing in storage: %s", receipt.file.name)
        raise Http404(_("Kvittot finns inte.")) from None
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def download_pdf(request, pk):
    if not _can_review(request.user):
        raise Http404
    claim = get_object_or_404(_claim_queryset(), pk=pk)
    if not claim.pdf:
        raise Http404(_("PDF:en har inte genererats än."))
    if not claim.pdf_is_current:
        # Signing or editing the claim after the file was built makes it stale.
        # A signed claim must not hand out a PDF with a blank signature line.
        raise Http404(_("PDF:en är inte uppdaterad än."))
    try:
        response = FileResponse(
            claim.pdf.open("rb"),
            content_type="application/pdf",
            as_attachment=True,
            filename=claim.pdf_filename,
        )
    except FileNotFoundError:
        logger.warning("Claim PDF missing in storage: %s", claim.pdf.name)
        raise Http404(_("PDF:en har inte genererats än.")) from None
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def signature_image(request, pk):
    """Stream one signature image to a reader who may see signatures.

    The image lives in private storage, so it is previewed through Django like a
    receipt and never through a storage URL. The signature is the treasurer's,
    so it needs its own permission rather than the claim one.
    """
    if not _can_read_signature(request.user):
        raise Http404
    signature = get_object_or_404(ExpenseSignature, pk=pk)
    content_type = guess_type(signature.image.name)[0] or "image/png"
    try:
        response = FileResponse(signature.image.open("rb"), content_type=content_type)
    except FileNotFoundError:
        logger.warning("Signature image missing in storage: %s", signature.image.name)
        raise Http404(_("Signaturen finns inte.")) from None
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def signature_preview(request, pk):
    """Show the claim form signed with this signature, before it is activated.

    Built on request from sample values and never stored, so trying a size costs
    nothing. It needs the signature permission, like the image itself.
    """
    if not _can_read_signature(request.user):
        raise Http404
    signature = get_object_or_404(ExpenseSignature, pk=pk)
    try:
        document = build_signature_preview(signature)
    except Exception:
        logger.exception("Could not build the preview for signature %s", signature.pk)
        raise Http404(_("Signaturen finns inte.")) from None
    response = HttpResponse(document, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="signatur-{signature.pk}.pdf"'
    response["Cache-Control"] = "private, no-store"
    return response
