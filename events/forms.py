import logging
import re

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _

from core.admin_base import UnfoldFormMixin
from core.admin_widgets import (
    FLATPICKR_DATETIME_INPUT_FORMATS,
    SafeAdminImageWidget,
    flatpickr_datetime_field,
    flatpickr_datetime_widget,
)
from date.functions import slugify_max
from events import models
from events.models import EVENT_TEMPLATE_CHOICES_COMMON, EVENT_TEMPLATE_CHOICES_KK, Event

logger = logging.getLogger('date')

slug_transtable = str.maketrans("åäö ", "aao_")


def _slug_base_from_title(title):
    base_slug = (title or "").lower().translate(slug_transtable)
    base_slug = re.sub("[^a-zA-Z0-9_]*", '', base_slug)
    return re.sub("__+", '_', base_slug).strip('_')


def _slug_with_suffix(base_slug, suffix):
    suffix_text = "_" + str(suffix)
    base_max_length = models.POST_SLUG_MAX_LENGTH - len(suffix_text)
    return base_slug[:base_max_length].rstrip('_') + suffix_text


def unique_event_slug(slug, title, instance=None):
    slug = (slug or "").strip()
    if slug == "":
        slug = _slug_base_from_title(title)

    slug = slugify_max(slug, max_length=models.POST_SLUG_MAX_LENGTH) or "event"
    base_slug = slug

    collisions = Event.objects.filter(slug=slug)
    if instance and instance.pk:
        collisions = collisions.exclude(pk=instance.pk)

    suffix = 1
    while collisions.exists():
        slug = _slug_with_suffix(base_slug, suffix)
        collisions = Event.objects.filter(slug=slug)
        if instance and instance.pk:
            collisions = collisions.exclude(pk=instance.pk)
        suffix += 1

    return slug


def _template_choices():
    if settings.KK_EVENT_TEMPLATES_ENABLED:
        return EVENT_TEMPLATE_CHOICES_COMMON + EVENT_TEMPLATE_CHOICES_KK
    return EVENT_TEMPLATE_CHOICES_COMMON


class ChoiceListField(forms.CharField):
    """Validate individual rows before joining them for the existing model field."""

    def to_python(self, value):
        if isinstance(value, list):
            if any(',' in option for option in value):
                raise ValidationError(_('Ett alternativ får inte innehålla kommatecken.'), code='comma_in_option')
            value = ','.join(value)
        return super().to_python(value)

    def has_changed(self, initial, data):
        if isinstance(initial, str) and isinstance(data, list):
            initial = ','.join(choice.strip() for choice in initial.split(',') if choice.strip())
        return super().has_changed(initial, data)


class EventRegistrationChoiceForm(forms.ModelForm):
    def clean_choice_list(self):
        choices = self.cleaned_data['choice_list']
        if self.instance.pk and choices == ','.join(self.instance.get_choices()):
            # The editor hides blank slots, but billing prices still use them.
            return self.instance.choice_list
        return choices


