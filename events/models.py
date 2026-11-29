import logging
import os
import re
from datetime import timedelta

from django import forms
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import connections, models, router
from django.db.models import JSONField, Max, Q
from django.template.defaulttags import register
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.text import slugify
from django.utils.timezone import now
from django.utils.translation import get_language
from django.utils.translation import gettext_lazy as _

from core.fields import PublicFileField
from events.images import dominant_color, process_background_image

logger = logging.getLogger('date')

POST_SLUG_MAX_LENGTH = 50
BACKGROUND_PICTURE_FIELDS = ('image', 's3_image')
LANGUAGE_CODE_PATTERN = re.compile(r"^[a-z]{2}")
EVENT_TEMPLATE_CHOICES_COMMON = (
    ("", _("Normal evenemangssida")),
    ("events/arsfest.html", _("Årsfest")),
)

EVENT_TEMPLATE_CHOICES_KK = (
    ("events/baal_detail.html", _("Baal")),
    ("events/kk100_detail.html", _("100 Baal")),
    ("events/tomtejakt.html", _("Tomtejakt")),
    ("events/wappmiddag.html", _("Wappmiddag")),
)

EVENT_TEMPLATE_CHOICES = EVENT_TEMPLATE_CHOICES_COMMON + EVENT_TEMPLATE_CHOICES_KK


def registration_terms_feature_enabled():
    return settings.REGISTRATION_TERMS_ENABLED


class EventQuerySet(models.QuerySet):
    def published(self):
        return self.filter(published_time__isnull=False, published_time__lte=now())


def upload_to(instance, filename):
    filename_base, filename_ext = os.path.splitext(filename)

    file_location = f"events/{slugify(filename_base)}{filename_ext.lower()}"
    return file_location


class BackgroundImageLayout(models.TextChoices):
    FULL = 'full', _('Fyll hela bakgrunden')
    SIDES = 'sides', _('Visa bilden på sidorna')


