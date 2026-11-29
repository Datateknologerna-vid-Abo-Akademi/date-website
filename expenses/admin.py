import logging

from django import forms
from django.contrib import admin, messages
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from core.admin_base import CompactTabularInline, ModelAdmin
from core.admin_widgets import SafeAdminFileWidget

from .forms import localize_money_field
from .models import ExpenseClaim, ExpenseReceipt, ExpenseSignature
from .tasks import generate_expense_pdf

logger = logging.getLogger("date")


class ExpenseReceiptInline(CompactTabularInline):
    model = ExpenseReceipt
    extra = 0
    fields = ("receipt_link", "uploaded_at")
    readonly_fields = ("receipt_link", "uploaded_at")

    def has_add_permission(self, request, obj=None):
        # Receipts arrive with the member's submission; an admin-added row would
        # have no file, because every field here is read-only.
        return False

    def has_delete_permission(self, request, obj=None):
        # The PDF was built with these receipts. Removing one would leave the
        # signed record disagreeing with the database, and the inline cannot
        # regenerate the PDF.
        return False

    @admin.display(description=_("Kvitto"))
    def receipt_link(self, obj):
        if not obj.pk:
            return ""
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">{}</a>',
            reverse("expenses:receipt", args=[obj.pk]),
            _("Öppna kvitto"),
        )


class ExpenseSignatureForm(forms.ModelForm):
    """Admin form for the signature image.

    Only one row may be active, and ``ExpenseSignature.save()`` keeps that rule
    by deactivating the previous row in the same transaction. Checking the
    partial unique constraint here would compare against the state before that
    save, which still has the old row active, so a renewal would be refused
    before it could do its job. A row that is being activated is therefore left
    to the save; every other constraint is still checked.
    """

    class Meta:
        model = ExpenseSignature
        fields = ("name", "image", "is_active")
        widgets = {
            # The same upload widget the other admin file fields use, so the
            # field has Unfold's border, file name row and buttons instead of
            # the browser's bare file input. The picker also offers the formats
            # the model accepts, so a wrong file is caught before the upload.
            "image": SafeAdminFileWidget(attrs={"accept": "image/png,image/jpeg,image/webp"}),
        }

    def validate_constraints(self):
        if self.cleaned_data.get("is_active"):
            return
        super().validate_constraints()


@admin.register(ExpenseSignature)
class ExpenseSignatureAdmin(ModelAdmin):
    """Upload the money responsible's signature once, and renew it by year.

    The image is stamped onto every claim that is signed while the row is
    active. The older rows are kept: a claim signed last year keeps pointing at
    the signature it was signed with, so its PDF is rebuilt unchanged.
    """

    form = ExpenseSignatureForm
    list_display = ("name", "is_active", "uploaded_at", "uploaded_by")
    fields = ("name", "image", "image_preview", "is_active", "uploaded_by", "uploaded_at")
    readonly_fields = ("image_preview", "uploaded_by", "uploaded_at")

    @admin.display(description=_("Förhandsgranskning"))
    def image_preview(self, obj):
        if not obj.pk or not obj.image:
            return "-"
        return format_html(
            '<img src="{}" alt="{}" style="max-width: 100%; max-height: 12rem;">',
            reverse("expenses:signature-image", args=[obj.pk]),
            _("Skattmästarens signatur"),
        )

    def save_model(self, request, obj, form, change):
        if not change:
            obj.uploaded_by = request.user
        super().save_model(request, obj, form, change)

    def has_delete_permission(self, request, obj=None):
        # A signature a claim was signed with is part of that claim's record.
        if obj is not None and obj.signed_claims.exists():
            return False
        return super().has_delete_permission(request, obj)


