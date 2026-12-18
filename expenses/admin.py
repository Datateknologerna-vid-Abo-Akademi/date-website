import logging

from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.utils import unquote
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import Http404, HttpResponseRedirect
from django.template.response import TemplateResponse
from django.urls import NoReverseMatch, path, reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.functional import Promise
from django.utils.html import format_html, format_html_join
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from core.admin_base import CompactTabularInline, ModelAdmin
from core.admin_widgets import SafeAdminFileWidget

from .emails import notify_member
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
    editable fields it shows so the form also works on its own. The decision,
    the signing and the payment are not among them: the steps write those.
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
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "amount" in self.fields:
            localize_money_field(self.fields["amount"])
        if self.is_bound:
            # Which fields are editable follows the claim's stage when the form
            # is posted, not when the page was drawn. A field the page showed
            # read-only, because the claim was pending or signed then, is not in
            # the post; it keeps its stored value instead of being saved empty,
            # which would wipe a reason the board wrote in the meantime.
            for name, field in self.fields.items():
                if self.add_prefix(name) not in self.data:
                    field.disabled = True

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
        kwargs.setdefault("initial", {"reviewed_at": timezone.localdate()})
        super().__init__(*args, **kwargs)
        self.fields["decision_note"].required = note_required

    def clean_reviewed_at(self):
        return self._not_in_future(self.cleaned_data["reviewed_at"])

    def clean_decision_note(self):
        return self.cleaned_data["decision_note"].strip()


class PaymentForm(_ActionForm):
    paid_at = _date_field(_("Betald"), _("Dagen beloppet betalades ut."))

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("initial", {"paid_at": timezone.localdate()})
        super().__init__(*args, **kwargs)

    def clean_paid_at(self):
        return self._not_in_future(self.cleaned_data["paid_at"])


class Step:
    """One move of a claim to its next stage, from a button or the action menu.

    `start` is the stages the move begins from and `values` what it writes. The
    move is one update conditional on `start`, so a claim someone else moved
    after the page was drawn is reported as skipped instead of overwritten.
    `in_list` puts the button on the claim's row as well as on its own page; the
    steps that undo something are only on the claim's page, behind their
    confirmation, so no undo is one click from the list.
    """

    def __init__(self, name, button, title, start, values, done, skipped, **options):
        self.name = name
        self.button = button
        self.title = title
        self.start = start
        self.values = values
        self.done = done
        self.skipped = skipped
        self.explain = options.get("explain", "")
        self.form = options.get("form")
        self.in_list = options.get("in_list", True)
        self.style = options.get("style", "primary")
        # Whether the step changes what the PDF shows, so it is redrawn on commit.
        self.rebuild = options.get("rebuild", False)
        self.notify_member = options.get("notify_member", False)

    def make_form(self, data=None):
        return self.form(data) if self.form else None


def _decision(status):
    def values(request, data, signature):
        return {
            "status": status,
            "reviewed_by_id": request.user.pk,
            "reviewed_at": data["reviewed_at"],
            "decision_note": data["decision_note"],
        }

    return values