class Event(models.Model):  # type: ignore[django-manager-missing]
    title = models.CharField(_('Titel'), max_length=255, blank=False)
    title_shine = models.BooleanField(
        _('Glanseffekt på titeln'),
        default=False,
        # A database default keeps inserts from the previous release working
        # while blue-green deploys share the database.
        db_default=False,
        help_text=_('Visar titeln med glanseffekt på startsidan, i evenemangslistan och på evenemangssidan.'),
    )
    content = models.TextField(_('Innehåll'), blank=True)
    template = models.CharField(
        _('Mall'),
        max_length=255,
        choices=EVENT_TEMPLATE_CHOICES,
        blank=True,
    )
    event_date_start = models.DateTimeField(_('Startdatum'), default=now)
    event_date_end = models.DateTimeField(_('Slutdatum'), default=now)
    sign_up_max_participants = models.IntegerField(_('Maximal antal deltagare (0 för ingen begränsning)'), default=0)
    sign_up = models.BooleanField(_('Anmälning'), default=True)
    attendee_nr_counter = models.PositiveBigIntegerField(default=0, editable=False)
    sign_up_members = models.DateTimeField(_('Anmälan öppnas (medlemmar)'), null=True, blank=True, default=now)
    sign_up_others = models.DateTimeField(_('Anmälan öppnas (övriga)'), null=True, blank=True, default=now)
    sign_up_deadline = models.DateTimeField(_('Anmälningen stängs'), null=True, blank=True, default=now)
    sign_up_cancelling = models.BooleanField(_('Avanmälning'), default=False)
    # Null means no window of its own, so cancelling follows the entry that
    # closes signup. A timestamp default would put the server's start time in
    # every new event, and a field left alone in the admin would then close
    # cancellation the moment the switch is ticked.
    sign_up_cancelling_deadline = models.DateTimeField(_('Avanmälningen stängs'), null=True, blank=True, default=None)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    created_time = models.DateTimeField(_('Skapad'), default=now)
    published_time = models.DateTimeField(
        _('Publiceras'),
        null=True,
        blank=True,
        default=now,
        help_text=_('Lämna tomt för att dölja evenemanget. Välj en framtida tid för schemalagd publicering.'),
    )
    modified_time = models.DateTimeField(_('Modifierad'), editable=False, null=True, blank=True)
    slug = models.SlugField(_('Slug'), unique=True, allow_unicode=False, max_length=POST_SLUG_MAX_LENGTH, blank=True)
    sign_up_avec = models.BooleanField(_('Avec'), default=False)
    require_registration_terms = models.BooleanField(_('Kräv godkännande av anmälningsvillkor'), default=True)
    members_only = models.BooleanField(_('Kräv inloggning för innehåll'), default=False)
    passcode = models.CharField(_('Passcode'), max_length=255, blank=True)
    image = models.ImageField(_('Bakgrundsbild'), null=True, blank=True, upload_to=upload_to)
    s3_image = PublicFileField(verbose_name=_('Bakgrundsbild'), null=True, blank=True, upload_to=upload_to)
    background_image_layout = models.CharField(
        _('Bakgrundsbildens layout'),
        max_length=10,
        choices=BackgroundImageLayout.choices,
        default=BackgroundImageLayout.FULL,
        # Also a database default: during a blue-green deploy the previous release
        # still inserts events into the shared database without this column.
        db_default=BackgroundImageLayout.FULL,
        help_text=_(
            'Hur bakgrundsbilden visas på evenemangssidan. "Visa bilden på sidorna" visar bilden förminskad '
            'till vänster och höger om texten, och som en banderoll ovanför texten på smala skärmar.'
        ),
    )
    # Filled in from the picture on upload; the event page uses it as the page
    # background instead of plain black.
    background_image_color = models.CharField(
        _('Bakgrundsbildens huvudfärg'),
        max_length=7,
        blank=True,
        editable=False,
        default='',
        db_default='',
    )
    captcha = models.BooleanField(_('Captcha'), default=False)
    redirect_link = models.URLField(_('Redirect Link'), blank=True)
    parent = models.ForeignKey(
        'self', on_delete=models.CASCADE, null=True, blank=True, related_name='children', default=None
    )  # noqa: E501

    objects = EventQuerySet.as_manager()  # type: ignore[django-manager-missing]

    class Meta:
        verbose_name = _('evenemang')
        verbose_name_plural = _('evenemang')
        ordering = ('id',)
        indexes = [
            # Homepage/listing filters: published events by end date.
            models.Index(fields=['published_time', 'event_date_end'], name='event_pub_end_idx'),
            # Admin changelist default ordering and date hierarchy.
            models.Index(fields=['event_date_start'], name='event_date_start_idx'),
        ]

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        update_fields = kwargs.get('update_fields')
        if update_fields is None:
            self._prepare_background_picture(BACKGROUND_PICTURE_FIELDS)
        else:
            # Materialised: a generator would be used up by the check below and then
            # reach Django empty, which saves nothing.
            update_fields = kwargs['update_fields'] = {*update_fields}
            saved_pictures = [name for name in BACKGROUND_PICTURE_FIELDS if name in update_fields]
            if saved_pictures:
                self._prepare_background_picture(saved_pictures)
                update_fields.add('background_image_color')
        super().save(*args, **kwargs)

    def get_absolute_url(self):
        return reverse('events:detail', args=[self.slug])

    def _prepare_background_picture(self, saved_fields):
        """Shrink newly uploaded pictures and keep the tint matching the shown picture.

        An uncommitted FieldFile is one assigned since the last save, so pictures that
        are already stored are never reprocessed. The colour must belong to the picture
        the page shows after this save, which is `image` before `s3_image` (see
        background_image_url). A picture field left out of `saved_fields` keeps what
        the database holds, whatever the instance holds.
        """
        colours = {}
        for field_name in saved_fields:
            field_file = getattr(self, field_name)
            if field_file and not field_file._committed:
                fitted, colours[field_name] = process_background_image(field_file.file)
                if fitted is not None:
                    setattr(self, field_name, fitted)

        stored = self._stored_background_picture_names()
        after_save = {
            name: (getattr(self, name).name or '') if name in saved_fields else stored.get(name, '')
            for name in BACKGROUND_PICTURE_FIELDS
        }
        shown = next((name for name, file_name in after_save.items() if file_name), None)
        if shown is None:
            self.background_image_color = ''
        elif shown in colours:
            self.background_image_color = colours[shown]
        elif not self._state.adding and after_save[shown] != next((name for name in stored.values() if name), ''):
            # For example `image` was cleared and an older `s3_image` now shows.
            self.background_image_color = self.stored_background_picture_color(
                shown, None if shown in saved_fields else after_save[shown]
            )

    def _stored_background_picture_names(self):
        """Picture field names to stored file names, as the database holds them."""
        if self._state.adding:
            return {}
        row = type(self)._default_manager.filter(pk=self.pk).values_list(*BACKGROUND_PICTURE_FIELDS).first()
        if row is None:
            return {}
        return dict(zip(BACKGROUND_PICTURE_FIELDS, (name or '' for name in row), strict=True))

    @property
    def shown_background_picture_field(self):
        """Name of the picture field the page shows, or None: `image` before `s3_image`."""
        return next((name for name in BACKGROUND_PICTURE_FIELDS if getattr(self, name)), None)

    def stored_background_picture_color(self, field_name, file_name=None):
        """Read the dominant colour of an already stored picture, or '' if unreadable.

        `file_name` reads that stored file instead of the one the instance holds.
        """
        picture = getattr(self, field_name)
        if file_name is not None:
            field = self._meta.get_field(field_name)
            picture = field.attr_class(self, field, file_name)
        try:
            with picture.open('rb'):
                return dominant_color(picture)
        except Exception as exc:  # missing local file, S3 error, ...
            logger.warning("Could not open background image of event %s: %s", self.pk, exc)
            return ''

    @property
    def published(self):
        return self.published_time is not None and self.published_time <= now()

    @property
    def background_image_url(self):
        for field_name in ("image", "s3_image"):
            field = getattr(self, field_name, None)
            if not field:
                continue
            try:
                return field.url
            except Exception as exc:
                logger.warning(
                    "Unable to resolve %s URL for event %s (%s): %s",
                    field_name,
                    self.pk,
                    self.slug or self.title,
                    exc,
                )
        return ""

    def event_date_start_pretty(self):
        return self.event_date_start.strftime("%-d %B")

    def publish(self):
        self.published_time = now()
        self.save()

    def unpublish(self):
        self.published_time = None
        self.save()

    def update(self):
        self.modified_time = now()
        self.save()

    def get_registrations(self):
        if self.parent:
            return EventAttendees.objects.filter(event=self.parent, original_event=self).order_by('attendee_nr')
        return EventAttendees.objects.filter(event=self).order_by('attendee_nr')

    def get_manageable_registrations(self):
        """Registrations a visitor can change or cancel from this event's page.

        A parent event stores its children's signups on itself, and
        ``get_registrations()`` lists all of them, but a child signup answers
        the child's questions and belongs on the child's page. Managing it from
        the parent would show and save the wrong fields, so a parent only offers
        rows it owns: itself, or legacy rows with no origin. A child event keeps
        the filtered queryset it already has.
        """
        registrations = self.get_registrations()
        if self.parent_id:
            return registrations
        return registrations.filter(Q(original_event=self) | Q(original_event__isnull=True))

    def get_highest_attendee_nr(self):
        return EventAttendees.objects.filter(event=self).aggregate(Max('attendee_nr'))

    def reserve_attendee_nrs(self, count=1):
        if count < 1:
            raise ValueError('count must be positive')

        db_alias = self._state.db or router.db_for_write(type(self), instance=self)
        connection = connections[db_alias]
        table = connection.ops.quote_name(self._meta.db_table)
        attendee_table = connection.ops.quote_name(EventAttendees._meta.db_table)
        counter = connection.ops.quote_name('attendee_nr_counter')
        pk_column = connection.ops.quote_name(self._meta.pk.column)
        attendee_event_column = connection.ops.quote_name(EventAttendees._meta.get_field('event').column)
        attendee_nr_column = connection.ops.quote_name(EventAttendees._meta.get_field('attendee_nr').column)
        greatest = 'MAX' if connection.vendor == 'sqlite' else 'GREATEST'
        increment = count * 10
        with connection.cursor() as cursor:
            cursor.execute(
                f'''
                UPDATE {table}
                SET {counter} = (
                    {greatest}(
                        {counter},
                        COALESCE(
                            (SELECT MAX({attendee_nr_column}) FROM {attendee_table}
                             WHERE {attendee_event_column} = %s),
                            0
                        )
                    ) / 10
                ) * 10 + %s
                WHERE {pk_column} = %s
                RETURNING {counter}
                ''',  # noqa: S608
                [self.pk, increment, self.pk],
            )
            row = cursor.fetchone()
        if row is None:
            raise type(self).DoesNotExist(f'Event {self.pk} no longer exists')

        end = row[0]
        self.attendee_nr_counter = end
        return list(range(end - increment + 10, end + 1, 10))

    def cancel_event_attendance(self, user):
        if self.sign_up:
            registration = EventAttendees.objects.get(user=user, event=self)
            registration.delete()

    def registration_is_open_members(self):
        if self.sign_up_members is None:
            return False
        return now() >= self.sign_up_members and not self.registration_past_due()

    def registration_is_open_others(self):
        if self.sign_up_others is None:
            return False
        return now() >= self.sign_up_others and not self.registration_past_due()

    def registration_past_due(self):
        if self.sign_up_deadline is None:
            return False
        return now() > self.sign_up_deadline

    def registration_change_deadline(self):
        """The last moment a signup can still be changed.

        The registration deadline is the natural end, and an event that is over
        cannot be changed either, so the earlier of the two wins. A missing
        registration deadline means sign-ups never close (see
        registration_past_due); the end of the event still bounds the change.
        """
        if self.sign_up_deadline is None:
            return self.event_date_end
        return min(self.sign_up_deadline, self.event_date_end)

    def registration_cancel_deadline(self):
        """The last moment a signup can still be cancelled, or None when off.

        Cancelling is switched on per event, and its own deadline sets the
        window rather than extending the registration one: an event that orders
        catering on Wednesday has to stop accepting cancellations on Wednesday
        even when signup runs to Thursday. The end of the event bounds it, and
        an event that has no deadline of its own falls back to the change
        deadline so switching cancelling on is enough to keep it usable.
        """
        if not self.sign_up_cancelling:
            return None
        if self.sign_up_cancelling_deadline is not None:
            return min(self.sign_up_cancelling_deadline, self.event_date_end)
        return self.registration_change_deadline()

    def registration_change_is_open(self, at=None):
        at = at or now()
        return self.sign_up and at <= self.registration_change_deadline()

    def registration_cancel_is_open(self, at=None):
        at = at or now()
        deadline = self.registration_cancel_deadline()
        return self.sign_up and deadline is not None and at <= deadline

    def registration_management_deadline(self):
        """The last moment the change and cancel page has anything left to do.

        A signed management link names this moment, so a link stops working
        when neither changing nor cancelling is possible any more even if the
        mailbox is reachable long after the event.
        """
        deadlines = [self.registration_change_deadline()]
        cancel_deadline = self.registration_cancel_deadline()
        if cancel_deadline is not None:
            deadlines.append(cancel_deadline)
        return max(deadlines)

    def registration_management_is_open(self, at=None):
        return self.registration_change_is_open(at) or self.registration_cancel_is_open(at)

    def event_is_full(self):
        if self.sign_up_max_participants == 0:
            return False
        elif self.parent:
            return (
                EventAttendees.objects.filter(event=self.parent, original_event=self).count()
                >= self.sign_up_max_participants
            )  # noqa: E501
        return EventAttendees.objects.filter(event=self).count() >= self.sign_up_max_participants

    def remaining_places(self):
        if self.sign_up_max_participants == 0:
            return 0
        if self.parent:
            registrations = EventAttendees.objects.filter(event=self.parent, original_event=self).count()
        else:
            registrations = EventAttendees.objects.filter(event=self).count()
        return max(self.sign_up_max_participants - registrations, 0)

    def get_registration_form(self):
        return EventRegistrationForm.objects.filter(event=self).order_by('choice_number')

    def get_registration_form_public_info(self):
        return EventRegistrationForm.objects.filter(event=self, public_info=True)

    def make_registration_form(self, data=None):
        if self.sign_up:
            registration_questions = list(self.get_registration_form())
            fields = {
                'user': forms.CharField(label=_('Namn'), max_length=255),
                'email': forms.EmailField(label=_('Email'), validators=[self.validate_unique_email], max_length=320),  # noqa: E501
                'anonymous': forms.BooleanField(label=_('Anonymt'), required=False),
            }
            if self.slug in settings.CONTENT_VARIABLES.get('INTERNATIONAL_EVENT_SLUGS', []):
                fields['user'] = forms.CharField(label='Nimi/Namn/Name', max_length=255)
                fields['email'] = forms.EmailField(
                    label='Sähköposti/E-post/Email', validators=[self.validate_unique_email], max_length=320
                )
                fields['anonymous'] = forms.BooleanField(label='Anonyymi/Anonym/Anonymous', required=False)
            if registration_questions:
                for question in registration_questions:
                    if question.type == "select":
                        choices = question.get_choices()
                        fields[question.name] = forms.ChoiceField(
                            label=question.name,
                            # TODO this smells fishy, investigate
                            choices=list(map(list, zip(choices, choices, strict=False))),
                            required=question.required,
                        )
                    elif question.type == "checkbox":
                        fields[question.name] = forms.BooleanField(label=question.name, required=question.required)
                    elif question.type == "text":
                        fields[question.name] = forms.CharField(
                            label=question.name,
                            required=question.required,
                            max_length=255,
                        )
            if registration_terms_feature_enabled() and self.require_registration_terms:
                fields['terms_accepted'] = forms.BooleanField(
                    label=self.get_registration_terms_label(),
                    help_text=self.get_registration_terms_help_text(),
                    required=True,
                    widget=forms.CheckboxInput(attrs={'class': 'terms-checkbox'}),
                )
            if self.sign_up_avec:
                fields['avec'] = forms.BooleanField(label='Avec', required=False)
                fields['avec_user'] = forms.CharField(
                    label='Namn', max_length=255, required=False, widget=forms.TextInput(attrs={'class': "avec-field"})
                )
                fields['avec_email'] = forms.EmailField(
                    label='Email',
                    validators=[self.validate_unique_email],
                    required=False,
                    widget=forms.TextInput(attrs={'class': "avec-field"}),
                    max_length=320,
                )
                fields['avec_anonymous'] = forms.BooleanField(
                    label='Anonymt', required=False, widget=forms.CheckboxInput(attrs={'class': "avec-field"})
                )
                if registration_questions:
                    for question in registration_questions:
                        if not question.hide_for_avec:
                            if question.type == "select":
                                choices = question.get_choices()
                                fields['avec_' + question.name] = forms.ChoiceField(
                                    label=question.name,
                                    choices=list(map(list, zip(choices, choices, strict=False))),  # noqa: E501
                                    required=False,
                                    widget=forms.Select(attrs={'class': "avec-field"}),
                                )
                            elif question.type == "checkbox":
                                fields['avec_' + question.name] = forms.BooleanField(
                                    label=question.name,
                                    required=False,
                                    widget=forms.CheckboxInput(attrs={'class': "avec-field"}),
                                )
                            elif question.type == "text":
                                fields['avec_' + question.name] = forms.CharField(
                                    label=question.name,
                                    required=False,
                                    widget=forms.TextInput(attrs={'class': "avec-field"}),
                                    max_length=255,
                                )
            return type(
                'EventAttendeeForm',
                (forms.BaseForm,),
                {'base_fields': fields, 'data': data},
            )

    def get_registration_terms_label(self):
        language = LANGUAGE_CODE_PATTERN.match(get_language() or "")
        language_code = language.group(0) if language else "sv"
        registration_terms_url = reverse('staticpages:registration_terms')

        labels = {
            "en": (
                'I have read and agree to the <a href="{}" target="_blank" rel="noopener noreferrer">'
                'event registration terms</a>.'
            ),
            "sv": (
                'Jag har läst och godkänner <a href="{}" target="_blank" rel="noopener noreferrer">'
                'anmälningsvillkoren för evenemanget</a>.'
            ),
        }

        return format_html(
            labels.get(language_code, labels["sv"]),
            registration_terms_url,
        )

    def get_registration_terms_help_text(self):
        language = LANGUAGE_CODE_PATTERN.match(get_language() or "")
        language_code = language.group(0) if language else "sv"
        equality_plan_url = reverse('staticpages:equality_plan')

        help_texts = {
            "en": 'Read more: <a href="{}" target="_blank" rel="noopener noreferrer">Equality plan</a>',
            "sv": 'Läs också: <a href="{}" target="_blank" rel="noopener noreferrer">Jämlikhetsplan</a>',
        }

        return format_html(help_texts.get(language_code, help_texts["sv"]), equality_plan_url)

    @register.filter
    def show_attendee_list(self):
        return self.event_date_end > now() + timedelta(-1)

    @register.filter
    def show_attendee_tab(self):
        """Whether the Anmälda tab has anything to offer on an event page.

        The tab is dropped when the list is not shown for the event, and when the
        event neither takes sign-ups nor holds registrations, because the list
        would stay empty. An event with sign-ups off and no registrations
        therefore shows no registration tabs at all.
        """
        if not self.show_attendee_list():
            return False
        return self.sign_up or self.get_registrations().exists()

    def validate_unique_email(self, email):
        # Indexed existence check instead of scanning every attendee row on
        # each signup (the unique_together constraint on (event, email) is the
        # real guard; races surface as IntegrityError in _create_attendee).
        registrations = self.get_registrations()
        if registrations.filter(email=email).exists():
            logger.debug("SAME EMAIL")
            raise ValidationError(_("Det finns redan någon anmäld med denna email"))

    def get_sign_up_max_participants(self):
        if self.sign_up_max_participants == 0:
            return "Ingen Begränsning"
        return self.sign_up_max_participants

    def exclude_indexing(self):
        # Adjust this to change the grace period
        grace_period = timedelta(days=7)
        return self.event_date_end + grace_period < now()

    def in_past_event_list(self):
        today = timezone.now()
        past_events = Event.objects.published().filter(event_date_end__lte=today).order_by('-event_date_end')[:5]
        logger.debug(past_events)
        logger.debug(self)
        return self in past_events