class ExpenseClaimAdminForm(forms.ModelForm):
    """Admin form that takes the amount with a comma, as the site does.

    The admin passes its own field list to the form factory; this one names the
    editable fields it shows so the form also works on its own.
    """

    class Meta:
        model = ExpenseClaim
        fields = (
            "recipient_name",
            "description",
            "amount",
            "payment_method",
            "bank_account",
            "status",
            "reviewed_by",
            "reviewed_at",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "amount" in self.fields:
            localize_money_field(self.fields["amount"])


class SignedFilter(admin.SimpleListFilter):
    """Find the approved claims still waiting for the signature.

    The signing workflow starts from the list, so the treasurer needs a way to
    see what is left rather than reading the Signerad column claim by claim.
    """

    title = _("Signering")
    parameter_name = "signed"

    def lookups(self, request, model_admin):
        return (("yes", _("Signerade")), ("no", _("Osignerade")))

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(signature__isnull=False)
        if self.value() == "no":
            return queryset.filter(signature__isnull=True)
        return queryset


@admin.register(ExpenseClaim)
class ExpenseClaimAdmin(ModelAdmin):
    form = ExpenseClaimAdminForm
    list_display = (
        "recipient_name",
        "amount",
        "payment_method",
        "status",
        "submitted_by",
        "submitted_at",
        "pdf_ready",
        "signed",
    )
    list_filter = ("status", "payment_method", SignedFilter)
    list_select_related = ("submitted_by", "reviewed_by")
    search_fields = (
        "recipient_name",
        "description",
        "submitted_by__first_name",
        "submitted_by__last_name",
        "submitted_by__username",
    )
    date_hierarchy = "submitted_at"
    readonly_fields = (
        "submitted_by",
        "submitted_at",
        "signature_link",
        "signed_by",
        "treasurer_signature_date",
        "pdf_download_link",
        "pdf_generated_at",
    )
    fields = (
        "recipient_name",
        "description",
        "amount",
        "payment_method",
        "bank_account",
        "submitted_by",
        "submitted_at",
        "status",
        "reviewed_by",
        "reviewed_at",
        "signature_link",
        "signed_by",
        "treasurer_signature_date",
        "pdf_download_link",
        "pdf_generated_at",
    )
    inlines = (ExpenseReceiptInline,)
    actions = ("mark_approved", "mark_rejected", "stamp_signature", "clear_signature", "regenerate_pdf")

    def has_add_permission(self, request):
        # A claim is submitted by a member from the site; the add form could not
        # set the read-only submitted_by, so an admin-created row would fail.
        return False

    @admin.display(boolean=True, description=_("PDF"))
    def pdf_ready(self, obj):
        return bool(obj.pdf)

    @admin.display(boolean=True, description=_("Signerad"))
    def signed(self, obj):
        return obj.signature_id is not None

    @admin.display(description=_("PDF"))
    def pdf_download_link(self, obj):
        if not obj.pk or not obj.pdf:
            return _("Inte genererad")
        return format_html(
            '<a href="{}">{}</a>',
            reverse("expenses:pdf", args=[obj.pk]),
            _("Ladda ned PDF"),
        )

    @admin.display(description=_("Skattmästarens signatur"))
    def signature_link(self, obj):
        if not obj.signature_id:
            return _("Inte signerad")
        return format_html(
            '<a href="{}">{}</a>',
            reverse("admin:expenses_expensesignature_change", args=[obj.signature_id]),
            obj.signature.name,
        )

    @admin.action(description=_("Stämpla skattmästarens signatur"), permissions=["change"])
    def stamp_signature(self, request, queryset):
        signature = ExpenseSignature.objects.filter(is_active=True).first()
        if signature is None:
            self.message_user(
                request,
                _("Ingen aktiv signatur finns. Ladda upp en under Skattmästarens signatur."),
                level=messages.WARNING,
            )
            return

        signed = failed = already_signed = not_approved = 0
        today = timezone.localdate()
        for claim in queryset:
            if claim.signature_id is not None:
                already_signed += 1
                continue
            if claim.status != ExpenseClaim.STATUS_APPROVED:
                not_approved += 1
                continue
            claim.signature = signature
            claim.signed_by = request.user
            claim.treasurer_signature_date = today
            claim.save(update_fields=["signature", "signed_by", "treasurer_signature_date"])
            try:
                generate_expense_pdf.delay(claim.pk)
            except Exception:
                # A claim is signed when its PDF shows the signature. If the
                # rebuild cannot be queued, put the row back rather than leave
                # the record saying signed over a blank line.
                logger.exception("Could not queue the signed PDF for expense claim %s", claim.pk)
                claim.signature = None
                claim.signed_by = None
                claim.treasurer_signature_date = None
                claim.save(update_fields=["signature", "signed_by", "treasurer_signature_date"])
                failed += 1
            else:
                signed += 1

        self.message_user(
            request,
            format_lazy(_("{count} utlägg signerade med signaturen {name}."), count=signed, name=signature.name),
            level=messages.SUCCESS if signed else messages.WARNING,
        )
        if already_signed:
            self.message_user(
                request,
                format_lazy(_("{count} utlägg var redan signerade."), count=already_signed),
                level=messages.WARNING,
            )
        if not_approved:
            self.message_user(
                request,
                format_lazy(_("{count} utlägg var inte godkända och signerades inte."), count=not_approved),
                level=messages.WARNING,
            )
        if failed:
            self.message_user(
                request,
                format_lazy(_("{count} utlägg kunde inte signeras eftersom PDF:en inte kunde köas."), count=failed),
                level=messages.ERROR,
            )

    @admin.action(description=_("Ta bort signaturen"), permissions=["change"])
    def clear_signature(self, request, queryset):
        cleared = failed = not_signed = 0
        for claim in queryset:
            if claim.signature_id is None:
                not_signed += 1
                continue
            previous = (claim.signature_id, claim.signed_by_id, claim.treasurer_signature_date)
            claim.signature = None
            claim.signed_by = None
            claim.treasurer_signature_date = None
            claim.save(update_fields=["signature", "signed_by", "treasurer_signature_date"])
            try:
                generate_expense_pdf.delay(claim.pk)
            except Exception:
                logger.exception("Could not queue the unsigned PDF for expense claim %s", claim.pk)
                claim.signature_id, claim.signed_by_id, claim.treasurer_signature_date = previous
                claim.save(update_fields=["signature", "signed_by", "treasurer_signature_date"])
                failed += 1
            else:
                cleared += 1

        self.message_user(
            request,
            format_lazy(_("{count} signeringar borttagna."), count=cleared),
            level=messages.SUCCESS if cleared else messages.WARNING,
        )
        if not_signed:
            self.message_user(
                request,
                format_lazy(_("{count} utlägg var inte signerade."), count=not_signed),
                level=messages.WARNING,
            )
        if failed:
            self.message_user(
                request,
                format_lazy(
                    _("{count} signeringar kunde inte tas bort eftersom PDF:en inte kunde köas."), count=failed
                ),
                level=messages.ERROR,
            )

    @admin.action(description=_("Generera PDF på nytt"), permissions=["change"])
    def regenerate_pdf(self, request, queryset):
        started = 0
        failed = 0
        for claim in queryset:
            try:
                generate_expense_pdf.delay(claim.pk)
            except Exception:
                logger.exception("Could not queue PDF regeneration for expense claim %s", claim.pk)
                failed += 1
            else:
                started += 1
        self.message_user(request, format_lazy(_("PDF-generering startad för {count} utlägg."), count=started))
        if failed:
            self.message_user(
                request,
                format_lazy(_("PDF-generering kunde inte startas för {count} utlägg."), count=failed),
                level=messages.WARNING,
            )

    @admin.action(description=_("Godkänn valda utlägg"), permissions=["change"])
    def mark_approved(self, request, queryset):
        self._mark_reviewed(request, queryset, ExpenseClaim.STATUS_APPROVED, _("godkända"))

    @admin.action(description=_("Neka valda utlägg"), permissions=["change"])
    def mark_rejected(self, request, queryset):
        self._mark_reviewed(request, queryset, ExpenseClaim.STATUS_REJECTED, _("nekade"))

    def _mark_reviewed(self, request, queryset, status: str, label) -> None:
        """Decide the pending claims only; a decision is not overwritten silently."""
        updated = queryset.filter(status=ExpenseClaim.STATUS_PENDING).update(
            status=status,
            reviewed_by_id=request.user.pk,
            reviewed_at=timezone.localdate(),
        )
        skipped = queryset.count() - updated
        self.message_user(request, format_lazy(_("{count} utlägg markerade som {label}."), count=updated, label=label))
        if skipped:
            self.message_user(
                request,
                format_lazy(_("{count} utlägg hoppades över eftersom de redan hade behandlats."), count=skipped),
                level=messages.WARNING,
            )
