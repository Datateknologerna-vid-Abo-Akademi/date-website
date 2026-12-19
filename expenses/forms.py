from decimal import Decimal
from pathlib import Path

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import MaxLengthValidator
from django.utils import formats
from django.utils.translation import gettext_lazy as _
from PIL import Image
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from .models import MAX_RECEIPT_BYTES, RECEIPT_EXTENSIONS, ExpenseClaim
from .tasks import MAX_RECEIPT_JPEG_BYTES

MAX_RECEIPTS = 10
MAX_TOTAL_BYTES = 30 * 1024 * 1024
# A receipt is a photo of a paper slip, not a poster. The bounds stop a small
# compressed file from expanding into a large decode in the worker.
MAX_IMAGE_PIXELS = 40_000_000
MAX_PDF_PAGES = 50
# A few sentences; it also bounds the form's own pages in the mailed PDF.
MAX_DESCRIPTION_LENGTH = 2_000
# The board's mail carries the claim's whole form, and Gmail and Microsoft 365
# take 25 MB per message, base64 growing an attachment by a third. A claim
# whose form would be larger is refused at submission, saying what to change;
# the room left under 25 MB absorbs pypdf writing a receipt PDF a little larger
# than it came.
MAX_MAILED_PDF_BYTES = 15 * 1024 * 1024
# The form's own pages with the logo and a description at its longest, well
# rounded up.
FORM_PAGE_BYTES = 512 * 1024
# A receipt picture at its cap in the build, plus the quarter reportlab's
# ASCII85 encoding adds and the image's own PDF objects.
IMAGE_PDF_BYTES = MAX_RECEIPT_JPEG_BYTES * 5 // 4 + 16 * 1024
# Pillow identifies the content itself, so a BMP named .jpg would otherwise pass
# the extension check and be served later as image/jpeg.
IMAGE_FORMATS = frozenset({"JPEG", "PNG", "GIF", "WEBP"})
ALLOWED_RECEIPT_TYPES = _("JPEG-, PNG-, GIF- eller WebP-bilder och PDF-filer")


def mailed_pdf_bytes(files) -> tuple[int, int]:
    """About the most the claim's form will weigh, and the part its PDF receipts take.

    A PDF receipt counts at its upload size: the build appends its pages as they
    are. A picture counts at the most the build lets one take, whatever its
    upload size, because the build shrinks it. Nothing is parsed here, so the
    check costs the web request no time.
    """
    pdfs = sum(uploaded.size for uploaded in files if Path(uploaded.name).suffix.lower() == ".pdf")
    images = sum(1 for uploaded in files if Path(uploaded.name).suffix.lower() != ".pdf")
    return FORM_PAGE_BYTES + images * IMAGE_PDF_BYTES + pdfs, pdfs


def _megabytes(size: int) -> str:
    return formats.number_format(size / (1024 * 1024), 1)


class BrowserMaxLengthValidator(MaxLengthValidator):
    """Count a line break as one character, the way the browser's maxlength does.

    The browser sends it as CRLF, which a plain length counts twice, so a
    description the textarea accepted would come back too long.
    """

    def clean(self, x):
        return len(x.replace("\r\n", "\n"))


class MoneyInput(forms.TextInput):
    """A text input that shows an amount with the locale's decimal separator.

    A number input is tied to the browser's own number format and cannot show
    the comma a Finnish or Swedish member expects, so the amount is a text input
    with a decimal keyboard hint instead.
    """

    def format_value(self, value):
        if value is None or value == "":
            return ""
        if isinstance(value, Decimal):
            return formats.number_format(value, decimal_pos=2, force_grouping=False)
        return super().format_value(value)


def localize_money_field(field) -> None:
    """Make a DecimalField read and write 25,50 as well as 25.50."""
    attrs = {**field.widget.attrs, "inputmode": "decimal"}
    field.localize = True
    field.widget = MoneyInput(attrs=attrs)


class MultipleFileInput(forms.FileInput):
    """File input that posts every selected file instead of only the last one."""

    allow_multiple_selected = True