Claim = ExpenseClaim
STEPS = {
    step.name: step
    for step in (
        Step(
            "approve",
            _("Godkänn"),
            _("Godkänn kostnadsersättningen"),
            (Claim.STAGE_PENDING,),
            _decision(Claim.STATUS_APPROVED),
            _("{count} utlägg markerade som godkända."),
            _("{count} utlägg hoppades över eftersom de inte väntade på beslut."),
            form=DecisionForm,
            rebuild=True,
            notify_member=True,
        ),
        Step(
            "reject",
            _("Neka"),
            _("Neka kostnadsersättningen"),
            (Claim.STAGE_PENDING,),
            _decision(Claim.STATUS_REJECTED),
            _("{count} utlägg markerade som nekade."),
            _("{count} utlägg hoppades över eftersom de inte väntade på beslut."),
            form=lambda data: DecisionForm(data, note_required=True),
            style="plain",
            rebuild=True,
            notify_member=True,
        ),
        Step(
            "sign",
            _("Signera"),
            _("Stämpla skattmästarens signatur"),
            (Claim.STAGE_APPROVED,),
            lambda request, data, signature: {
                "signature_id": signature.pk,
                "signed_by_id": request.user.pk,
                "treasurer_signature_date": timezone.localdate(),
            },
            _("{count} utlägg signerade med signaturen {name}."),
            _("{count} utlägg hoppades över eftersom de inte var godkända eller redan var signerade."),
            rebuild=True,
        ),
        Step(
            "pay",
            _("Markera betald"),
            _("Markera som betald"),
            (Claim.STAGE_SIGNED,),
            lambda request, data, signature: {"paid_at": data["paid_at"]},
            _("{count} utlägg markerade som betalda och arkiverade."),
            _("{count} utlägg hoppades över eftersom de inte var signerade eller redan var betalda."),
            form=PaymentForm,
        ),
        Step(
            "reset",
            _("Återställ till Väntar"),
            _("Återställ till Väntar"),
            (Claim.STAGE_APPROVED, Claim.STAGE_REJECTED),
            lambda request, data, signature: {
                "status": Claim.STATUS_PENDING,
                "reviewed_by_id": None,
                "reviewed_at": None,
                "decision_note": "",
            },
            _("{count} utlägg återställda till Väntar."),
            _("{count} utlägg hoppades över eftersom de väntade redan eller var signerade."),
            explain=_("Beslutet, beslutsdatumet och motiveringen tas bort, så att utlägget kan behandlas på nytt."),
            in_list=False,
            style="danger",
            rebuild=True,
        ),
        Step(
            "unsign",
            _("Ta bort signaturen"),
            _("Ta bort signaturen"),
            (Claim.STAGE_SIGNED,),
            lambda request, data, signature: {
                "signature_id": None,
                "signed_by_id": None,
                "treasurer_signature_date": None,
            },
            _("{count} signeringar borttagna."),
            _("{count} utlägg hoppades över eftersom de inte var signerade eller redan var betalda."),
            explain=_("Signaturen tas bort och PDF:en ritas om utan den. Sedan kan uppgifterna rättas."),
            in_list=False,
            style="danger",
            rebuild=True,
        ),
        Step(
            "unpay",
            _("Ångra betalningen"),
            _("Ångra betalningen"),
            (Claim.STAGE_PAID,),
            lambda request, data, signature: {"paid_at": None},
            _("{count} betalningar ångrade."),
            _("{count} utlägg hoppades över eftersom de inte var betalda."),
            explain=_("Betalningsdatumet tas bort och utlägget flyttas tillbaka från arkivet."),
            in_list=False,
            style="danger",
        ),
    )
}


def _button_class(style: str) -> str:
    """A link styled as a button in either admin theme."""
    if not getattr(settings, "USE_UNFOLD", False):
        return "button"
    base = "border font-medium inline-flex items-center px-2 py-1 rounded-default text-xs whitespace-nowrap transition"
    if style == "primary":
        return f"{base} bg-primary-600 border-transparent text-white hover:bg-primary-700"
    if style == "danger":
        colour = "text-red-600 hover:bg-red-50 dark:text-red-500"
    else:
        colour = "text-font-default-light hover:bg-base-50 dark:text-font-default-dark"
    return f"{base} border-base-200 dark:border-base-700 dark:hover:bg-base-800 {colour}"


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


