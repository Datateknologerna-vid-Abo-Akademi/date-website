import io
import logging

from celery import shared_task
from django.conf import settings
from django.contrib.staticfiles import finders
from django.core.files.base import ContentFile
from django.utils import timezone
from pypdf import PdfReader, PdfWriter
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import cm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen import canvas

logger = logging.getLogger("date")

PAGE_WIDTH, PAGE_HEIGHT = A4

# The claim page follows the association's printed reimbursement form: the same
# A4 margins, Times, labels and order. The text is deliberately fixed Swedish,
# not translated: it is the paper form the treasurer files, and it is generated
# by a worker with no request language.
MARGIN = 2.54 * cm
CONTENT_WIDTH = PAGE_WIDTH - 2 * MARGIN
BODY_FONT = "Times-Roman"
BOLD_FONT = "Times-Bold"
ITALIC_FONT = "Times-Italic"
BODY_SIZE = 14
NAME_SIZE = 22
TITLE_SIZE = 18
LOGO_SIZE = 2.54 * cm
# The form's label column, and the value column beside it.
LABEL_COLUMN = 4.24 * cm
VALUE_WIDTH = 11.66 * cm - 0.3 * cm
ROW_GAP = 1.5 * cm
LINE_GAP = 0.62 * cm
RULE_LENGTH = 4.4 * cm
SIGNATURE_WIDTH = 7 * cm
SIGNATURE_HEIGHT = 1.2 * cm
DECISION_GAP = 2 * cm
SIGNATURE_GAP = 2.8 * cm
DATE_GAP = 1.1 * cm
NOTE_ABOVE_BOTTOM = 3.6 * cm
# The decision date and the signing are one block. It moves to the next page
# rather than splitting when a long description has taken the first one, and the
# height leaves room for the note below it.
DECISION_BLOCK = 7.5 * cm


@shared_task
def generate_expense_pdf(expense_id: int) -> None:
    """Render the claim and its receipts into the form the treasurer signs."""
    from .models import ExpenseClaim

    try:
        expense = ExpenseClaim.objects.prefetch_related("receipts").select_related("signature").get(pk=expense_id)
    except ExpenseClaim.DoesNotExist:
        logger.warning("Expense claim %s disappeared before its PDF was generated", expense_id)
        return

    document = _build_document(expense)
    previous_name = expense.pdf.name if expense.pdf else ""
    previous_storage = expense.pdf.storage if expense.pdf else None
    expense.pdf.save(f"kostnadsersattning-{expense.pk}.pdf", ContentFile(document), save=False)
    expense.pdf_generated_at = timezone.now()
    try:
        expense.save(update_fields=["pdf", "pdf_generated_at"])
    except Exception:
        # Keep the model pointing at the old object. The replacement may be an
        # orphan in storage, but the previous working PDF is still there.
        expense.pdf.name = previous_name
        raise
    if previous_name and previous_storage is not None:
        try:
            previous_storage.delete(previous_name)
        except Exception:
            logger.exception("Could not delete the previous PDF for expense claim %s", expense.pk)


def _sanitize(text) -> str:
    """Drop characters reportlab's built-in cp1252 fonts cannot draw."""
    return str(text).encode("cp1252", "replace").decode("cp1252")


def _wrap(canvas_, text, font: str, size: int, max_width: float) -> list[str]:
    """Wrap on words using reportlab's own string widths, not character counts."""
    lines: list[str] = []
    current = ""
    for word in _sanitize(text).split():
        candidate = f"{current} {word}".strip()
        if not current or canvas_.stringWidth(candidate, font, size) <= max_width:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def _fit_size(canvas_, text, font: str, start: int, minimum: int, max_width: float) -> int:
    """Shrink a heading until it clears the logo instead of running into it."""
    size = start
    while size > minimum and canvas_.stringWidth(_sanitize(text), font, size) > max_width:
        size -= 1
    return size


def _logo_path() -> str | None:
    """Resolve the association mark the site header uses."""
    name = str(settings.CONTENT_VARIABLES.get("EVENT_TEMPLATE_LOGO", "") or "")
    return finders.find(name) if name else None