class EventRegistrationForm(models.Model):  # type: ignore[django-manager-missing]
    RESERVED_NAMES = {
        'anonymous',
        'avec',
        'avec_anonymous',
        'avec_email',
        'avec_user',
        'email',
        'signup_action',
        'terms_accepted',
        'user',
    }

    event = models.ForeignKey(Event, verbose_name='Event', on_delete=models.CASCADE)
    choice_number = models.PositiveSmallIntegerField(_('#'), blank=True, default=0)
    name = models.CharField(_('Namn'), max_length=255, blank=True)
    type = models.CharField(  # noqa: DJ001
        _('Typ'),
        choices=(("text", "Text"), ("select", "Multiple choice"), ("checkbox", "Kryssryta")),
        blank=True,
        max_length=255,
        null=True,
    )
    required = models.BooleanField(_('Krävd'), default=False)
    public_info = models.BooleanField(_('Öppen info'), default=False)
    choice_list = models.CharField(_('Alternativ'), max_length=255, blank=True)
    hide_for_avec = models.BooleanField(_('Göm för avec'), default=False)

    class Meta:
        verbose_name = _('Anmälningsfält')
        verbose_name_plural = _('Anmälningsfält')
        ordering = ['choice_number']

    def __str__(self):
        return str(self.name)

    def get_inline_title(self):
        # The collapsed block on the event page is the field name.
        return str(self.name) or f'#{self.choice_number}'

    def get_choices(self):
        return [choice.strip() for choice in str(self.choice_list).split(',') if choice.strip()]

    def clean(self):
        super().clean()
        stored = None
        if self.pk:
            stored = EventRegistrationForm.objects.filter(pk=self.pk).values('name', 'type', 'choice_list').first()
            if stored and all(stored[field] == getattr(self, field) for field in stored):
                return

        name = self.name.strip()
        if not name:
            raise ValidationError({'name': _('Ange ett namn för anmälningsfältet.')})
        if name in self.RESERVED_NAMES or name.startswith('avec_'):
            raise ValidationError({'name': _('Detta namn används redan av anmälningsformuläret.')})
        self.name = name
        if self.type == 'select':
            choices = self.get_choices()
            if not choices:
                raise ValidationError({'choice_list': _('Ange minst ett alternativ.')})
            if len(set(choices)) != len(choices):
                raise ValidationError({'choice_list': _('Alternativen måste vara unika.')})
            if not stored or self.choice_list != stored['choice_list']:
                self.choice_list = ','.join(choices)
        else:
            self.choice_list = ''

    def save(self, *args, **kwargs):  # noqa: DJ012
        # Only set choice_number if it's the default value (0).
        if self.choice_number == 0:
            # Get the current maximum choice_number for the related event.
            max_choice_number = EventRegistrationForm.objects.filter(event=self.event).aggregate(Max('choice_number'))[
                'choice_number__max'
            ]

            if max_choice_number is None:
                # If there are no records, start from 10.
                self.choice_number = 10
            else:
                # Increment the max choice_number by 10.
                self.choice_number = max_choice_number + 10

        super().save(*args, **kwargs)


