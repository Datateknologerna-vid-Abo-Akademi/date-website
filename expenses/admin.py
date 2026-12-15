import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.template.response import TemplateResponse
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from core.admin_base import CompactTabularInline, ModelAdmin
from core.admin_widgets import SafeAdminFileWidget

from .forms import localize_money_field
from .models import ExpenseClaim, ExpenseReceipt, ExpenseSignature
from .pdf_state import RENDERED_FIELDS
from .tasks import generate_expense_pdf

logger = logging.getLogger("date")


def _reverse_or_none(name, *args):
    """Resolve a site route for an admin link, or None when it is not mounted.

    `EXPENSES_ENABLED=False` removes the site routes while the admin still holds
    the claims. A link then has no destination, so the page says what it is
    instead of raising NoReverseMatch and turning the change page into a 500.
    """
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return None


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
        url = _reverse_or_none("expenses:receipt", obj.pk)
        if url is None:
            return _("Kvitto #%(pk)s") % {"pk": obj.pk}
        return format_html(
            '<a href="{}" target="_blank" rel="noopener">{}</a>',
            url,
            _("Öppna kvitto"),
        )


class PrivateSignatureWidget(SafeAdminFileWidget):
    """Signature upload field that never renders the stored file's URL.

    The image lives in private storage, so ``value.url`` is a presigned S3 link
    that anyone holding it can replay for as long as it lasts. The preview beside
    the field streams through ``expenses:signature-image`` instead, which checks
    the permission on every request, so this widget shows only the upload control.
    """

    def is_initial(self, value):
        return False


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
        fields = ("name", "image", "scale", "is_active")
        widgets = {
            # The same upload widget the other admin file fields use, so the
            # field has Unfold's border and upload control instead of the
            # browser's bare file input. The picker also offers the formats the
            # model accepts, so a wrong file is caught before the upload. The
            # signature is private, so the stored file's URL is not rendered; the
            # authenticated preview beside the field shows the image.
            "image": PrivateSignatureWidget(attrs={"accept": "image/png,image/jpeg,image/webp"}),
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
    fields = ("name", "image", "image_preview", "scale", "form_preview", "is_active", "uploaded_by", "uploaded_at")
    readonly_fields = ("image_preview", "form_preview", "uploaded_by", "uploaded_at")

    def _image_is_locked(self, request, obj=None) -> bool:
        # A claim points at this row and the renderer reads its current image, so
        # replacing the image would rewrite signatures on claims that were signed
        # years ago. A used row keeps the image it signed with; a new signature is
        # a new row. A reader without change permission never gets the upload
        # control either, and the stock read-only FileField would render the
        # private file's storage URL, so the field is left out and the
        # authenticated preview is what shows the image.
        if obj is None or not obj.pk:
            return False
        if not self.has_change_permission(request, obj):
            return True
        return obj.signed_claims.exists()

    def get_fields(self, request, obj=None):
        fields = list(super().get_fields(request, obj))
        if "image" in fields and self._image_is_locked(request, obj):
            fields.remove("image")
        return fields

    def get_readonly_fields(self, request, obj=None):
        # The size is part of how the signed claims look, so it locks with the image.
        readonly = super().get_readonly_fields(request, obj)
        if self._image_is_locked(request, obj):
            return (*readonly, "scale")
        return readonly

    @admin.display(description=_("På blanketten"))
    def form_preview(self, obj):
        if not obj.pk or not obj.image:
            return _("Spara signaturen för att förhandsgranska den på blanketten.")
        url = _reverse_or_none("expenses:signature-preview", obj.pk)
        if url is None:
            return "-"
        # Unfold resets link colours, so the link borrows the colour Unfold gives
        # its own links; the stock admin colours it anyway.
        return format_html(
            '<a href="{}" target="_blank" rel="noopener" class="text-primary-600 dark:text-primary-500">{}</a>',
            url,
            _("Förhandsgranska på blanketten"),
        )

    @admin.display(description=_("Förhandsgranskning"))
    def image_preview(self, obj):
        if not obj.pk or not obj.image:
            return "-"
        url = _reverse_or_none("expenses:signature-image", obj.pk)
        if url is None:
            return "-"
        return format_html(
            '<img src="{}" alt="{}" style="max-width: 100%; max-height: 12rem;">',
            url,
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
    editable fields it shows so the form also works on its own. The decision is
    not among them: the actions write it, date, decider and reason together.
    """

    class Meta:
        model = ExpenseClaim
        fields = (
            "recipient_name",
            "description",
            "amount",
            "payment_method",
            "bank_account",
            "decision_note",
            "paid_at",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "amount" in self.fields:
            localize_money_field(self.fields["amount"])

    def clean_decision_note(self):
        # The reason can be corrected here, but a rejected claim keeps one: the
        # member reads it on their claim page, and a bare "Nekad" tells them
        # nothing about what to fix.
        note = (self.cleaned_data.get("decision_note") or "").strip()
        if self.instance.status == ExpenseClaim.STATUS_REJECTED and not note:
            raise ValidationError(_("Skriv en motivering när utlägget nekas. Medlemmen ser den."))
        return note


def _admin_input_attrs(field) -> dict:
    """Unfold's own input classes for a plain form on an admin page.

    The change form gets them from Unfold's widgets; a form the app renders
    itself does not, and without them Unfold draws an unstyled browser control.
    """
    if not getattr(settings, "USE_UNFOLD", False):
        return {}
    from unfold.widgets import INPUT_CLASSES, TEXTAREA_CLASSES

    classes = TEXTAREA_CLASSES if isinstance(field.widget, forms.Textarea) else INPUT_CLASSES
    return {"class": " ".join(classes)}


class _ActionForm(forms.Form):
    """A date an action records, asked for because it is not always today."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs.update(_admin_input_attrs(field))
            if isinstance(field, forms.DateField):
                field.widget.attrs["max"] = timezone.localdate().isoformat()

    @staticmethod
    def _not_in_future(value):
        if value and value > timezone.localdate():
            raise ValidationError(_("Datumet kan inte vara i framtiden."))
        return value


def _date_field(label, help_text):
    # A native date picker posts ISO dates whatever the admin language, and the
    # Finnish input formats would not accept them, so ISO is named outright.
    return forms.DateField(
        label=label,
        help_text=help_text,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
    )


class DecisionForm(_ActionForm):
    reviewed_at = _date_field(
        _("Beslutsdatum"),
        _("Dagen styrelsen fattade beslutet, till exempel mötesdatumet. Det skrivs på blanketten."),
    )
    decision_note = forms.CharField(
        label=_("Motivering"),
        required=False,
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text=_("Visas för medlemmen på sidan Kostnadsersättningar. Krävs när utlägget nekas."),
    )

    def __init__(self, *args, note_required=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["decision_note"].required = note_required

    def clean_reviewed_at(self):
        return self._not_in_future(self.cleaned_data["reviewed_at"])

    def clean_decision_note(self):
        return self.cleaned_data["decision_note"].strip()


class PaymentForm(_ActionForm):
    paid_at = _date_field(_("Betald"), _("Dagen beloppet betalades ut."))

    def clean_paid_at(self):
        return self._not_in_future(self.cleaned_data["paid_at"])


class ArchiveFilter(admin.SimpleListFilter):
    """Keep paid claims out of the working list.

    A paid claim needs nothing more, so the list opens on the claims that still
    do and the paid ones are one click away. Django labels the unfiltered choice
    "All", which here is the unpaid list, so the first choice is renamed.
    """

    title = _("Arkiv")
    parameter_name = "archive"

    def lookups(self, request, model_admin):
        return (("paid", _("Betalda")), ("all", _("Alla")))

    def choices(self, changelist):
        choices = super().choices(changelist)
        yield {**next(choices), "display": _("Obetalda")}
        yield from choices

    def queryset(self, request, queryset):
        if self.value() == "paid":
            return queryset.filter(paid_at__isnull=False)
        if self.value() == "all":
            return queryset
        return queryset.filter(paid_at__isnull=True)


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
        "paid_at",
    )
    list_filter = (ArchiveFilter, "status", "payment_method", SignedFilter)
    list_select_related = ("submitted_by", "reviewed_by")
    search_fields = (
        "recipient_name",
        "description",
        "submitted_by__first_name",
        "submitted_by__last_name",
        "submitted_by__username",
    )
    date_hierarchy = "submitted_at"
    # The decision is made, and undone, only through the actions, which write the
    # date, the decider and the reason together; editing one of them here could
    # leave the reason or the date of an earlier decision under a new one.
    readonly_fields = (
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
        "decision_note",
        "signature_link",
        "signed_by",
        "treasurer_signature_date",
        "paid_at",
        "pdf_download_link",
        "pdf_generated_at",
    )
    inlines = (ExpenseReceiptInline,)
    actions = (
        "mark_approved",
        "mark_rejected",
        "reset_decision",
        "stamp_signature",
        "mark_paid",
        "clear_signature",
        "regenerate_pdf",
    )
    # The site page is the member's own; the admin change page is the reviewer's.
    view_on_site = False

    # The values the signed PDF is drawn from. Once a claim carries a signature
    # the change form shows them read-only: a regenerated PDF would otherwise put
    # the treasurer's signature under values the treasurer never saw. Removing the
    # signing first is what lets the values be corrected.
    SIGNED_CLAIM_LOCKED_FIELDS = (
        "recipient_name",
        "description",
        "amount",
        "payment_method",
        "bank_account",
    )

    def get_readonly_fields(self, request, obj=None):
        readonly = super().get_readonly_fields(request, obj)
        if obj is not None and obj.signature_id is not None:
            return (*readonly, *self.SIGNED_CLAIM_LOCKED_FIELDS)
        return readonly

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        # Write only the fields this form owns. Saving the whole instance would
        # write back the signing and PDF columns a concurrent signing or rebuild
        # changed after the change form was loaded, silently undoing it.
        changed_fields = list(form.changed_data)
        if not changed_fields:
            return
        obj.save(update_fields=changed_fields)
        # The stored PDF has to be redrawn from the new values, after the admin's
        # transaction commits so the worker cannot read the old row. The note and
        # the paid date are not on the form, so changing only them rebuilds nothing.
        if set(changed_fields) & set(RENDERED_FIELDS):
            transaction.on_commit(lambda: self._rebuild_pdf(request, obj))

    def _queue_pdf(self, claim) -> bool:
        try:
            generate_expense_pdf.delay(claim.pk)
        except Exception:
            logger.exception("Could not queue PDF generation for expense claim %s", claim.pk)
            return False
        return True

    def _rebuild_pdf(self, request, claim) -> None:
        if not self._queue_pdf(claim):
            self.message_user(
                request,
                format_lazy(_("PDF-generering kunde inte startas för {count} utlägg."), count=1),
                level=messages.WARNING,
            )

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
        if not obj.pdf_is_current:
            # A signing or an edit changed the claim after the file was built.
            return _("PDF:en är inte uppdaterad än.")
        url = _reverse_or_none("expenses:pdf", obj.pk)
        if url is None:
            return _("Ladda ned PDF")
        return format_html(
            '<a href="{}">{}</a>',
            url,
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
        cleared = failed = not_signed = paid = 0
        for claim in queryset:
            if claim.signature_id is None:
                not_signed += 1
                continue
            if claim.paid_at is not None:
                # Paid means signed; the payment date comes off first.
                paid += 1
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
        if paid:
            self.message_user(
                request,
                format_lazy(
                    _("{count} utlägg är betalda och behöll signaturen. Ta bort betalningsdatumet först."),
                    count=paid,
                ),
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

    def _ask(self, request, queryset, form, action, title, button):
        """The page between choosing an action and running it, with its form.

        It posts the same action and selection back with ``apply`` set, which is
        when the action runs. Cancelling is a plain link back to the list.
        """
        context = {
            **self.admin_site.each_context(request),
            "title": title,
            "opts": self.model._meta,
            "form": form,
            "claims": queryset,
            "action": action,
            "button": button,
            "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(request, "admin/expenses/expenseclaim/action_form.html", context)

    @admin.action(description=_("Godkänn valda utlägg"), permissions=["change"])
    def mark_approved(self, request, queryset):
        return self._decide(request, queryset, ExpenseClaim.STATUS_APPROVED)

    @admin.action(description=_("Neka valda utlägg"), permissions=["change"])
    def mark_rejected(self, request, queryset):
        return self._decide(request, queryset, ExpenseClaim.STATUS_REJECTED)

    def _decide(self, request, queryset, status: str):
        rejecting = status == ExpenseClaim.STATUS_REJECTED
        form = DecisionForm(
            request.POST if "apply" in request.POST else None,
            note_required=rejecting,
            initial={"reviewed_at": timezone.localdate()},
        )
        if not form.is_bound or not form.is_valid():
            if rejecting:
                return self._ask(request, queryset, form, "mark_rejected", _("Neka valda utlägg"), _("Neka"))
            return self._ask(request, queryset, form, "mark_approved", _("Godkänn valda utlägg"), _("Godkänn"))
        label = _("nekade") if rejecting else _("godkända")
        self._mark_reviewed(request, queryset, status, label, **form.cleaned_data)
        return None

    @admin.action(description=_("Markera valda som betalda"), permissions=["change"])
    def mark_paid(self, request, queryset):
        form = PaymentForm(
            request.POST if "apply" in request.POST else None,
            initial={"paid_at": timezone.localdate()},
        )
        if not form.is_bound or not form.is_valid():
            return self._ask(
                request, queryset, form, "mark_paid", _("Markera valda som betalda"), _("Markera som betalda")
            )
        selected = [claim.pk for claim in queryset]
        # Only a signed claim can be paid, and a payment already recorded is not
        # moved. The paid date is not on the PDF, so nothing is rebuilt.
        paid = ExpenseClaim.objects.filter(
            pk__in=selected,
            status=ExpenseClaim.STATUS_APPROVED,
            signature__isnull=False,
            paid_at__isnull=True,
        ).update(paid_at=form.cleaned_data["paid_at"])
        self.message_user(
            request,
            format_lazy(_("{count} utlägg markerade som betalda och arkiverade."), count=paid),
            level=messages.SUCCESS if paid else messages.WARNING,
        )
        if len(selected) > paid:
            self.message_user(
                request,
                format_lazy(
                    _("{count} utlägg hoppades över eftersom de inte var signerade eller redan var betalda."),
                    count=len(selected) - paid,
                ),
                level=messages.WARNING,
            )
        return None

    @admin.action(description=_("Återställ valda till Väntar"), permissions=["change"])
    def reset_decision(self, request, queryset):
        """Undo a decision so it can be made again, with its own date and reason.

        A signed claim is skipped: its PDF carries the decision, so the signing
        comes off first. The PDF is rebuilt because it prints the decision date.
        """
        reset = []
        for claim in queryset.exclude(status=ExpenseClaim.STATUS_PENDING).filter(signature__isnull=True):
            updated = (
                ExpenseClaim.objects.filter(pk=claim.pk, signature__isnull=True)
                .exclude(status=ExpenseClaim.STATUS_PENDING)
                .update(status=ExpenseClaim.STATUS_PENDING, reviewed_by=None, reviewed_at=None, decision_note="")
            )
            if updated:
                reset.append(claim.pk)
        if reset:

            def rebuild_reset() -> None:
                self._rebuild_decided(request, tuple(reset))

            transaction.on_commit(rebuild_reset)
        self.message_user(
            request,
            format_lazy(_("{count} utlägg återställda till Väntar."), count=len(reset)),
            level=messages.SUCCESS if reset else messages.WARNING,
        )
        skipped = queryset.count() - len(reset)
        if skipped:
            self.message_user(
                request,
                format_lazy(
                    _("{count} utlägg hoppades över eftersom de väntade redan eller var signerade."), count=skipped
                ),
                level=messages.WARNING,
            )

    def _mark_reviewed(self, request, queryset, status: str, label, reviewed_at, decision_note) -> None:
        """Decide the pending claims only; a decision is not overwritten silently."""
        decided = []
        for claim in queryset.filter(status=ExpenseClaim.STATUS_PENDING):
            # The update is conditional so a concurrent decision is counted as
            # skipped and only a claim this action actually decided is rebuilt.
            updated = ExpenseClaim.objects.filter(pk=claim.pk, status=ExpenseClaim.STATUS_PENDING).update(
                status=status,
                reviewed_by_id=request.user.pk,
                reviewed_at=reviewed_at,
                decision_note=decision_note,
            )
            if updated:
                decided.append(claim.pk)
        skipped = queryset.count() - len(decided)
        if decided:
            # The printed form carries the decision date, so the PDF is redrawn
            # after the decision instead of waiting for the signing run. Queued on
            # commit, because a deployment with ATOMIC_REQUESTS would otherwise
            # let a worker read the row before the decision is visible.
            def rebuild_decided() -> None:
                self._rebuild_decided(request, tuple(decided))

            transaction.on_commit(rebuild_decided)
        self.message_user(
            request,
            format_lazy(_("{count} utlägg markerade som {label}."), count=len(decided), label=label),
        )
        if skipped:
            self.message_user(
                request,
                format_lazy(
                    _(
                        "{count} utlägg hoppades över eftersom de redan hade behandlats. "
                        "Återställ dem till Väntar för att ändra beslutet."
                    ),
                    count=skipped,
                ),
                level=messages.WARNING,
            )

    def _rebuild_decided(self, request, claim_ids: tuple[int, ...]) -> None:
        failed = 0
        for claim_id in claim_ids:
            try:
                generate_expense_pdf.delay(claim_id)
            except Exception:
                logger.exception("Could not queue PDF regeneration for expense claim %s", claim_id)
                failed += 1
        if failed:
            self.message_user(
                request,
                format_lazy(_("PDF-generering kunde inte startas för {count} utlägg."), count=failed),
                level=messages.WARNING,
            )
