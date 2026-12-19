import uuid
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.translation import gettext_lazy as _
from PIL import Image
from schwifty import IBAN

from .pdf_state import render_state, state_digest

# One receipt may be at most this large. The form caps the total below the
# per-file limit too; the admin inline is read-only, so the form is the only
# upload path.
MAX_RECEIPT_BYTES = 10 * 1024 * 1024
RECEIPT_EXTENSIONS = ("jpg", "jpeg", "png", "gif", "webp", "pdf")

# One signature is one scan of a name, and the worker decodes it into every PDF
# it stamps. The caps keep that decode small.
MAX_SIGNATURE_BYTES = 2 * 1024 * 1024
MAX_SIGNATURE_PIXELS = 20_000_000
SIGNATURE_EXTENSIONS = ("png", "jpg", "jpeg", "webp")
# Pillow identifies the content itself, so a BMP renamed to .png is refused
# here instead of drawing nothing on a document that says it was signed.
SIGNATURE_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})


def _uuid_name(filename: str) -> str:
    """Return a random storage name, keeping only a receipt-like extension.

    The extension is not trusted: anything unrecognised is dropped rather than
    reflected into the storage path.
    """
    suffix = Path(filename).suffix.lower().lstrip(".")
    if suffix not in RECEIPT_EXTENSIONS:
        return uuid.uuid4().hex
    return f"{uuid.uuid4().hex}.{suffix}"


def receipt_upload_to(instance, filename):
    return f"expenses/receipts/{timezone.localdate().year}/{_uuid_name(filename)}"


def pdf_upload_to(instance, filename):
    year = timezone.localdate(instance.submitted_at).year if instance.submitted_at else timezone.localdate().year
    return f"expenses/pdfs/{year}/{_uuid_name(filename)}"