def _build_document(expense) -> bytes:
    receipts = list(expense.receipts.all())
    buffer = io.BytesIO()
    canvas_ = canvas.Canvas(buffer, pagesize=A4)

    y = _draw_form_header(canvas_)
    y -= 2.4 * cm
    y = _draw_claim_details(canvas_, y, expense)

    if y - DECISION_BLOCK < MARGIN:
        canvas_.showPage()
        y = PAGE_HEIGHT - MARGIN
    y = _draw_decision_and_signature(canvas_, y, expense)

    if receipts:
        # The form puts the pointer to the receipt pages near the bottom. It is
        # pulled up if the decision block ended lower than that.
        note_y = max(MARGIN + 0.6 * cm, min(MARGIN + NOTE_ABOVE_BOTTOM, y - 0.7 * cm))
        canvas_.setFont(ITALIC_FONT, BODY_SIZE)
        canvas_.drawString(MARGIN, note_y, "Kvitton, se nästa sida.")

    image_number = 0
    for receipt in receipts:
        if receipt.is_pdf:
            continue
        image_number += 1
        canvas_.showPage()
        _draw_receipt_page(canvas_, receipt, image_number, expense)

    canvas_.save()

    writer = PdfWriter()
    writer.append(PdfReader(io.BytesIO(buffer.getvalue())))
    for receipt in receipts:
        if not receipt.is_pdf:
            continue
        try:
            with receipt.file.open("rb") as file_handle:
                writer.append(PdfReader(io.BytesIO(file_handle.read())))
        except Exception:
            logger.exception("Could not append PDF receipt %s on claim %s", receipt.pk, expense.pk)
            writer.append(_failure_page(receipt.pk))

    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def _draw_form_header(canvas_) -> float:
    """The association's mark and the form title, on the first page only."""
    top = PAGE_HEIGHT - MARGIN
    _draw_logo(canvas_, top)
    association_name = settings.CONTENT_VARIABLES.get("ASSOCIATION_NAME_FULL", "")
    if association_name:
        size = _fit_size(canvas_, association_name, BOLD_FONT, NAME_SIZE, 14, CONTENT_WIDTH - LOGO_SIZE - 0.5 * cm)
        canvas_.setFont(BOLD_FONT, size)
        canvas_.drawString(MARGIN, top - 0.9 * cm, _sanitize(association_name))
    canvas_.setFont(BOLD_FONT, TITLE_SIZE)
    canvas_.drawString(MARGIN, top - 1.85 * cm, "KOSTNADSERSÄTTNING")
    return top - LOGO_SIZE


def _draw_logo(canvas_, top: float) -> None:
    logo = _logo_path()
    if not logo:
        return
    try:
        canvas_.drawImage(
            ImageReader(logo),
            PAGE_WIDTH - MARGIN - LOGO_SIZE,
            top - LOGO_SIZE,
            width=LOGO_SIZE,
            height=LOGO_SIZE,
            preserveAspectRatio=True,
            anchor="sw",
            mask="auto",
        )
    except Exception:
        # A mark that cannot be read is not worth failing a claim over.
        logger.exception("Could not draw the association logo on an expense claim")


def _draw_claim_details(canvas_, y: float, expense) -> float:
    """The form's four fields, filled in from the claim."""
    y = _draw_field(canvas_, y, "Mottagare", expense.recipient_name)
    y = _draw_field(canvas_, y, "Vad", expense.description)
    y = _draw_sum_field(canvas_, y, expense.amount)
    return _draw_payment_field(canvas_, y, expense)


def _draw_field(canvas_, y: float, label: str, text) -> float:
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(MARGIN, y, label)
    lines = _wrap(canvas_, text, BODY_FONT, BODY_SIZE, VALUE_WIDTH)
    canvas_.setFont(BODY_FONT, BODY_SIZE)
    for index, line in enumerate(lines):
        if index and y < MARGIN:
            # A long value continues on the next page without repeating the
            # label; the form's other rows follow when the value ends.
            canvas_.showPage()
            y = PAGE_HEIGHT - MARGIN
        canvas_.drawString(MARGIN + LABEL_COLUMN, y, line)
        y -= LINE_GAP
    return y - (ROW_GAP - LINE_GAP) if len(lines) == 1 else y - 0.4 * cm


def _draw_sum_field(canvas_, y: float, amount) -> float:
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(MARGIN, y, "Summa")
    value_x = MARGIN + LABEL_COLUMN
    amount_text = _sanitize(amount)
    canvas_.setFont(BODY_FONT, BODY_SIZE)
    canvas_.drawString(value_x, y, amount_text)
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(value_x + canvas_.stringWidth(amount_text, BODY_FONT, BODY_SIZE) + 0.2 * cm, y, "€")
    return y - ROW_GAP


def _draw_payment_field(canvas_, y: float, expense) -> float:
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(MARGIN, y, "Ersättning")
    value_x = MARGIN + LABEL_COLUMN
    is_bank = expense.payment_method == expense.PAYMENT_BANK
    _draw_checkbox(canvas_, value_x, y - 0.06 * cm, checked=not is_bank)
    _draw_checkbox(canvas_, value_x, y - 0.06 * cm - LINE_GAP, checked=is_bank)
    canvas_.setFont(BODY_FONT, BODY_SIZE)
    canvas_.drawString(value_x + 0.7 * cm, y, "Kontant")
    bank = f"Bank, kontonummer: {expense.bank_account}".strip()
    canvas_.drawString(value_x + 0.7 * cm, y - LINE_GAP, _sanitize(bank))
    return y - ROW_GAP - LINE_GAP