class _SignedDuringSave(Exception):
    """A signing landed between the change form's check and its write."""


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
    list_select_related = ("submitted_by", "reviewed_by", "signature")
    search_fields = (
        "recipient_name",
        "description",
        "submitted_by__first_name",
        "submitted_by__last_name",
        "submitted_by__username",
    )
    date_hierarchy = "submitted_at"
    # The decision, the signing and the payment are made, and undone, only through
    # the steps (the buttons and the action menu), which write each of them whole
    # and only from the stage they start from. Editing one field of them here
    # could leave the reason or date of an earlier decision under a new one.
    readonly_fields = (
        "next_steps",
        "submitted_by",
        "submitted_at",
        "status",
        "reviewed_by",
        "reviewed_at",
        "signature_link",
        "signed_by",
        "treasurer_signature_date",
        "paid_at",
        "pdf_download_link",
        "pdf_generated_at",
    )
    fields = (
        "next_steps",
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
    # The forward steps for several claims at once, such as signing everything a
    # meeting approved. The undo steps are only on a claim's own page.
    actions = ("mark_approved", "mark_rejected", "stamp_signature", "mark_paid", "regenerate_pdf")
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
        readonly = list(super().get_readonly_fields(request, obj))
        if obj is not None and obj.signature_id is not None:
            readonly += self.SIGNED_CLAIM_LOCKED_FIELDS
        if obj is not None and obj.status == ExpenseClaim.STATUS_PENDING:
            # A pending claim has no decision to explain, and the member would
            # read a reason written here as one. The decision step asks for it.
            readonly.append("decision_note")
        return readonly

    def get_form(self, request, obj=None, change=False, **kwargs):
        form = super().get_form(request, obj, change=change, **kwargs)
        if not (
            request.method == "POST"
            and obj is not None
            and obj.signature_id is not None
            and any(name in request.POST for name in self.SIGNED_CLAIM_LOCKED_FIELDS)
        ):
            return form

        # The page was drawn before the claim was signed, so it still posts the
        # values the signing locked. The form no longer has those fields and
        # would save without them, dropping the edits without a word.
        class StalePageForm(form):  # type: ignore[valid-type, misc]
            def clean(self):
                self.add_error(None, _("Kostnadsersättningen signerades medan sidan var öppen. Ladda om sidan."))
                return super().clean()

        return StalePageForm

    def changeform_view(self, request, object_id=None, form_url="", extra_context=None):
        try:
            return super().changeform_view(request, object_id, form_url, extra_context)
        except _SignedDuringSave:
            # Raised inside the admin's transaction, so nothing of the save stays.
            self.message_user(
                request,
                _("Kostnadsersättningen signerades medan sidan var öppen, så ändringarna sparades inte."),
                level=messages.ERROR,
            )
            return HttpResponseRedirect(request.get_full_path())

    def get_fields(self, request, obj=None):
        fields = super().get_fields(request, obj)
        if obj is None or not self.has_change_permission(request, obj):
            return [name for name in fields if name != "next_steps"]
        return fields

    def get_list_display(self, request):
        list_display = list(super().get_list_display(request))
        if not hasattr(request, "user") or not self.has_change_permission(request):
            return list_display
        back = request.get_full_path()

        @admin.display(description=_("Nästa steg"))
        def next_step(claim):
            return self._step_buttons(claim, back, in_list=True)

        return [*list_display, next_step]

    def get_urls(self):
        return [
            path(
                "<path:object_id>/step/<slug:step>/",
                self.admin_site.admin_view(self.step_view),
                name="expenses_expenseclaim_step",
            ),
            *super().get_urls(),
        ]

    def save_model(self, request, obj, form, change):
        if not change:
            super().save_model(request, obj, form, change)
            return
        # Write only the fields this form owns. Saving the whole instance would
        # write back the signing and PDF columns a concurrent signing or rebuild
        # changed after the change form was loaded, silently undoing it.
        changed_fields = list(form.changed_data)
        # clean() empties the account when the claim stops being a bank transfer,
        # but the form only reports the method as changed.
        if "payment_method" in changed_fields and "bank_account" not in changed_fields:
            changed_fields.append("bank_account")
        if not changed_fields:
            return
        if set(changed_fields) & set(self.SIGNED_CLAIM_LOCKED_FIELDS):
            # get_form() checked the signing when the request began. Lock the row
            # and check again, so a signing that landed since then is not written
            # over and none can land before this save commits.
            current = ExpenseClaim.objects.select_for_update().filter(pk=obj.pk)
            if current.values_list("signature_id", flat=True).first() is not None:
                raise _SignedDuringSave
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
            self._warn_unqueued(request, [claim])

    def _warn_unqueued(self, request, claims) -> None:
        # Named the way the list shows them (recipient and amount), with a link to
        # a list of just these claims: a failed claim and one whose rebuild is
        # merely waiting both show a cross, and the filtered list a step returns
        # to may no longer hold them.
        query = urlencode({"id__in": ",".join(str(claim.pk) for claim in claims), "archive": "all"})
        self.message_user(
            request,
            format_html(
                '{} <a href="{}">{}</a>',
                format_lazy(_("PDF:en kunde inte köas för {claims}."), claims="; ".join(map(str, claims))),
                f"{reverse('admin:expenses_expenseclaim_changelist')}?{query}",
                _("Visa dem och kör Generera PDF på nytt."),
            ),
            level=messages.WARNING,
        )

    def has_add_permission(self, request):
        # A claim is submitted by a member from the site; the add form could not
        # set the read-only submitted_by, so an admin-created row would fail.
        return False

    @admin.display(boolean=True, description=_("PDF"))
    def pdf_ready(self, obj):
        # Up to date, not merely built: a signing or an edit whose rebuild has
        # not run, or could not be queued, shows here as a cross.
        return obj.pdf_is_current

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

    @admin.action(description=_("Generera PDF på nytt"), permissions=["change"])
    def regenerate_pdf(self, request, queryset):
        claims = list(queryset)
        failed = [claim for claim in claims if not self._queue_pdf(claim)]
        self.message_user(
            request, format_lazy(_("PDF-generering startad för {count} utlägg."), count=len(claims) - len(failed))
        )
        if failed:
            self._warn_unqueued(request, failed)

    # On the claim's page the field also holds the undo steps, so it is not
    # called "next step" there.
    @admin.display(description=_("Åtgärder"))
    def next_steps(self, obj):
        if obj is None or obj.pk is None:
            return ""
        return self._step_buttons(obj, reverse("admin:expenses_expenseclaim_change", args=[obj.pk]), in_list=False)

    def _step_buttons(self, claim, back, in_list):
        query = urlencode({"next": back})
        buttons = [
            (
                _button_class(step.style),
                f"{reverse('admin:expenses_expenseclaim_step', args=[claim.pk, step.name])}?{query}",
                step.button,
            )
            for step in STEPS.values()
            if claim.stage in step.start and (step.in_list or not in_list)
        ]
        if not buttons:
            return "–"
        return format_html(
            '<span style="display:inline-flex;flex-wrap:wrap;gap:.5rem">{}</span>',
            format_html_join("", '<a class="{}" href="{}">{}</a>', buttons),
        )

    def step_view(self, request, object_id, step):
        """One step for one claim: its page asks for the date or a confirmation."""
        if step not in STEPS:
            raise Http404
        claim = self.get_object(request, unquote(object_id))
        if claim is None:
            raise Http404
        if not self.has_change_permission(request, claim):
            raise PermissionDenied
        back = request.GET.get("next", "")
        if not url_has_allowed_host_and_scheme(back, {request.get_host()}, require_https=request.is_secure()):
            back = reverse("admin:expenses_expenseclaim_change", args=[claim.pk])
        if request.method != "POST" and claim.stage not in STEPS[step].start:
            # The button was drawn before someone else moved the claim.
            self.message_user(request, format_lazy(STEPS[step].skipped, count=1), messages.WARNING)
            return HttpResponseRedirect(back)
        form = STEPS[step].make_form(request.POST if request.method == "POST" else None)
        if request.method == "POST" and (form is None or form.is_valid()):
            self._move(request, [claim], step, form.cleaned_data if form else {})
            return HttpResponseRedirect(back)
        return self._ask(request, [claim], STEPS[step], form, back)

    def _bulk(self, request, queryset, step, action):
        form = STEPS[step].make_form(request.POST if "apply" in request.POST else None)
        if "apply" not in request.POST or (form is not None and not form.is_valid()):
            return self._ask(request, queryset, STEPS[step], form, request.get_full_path(), action=action)
        self._move(request, queryset, step, form.cleaned_data if form else {})
        return None

    @admin.action(description=_("Godkänn valda utlägg"), permissions=["change"])
    def mark_approved(self, request, queryset):
        return self._bulk(request, queryset, "approve", "mark_approved")

    @admin.action(description=_("Neka valda utlägg"), permissions=["change"])
    def mark_rejected(self, request, queryset):
        return self._bulk(request, queryset, "reject", "mark_rejected")

    @admin.action(description=_("Stämpla skattmästarens signatur"), permissions=["change"])
    def stamp_signature(self, request, queryset):
        return self._bulk(request, queryset, "sign", "stamp_signature")

    @admin.action(description=_("Markera valda som betalda"), permissions=["change"])
    def mark_paid(self, request, queryset):
        return self._bulk(request, queryset, "pay", "mark_paid")

    def _ask(self, request, claims, step, form, back, action=None):
        """The page between choosing a step and making it.

        It posts back to where it came from with ``apply`` set: the step page
        itself, or the list with the action and the selection for a bulk step.
        """
        explain = step.explain
        if step.name == "sign":
            signature = ExpenseSignature.objects.filter(is_active=True).first()
            explain = (
                format_lazy(_("Signaturen {name} stämplas på blanketten med dagens datum."), name=signature.name)
                if signature
                else _("Ingen aktiv signatur finns. Ladda upp en under Skattmästarens signatur.")
            )
        context = {
            **self.admin_site.each_context(request),
            "title": step.title,
            "opts": self.model._meta,
            "form": form,
            "claims": claims,
            "explain": explain,
            "button": step.button,
            "danger": step.style == "danger",
            "back": back,
            "action": action,
            "action_checkbox_name": admin.helpers.ACTION_CHECKBOX_NAME,
        }
        return TemplateResponse(request, "admin/expenses/expenseclaim/action_form.html", context)

    def _move(self, request, claims, name, data) -> None:
        """Make one step on each claim that is still where the step starts.

        Every move is one conditional update and is written to the claim's
        history. A move stands even when its PDF cannot be queued: the old file
        stops matching the claim's values, so it is no longer offered for
        download, and the list's PDF column shows it as out of date until
        "Generera PDF på nytt" succeeds.
        """
        step = STEPS[name]
        claims = list(claims)
        signature = None
        if name == "sign":
            signature = ExpenseSignature.objects.filter(is_active=True).first()
            if signature is None:
                self.message_user(
                    request,
                    _("Ingen aktiv signatur finns. Ladda upp en under Skattmästarens signatur."),
                    level=messages.WARNING,
                )
                return
        values = step.values(request, data, signature)
        moved = []
        for claim in claims:
            if not ExpenseClaim.objects.filter(ExpenseClaim.in_stages(*step.start), pk=claim.pk).update(**values):
                continue
            detail = data.get("reviewed_at") or data.get("paid_at")
            detail = date_format(detail, "SHORT_DATE_FORMAT") if detail else getattr(signature, "name", "")
            self.log_change(request, claim, f"{step.title}: {detail}" if detail else str(step.title))
            moved.append(claim.pk)

        if moved and step.rebuild:

            def after_commit() -> None:
                self._rebuild_moved(request, tuple(moved), notify=step.notify_member)

            transaction.on_commit(after_commit)
        done: str | Promise = format_lazy(step.done, count=len(moved), name=getattr(signature, "name", ""))
        if moved and name == "pay":
            # A paid claim leaves the default list, which looks like it vanished.
            archive = f"{reverse('admin:expenses_expenseclaim_changelist')}?archive=paid"
            done = format_html('{} <a href="{}">{}</a>', done, archive, _("Visa arkivet"))
        self.message_user(request, done, level=messages.SUCCESS if moved else messages.WARNING)
        skipped = len(claims) - len(moved)
        if skipped:
            self.message_user(request, format_lazy(step.skipped, count=skipped), level=messages.WARNING)

    def _rebuild_moved(self, request, claim_ids: tuple[int, ...], notify: bool) -> None:
        # The printed form carries the decision and its date, so the PDF is redrawn
        # after a decision instead of waiting for the signing. Queued on commit,
        # so a worker cannot read the row before the decision is visible.
        failed = []
        for claim in ExpenseClaim.objects.filter(pk__in=claim_ids).select_related("submitted_by"):
            if not self._queue_pdf(claim):
                failed.append(claim)
            if notify:
                notify_member(request, claim)
        if failed:
            self._warn_unqueued(request, failed)