def validate_receipt_size(file):
    if file.size > MAX_RECEIPT_BYTES:
        raise ValidationError(
            _("Varje kvitto får vara högst %(megabytes)d MB.") % {"megabytes": MAX_RECEIPT_BYTES // (1024 * 1024)}
        )


def signature_upload_to(instance, filename):
    return f"expenses/signatures/{_uuid_name(filename)}"


def validate_signature_image(file):
    """Refuse anything the worker could not draw onto a claim.

    The extension is checked separately; this reads the content, so a renamed
    file and a file that only looks like an image both fail at upload time
    instead of leaving a signed document without its signature.
    """
    if file.size > MAX_SIGNATURE_BYTES:
        raise ValidationError(
            _("Signaturbilden får vara högst %(megabytes)d MB.") % {"megabytes": MAX_SIGNATURE_BYTES // (1024 * 1024)}
        )
    try:
        with Image.open(file) as image:
            if image.format not in SIGNATURE_FORMATS:
                raise ValidationError(_("Endast PNG-, JPEG- och WebP-bilder är tillåtna."))
            width, height = image.size
            if width * height > MAX_SIGNATURE_PIXELS:
                raise ValidationError(_("Signaturbilden har för många pixlar. Förminska den och försök igen."))
            image.verify()
    except (OSError, ValueError, Image.DecompressionBombError) as error:
        raise ValidationError(_("Filen är inte en giltig bild.")) from error
    finally:
        file.seek(0)


class ExpenseClaim(models.Model):
    """A member's claim for reimbursement, with receipts and a generated PDF."""

    PAYMENT_CASH = "cash"
    PAYMENT_BANK = "bank"
    PAYMENT_CHOICES = [
        (PAYMENT_CASH, _("Kontant")),
        (PAYMENT_BANK, _("Banköverföring")),
    ]

    STATUS_PENDING = "pending"
    STATUS_APPROVED = "approved"
    STATUS_REJECTED = "rejected"
    STATUS_CHOICES = [
        (STATUS_PENDING, _("Väntar")),
        (STATUS_APPROVED, _("Godkänd")),
        (STATUS_REJECTED, _("Nekad")),
    ]

    # Where a claim is in the treasurer's workflow: the decision, then the
    # signing, then the payment. `stage` reads it from a loaded claim and
    # `in_stages` filters on it in the database; they describe the same states,
    # so the admin's buttons and its guarded updates cannot disagree.
    STAGE_PENDING = "pending"
    STAGE_REJECTED = "rejected"
    STAGE_APPROVED = "approved"
    STAGE_SIGNED = "signed"
    STAGE_PAID = "paid"

    recipient_name = models.CharField(
        _("Mottagare"),
        max_length=255,
        help_text=_("Vanligtvis ditt eget namn, den som ska få betalningen."),
    )
    description = models.TextField(_("Beskrivning"))
    amount = models.DecimalField(
        _("Belopp (EUR)"),
        max_digits=8,
        decimal_places=2,
        validators=[MinValueValidator(Decimal("0.01"), message=_("Beloppet måste vara minst 0,01 EUR."))],
        help_text=_("Beloppet i euro, till exempel 25,50."),
    )
    payment_method = models.CharField(_("Betalningsmetod"), max_length=4, choices=PAYMENT_CHOICES)
    bank_account = models.CharField(
        _("Bankkonto (IBAN)"),
        max_length=42,
        blank=True,
        help_text=_("Krävs endast för banköverföring, till exempel FI21 1234 5600 0007 85."),
    )

    submitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="expense_claims",
        verbose_name=_("Inskickad av"),
    )
    submitted_at = models.DateTimeField(_("Inskickad"), auto_now_add=True)

    status = models.CharField(_("Status"), max_length=8, choices=STATUS_CHOICES, default=STATUS_PENDING)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_expense_claims",
        verbose_name=_("Behandlad av"),
    )
    # The date the board decided, which is usually a meeting before the day the
    # treasurer records it or signs. The decision actions ask for it.
    reviewed_at = models.DateField(_("Beslutsdatum"), null=True, blank=True)
    # The database default keeps an INSERT from the previous release, which does
    # not know the column, working while both releases share the database.
    decision_note = models.TextField(
        _("Motivering"),
        blank=True,
        default="",
        db_default="",
        help_text=_("Visas för medlemmen på sidan Kostnadsersättningar. Krävs när utlägget nekas."),
    )
    signature = models.ForeignKey(
        "ExpenseSignature",
        null=True,
        blank=True,
        # The image is part of a signed claim, so a signature that has been used
        # cannot be deleted and leave the record pointing at nothing.
        on_delete=models.PROTECT,
        related_name="signed_claims",
        verbose_name=_("Skattmästarens signatur"),
    )
    signed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="signed_expense_claims",
        verbose_name=_("Signerad av"),
    )
    treasurer_signature_date = models.DateField(_("Skattmästarens signeringsdatum"), null=True, blank=True)
    # Paid is a date rather than a fourth status: a paid claim is still the
    # approved, signed claim its PDF shows, and the status is part of the PDF
    # fingerprint, so a status change would make every paid claim's file stale.
    paid_at = models.DateField(
        _("Betald"),
        null=True,
        blank=True,
        help_text=_("Dagen beloppet betalades ut. En betald kostnadsersättning flyttas till arkivet."),
    )

    pdf = models.FileField(_("PDF"), upload_to=pdf_upload_to, blank=True)
    pdf_generated_at = models.DateTimeField(_("PDF genererad"), null=True, blank=True)
    # The fingerprint of the claim values the stored PDF was drawn from. The file
    # is offered for download only while it matches the claim, so a signing or an
    # edit cannot leave an outdated document looking current.
    pdf_source_state = models.CharField(_("PDF underlag"), max_length=64, blank=True, editable=False)

    class Meta:
        ordering = ["-submitted_at"]
        verbose_name = _("kostnadsersättning")
        verbose_name_plural = _("kostnadsersättningar")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="expenses_expenseclaim_amount_positive",
            ),
            models.CheckConstraint(
                condition=~models.Q(payment_method="bank") | models.Q(bank_account__gt=""),
                name="expenses_expenseclaim_bank_account_required",
            ),
        ]

    def __str__(self):
        # Admin titles and breadcrumbs show the amount the way the site does,
        # with the locale's decimal separator.
        amount = number_format(self.amount, 2) if self.amount is not None else ""
        return f"{self.recipient_name}, {amount} EUR"

    def get_absolute_url(self):
        return reverse("expenses:detail", args=[self.pk])

    @property
    def stage(self) -> str:
        if self.paid_at:
            return self.STAGE_PAID
        if self.status != self.STATUS_APPROVED:
            return self.status
        return self.STAGE_SIGNED if self.signature_id else self.STAGE_APPROVED

    @classmethod
    def in_stages(cls, *stages: str) -> models.Q:
        conditions = {
            cls.STAGE_PENDING: models.Q(status=cls.STATUS_PENDING, paid_at__isnull=True),
            cls.STAGE_REJECTED: models.Q(status=cls.STATUS_REJECTED, paid_at__isnull=True),
            cls.STAGE_APPROVED: models.Q(status=cls.STATUS_APPROVED, signature__isnull=True, paid_at__isnull=True),
            cls.STAGE_SIGNED: models.Q(status=cls.STATUS_APPROVED, signature__isnull=False, paid_at__isnull=True),
            cls.STAGE_PAID: models.Q(paid_at__isnull=False),
        }
        query = models.Q(pk__in=[])
        for stage in stages:
            query |= conditions[stage]
        return query

    def clean(self):
        super().clean()
        # A stamped claim carries the signature of the money responsible, which
        # is only meaningful on an approved claim. Changing the decision means
        # removing the signing first, so the record never says signed and
        # rejected at once. Paying comes after the decision and the signing.
        # Both are errors on the claim, not on a field: the admin shows status,
        # signing and payment read-only, and Django refuses an error for a field
        # the form does not have with a 500 instead of a message.
        if self.signature_id and self.status != self.STATUS_APPROVED:
            raise ValidationError(_("Ta bort signaturen innan status ändras."))
        if self.paid_at and not self.signature_id:
            raise ValidationError(_("Bara en signerad kostnadsersättning kan markeras som betald."))
        if self.payment_method != self.PAYMENT_BANK:
            self.bank_account = ""
            return
        account = (self.bank_account or "").strip()
        if not account:
            raise ValidationError({"bank_account": _("Bankkonto (IBAN) krävs för banköverföring.")})
        try:
            # Stored formatted so the same value reads well on the page and in
            # the PDF. Validating here rather than only in the site form is what
            # makes the admin change form check the IBAN too.
            self.bank_account = IBAN(account).formatted
        except ValueError as error:
            raise ValidationError({"bank_account": _("Ogiltigt IBAN-nummer.")}) from error

    @property
    def is_reviewed(self):
        return self.status != self.STATUS_PENDING

    @property
    def pdf_is_current(self):
        """Whether the stored PDF still matches the values it was drawn from.

        A signing, a re-signing or an edit changes the claim after the document
        was built. Until the worker stores a new one, the old file is not offered
        for download: a signed claim must never hand out a PDF with a blank
        signature line.
        """
        return bool(self.pdf) and self.pdf_source_state == state_digest(render_state(self))

    @property
    def pdf_filename(self):
        return f"kostnadsersattning-{self.pk}.pdf"