class MultipleReceiptField(forms.FileField):
    """Accept up to MAX_RECEIPTS receipts and check each file's contents.

    The extension decides how the file is parsed, and the parse decides whether
    the file is accepted: the browser's Content-Type is easy to spoof and some
    devices send ``application/octet-stream`` for a perfectly good photo.
    Nothing is read into a bytes buffer, so a 10 MB upload costs a stream, not
    a second copy in memory.
    """

    default_error_messages = {
        "too_many": _("Du kan skicka med högst %(count)d kvitton per utlägg."),
        "too_large": _("Varje kvitto får vara högst %(megabytes)d MB."),
        "too_large_total": _("Kvittona får tillsammans vara högst %(megabytes)d MB."),
        "unsupported": _("Endast %(types)s är tillåtna."),
        "invalid": _("Filen är inte en giltig bild eller PDF."),
        "too_many_pixels": _("Bilden har för många pixlar. Förminska den och försök igen."),
        "too_many_pages": _("PDF:en har för många sidor."),
        "too_large_to_mail": _(
            "PDF-kvittona blir %(size)s MB tillsammans, men bara %(room)s MB ryms i mejlet till styrelsen. "
            "Förminska PDF-filerna eller skicka kvittona som bilder: bilder förminskas automatiskt."
        ),
    }

    def __init__(self, *args, **kwargs):
        kwargs.setdefault(
            "widget",
            MultipleFileInput(
                attrs={"multiple": True, "class": "form-control", "accept": "image/*,application/pdf"},
            ),
        )
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        if not isinstance(data, (list, tuple)):
            data = [data] if data else []
        if not data:
            if self.required:
                raise ValidationError(self.error_messages["required"], code="required")
            return []
        if len(data) > MAX_RECEIPTS:
            raise ValidationError(
                self.error_messages["too_many"] % {"count": MAX_RECEIPTS},
                code="too_many",
            )
        files = []
        total = 0
        for uploaded in data:
            uploaded = super().clean(uploaded, initial)
            if uploaded.size > MAX_RECEIPT_BYTES:
                raise ValidationError(
                    self.error_messages["too_large"] % {"megabytes": MAX_RECEIPT_BYTES // (1024 * 1024)},
                    code="too_large",
                )
            total += uploaded.size
            if total > MAX_TOTAL_BYTES:
                raise ValidationError(
                    self.error_messages["too_large_total"] % {"megabytes": MAX_TOTAL_BYTES // (1024 * 1024)},
                    code="too_large_total",
                )
            self._validate_contents(uploaded)
            files.append(uploaded)
        size, merged = mailed_pdf_bytes(files)
        if size > MAX_MAILED_PDF_BYTES:
            raise ValidationError(
                self.error_messages["too_large_to_mail"]
                % {"size": _megabytes(merged), "room": _megabytes(MAX_MAILED_PDF_BYTES - (size - merged))},
                code="too_large_to_mail",
            )
        return files

    def _validate_contents(self, uploaded) -> None:
        suffix = Path(uploaded.name).suffix.lower().lstrip(".")
        if suffix not in RECEIPT_EXTENSIONS:
            raise ValidationError(
                self.error_messages["unsupported"] % {"types": ALLOWED_RECEIPT_TYPES},
                code="unsupported",
            )
        try:
            if suffix == "pdf":
                reader = PdfReader(uploaded)
                # Force the cross-reference table to be parsed now: a truncated
                # or password-protected PDF otherwise fails only when the
                # worker tries to append it.
                page_count = len(reader.pages)
                if page_count > MAX_PDF_PAGES:
                    raise ValidationError(self.error_messages["too_many_pages"], code="too_many_pages")
            else:
                with Image.open(uploaded) as image:
                    if image.format not in IMAGE_FORMATS:
                        raise ValidationError(self.error_messages["invalid"], code="invalid")
                    width, height = image.size
                    if width * height > MAX_IMAGE_PIXELS:
                        raise ValidationError(self.error_messages["too_many_pixels"], code="too_many_pixels")
                    image.verify()
        except (OSError, ValueError, PyPdfError, Image.DecompressionBombError) as error:
            raise ValidationError(self.error_messages["invalid"], code="invalid") from error
        finally:
            uploaded.seek(0)


class ExpenseClaimForm(forms.ModelForm):
    receipts = MultipleReceiptField(
        required=True,
        label=_("Kvitton"),
        help_text=_("Du kan välja flera filer samtidigt, både bilder och PDF-filer. Varje fil får vara högst 10 MB."),
    )
    # Declared fields come first by default, which would ask for the receipts
    # before the member has described the claim.
    field_order = ["recipient_name", "description", "amount", "payment_method", "bank_account", "receipts"]

    class Meta:
        model = ExpenseClaim
        fields = ["recipient_name", "description", "amount", "payment_method", "bank_account"]
        widgets = {
            "payment_method": forms.Select(attrs={"class": "form-select"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            # The template renders the help and error block under this id, which
            # is also the one Django points a control with help text at.
            field.widget.attrs.setdefault("aria-describedby", f"{self[name].auto_id}_helptext")
            if name in ("payment_method", "description", "receipts"):
                continue
            field.widget.attrs.setdefault("class", "form-control")
        # The model's blank choice is the untranslated admin default; the site is
        # Swedish, so say what the empty option means.
        payment_choices = list(self.fields["payment_method"].choices)
        self.fields["payment_method"].choices = [
            ("", _("Välj betalningsmetod")),
            *(choice for choice in payment_choices if choice[0]),
        ]
        localize_money_field(self.fields["amount"])
        description = self.fields["description"]
        description.max_length = MAX_DESCRIPTION_LENGTH
        description.validators.append(BrowserMaxLengthValidator(MAX_DESCRIPTION_LENGTH))
        description.widget.attrs["maxlength"] = str(MAX_DESCRIPTION_LENGTH)
        self.fields["bank_account"].widget.attrs.update({"placeholder": "FI21 1234 5600 0007 85"})

    def add_error(self, field, error):
        super().add_error(field, error)
        # Mark the control itself, not only the message under it: the red border
        # is what tells the member which box to fix, and a screen reader announces
        # the field as invalid. A model validation error arrives as one error
        # carrying an error dict, so the field argument alone names nothing; the
        # dict keys are the controls to mark.
        for name in self._invalid_field_names(field, error):
            if name in self.fields:
                self.fields[name].widget.attrs["aria-invalid"] = "true"

    @staticmethod
    def _invalid_field_names(field, error):
        if field:
            return (field,)
        if isinstance(error, ValidationError) and hasattr(error, "error_dict"):
            return tuple(error.error_dict)
        if isinstance(error, dict):
            return tuple(error)
        return ()
