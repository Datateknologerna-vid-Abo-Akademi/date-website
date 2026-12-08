import datetime
import logging

from dateutil.relativedelta import relativedelta
from django import forms
from django.conf import settings
from django.contrib.auth.forms import PasswordResetForm, ReadOnlyPasswordHashField
from django.core.validators import RegexValidator
from django.template import loader
from django.utils.translation import gettext_lazy as _

from core.admin_base import UnfoldFormMixin
from core.utils import send_email_task
from members.models import (
    SUB_RE_SCALE_DAY,
    SUB_RE_SCALE_MONTH,
    SUB_RE_SCALE_YEAR,
    Member,
    MembershipType,
    SubscriptionPayment,
)

logger = logging.getLogger('date')

# Restrict usernames to ASCII letters, numbers, dots, underscores, and hyphens
USERNAME_VALIDATOR = RegexValidator(
    r'^[0-9a-zA-Z._-]+$',
    _('Enter a valid username consisting only of letters, numbers, dots, underscores, and hyphens.'),
)


def apply_default_membership_initial(form):
    """Preselect the configured membership type, when the form offers it.

    Member.membership_type defaults to Gulnäbb (pk 1), so a form that offers the
    freshman type would open on it and turn every member who does not touch the
    field into a gulnäbb. Where a site sets
    MEMBERS_SIGNUP_DEFAULT_MEMBERSHIP_TYPE, the form starts on that type instead.
    Nothing happens when the setting is unset or the type is not offered.
    """
    default_name = getattr(settings, 'MEMBERS_SIGNUP_DEFAULT_MEMBERSHIP_TYPE', None)
    field = form.fields.get('membership_type')
    if not default_name or field is None:
        return
    choice = field.queryset.filter(name=default_name).order_by('pk').first()
    if choice is not None:
        field.initial = choice.pk