class ExpenseReceipt(models.Model):
    claim = models.ForeignKey(
        ExpenseClaim,
        on_delete=models.CASCADE,
        related_name="receipts",
        verbose_name=_("Kostnadsersättning"),
    )
    file = models.FileField(
        _("Fil"),
        upload_to=receipt_upload_to,
        validators=[
            FileExtensionValidator(
                RECEIPT_EXTENSIONS,
                message=_("Endast bilder (JPEG, PNG, GIF, WebP) och PDF-filer är tillåtna."),
            ),
            validate_receipt_size,
        ],
    )
    uploaded_at = models.DateTimeField(_("Uppladdad"), auto_now_add=True)

    class Meta:
        ordering = ["uploaded_at", "pk"]
        verbose_name = _("kvitto")
        verbose_name_plural = _("kvitton")

    def __str__(self):
        return _("Kvitto #%(pk)s") % {"pk": self.pk}

    @property
    def is_pdf(self):
        return Path(self.file.name).suffix.lower() == ".pdf"


class ExpenseSignature(models.Model):
    """A signature image, stamped onto the claims it signed.

    The old rows are kept when the signature is renewed for a new year: a
    signed claim points at the signature it was signed with, so regenerating its
    PDF later still draws the image that was on it, not whoever signs today.
    """

    name = models.CharField(
        _("Namn"),
        max_length=255,
        help_text=_("Håller isär årets signaturer i admin, till exempel Skattmästare 2026."),
    )
    image = models.FileField(
        _("Signaturbild"),
        upload_to=signature_upload_to,
        validators=[
            FileExtensionValidator(
                SIGNATURE_EXTENSIONS,
                message=_("Endast PNG-, JPEG- och WebP-bilder är tillåtna."),
            ),
            validate_signature_image,
        ],
        help_text=_(
            "Bilden placeras på raden Skattmästarens underskrift i PDF:en. "
            "En bild med genomskinlig bakgrund blir snyggast."
        ),
    )
    # How large the image is drawn on the signature line. 100 fits it to the
    # line's box; a scan with wide margins needs more.
    scale = models.PositiveSmallIntegerField(
        _("Storlek (%)"),
        default=100,
        db_default=100,
        validators=[MinValueValidator(50), MaxValueValidator(150)],
        help_text=_(
            "Hur stor signaturen ritas på blanketten, 50–150 %. Beskär bilden tätt runt namnteckningen, "
            "spara och förhandsgranska innan du aktiverar den."
        ),
    )
    is_active = models.BooleanField(
        _("Aktiv"),
        default=False,
        help_text=_("Den aktiva signaturen stämplas på de utlägg du signerar. Bara en signatur kan vara aktiv."),
    )
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        editable=False,
        on_delete=models.SET_NULL,
        related_name="uploaded_expense_signatures",
        verbose_name=_("Uppladdad av"),
    )
    uploaded_at = models.DateTimeField(_("Uppladdad"), auto_now_add=True)

    class Meta:
        ordering = ["-uploaded_at"]
        verbose_name = _("Skattmästarens signatur")
        verbose_name_plural = _("Skattmästarens signaturer")
        constraints = [
            models.UniqueConstraint(
                fields=["is_active"],
                condition=models.Q(is_active=True),
                name="expenses_expensesignature_one_active",
            ),
        ]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Activating the new year's signature is one save: the row that was
        # active is deactivated in the same transaction, so the partial unique
        # constraint never sees two active rows.
        with transaction.atomic():
            if self.is_active:
                type(self).objects.exclude(pk=self.pk).filter(is_active=True).update(is_active=False)
            super().save(*args, **kwargs)