class EventAttendees(models.Model):  # type: ignore[django-manager-missing]
    event = models.ForeignKey(Event, verbose_name='Event', on_delete=models.CASCADE)
    attendee_nr = models.PositiveBigIntegerField(_('#'), blank=True)
    user = models.CharField(_('Namn'), blank=False, max_length=255)
    email = models.EmailField(  # noqa: DJ001
        _('E-postadress'), blank=False, null=True, unique=False
    )
    preferences = JSONField(_('Svar'), default=list, blank=True)
    anonymous = models.BooleanField(_('Anonymt'), default=False)
    time_registered = models.DateTimeField(_('Registrerad'))
    avec_for = models.ForeignKey("self", verbose_name=_('Avec till'), null=True, blank=True, on_delete=models.CASCADE)
    original_event = models.ForeignKey(
        Event,
        verbose_name=_('Ursprungligt evenemang'),
        related_name='original_event',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
    )  # noqa: E501

    class Meta:
        verbose_name = _('deltagare')
        verbose_name_plural = _('deltagare')
        ordering = ['attendee_nr']
        unique_together = ('event', 'email')
        constraints = [
            models.UniqueConstraint(
                fields=('event', 'attendee_nr'),
                name='unique_attendee_nr_per_event',
            ),
        ]
        indexes = [
            # Admin changelist ordering, date hierarchy and time_registered filter.
            models.Index(fields=['time_registered'], name='attendee_time_registered_idx'),
        ]

    def __str__(self):
        return str(self.user)

    def get_inline_title(self):
        # The collapsed attendee block has to identify the person at a glance:
        # name, email, and a marker for an anonymous signup.
        parts = [str(self.user or '-')]
        if self.email:
            parts.append(self.email)
        title = ' · '.join(parts)
        if self.anonymous:
            title = f'{title} (anonym)'
        return title

    @register.filter
    def get_preference(self, key):
        return self.preferences.get(str(key), "")

    def clean(self):
        super().clean()
        if not self.avec_for_id:
            return
        if self.pk and self.avec_for_id == self.pk:
            raise ValidationError({'avec_for': _('En deltagare kan inte vara sin egen avec.')})
        if self.event_id and self.avec_for.event_id != self.event_id:
            raise ValidationError({'avec_for': _('Avec-deltagaren måste höra till samma evenemang.')})
        if self.avec_for.original_event_id != self.original_event_id:
            # Child events share the parent's attendee rows, so the storage
            # event cannot tell two children apart. A partner from a sibling
            # event would be edited with the wrong questions and cancelled
            # along with a signup of another event.
            raise ValidationError({'avec_for': _('Avec-deltagaren måste höra till samma evenemang.')})

    def save(self, *args, **kwargs):  # noqa: DJ012
        if self.attendee_nr is None:
            self.attendee_nr = self.event.reserve_attendee_nrs()[0]
        if self.time_registered is None:
            self.time_registered = now()
        if isinstance(self.preferences, list):
            self.preferences = {}
        super().save(*args, **kwargs)