class EventCreationForm(UnfoldFormMixin, forms.ModelForm):
    user = None
    redirect_link = forms.URLField(required=False, assume_scheme="https")
    published_time = flatpickr_datetime_field(initial=now, required=False)
    event_date_start = flatpickr_datetime_field(initial=now())
    event_date_end = flatpickr_datetime_field(initial=now())
    sign_up_others = flatpickr_datetime_field(initial=now(), required=False)
    sign_up_members = flatpickr_datetime_field(initial=now(), required=False)
    sign_up_deadline = flatpickr_datetime_field(initial=now(), required=False)
    # No initial: an empty field means no window of its own, so cancelling
    # follows the entry that closes signup instead of starting at the server's
    # clock and being closed before it ever opened.
    sign_up_cancelling_deadline = flatpickr_datetime_field(required=False)
    parent: forms.ModelChoiceField = forms.ModelChoiceField(
        queryset=Event.objects.filter(event_date_end__gte=now()), required=False
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'published_time' in self.fields:
            self.fields['published_time'].help_text = _("Leave blank to keep the event hidden.")
        for field_name in ('image', 's3_image'):
            if field_name in self.fields:
                self.fields[field_name].widget = SafeAdminImageWidget()
        if 'require_registration_terms' in self.fields:
            if models.registration_terms_feature_enabled():
                self.fields['require_registration_terms'].initial = True
            else:
                self.fields.pop('require_registration_terms')
        if 'template' in self.fields:
            self.fields['template'].choices = _template_choices()

    class Meta:
        model = Event
        temp_fields = (
            'title',
            'title_shine',
            'event_date_start',
            'event_date_end',
            'content',
            'template',
            'sign_up',
            'sign_up_max_participants',
            'sign_up_others',
            'sign_up_members',
            'sign_up_deadline',
            'sign_up_cancelling',
            'sign_up_cancelling_deadline',
            'published_time',
            'sign_up_avec',
            'require_registration_terms',
            'slug',
            'members_only',
            'passcode',
            'captcha',
            'redirect_link',
            'parent',
        )
        if settings.USE_S3:  # type: ignore[misc]
            fields = temp_fields + ('s3_image', 'background_image_layout')
        else:
            fields = temp_fields + ('image', 'background_image_layout')

    def clean_slug(self):
        return unique_event_slug(
            self.cleaned_data.get('slug'),
            self.cleaned_data.get('title'),
            self.instance,
        )

    def save(self, commit=True):
        post = super().save(commit=False)

        if self.user is None:
            return None
        post.author = self.user

        if not post.sign_up:
            post.sign_up_max_participants = 0
            post.sign_up_others = None
            post.sign_up_members = None
            post.sign_up_deadline = None
            post.sign_up_cancelling = False
            post.sign_up_cancelling_deadline = None

        if commit:
            post.update_or_create(pk=post.pk)
        return post


class EventEditForm(UnfoldFormMixin, forms.ModelForm):
    user = None
    redirect_link = forms.URLField(required=False, assume_scheme="https")
    published_time = flatpickr_datetime_field(required=False)

    event_date_start = flatpickr_datetime_field(initial=now())
    event_date_end = flatpickr_datetime_field(initial=now())

    sign_up_args = {
        "widget": flatpickr_datetime_widget(),
        "input_formats": FLATPICKR_DATETIME_INPUT_FORMATS,
        "initial": now(),
        "required": False,
    }
    sign_up_others = forms.DateTimeField(**sign_up_args)
    sign_up_members = forms.DateTimeField(**sign_up_args)
    sign_up_deadline = forms.DateTimeField(**sign_up_args)
    # No initial, for the reason the creation form gives: an empty field is the
    # "follow the signup deadline" choice, and a prefilled timestamp is not.
    sign_up_cancelling_deadline = forms.DateTimeField(
        widget=flatpickr_datetime_widget(),
        input_formats=FLATPICKR_DATETIME_INPUT_FORMATS,
        required=False,
    )
    parent: forms.ModelChoiceField = forms.ModelChoiceField(queryset=Event.objects.all(), required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'published_time' in self.fields:
            self.fields['published_time'].help_text = _("Leave blank to keep the event hidden.")
        for field_name in ('image', 's3_image'):
            if field_name in self.fields:
                self.fields[field_name].widget = SafeAdminImageWidget()
        if 'require_registration_terms' in self.fields and not models.registration_terms_feature_enabled():
            self.fields.pop('require_registration_terms')
        if 'template' in self.fields:
            self.fields['template'].choices = _template_choices()
        # Keep the parent an edited event already has, even after that parent
        # has ended. Limiting the dropdown to future events alone silently
        # cleared the link on the next save, which removed the child from its
        # parent's registration list.
        try:
            if getattr(self, 'instance', None) and getattr(self.instance, 'pk', None):
                parent_filter = Q(event_date_end__gte=now())
                if self.instance.parent_id:
                    parent_filter |= Q(pk=self.instance.parent_id)
                self.fields['parent'].queryset = Event.objects.filter(parent_filter).exclude(pk=self.instance.pk)
            else:
                # creation: only future events
                self.fields['parent'].queryset = Event.objects.filter(event_date_end__gte=now())
        except KeyError:
            # "parent" field not present during form init — safe to skip
            pass

    class Meta:
        model = Event
        temp_fields = (
            'title',
            'title_shine',
            'event_date_start',
            'event_date_end',
            'content',
            'template',
            'sign_up',
            'sign_up_max_participants',
            'sign_up_others',
            'sign_up_members',
            'sign_up_deadline',
            'sign_up_cancelling',
            'sign_up_cancelling_deadline',
            'published_time',
            'sign_up_avec',
            'require_registration_terms',
            'slug',
            'members_only',
            'passcode',
            'captcha',
            'redirect_link',
            'parent',
        )
        if settings.USE_S3:  # type: ignore[misc]
            fields = temp_fields + ('s3_image', 'background_image_layout')
        else:
            fields = temp_fields + ('image', 'background_image_layout')

    def clean_slug(self):
        slug = (self.cleaned_data.get('slug') or "").strip()
        if slug == "" and self.instance and self.instance.slug:
            return self.instance.slug
        return unique_event_slug(slug, self.cleaned_data.get('title'), self.instance)

    def save(self, commit=True):
        post = super().save(commit=False)

        if self.user is None:
            return None

        post.modified_time = now()

        if not post.sign_up:
            post.sign_up_max_participants = 0
            post.sign_up_others = None
            post.sign_up_members = None
            post.sign_up_deadline = None
            post.sign_up_cancelling = False
            post.sign_up_cancelling_deadline = None

        if commit:
            post.update_or_create(pk=post.pk)
        return post


class PasscodeForm(forms.Form):
    passcode = forms.CharField()


class SignupManagementRequestForm(forms.Form):
    """Ask where to send the change and cancel link."""

    email = forms.EmailField(
        label=_('E-postadress'),
        max_length=320,
        widget=forms.EmailInput(attrs={'autocomplete': 'email'}),
    )


_KNOWN_QUESTION_TYPES = {'text', 'select', 'checkbox'}


def _stored_preferences(attendee):
    """The answers as a mapping, whatever legacy or hand-written rows hold."""
    return attendee.preferences if isinstance(attendee.preferences, dict) else {}


def _select_choices(question, initial):
    """The offered options, plus the stored answer when it is no longer one.

    An admin who renames or drops an option leaves the signups that picked it
    holding a value the select cannot show, and a select without a matching
    option submits the first choice. Saving a name change would then quietly
    move that answer, and the billing price that follows it, to another option.
    """
    choices = question.get_choices()
    if initial and initial not in choices:
        return [*choices, initial]
    return choices


def _registration_question_field(question, initial, *, required):
    if question.type == 'select':
        choices = _select_choices(question, initial)
        # An optional question needs a way to stay unanswered. Without an empty
        # choice the browser submits whichever option happens to be first, so
        # saving an unrelated change would invent an answer, and the price
        # billing reads from it.
        options = [('', '---------')] if not required else []
        options += [(choice, choice) for choice in choices]
        return forms.ChoiceField(
            label=question.name,
            choices=options,
            required=required,
            initial=initial,
        )
    if question.type == 'checkbox':
        return forms.BooleanField(label=question.name, required=required, initial=bool(initial))
    return forms.CharField(label=question.name, required=required, max_length=255, initial=initial or '')


class EventAttendeeChangeForm(forms.Form):
    """The parts of a signup its owner can change after registering.

    The address is the identity the link was sent to, and the registration terms
    were accepted at signup, so neither is asked again. A signup that brought a
    partner edits that partner's name, anonymous flag and answers here too: the
    two were registered together. The partner's address stays fixed for the same
    reason the owner's does, since it is what their own link is bound to.
    """

    def __init__(self, event, attendee, avec=None, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.event = event
        self.attendee = attendee
        self.avec = avec
        self.fields['user'] = forms.CharField(label=_('Namn'), max_length=255, initial=attendee.user)
        self.fields['anonymous'] = forms.BooleanField(label=_('Anonymt'), required=False, initial=attendee.anonymous)
        attendee_preferences = _stored_preferences(attendee)
        for question in event.get_registration_form():
            if question.type not in _KNOWN_QUESTION_TYPES:
                # The signup form skips a question without a known type, so the
                # change page must not invent an answer for one either.
                continue
            if attendee.avec_for_id and question.hide_for_avec:
                # The partner was never asked this at signup, so the page must
                # not ask for it now and overwrite the stored answer with None.
                continue
            self.fields[question.name] = _registration_question_field(
                question,
                attendee_preferences.get(str(question), ''),
                # Only the primary's answers were required at signup: every
                # question asked of a partner was optional there, so an
                # unanswered one must not block the owner from saving.
                required=question.required and not attendee.avec_for_id,
            )
        if avec is None:
            return
        self.fields['avec_user'] = forms.CharField(label=_('Namn'), max_length=255, initial=avec.user)
        self.fields['avec_anonymous'] = forms.BooleanField(label=_('Anonymt'), required=False, initial=avec.anonymous)
        avec_preferences = _stored_preferences(avec)
        for question in event.get_registration_form():
            if question.type not in _KNOWN_QUESTION_TYPES or question.hide_for_avec:
                continue
            self.fields['avec_' + question.name] = _registration_question_field(
                question, avec_preferences.get(str(question), ''), required=False
            )

    @property
    def has_avec(self):
        return 'avec_user' in self.fields