def _draw_checkbox(canvas_, x: float, y: float, *, checked: bool) -> None:
    """Draw the form's box, ticked when that is how the member is paid."""
    size = 0.34 * cm
    canvas_.setLineWidth(1)
    canvas_.rect(x, y, size, size)
    if checked:
        canvas_.setLineWidth(1.3)
        canvas_.line(x + 0.07 * cm, y + 0.16 * cm, x + 0.14 * cm, y + 0.06 * cm)
        canvas_.line(x + 0.14 * cm, y + 0.06 * cm, x + 0.28 * cm, y + 0.27 * cm)


def _draw_decision_and_signature(canvas_, y: float, expense) -> float:
    """The decision date, the signature itself and the date it was signed."""
    y -= DECISION_GAP
    _draw_dated_rule(canvas_, y, "Beslutsdatum:", expense.reviewed_at)

    y -= SIGNATURE_GAP
    label = "Skattmästarens underskrift:"
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(MARGIN, y, label)
    rule_x = MARGIN + stringWidth(label, BOLD_FONT, BODY_SIZE) + 0.3 * cm
    canvas_.line(rule_x, y - 0.1 * cm, PAGE_WIDTH - MARGIN, y - 0.1 * cm)
    _draw_claim_signature(canvas_, expense, rule_x, y)

    y -= DATE_GAP
    _draw_dated_rule(canvas_, y, "Datum:", expense.treasurer_signature_date)
    return y


def _draw_dated_rule(canvas_, y: float, label: str, value) -> None:
    """A bold label, a rule after it and the date written on the rule."""
    canvas_.setFont(BOLD_FONT, BODY_SIZE)
    canvas_.drawString(MARGIN, y, label)
    rule_x = MARGIN + stringWidth(label, BOLD_FONT, BODY_SIZE) + 0.25 * cm
    canvas_.line(rule_x, y - 0.1 * cm, rule_x + RULE_LENGTH, y - 0.1 * cm)
    if value:
        canvas_.setFont(BODY_FONT, BODY_SIZE)
        canvas_.drawString(rule_x + 0.15 * cm, y + 0.1 * cm, f"{value:%d.%m.%Y}")


def _draw_claim_signature(canvas_, expense, x: float, y: float) -> None:
    """Put the claim's own signature image on its rule.

    The image is the one the claim was signed with, not whichever signature is
    active now, which is what keeps a regenerated old PDF unchanged.
    """
    signature = expense.signature
    if signature is None:
        return
    try:
        with signature.image.open("rb") as file_handle:
            image = ImageReader(io.BytesIO(file_handle.read()))
        canvas_.drawImage(
            image,
            x + 0.1 * cm,
            y - 0.02 * cm,
            width=SIGNATURE_WIDTH,
            height=SIGNATURE_HEIGHT,
            preserveAspectRatio=True,
            anchor="sw",
            mask="auto",
        )
    except Exception:
        logger.exception("Could not embed signature %s on expense claim %s", signature.pk, expense.pk)


def _draw_receipt_page(canvas_, receipt, number: int, expense) -> None:
    """One receipt image on its own page, the way the form inserts it."""
    canvas_.setFont(ITALIC_FONT, 11)
    canvas_.drawString(MARGIN, PAGE_HEIGHT - MARGIN, f"Kvitto {number}")
    try:
        with receipt.file.open("rb") as file_handle:
            image = ImageReader(io.BytesIO(file_handle.read()))
        canvas_.drawImage(
            image,
            MARGIN,
            MARGIN,
            width=CONTENT_WIDTH,
            height=PAGE_HEIGHT - 2 * MARGIN - 1.3 * cm,
            preserveAspectRatio=True,
            anchor="n",
            mask="auto",
        )
    except Exception:
        logger.exception("Could not embed image receipt %s on claim %s", receipt.pk, expense.pk)
        canvas_.setFont(BODY_FONT, 11)
        canvas_.drawString(MARGIN, PAGE_HEIGHT / 2, f"Kvitto {number}: [kunde inte bädda in bild]")


def _failure_page(receipt_id: int) -> PdfReader:
    """A readable stand-in page so a bad receipt cannot silently shrink the PDF."""
    buffer = io.BytesIO()
    canvas_ = canvas.Canvas(buffer, pagesize=A4)
    canvas_.setFont(BODY_FONT, 12)
    canvas_.drawString(MARGIN, PAGE_HEIGHT / 2, f"Kvitto #{receipt_id} kunde inte bifogas i PDF:en.")
    canvas_.save()
    return PdfReader(io.BytesIO(buffer.getvalue()))