class MemberCreationForm(UnfoldFormMixin, forms.ModelForm):
    send_email = forms.BooleanField(required=False)
    year_of_admission = forms.IntegerField(
        initial=lambda: datetime.datetime.now().year, required=False, label=_('Inskrivningsår')
    )

    username = forms.CharField(
        max_length=20,
        validators=[USERNAME_VALIDATOR],
        label=_('Användarnamn'),
    )

    password = forms.CharField(
        widget=forms.PasswordInput(), required=True, min_length=8, error_messages={'required': 'Password is required'}
    )

    class Meta:
        model = Member
        fields = (
            'username',
            'email',
            'first_name',
            'last_name',
            'phone',
            'address',
            'zip_code',
            'city',
            'country',
            'membership_type',
            'year_of_admission',
            'archive_access_eligible',
            'password',
            'groups',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        membership_names = getattr(settings, 'MEMBERSHIP_TYPE_NAMES', None)
        if membership_names:
            self.fields['membership_type'].queryset = MembershipType.objects.filter(name__in=membership_names)
        if not getattr(settings, 'ARCHIVE_ACCESS_REQUIRES_ELIGIBILITY', False):
            self.fields.pop('archive_access_eligible', None)
        apply_default_membership_initial(self)

    def save(self, commit=True):
        member = super().save(commit=False)
        member.set_password(self.cleaned_data['password'])
        if commit:
            member.save()
            logger.debug("Saved new member: %s", member)
        return member


class AdminMemberUpdateForm(UnfoldFormMixin, forms.ModelForm):
    password = ReadOnlyPasswordHashField(
        label="Lösenord",
        help_text=(
            "Raw passwords are not stored, so there is no way to see "
            "this user's password, but you can change the password "
            "using <a href=\"../password/\">this form</a>."
        ),
    )

    # Validated in clean_username so legacy usernames that predate
    # USERNAME_VALIDATOR (e.g. containing "é") can still be saved unchanged.
    username = forms.CharField(
        max_length=20,
        label=_('Användarnamn'),
    )

    class Meta:
        model = Member
        fields = (
            'username',
            'email',
            'first_name',
            'last_name',
            'phone',
            'address',
            'zip_code',
            'city',
            'country',
            'membership_type',
            'archive_access_eligible',
            'groups',
            'github_id',
            'password',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        membership_names = getattr(settings, 'MEMBERSHIP_TYPE_NAMES', None)
        if membership_names:
            self.fields['membership_type'].queryset = MembershipType.objects.filter(name__in=membership_names)
        if not getattr(settings, 'ARCHIVE_ACCESS_REQUIRES_ELIGIBILITY', False):
            self.fields.pop('archive_access_eligible', None)

    def clean_username(self):
        username = self.cleaned_data['username']
        if not self.instance.pk or username != self.instance.username:
            USERNAME_VALIDATOR(username)
        return username

    def save(self, commit=True):
        member = super().save(commit=False)
        password = None
        if password:
            member.set_password(password)
        if commit:
            member.save()
        return member


class CustomPasswordResetForm(PasswordResetForm):
    def send_mail(
        self,
        subject_template_name,
        email_template_name,
        context,
        from_email,
        to_email,
        html_email_template_name=None,
    ):
        context.update(settings.CONTENT_VARIABLES)

        subject = loader.render_to_string(subject_template_name, context)
        # Email subject *must not* contain newlines
        subject = "".join(subject.splitlines())
        body = loader.render_to_string(email_template_name, context)

        from_email = from_email or settings.DEFAULT_FROM_EMAIL

        if html_email_template_name is not None:
            html_email = loader.render_to_string(html_email_template_name, context)
            send_email_task.delay(subject, body, from_email, [to_email], html_message=html_email)
        else:
            send_email_task.delay(subject, body, from_email, [to_email])


class SubscriptionPaymentForm(forms.ModelForm):
    class Meta:
        model = SubscriptionPayment
        fields = (
            'member',
            'subscription',
            'date_paid',
            'amount_paid',
        )

    def save(self, commit=True):
        subscription_payment = super().save(commit=False)
        if subscription_payment.subscription.does_expire:
            date_paid = subscription_payment.date_paid
            sub_duration = subscription_payment.subscription.renewal_period
            sub_duration_type = subscription_payment.subscription.renewal_scale
            delta = 0
            if sub_duration_type == SUB_RE_SCALE_DAY:
                delta = relativedelta(days=+sub_duration)
            elif sub_duration_type == SUB_RE_SCALE_MONTH:
                delta = relativedelta(months=+sub_duration)
            elif sub_duration_type == SUB_RE_SCALE_YEAR:
                delta = relativedelta(years=+sub_duration)
            subscription_payment.date_expires = date_paid + delta
            logger.debug(f"Calculated expiry date for subscription: {subscription_payment.date_expires}")
        else:
            subscription_payment.date_expires = None
        if commit:
            subscription_payment.save()
            logger.debug("SubscriptionPayment saved")
        return subscription_payment


class SignUpForm(forms.ModelForm):
    username = forms.CharField(
        max_length=20,
        validators=[USERNAME_VALIDATOR],
        help_text=_('detta fält är obligatoriskt'),
        label=_('Användarnamn'),
        widget=forms.TextInput(
            attrs={'autocomplete': 'username', 'autocapitalize': 'none', 'autocorrect': 'off', 'spellcheck': 'false'}
        ),
    )
    email = forms.EmailField(
        max_length=200,
        help_text=_('detta fält är obligatoriskt'),
        label=_('E-postadress'),
        widget=forms.EmailInput(attrs={'autocomplete': 'email', 'spellcheck': 'false'}),
    )
    password = forms.CharField(
        widget=forms.PasswordInput(attrs={'autocomplete': 'new-password'}),
        required=True,
        min_length=8,
        error_messages={'required': 'Password is required'},
        help_text=_('detta fält är obligatoriskt'),
        label=_('Lösenord'),
    )
    first_name = forms.CharField(
        max_length=100,
        required=True,
        label=_('Förnamn'),
        widget=forms.TextInput(attrs={'autocomplete': 'given-name'}),
    )
    last_name = forms.CharField(
        max_length=100,
        required=True,
        label=_('Efternamn'),
        widget=forms.TextInput(attrs={'autocomplete': 'family-name'}),
    )
    year_of_admission = forms.IntegerField(
        initial=lambda: datetime.datetime.now().year, required=False, label=_('Inskrivningsår')
    )

    # Browsers only offer autofill and the right mobile keyboard when each
    # field says what it holds. The model fields below are rendered with a
    # plain text input unless we set this here, and the settings-driven field
    # filtering means any of them may be absent.
    AUTOCOMPLETE_FIELDS = {
        'phone': ('tel', 'tel'),
        'address': ('street-address', 'text'),
        'zip_code': ('postal-code', 'text'),
        'city': ('address-level2', 'text'),
        'country': ('country-name', 'text'),
    }

    class Meta:
        model = Member
        fields = (
            'username',
            'email',
            'first_name',
            'last_name',
            'phone',
            'address',
            'zip_code',
            'city',
            'country',
            'membership_type',
            'year_of_admission',
            'password',
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        signup_fields = getattr(settings, 'MEMBERS_SIGNUP_FIELDS', None)
        if signup_fields:
            allowed_fields = set(signup_fields)
            for field_name in tuple(self.fields):
                if field_name not in allowed_fields:
                    self.fields.pop(field_name)

        membership_names = getattr(settings, 'MEMBERSHIP_TYPE_NAMES', None)
        if membership_names and 'membership_type' in self.fields:
            self.fields['membership_type'].queryset = MembershipType.objects.filter(name__in=membership_names)

        city_label = getattr(settings, 'MEMBERS_SIGNUP_CITY_LABEL', None)
        if city_label and 'city' in self.fields:
            self.fields['city'].label = city_label

        apply_default_membership_initial(self)

        for field_name, (autocomplete, input_type) in self.AUTOCOMPLETE_FIELDS.items():
            field = self.fields.get(field_name)
            if field is None:
                continue
            field.widget.attrs['autocomplete'] = autocomplete
            field.widget.input_type = input_type


class MemberEditForm(forms.ModelForm):
    first_name = forms.CharField(required=True)
    last_name = forms.CharField(required=True)

    class Meta:
        model = Member
        fields = ['first_name', 'last_name', 'phone', 'address', 'zip_code', 'city', 'country']
