import importlib
import logging
import re
import tempfile
import threading
import time
from datetime import UTC, datetime, timedelta
from io import BytesIO, StringIO
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import MagicMock, PropertyMock, patch

import pillow_heif
from django import forms
from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.contrib.sessions.models import Session
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import QuerySet
from django.forms.models import inlineformset_factory
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.client import RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.formats import date_format
from django.utils.translation import gettext
from django_ckeditor_5.widgets import CKEditor5Widget
from PIL import ExifTags, Image, ImageCms

from billing.models import EventInvoice
from events.admin import EventAttendeesFormInline, EventRegistrationFormSet
from events.forms import ChoiceListField, EventCreationForm, EventEditForm
from events.images import dominant_color, process_background_image
from events.models import BackgroundImageLayout, Event, EventAttendees, EventRegistrationForm
from events.registration import EventSignupError, register_event_signup, update_event_registration
from events.routing import websocket_urlpatterns
from events.signup_management import (
    MANAGE_REQUEST_EMAIL_LIMIT,
    MANAGE_REQUEST_SESSION_LIMIT,
    get_avec_for,
    make_manage_token,
    read_manage_token,
)
from events.tasks import send_signup_management_email
from events.websocket_utils import ws_data, ws_send
from events.widgets import ChoiceListWidget, EventAnswersWidget
from members.models import ORDINARY_MEMBER, Member, MembershipType, Subscription, SubscriptionPayment
from news.models import Category, Post
from staticpages.models import StaticPage, StaticPageNav, StaticUrl

logger = logging.getLogger('date')


class EventTestCase(TestCase):
    def setUp(self):
        self.member = Member.objects.create_user(
            username="testuser",
            password="test",
            email="testuser@example.com",
            first_name="Test",
            last_name="User",
            phone="123456789",
            address="123 Test Street",
            zip_code="00000",
            city="Test City",
            country="Finland",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
            is_superuser=False,
            is_active=True,
        )

        subscription = Subscription.objects.create(
            name="Basic Subscription", does_expire=True, renewal_scale="year", renewal_period=1, price=100.00
        )

        self.subpay = SubscriptionPayment.objects.create(
            member=self.member,
            subscription=subscription,
            date_paid=timezone.now() - timezone.timedelta(days=1),
            date_expires=timezone.now() + timezone.timedelta(days=365),
            amount_paid=100.00,
        )

        self.event = Event.objects.create(
            title='Test event',
            slug='test',
            author_id=self.member.id,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=(timezone.now() + timezone.timedelta(days=7)),
        )
        self.content = {'user': 'person', 'email': 'person@test.com', 'terms_accepted': 'on'}
        self.assertIsNotNone(self.event)
        self.assertTrue(self.event.published)

    def test_attending_event(self):
        c = Client()
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertEqual(response.redirect_chain[0][1], 302)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.event.get_registrations().count(), 1)

    def test_duplicate_attendance(self):
        self.assertEqual(self.event.get_registrations().count(), 0)
        c = Client()
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertEqual(response.redirect_chain[0][1], 302)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.event.get_registrations().count(), 1)
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        # Expect bad request status 400 since duplicate attendance not allowed
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event.get_registrations().count(), 1)

    def test_unpublished_event(self):
        self.event.unpublish()
        self.assertEqual(self.event.get_registrations().count(), 0)
        c = Client()
        response = c.post(
            reverse('events:detail', args=[self.event.slug]),
            {'user': 'person', 'email': 'person@test.com', 'terms_accepted': 'on'},
            follow=True,
        )
        self.assertEqual(response.redirect_chain[0][1], 302)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.event.get_registrations().count(), 1)

    def test_form_validation(self):
        self.assertEqual(self.event.get_registrations().count(), 0)
        c = Client()
        self.content['email'] = 'no-email-provided'
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event.get_registrations().count(), 0)

    def test_member_registration(self):
        self.event.sign_up_members = timezone.now()
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=5)
        self.event.save()
        self.assertIsNotNone(self.event)
        c = Client()
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.event.get_registrations().count(), 0)

    def test_member_registration_with_subscription(self):
        self.event.sign_up_members = timezone.now() - timezone.timedelta(days=1)
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=1)
        self.event.save()
        c = Client()
        c.login(username=self.member.username, password='test')
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertIsNotNone(self.event.sign_up_members)
        self.assertEqual(response.status_code, 200)

        self.event.sign_up_members = timezone.now() + timezone.timedelta(days=1)
        self.event.save()
        self.content['email'] = 'person2@test.com'
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertEqual(response.status_code, 403)

    def test_get_event_feed(self):
        c = Client()
        response = c.get(reverse('events:feed'))
        self.assertEqual(response.status_code, 200)

    def test_get_event_detail(self):
        c = Client()
        response = c.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(response.status_code, 200)
        response = c.get(reverse('events:detail', args=['no-such-event']))
        self.assertEqual(response.status_code, 404)

    def test_scheduled_event_is_hidden_until_publish_time(self):
        self.event.published_time = timezone.now() + timezone.timedelta(days=1)
        self.event.save()

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse('events:index'))
        self.assertNotIn(self.event, list(response.context["event_list"]))
        self.assertNotIn(self.event, list(response.context["past_events"]))

    def test_past_publish_time_makes_event_public(self):
        self.event.published_time = timezone.now() - timezone.timedelta(minutes=1)
        self.event.save()

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(response.status_code, 200)

        response = self.client.get(reverse('events:index'))
        self.assertIn(self.event, list(response.context["past_events"]))

    def test_event_detail_shows_closed_registration_message_after_deadline(self):
        self.event.sign_up_members = timezone.now() - timezone.timedelta(days=2)
        self.event.sign_up_others = timezone.now() - timezone.timedelta(days=1)
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.save()

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["registration_closed"])
        self.assertContains(response, "Anmälningstiden gick ut")
        self.assertNotContains(response, "Anmälan öppnas")

    def test_event_detail_uses_public_opening_for_authenticated_user_without_subscription(self):
        inactive_member = Member.objects.create_user(
            username="inactive-user",
            password="test",
            email="inactive@example.com",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
        )
        self.event.sign_up_members = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=2)
        self.event.sign_up_deadline = timezone.now() + timezone.timedelta(days=3)
        self.event.save()
        self.client.login(username=inactive_member.username, password='test')

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_register_now"])
        self.assertEqual(response.context["next_signup_time"], self.event.sign_up_others)
        self.assertContains(response, date_format(timezone.localtime(self.event.sign_up_others), "j.n H:i"))
        self.assertNotContains(response, 'name="user"', html=False)
        self.assertNotContains(response, 'name="email"', html=False)

    def test_event_detail_falls_back_to_public_opening_when_member_opening_is_missing(self):
        self.event.sign_up_members = None
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=2)
        self.event.sign_up_deadline = timezone.now() + timezone.timedelta(days=3)
        self.event.save()
        self.client.login(username=self.member.username, password='test')

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["can_register_now"])
        self.assertEqual(response.context["next_signup_time"], self.event.sign_up_others)
        self.assertContains(response, date_format(timezone.localtime(self.event.sign_up_others), "j.n H:i"))

    def test_members_only_event_redirects_anonymous_user_to_login(self):
        self.event.members_only = True
        self.event.save()

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('members:login'), response.headers['Location'])

    def test_members_only_event_allows_authenticated_user(self):
        self.event.members_only = True
        self.event.save()
        self.client.login(username=self.member.username, password='test')

        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(response.status_code, 200)

    def test_members_only_event_signup_redirects_anonymous_user_to_login(self):
        self.event.members_only = True
        self.event.save()

        response = self.client.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('members:login'), response.headers['Location'])

    def test_get_events_index(self):
        c = Client()
        response = c.get(reverse('events:index'))
        self.assertEqual(response.status_code, 200)

    def test_past_deadline(self):
        self.event.sign_up_deadline = timezone.now()
        self.event.save()
        self.assertIsNotNone(self.event)
        c = Client()
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.event.get_registrations().count(), 0)

    def test_event_detail_view_with_and_without_passcode(self):
        self.event.passcode = 'secret'
        self.event.save()
        c = Client()
        wrong, right = {'passcode': 'wrong'}, {'passcode': 'secret'}
        incorrect = c.post(reverse('events:detail', args=[self.event.slug]), wrong)
        self.assertEqual(incorrect.status_code, 401)
        correct = c.post(reverse('events:detail', args=[self.event.slug]), right)
        self.assertEqual(correct.status_code, 200)
        self.assertNotContains(correct, "invalid passcode")

    def test_passcode_unlock_is_scoped_per_event(self):
        self.event.passcode = 'secret'
        self.event.save()
        other_event = Event.objects.create(
            title='Other secret event',
            slug='other-secret-event',
            author_id=self.member.id,
            sign_up_deadline=(timezone.now() + timezone.timedelta(days=7)),
            passcode='secret',
        )
        c = Client()

        unlocked = c.post(reverse('events:detail', args=[self.event.slug]), {'passcode': 'secret'})
        self.assertEqual(unlocked.status_code, 200)

        other_response = c.get(reverse('events:detail', args=[other_event.slug]))
        self.assertTemplateUsed(other_response, "events/event_passcode.html")

    def test_sign_up_members_before_sign_up_open(self):
        self.event.sign_up_members = timezone.now() + timezone.timedelta(days=1)
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=1)
        self.event.save()
        c = Client()
        c.login(username=self.member.username, password='test')
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.assertEqual(response.status_code, 403)

    def test_sign_up_members_without_subscription(self):
        self.event.sign_up_members = timezone.now() - timezone.timedelta(days=1)
        self.event.sign_up_others = timezone.now() + timezone.timedelta(days=1)
        self.event.save()
        self.subpay.delete()
        c = Client()
        c.login(username=self.member.username, password='test')
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertEqual(response.status_code, 403)

    def test_avec_data_posting(self):
        self.event.sign_up_avec = True
        self.event.save()
        c = Client()
        avec_data = {'avec': 'on', 'avec_user': 'Avec Person', 'avec_email': 'avec@test.com'}
        self.content.update(avec_data)
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content, follow=True)
        self.assertEqual(response.status_code, 200)
        person_registration = self.event.get_registrations().first()
        self.assertEqual(person_registration.user, 'person')
        self.assertEqual(person_registration.email, 'person@test.com')
        avec_registration = self.event.get_registrations().last()
        self.assertIsNotNone(avec_registration)
        self.assertEqual(avec_registration.user, 'Avec Person')
        self.assertEqual(avec_registration.email, 'avec@test.com')

    def test_redirect_link(self):
        self.event.redirect_link = 'https://www.google.com'
        self.event.save()
        c = Client()
        response = c.get(reverse('events:detail', args=[self.event.slug]))
        logger.debug(response.status_code)
        logger.debug(response.content)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['Location'], 'https://www.google.com')

    def test_biologica_vii_signup_redirects_to_attendee_fragment(self):
        biologica_event = Event.objects.create(
            title='Biologica VII',
            slug='biologica-vii',
            author_id=self.member.id,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=(timezone.now() + timezone.timedelta(days=7)),
        )
        c = Client()
        response = c.post(reverse('events:detail', args=[biologica_event.slug]), self.content)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers['Location'].endswith('#/attendee-list'))

    def test_arsfest_2026_invalid_signup_uses_arsfest_template(self):
        arsfest_2026 = Event.objects.create(
            title='Årsfest 2026',
            slug='arsfest-2026',
            author_id=self.member.id,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=(timezone.now() + timezone.timedelta(days=7)),
        )
        c = Client()
        invalid_content = {'user': 'person', 'email': 'invalid-email'}
        response = c.post(reverse('events:detail', args=[arsfest_2026.slug]), invalid_content)
        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, 'events/arsfest.html')

    def test_anonymous_attendance(self):
        c = Client()
        self.content['anonymous'] = 'on'
        c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        details = c.get(reverse('events:detail', args=[self.event.slug]))
        self.assertEqual(self.event.get_registrations().last().anonymous, True)
        with translation.override(details.wsgi_request.LANGUAGE_CODE):
            anonymous_label = gettext("Anonymt")
        self.assertContains(details, f"<i>{anonymous_label}</i>", count=1)

    def test_custom_fields(self):
        EventRegistrationForm(
            event=self.event, choice_number=1, name='field1', type='text', required=False, public_info=True
        ).save()
        EventRegistrationForm(
            event=self.event,
            choice_number=2,
            name='field2',
            type='select',
            required=False,
            public_info=True,
            choice_list='choice 1,choice 2,choice 3',
        ).save()
        EventRegistrationForm(
            event=self.event, choice_number=3, name='field3', type='checkbox', required=False, public_info=True
        ).save()

        c = Client()
        response = c.get(reverse('events:detail', args=[self.event.slug]))
        self.assertNotContains(response, 'Test value')
        self.assertContains(response, 'choice 2', count=2)
        self.assertNotContains(response, '<td>True</td>')

        choices = {'field1': 'Test value', 'field2': 'choice 2', 'field3': 'on'}
        self.content.update(choices)
        c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        response = c.get(reverse('events:detail', args=[self.event.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Test value', count=1)
        self.assertContains(response, 'choice 2', count=3)
        self.assertContains(response, '<td>True</td>', count=1)

    def test_max_participants(self):
        # Parent/standalone events have no hard cap: once full they keep accepting
        # signups as reserve-list overflow (see EventCapacityTests for the child-event
        # hard-block case).
        self.event.sign_up_max_participants = 1
        self.event.save()
        c = Client()

        c.post(reverse('events:detail', args=[self.event.slug]), self.content)
        self.content['email'] = 'person2@test.com'
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.event.get_registrations().count(), 2)

    def test_avec_signup_saves_custom_field_preferences_for_both_attendees(self):
        self.event.sign_up_avec = True
        self.event.sign_up_others = timezone.now() - timezone.timedelta(hours=1)
        self.event.save()

        EventRegistrationForm.objects.create(
            event=self.event,
            choice_number=1,
            name='meal',
            type='text',
            required=False,
        )
        c = Client()
        response = c.post(
            reverse('events:detail', args=[self.event.slug]),
            {
                'user': 'Primary',
                'email': 'primary@test.com',
                'terms_accepted': 'on',
                'meal': 'fish',
                'avec': 'on',
                'avec_user': 'Guest',
                'avec_email': 'guest@test.com',
                'avec_meal': 'veg',
            },
            follow=True,
        )

        self.assertEqual(response.status_code, 200)
        primary = self.event.get_registrations().get(email='primary@test.com')
        guest = self.event.get_registrations().get(email='guest@test.com')
        self.assertEqual(primary.preferences.get('meal'), 'fish')
        self.assertEqual(guest.preferences.get('meal'), 'veg')

    def test_avec_requires_name_and_email_when_selected(self):
        self.event.sign_up_avec = True
        self.event.save()
        c = Client()
        self.content.update({'avec': 'on'})

        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event.get_registrations().count(), 0)

    @patch('events.views.validate_captcha')
    @override_settings(CAPTCHA_SITE_KEY='test', TURNSTILE_SECRET_KEY='test')
    def test_captcha(self, mock_validate_captcha):
        mock_validate_captcha.return_value = False
        self.event.captcha = True
        self.event.save()

        c = Client()
        response = c.post(reverse('events:detail', args=[self.event.slug]), self.content)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event.get_registrations().count(), 0)

        mock_validate_captcha.return_value = True
        content = {
            'user': 'person',
            'email': 'person@test.com',
            'terms_accepted': 'on',
            'cf-turnstile-response': 'test',
        }
        response = c.post(reverse('events:detail', args=[self.event.slug]), content, follow=True)
        mock_validate_captcha.assert_called()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.event.get_registrations().count(), 1)

    def test_signup_requires_terms_acceptance_by_default(self):
        content = {'user': 'person', 'email': 'person@test.com'}

        response = self.client.post(reverse('events:detail', args=[self.event.slug]), content)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.event.get_registrations().count(), 0)

    def test_signup_allows_disabling_terms_checkbox_per_event(self):
        self.event.require_registration_terms = False
        self.event.save()
        content = {'user': 'person', 'email': 'person@test.com'}

        response = self.client.post(reverse('events:detail', args=[self.event.slug]), content, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.event.get_registrations().count(), 1)

    @override_settings(TEST=False)
    @patch('events.views.ws_send')
    def test_websocket_notification_runs_after_signup_commit(self, mock_ws_send):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(reverse('events:detail', args=[self.event.slug]), self.content)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.event.get_registrations().count(), 1)
        mock_ws_send.assert_not_called()
        self.assertEqual(len(callbacks), 1)

        callbacks[0]()

        mock_ws_send.assert_called_once()

    @override_settings(EXPERIMENTAL_FEATURES=['event_billing'], TEST=True)
    @patch('billing.handlers.handle_event_billing')
    def test_billing_runs_after_signup_commit(self, mock_handle_event_billing):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            response = self.client.post(reverse('events:detail', args=[self.event.slug]), self.content)

        self.assertEqual(response.status_code, 302)
        mock_handle_event_billing.assert_not_called()
        self.assertEqual(len(callbacks), 1)

        callbacks[0]()

        attendee = self.event.get_registrations().get()
        mock_handle_event_billing.assert_called_once_with(attendee)


class EventIndexingTests(TestCase):
    """Event pages stop being indexed a grace period after they end.

    The detail template emits ``<meta name="robots" content="noindex">`` when the
    event ended more than seven days ago, except for the five newest past events,
    which stay indexed because visitors still reach them from the past events list.
    """

    GRACE_PERIOD = timedelta(days=7)

    def setUp(self):
        self.now = timezone.now()
        self.author = Member.objects.create_user(username="indexing-author", email="indexing@example.com")
        self.published_time = self.now - timedelta(days=30)

    def _create_event(self, slug, *, ended):
        """Create a published event that ended ``ended`` before the test started."""
        event_date_end = self.now - ended
        return Event.objects.create(
            title=slug,
            slug=slug,
            author=self.author,
            event_date_start=event_date_end - timedelta(days=1),
            event_date_end=event_date_end,
            published_time=self.published_time,
        )

    def _fill_past_events_list(self, *, ended):
        """Create five events newer than ``ended`` so a target event drops off the list."""
        for index in range(5):
            self._create_event(f"newer-past-event-{index}", ended=ended - timedelta(hours=index + 1))

    def _detail_response(self, event):
        response = self.client.get(reverse('events:detail', args=[event.slug]))
        self.assertEqual(response.status_code, 200)
        return response

    def test_event_inside_grace_period_stays_indexed(self):
        # Five newer events push this one off the past events list, so only the
        # grace period keeps its page indexable.
        event = self._create_event("recent-past-event", ended=timedelta(days=6))
        self._fill_past_events_list(ended=timedelta(days=6))

        self.assertFalse(event.exclude_indexing())
        self.assertFalse(event.in_past_event_list())
        self.assertNotContains(self._detail_response(event), 'name="robots"')

    def test_event_after_grace_period_is_not_indexed(self):
        event = self._create_event("old-event", ended=timedelta(days=30))
        self._fill_past_events_list(ended=timedelta(days=30))

        self.assertTrue(event.exclude_indexing())
        self.assertFalse(event.in_past_event_list())
        self.assertContains(self._detail_response(event), '<meta name="robots" content="noindex">')

    def test_grace_period_boundary(self):
        inside = self._create_event("ended-inside-grace", ended=self.GRACE_PERIOD - timedelta(minutes=1))
        outside = self._create_event("ended-outside-grace", ended=self.GRACE_PERIOD + timedelta(minutes=1))

        self.assertFalse(inside.exclude_indexing())
        self.assertTrue(outside.exclude_indexing())

    def test_event_in_past_events_list_stays_indexed(self):
        event = self._create_event("past-event-in-list", ended=timedelta(days=30))

        self.assertTrue(event.exclude_indexing())
        self.assertTrue(event.in_past_event_list())
        self.assertNotContains(self._detail_response(event), 'name="robots"')

    def test_past_event_list_holds_the_five_newest_events(self):
        events = [self._create_event(f"past-event-{days}", ended=timedelta(days=days)) for days in range(8, 14)]

        self.assertEqual([event.in_past_event_list() for event in events], [True] * 5 + [False])
        self.assertTrue(all(event.exclude_indexing() for event in events))

    def test_unpublished_event_is_not_in_the_past_events_list(self):
        event = self._create_event("unpublished-past-event", ended=timedelta(days=1))
        event.unpublish()

        self.assertFalse(event.in_past_event_list())
        self.assertFalse(event.exclude_indexing())


class EventsUpcomingApiTests(TestCase):
    def setUp(self):
        self.author = Member.objects.create_user(username="api-test-author")
        self.event = Event.objects.create(
            title='Perftest',
            slug='perftest-api',
            author=self.author,
            event_date_start=timezone.now() + timezone.timedelta(days=1),
            event_date_end=timezone.now() + timezone.timedelta(days=1, hours=2),
        )

    def test_returns_published_upcoming_event(self):
        c = Client()
        response = c.get(reverse('api:events:upcoming'))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["events"]), 1)
        entry = payload["events"][0]
        self.assertEqual(entry["slug"], self.event.slug)
        self.assertEqual(entry["title"], self.event.title)
        self.assertEqual(entry["event_date_start"], self.event.event_date_start.isoformat())
        self.assertEqual(entry["event_date_end"], self.event.event_date_end.isoformat())
        self.assertEqual(entry["content"], self.event.content)
        self.assertEqual(entry["redirect_link"], self.event.redirect_link)
        self.assertTrue(entry["url"].endswith(reverse('events:detail', args=[self.event.slug])))

    def test_does_not_require_authentication(self):
        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry["slug"] for entry in response.json()["events"]], [self.event.slug])

    def test_excludes_unpublished_event(self):
        self.event.published_time = None
        self.event.save()

        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(response.json()["events"], [])

    def test_excludes_past_event(self):
        self.event.event_date_start = timezone.now() - timezone.timedelta(days=2)
        self.event.event_date_end = timezone.now() - timezone.timedelta(days=1)
        self.event.save()

        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(response.json()["events"], [])

    def test_excludes_members_only_event(self):
        self.event.members_only = True
        self.event.save()

        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(response.json()["events"], [])

    def test_excludes_passcode_protected_event(self):
        self.event.passcode = 'secret'
        self.event.save()

        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(response.json()["events"], [])

    def test_sets_public_cache_control_with_vary_cookie(self):
        response = self.client.get(reverse('api:events:upcoming'))

        self.assertIn('max-age=60', response.headers['Cache-Control'])
        self.assertIn('public', response.headers['Cache-Control'])
        self.assertIn('Cookie', response.headers['Vary'])

    def test_lang_parameter_overrides_cookie_language(self):
        self.event.title_en = 'English title'
        self.event.title_sv = 'Svensk titel'
        self.event.save()

        response = self.client.get(reverse('api:events:upcoming'), {'lang': 'en'})

        self.assertEqual(response.json()["events"][0]["title"], 'English title')

    def test_unknown_lang_parameter_is_ignored(self):
        response = self.client.get(reverse('api:events:upcoming'), {'lang': 'not-a-real-language'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["events"][0]["title"], self.event.title)

    def test_head_request_is_allowed(self):
        response = self.client.head(reverse('api:events:upcoming'))

        self.assertEqual(response.status_code, 200)

    def test_orders_tied_events_by_id(self):
        earlier_id_event = self.event
        later_id_event = Event.objects.create(
            title='Perftest 2',
            slug='perftest-api-2',
            author=self.author,
            event_date_start=earlier_id_event.event_date_start,
            event_date_end=earlier_id_event.event_date_end,
        )
        self.assertLess(earlier_id_event.pk, later_id_event.pk)

        response = self.client.get(reverse('api:events:upcoming'))

        self.assertEqual(
            [entry["slug"] for entry in response.json()["events"]],
            [earlier_id_event.slug, later_id_event.slug],
        )

    def test_response_is_not_truncated_below_the_cap(self):
        response = self.client.get(reverse('api:events:upcoming'))

        self.assertFalse(response.json()["truncated"])

    def test_response_reports_truncation_above_the_cap(self):
        Event.objects.create(
            title='Perftest 2',
            slug='perftest-api-2',
            author=self.author,
            event_date_start=self.event.event_date_start,
            event_date_end=self.event.event_date_end,
        )

        with patch('events.api.MAX_RESULTS', 1):
            response = self.client.get(reverse('api:events:upcoming'))

        payload = response.json()
        self.assertEqual(len(payload["events"]), 1)
        self.assertTrue(payload["truncated"])


class EventRegistrationWindowTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="window-tester",
            password="pwd",
            membership_type=self.membership_type,
        )

    def _create_event(self):
        return Event.objects.create(
            title="Window Event",
            slug=f"window-event-{Event.objects.count()}",
            author=self.author,
            sign_up_members=None,
            sign_up_others=None,
            sign_up_deadline=None,
        )

    def test_member_registration_window_requires_start_time(self):
        event = self._create_event()
        self.assertFalse(event.registration_is_open_members())

        event.sign_up_members = timezone.now() - timezone.timedelta(minutes=1)
        event.save()
        self.assertTrue(event.registration_is_open_members())

        event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        event.save()
        self.assertTrue(event.registration_past_due())
        self.assertFalse(event.registration_is_open_members())

    def test_open_for_others_respects_deadline(self):
        event = self._create_event()
        event.sign_up_others = timezone.now() - timezone.timedelta(minutes=5)
        event.sign_up_deadline = timezone.now() + timezone.timedelta(days=1)
        event.save()
        self.assertTrue(event.registration_is_open_others())

        event.sign_up_deadline = timezone.now() - timezone.timedelta(seconds=1)
        event.save()
        self.assertFalse(event.registration_is_open_others())


class EventAdminTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.admin_user = Member.objects.create_superuser(
            username="event-admin",
            password="pwd",
            email="admin@example.com",
            membership_type=self.membership_type,
        )
        self.event = Event.objects.create(
            title="Admin Event",
            slug="admin-event",
            author=self.admin_user,
        )

    def test_change_page_renders_with_translation_fields(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="title_sv"')
        self.assertContains(response, 'name="title_en"')
        self.assertContains(response, 'name="title_fi"')

    def test_change_page_hides_avec_for_inline_when_avec_is_disabled(self):
        EventAttendees.objects.create(
            event=self.event,
            user="No Avec",
            email="no-avec@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="eventattendees_set-0-avec_for"')

    def test_change_page_shows_avec_for_inline_when_avec_is_enabled(self):
        self.event.sign_up_avec = True
        self.event.save()
        EventAttendees.objects.create(
            event=self.event,
            user="Avec Host",
            email="avec-host@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="eventattendees_set-0-avec_for"')

    def test_change_page_hides_original_event_for_inline_without_child_events(self):
        EventAttendees.objects.create(
            event=self.event,
            user="Parent Only",
            email="parent-only@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'column-original_event')

    def test_change_page_shows_original_event_for_inline_with_child_events(self):
        child = Event.objects.create(
            title="Child Admin Event",
            slug="child-admin-event",
            author=self.admin_user,
            parent=self.event,
        )
        EventAttendees.objects.create(
            event=self.event,
            original_event=child,
            user="Child Attendee",
            email="child-attendee@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        # The inline is a stacked block, so the field renders as a readonly row
        # that links to the child event rather than as a table column.
        self.assertContains(response, reverse('admin:events_event_change', args=[child.pk]))

    @patch("modeltranslation.admin.TranslationInlineModelAdmin.get_formset")
    def test_attendees_inline_formset_passes_complete_exclude_list(self, get_formset):
        """The dynamic avec exclusion must preserve readonly exclusions.

        Production runs without translation inlines, so the exclude list our
        override passes up reaches Django's InlineModelAdmin.get_formset,
        which applies kwargs after its defaults and would otherwise drop the
        readonly-field exclusion and leave the readonly display fields required.
        """
        request = RequestFactory().get("/admin/events/event/change/")
        request.user = self.admin_user
        inline = EventAttendeesFormInline(Event, admin.site)

        inline.get_formset(request, obj=self.event)

        _, kwargs = get_formset.call_args
        expected = ["registered_at", "avec_for"]
        if settings.USE_UNFOLD:
            expected.append("open_link")
        self.assertCountEqual(kwargs["exclude"], expected)

    def _attendees_formset(self, rows, initial_forms=None):
        data = {
            "eventattendees_set-TOTAL_FORMS": len(rows),
            "eventattendees_set-INITIAL_FORMS": len(rows) if initial_forms is None else initial_forms,
            "eventattendees_set-MIN_NUM_FORMS": "0",
            "eventattendees_set-MAX_NUM_FORMS": "1000",
        }
        for row in rows:
            data.update(row)
        request = RequestFactory().get("/admin/events/event/change/")
        request.user = self.admin_user
        inline = EventAttendeesFormInline(Event, admin.site)
        formset_class = inline.get_formset(request, obj=self.event)
        return formset_class(
            data=data,
            instance=self.event,
            queryset=EventAttendees.objects.filter(event=self.event),
            prefix="eventattendees_set",
        )

    def _attendee_row(self, index, pk, nr, user, email):
        return {
            f"eventattendees_set-{index}-id": pk,
            f"eventattendees_set-{index}-event": self.event.pk,
            f"eventattendees_set-{index}-attendee_nr": nr,
            f"eventattendees_set-{index}-user": user,
            f"eventattendees_set-{index}-email": email,
        }

    def _ordered_attendee_rows(self):
        return list(
            EventAttendees.objects.filter(event=self.event).order_by("attendee_nr").values_list("user", "attendee_nr")
        )

    def test_drag_reorder_writes_final_numbers_without_unique_violation(self):
        # The admin_ordering drag submits the final values (10, 20, ...) in
        # the new visual order while the form indices keep the original
        # order. Here C(30) is dragged to the top, so the sequential per-row
        # saves would collide (B's final 30 vs C's current 30) without the
        # formset's pre-save band shift.
        for nr, user, email in (
            (10, "A", "a@example.com"),
            (20, "B", "b@example.com"),
            (30, "C", "c@example.com"),
        ):
            EventAttendees.objects.create(
                event=self.event,
                user=user,
                email=email,
                attendee_nr=nr,
                preferences={},
            )
        a, b, c = EventAttendees.objects.filter(event=self.event).order_by("attendee_nr")

        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 20, "A", "a@example.com"),
                self._attendee_row(1, b.pk, 30, "B", "b@example.com"),
                self._attendee_row(2, c.pk, 10, "C", "c@example.com"),
            ]
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(self._ordered_attendee_rows(), [("C", 10), ("A", 20), ("B", 30)])

    def test_drag_reorder_preserves_unchanged_rows(self):
        # Dragging C(30) between A(10) and B(20) leaves A's number unchanged;
        # Django skips saving unchanged forms, so the band shift must restore
        # A instead of leaving it on a shifted value.
        for nr, user, email in (
            (10, "A", "a@example.com"),
            (20, "B", "b@example.com"),
            (30, "C", "c@example.com"),
        ):
            EventAttendees.objects.create(
                event=self.event,
                user=user,
                email=email,
                attendee_nr=nr,
                preferences={},
            )
        a, b, c = EventAttendees.objects.filter(event=self.event).order_by("attendee_nr")

        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 10, "A", "a@example.com"),
                self._attendee_row(1, b.pk, 30, "B", "b@example.com"),
                self._attendee_row(2, c.pk, 20, "C", "c@example.com"),
            ]
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(self._ordered_attendee_rows(), [("A", 10), ("C", 20), ("B", 30)])

    def test_save_without_reorder_leaves_numbers_untouched(self):
        EventAttendees.objects.create(
            event=self.event,
            user="A",
            email="a@example.com",
            attendee_nr=10,
            preferences={},
        )
        EventAttendees.objects.create(
            event=self.event,
            user="B",
            email="b@example.com",
            attendee_nr=20,
            preferences={},
        )
        a, b = EventAttendees.objects.filter(event=self.event).order_by("attendee_nr")

        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 10, "A", "a@example.com"),
                self._attendee_row(1, b.pk, 20, "B", "b@example.com"),
            ]
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertEqual(self._ordered_attendee_rows(), [("A", 10), ("B", 20)])

    def test_deleting_a_primary_in_the_inline_also_deletes_its_changed_partner(self):
        # Django deletes marked rows while it walks the forms, so deleting a
        # primary can cascade its partner away before the partner's own changed
        # row is saved. That save then finds no row and inserts one that points
        # at the deleted primary. Deleting both in the same step avoids the
        # resurrected row (a foreign key error on postgres).
        primary = EventAttendees.objects.create(
            event=self.event,
            user="Primary",
            email="primary@example.com",
            attendee_nr=10,
            time_registered=timezone.now(),
            preferences={},
        )
        partner = EventAttendees.objects.create(
            event=self.event,
            user="Partner",
            email="partner@example.com",
            attendee_nr=20,
            time_registered=timezone.now(),
            preferences={},
        )
        partner.avec_for = primary
        partner.save(update_fields=["avec_for"])

        formset = self._attendees_formset(
            [
                {
                    **self._attendee_row(0, primary.pk, 10, "Primary", "primary@example.com"),
                    "eventattendees_set-0-DELETE": "on",
                },
                self._attendee_row(1, partner.pk, 20, "Partner renamed", "partner@example.com"),
            ]
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        self.assertFalse(EventAttendees.objects.filter(pk=primary.pk).exists())
        self.assertFalse(EventAttendees.objects.filter(pk=partner.pk).exists())

    def test_save_with_concurrent_signup_renumbers_stale_form_row(self):
        # A signup created after the admin page was loaded is not part of the
        # submitted formset but already holds attendee_nr 20. The stale form
        # row also claims 20; the save must renumber the stale row instead of
        # tripping unique_attendee_nr_per_event in the post-save restore.
        a = EventAttendees.objects.create(
            event=self.event,
            user="A",
            email="a@example.com",
            attendee_nr=10,
            preferences={},
        )
        x = EventAttendees.objects.create(
            event=self.event,
            user="X",
            email="x@example.com",
            attendee_nr=20,
            preferences={},
        )
        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 10, "A", "a@example.com"),
                {
                    "eventattendees_set-1-event": self.event.pk,
                    "eventattendees_set-1-attendee_nr": 20,
                    "eventattendees_set-1-user": "B",
                    "eventattendees_set-1-email": "b@example.com",
                },
            ],
            initial_forms=1,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        numbers = dict(EventAttendees.objects.filter(event=self.event).values_list("user", "attendee_nr"))
        self.assertEqual(numbers["A"], 10)
        self.assertEqual(numbers["X"], 20)
        self.assertNotEqual(numbers["B"], 20)
        self.assertEqual(len(set(numbers.values())), 3)
        self.assertTrue(EventAttendees.objects.filter(pk=x.pk, attendee_nr=20).exists())

    def test_drag_reorder_renumbers_row_claiming_concurrent_signup_number(self):
        # A drag submits final numbers for the rendered rows while a signup
        # created after the page load already holds one of them. The dragged
        # row must be renumbered; the signup keeps its allocated number.
        a = EventAttendees.objects.create(
            event=self.event,
            user="A",
            email="a@example.com",
            attendee_nr=10,
            preferences={},
        )
        b = EventAttendees.objects.create(
            event=self.event,
            user="B",
            email="b@example.com",
            attendee_nr=20,
            preferences={},
        )
        x = EventAttendees.objects.create(
            event=self.event,
            user="X",
            email="x@example.com",
            attendee_nr=30,
            preferences={},
        )
        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 10, "A", "a@example.com"),
                self._attendee_row(1, b.pk, 30, "B", "b@example.com"),
            ],
            initial_forms=2,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        numbers = dict(EventAttendees.objects.filter(event=self.event).values_list("user", "attendee_nr"))
        self.assertEqual(numbers["A"], 10)
        self.assertEqual(numbers["X"], 30)
        self.assertNotEqual(numbers["B"], 30)
        self.assertEqual(len(set(numbers.values())), 3)
        self.assertTrue(EventAttendees.objects.filter(pk=x.pk, attendee_nr=30).exists())

    def test_reorder_avoids_legacy_non_step_10_number_outside_formset(self):
        # The temporary band must not collide with a legacy/manual
        # non-step-10 number held by a row that is not part of the formset.
        a = EventAttendees.objects.create(
            event=self.event,
            user="A",
            email="a@example.com",
            attendee_nr=10,
            preferences={},
        )
        b = EventAttendees.objects.create(
            event=self.event,
            user="B",
            email="b@example.com",
            attendee_nr=20,
            preferences={},
        )
        x = EventAttendees.objects.create(
            event=self.event,
            user="X",
            email="x@example.com",
            attendee_nr=15,
            preferences={},
        )
        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 10, "A", "a@example.com"),
                self._attendee_row(1, b.pk, 30, "B", "b@example.com"),
            ],
            initial_forms=2,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        numbers = dict(EventAttendees.objects.filter(event=self.event).values_list("user", "attendee_nr"))
        self.assertEqual(numbers["A"], 10)
        self.assertEqual(numbers["B"], 30)
        self.assertEqual(numbers["X"], 15)
        self.assertTrue(EventAttendees.objects.filter(pk=x.pk, attendee_nr=15).exists())

    def test_deleted_row_frees_its_number_for_another_row(self):
        # A row marked for deletion only holds its number until the delete, so
        # another form row may take that number without being renumbered.
        a = EventAttendees.objects.create(
            event=self.event,
            user="A",
            email="a@example.com",
            attendee_nr=10,
            preferences={},
        )
        b = EventAttendees.objects.create(
            event=self.event,
            user="B",
            email="b@example.com",
            attendee_nr=20,
            preferences={},
        )
        deleted_row = self._attendee_row(1, b.pk, 20, "B", "b@example.com")
        deleted_row["eventattendees_set-1-DELETE"] = "on"
        formset = self._attendees_formset(
            [
                self._attendee_row(0, a.pk, 20, "A", "a@example.com"),
                deleted_row,
            ],
            initial_forms=2,
        )
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()

        numbers = dict(EventAttendees.objects.filter(event=self.event).values_list("user", "attendee_nr"))
        self.assertEqual(numbers["A"], 20)
        self.assertNotIn("B", numbers)
        self.assertFalse(EventAttendees.objects.filter(pk=b.pk).exists())

    def test_change_page_hides_hide_for_avec_when_avec_is_disabled(self):
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Question",
            type="text",
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="eventregistrationform_set-0-hide_for_avec"')

    def test_change_page_shows_hide_for_avec_when_avec_is_enabled(self):
        self.event.sign_up_avec = True
        self.event.save()
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Question",
            type="text",
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="eventregistrationform_set-0-hide_for_avec"')

    def test_add_page_renders_template_field(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="template"')

    def test_change_page_renders_template_field(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="template"')

    def test_change_page_renders_publish_time_field(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="published_time"')
        self.assertContains(response, "flatpickr-datetime")
        self.assertContains(response, timezone.localtime(self.event.published_time).strftime("%Y-%m-%d %H:%M"))
        self.assertContains(response, "core/js/flatpickr.min.js")
        self.assertContains(response, "core/css/admin-datetime.css")
        self.assertNotContains(response, "vDateField")
        self.assertNotContains(response, "vTimeField")
        self.assertContains(response, "Lämna tomt för att hålla evenemanget dolt.")
        self.assertContains(response, "Publicera inte")
        self.assertContains(response, 'data-clear-datetime="#id_published_time"')
        self.assertContains(response, "Publicera nu")
        self.assertContains(response, 'data-set-datetime="#id_published_time"')
        self.assertContains(response, 'data-set-datetime-value="')

    def test_edit_form_preserves_existing_slug_when_field_is_cleared(self):
        form = EventEditForm(instance=self.event)
        form.cleaned_data = {"title": self.event.title, "slug": ""}

        self.assertEqual(form.clean_slug(), "admin-event")

    def test_edit_form_regenerates_missing_slug(self):
        event = Event.objects.create(
            title="Missing Slug Event",
            slug="",
            author=self.admin_user,
        )
        form = EventEditForm(instance=event)
        form.cleaned_data = {"title": event.title, "slug": ""}

        self.assertEqual(form.clean_slug(), "missing_slug_event")

    def test_edit_form_keeps_an_ended_parent_in_the_parent_choices(self):
        ended_parent = Event.objects.create(
            title="Ended Parent",
            slug="ended-parent",
            author=self.admin_user,
            event_date_end=timezone.now() - timezone.timedelta(days=1),
        )
        child = Event.objects.create(
            title="Child Of Ended Parent",
            slug="child-of-ended-parent",
            author=self.admin_user,
            parent=ended_parent,
        )

        form = EventEditForm(instance=child)

        self.assertIn(ended_parent, form.fields["parent"].queryset)

    def test_admin_forms_assume_https_for_redirect_links(self):
        creation_form = EventCreationForm()
        edit_form = EventEditForm(instance=self.event)

        self.assertEqual(
            creation_form.fields["redirect_link"].clean("example.com"),
            "https://example.com",
        )
        self.assertEqual(
            edit_form.fields["redirect_link"].clean("example.com"),
            "https://example.com",
        )

    def test_admin_forms_accept_event_template_choice(self):
        creation_form = EventCreationForm()
        self.assertEqual(
            creation_form.fields["template"].clean("events/arsfest.html"),
            "events/arsfest.html",
        )

    @override_settings(KK_EVENT_TEMPLATES_ENABLED=True)
    def test_admin_forms_accept_kk_template_choice_when_enabled(self):
        edit_form = EventEditForm(instance=self.event)
        self.assertEqual(
            edit_form.fields["template"].clean("events/wappmiddag.html"),
            "events/wappmiddag.html",
        )

    def test_admin_forms_reject_kk_template_choice_when_disabled(self):
        edit_form = EventEditForm(instance=self.event)
        with self.assertRaises(ValidationError):
            edit_form.fields["template"].clean("events/wappmiddag.html")

    def test_admin_forms_accept_blank_event_template(self):
        creation_form = EventCreationForm()
        edit_form = EventEditForm(instance=self.event)

        self.assertEqual(creation_form.fields["template"].clean(""), "")
        self.assertEqual(edit_form.fields["template"].clean(""), "")

    def test_admin_forms_do_not_prefill_the_cancelling_deadline(self):
        # A blank field means "follow the entry that closes signup". A prefilled
        # timestamp (the server's own start time) would leave cancellation
        # closed the moment a board ticks Avanmalning on an event that asked for
        # it, and a stale prefill from event creation would do the same later.
        for form in (EventCreationForm(), EventEditForm(instance=self.event)):
            with self.subTest(form=type(form).__name__):
                self.assertIsNone(form.initial.get("sign_up_cancelling_deadline"))
                self.assertIsNone(form.fields["sign_up_cancelling_deadline"].initial)

    @override_settings(REGISTRATION_TERMS_ENABLED=True)
    def test_add_page_renders_registration_terms_field_when_feature_enabled(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="require_registration_terms"')

    @override_settings(REGISTRATION_TERMS_ENABLED=True)
    def test_change_page_renders_registration_terms_field_when_feature_enabled(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="require_registration_terms"')

    @override_settings(REGISTRATION_TERMS_ENABLED=False)
    def test_registration_terms_field_hidden_on_add_page_when_disabled(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_add"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="require_registration_terms"', status_code=200)

    @override_settings(REGISTRATION_TERMS_ENABLED=False)
    def test_registration_terms_field_hidden_on_change_page_when_disabled(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="require_registration_terms"', status_code=200)

    def test_change_page_renders_when_image_url_cannot_be_resolved(self):
        self.event.image = "events/broken.jpg"
        self.event.save(update_fields=["image"])
        self.client.force_login(self.admin_user)

        with patch(
            "django.db.models.fields.files.FieldFile.url",
            new_callable=PropertyMock,
            side_effect=RuntimeError("broken storage"),
        ):
            response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)

    def test_changelist_attendee_counts_ignore_attendee_ordering(self):
        child_event = Event.objects.create(
            title="Child Admin Event",
            slug="child-admin-event",
            author=self.admin_user,
            parent=self.event,
        )
        for attendee_nr in (10, 20):
            EventAttendees.objects.create(
                event=self.event,
                original_event=child_event,
                attendee_nr=attendee_nr,
                user=f"Attendee {attendee_nr}",
                email=f"attendee-{attendee_nr}@example.com",
                time_registered=timezone.now(),
            )
        request = RequestFactory().get(reverse("admin:events_event_changelist"))
        request.user = self.admin_user
        event_admin = admin.site._registry[Event]

        events = {
            event.pk: event
            for event in event_admin.get_queryset(request).filter(pk__in=[self.event.pk, child_event.pk])
        }

        self.assertEqual(events[self.event.pk]._attendee_count, 2)
        self.assertEqual(events[child_event.pk]._original_event_attendee_count, 2)
        self.assertEqual(event_admin.get_attendee_count(events[self.event.pk]), 2)
        self.assertEqual(event_admin.get_attendee_count(events[child_event.pk]), 2)

    def test_attendee_answers_render_one_control_per_registration_field(self):
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Meal",
            type="select",
            choice_list='fish,vegetarian',
        )
        EventAttendees.objects.create(
            event=self.event,
            user="Answer Editor",
            email="answer-editor@example.com",
            time_registered=timezone.now(),
            preferences={"Meal": "vegetarian"},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "eventattendees_set-0-preferences__key__0")
        self.assertContains(response, 'value="Meal"')
        self.assertContains(response, '<option value="vegetarian" selected>')
        self.assertContains(response, "events/css/admin_event_answers.css")
        self.assertNotContains(response, 'class="jsonwidget"')
        self.assertNotContains(response, "prettyjson/prettyjson.js")

    def test_attendee_inline_does_not_repeat_the_no_questions_help(self):
        EventAttendees.objects.create(
            event=self.event,
            user="No Questions",
            email="no-questions@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="event-answers-empty"')
        self.assertNotContains(response, "Det finns inga anmälningsfält")

    def test_answers_widget_uses_the_active_admin_themes_input_classes(self):
        question = EventRegistrationForm(name="Meal", type="select", choice_list="fish,vegetarian")

        html = EventAnswersWidget(questions=[question]).render("preferences", {"Meal": "fish"})

        if settings.USE_UNFOLD:
            self.assertIn("border-base-200", html)
            self.assertIn("appearance-none", html)
        else:
            self.assertNotIn("border-base-200", html)

    def test_attendee_inline_displays_duplicate_email_error(self):
        self.client.force_login(self.admin_user)
        first, second = [
            EventAttendees.objects.create(
                event=self.event, user=f'Test {i}', email=f'test{i}@example.invalid', time_registered=timezone.now()
            )
            for i in range(2)
        ]
        data = {
            'title_sv': self.event.title,
            'slug': self.event.slug,
            'sign_up': 'on',
            'eventregistrationform_set-TOTAL_FORMS': 0,
            'eventregistrationform_set-INITIAL_FORMS': 0,
            'eventattendees_set-TOTAL_FORMS': 2,
            'eventattendees_set-INITIAL_FORMS': 2,
            **self._attendee_row(0, first.pk, first.attendee_nr, first.user, first.email),
            **self._attendee_row(1, second.pk, second.attendee_nr, second.user, first.email),
        }
        response = self.client.post(reverse('admin:events_event_change', args=[self.event.pk]), data)
        self.assertContains(response, 'Deltagare med samma Event och E-postadress finns redan.')

    def test_attendee_registration_timestamp_uses_active_timezone(self):
        stamp = datetime(2026, 11, 27, 22, 30, tzinfo=UTC)
        attendee = EventAttendees(time_registered=stamp)
        with timezone.override('Europe/Helsinki'):
            expected = date_format(timezone.localtime(stamp), 'SHORT_DATETIME_FORMAT')
            inline = EventAttendeesFormInline(Event, admin.site)
            self.assertIn(expected, inline.registered_at(attendee))

    def test_choice_editor_validates_and_saves_existing_choices(self):
        self.client.force_login(self.admin_user)
        question = EventRegistrationForm.objects.create(
            event=self.event, name='Meal', type='select', choice_list='Fish,, Vegetarian'
        )
        url = reverse('admin:events_event_change', args=[self.event.pk])
        response = self.client.get(url)
        self.assertContains(response, 'value="Fish"')
        inline = next(i for i in response.context['inline_admin_formsets'] if i.formset.model is EventRegistrationForm)
        prefix = inline.formset.prefix
        data = {
            'title_sv': self.event.title,
            'slug': self.event.slug,
            'sign_up': 'on',
            'eventregistrationform_set-TOTAL_FORMS': 1,
            'eventregistrationform_set-INITIAL_FORMS': 1,
            'eventregistrationform_set-0-id': question.pk,
            'eventregistrationform_set-0-event': self.event.pk,
            'eventregistrationform_set-0-name': question.name,
            'eventregistrationform_set-0-type': question.type,
            'eventregistrationform_set-0-choice_list__count': 1,
            'eventregistrationform_set-0-choice_list__choice__0': '',
            'eventattendees_set-TOTAL_FORMS': 0,
            'eventattendees_set-INITIAL_FORMS': 0,
        }
        self.assertContains(self.client.post(url, data), 'Ange minst ett alternativ.')
        data[f'{prefix}-0-choice_list__choice__0'] = 'Fish, smoked'
        response = self.client.post(url, data)
        self.assertContains(response, 'Ett alternativ får inte innehålla kommatecken.')
        self.assertContains(response, 'value="Fish, smoked"')
        question.refresh_from_db()
        self.assertEqual(question.choice_list, 'Fish,, Vegetarian')

        data.update(
            {
                f'{prefix}-0-choice_number': question.choice_number,
                f'{prefix}-0-name': 'Renamed meal',
                f'{prefix}-0-choice_list__count': 3,
                f'{prefix}-0-choice_list__choice__0': 'Fish',
                f'{prefix}-0-choice_list__choice__1': 'Vegetarian',
                f'{prefix}-0-choice_list__choice__2': '',
            }
        )
        formset = type(inline.formset)(data, instance=self.event, prefix=prefix)
        self.assertTrue(formset.is_valid(), formset.errors)
        self.assertNotIn('choice_list', formset.forms[0].changed_data)
        formset.save()
        question.refresh_from_db()
        self.assertEqual(question.name, 'Renamed meal')
        self.assertEqual(question.choice_list, 'Fish,, Vegetarian')

        data.update(
            {
                f'{prefix}-0-choice_list__count': 2,
                f'{prefix}-0-choice_list__choice__0': ' Soup ',
                f'{prefix}-0-choice_list__choice__1': 'Salad',
            }
        )
        formset = type(inline.formset)(data, instance=self.event, prefix=prefix)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        question.refresh_from_db()
        self.assertEqual(question.choice_list, 'Soup,Salad')

    def test_choice_list_widget_renders_an_input_per_option(self):
        html = ChoiceListWidget().render("choice_list", "fish,vegetarian", {"id": "id_choice_list"})

        self.assertIn('name="choice_list__choice__0"', html)
        self.assertIn('value="fish"', html)
        self.assertIn('name="choice_list__choice__2"', html)
        self.assertIn('name="choice_list__count"', html)
        self.assertIn('aria-label="Alternativ"', html)

    def test_choice_list_widget_collects_rows_and_skips_gaps(self):
        value = ChoiceListWidget().value_from_datadict(
            {
                "choice_list__count": "3",
                "choice_list__choice__0": "fish",
                "choice_list__choice__2": " water ",
            },
            {},
            "choice_list",
        )

        self.assertEqual(value, ["fish", "water"])

    def test_choice_list_widget_accepts_a_single_posted_value(self):
        widget = ChoiceListWidget()

        self.assertEqual(
            widget.value_from_datadict({"choice_list": "fish,vegetarian,water"}, {}, "choice_list"),
            "fish,vegetarian,water",
        )
        self.assertIsNone(widget.value_from_datadict({}, {}, "choice_list"))

    def test_attendee_answers_are_saved_from_question_fields(self):
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Meal",
            type="select",
            choice_list='fish,vegetarian',
        )
        attendee = EventAttendees.objects.create(
            event=self.event,
            user="Answer Editor",
            email="answer-editor@example.com",
            time_registered=timezone.now(),
            preferences={"Meal": "fish"},
        )
        row = self._attendee_row(0, attendee.pk, attendee.attendee_nr, attendee.user, attendee.email)
        row.update(
            {
                "eventattendees_set-0-preferences__key__0": "Meal",
                "eventattendees_set-0-preferences__kind__0": "select",
                "eventattendees_set-0-preferences__value__0": "vegetarian",
            }
        )

        formset = self._attendees_formset([row])

        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences, {"Meal": "vegetarian"})

    def test_attendee_answers_survive_a_failed_save(self):
        """A bound answers field must not be parsed as JSON text again.

        The answers widget hands the field a dict, and JSONField.bound_data
        ran json.loads on it, so any validation error on the change page
        answered 500 and the submitted answers were lost.
        """
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Meal",
            type="select",
            choice_list="fish,vegetarian",
        )
        attendee = EventAttendees.objects.create(
            event=self.event,
            user="Answer Editor",
            email="answer-editor@example.com",
            time_registered=timezone.now(),
            preferences={"Meal": "fish"},
        )
        self.client.force_login(self.admin_user)
        row = self._attendee_row(0, attendee.pk, attendee.attendee_nr, attendee.user, attendee.email)
        row.update(
            {
                "eventattendees_set-0-preferences__key__0": "Meal",
                "eventattendees_set-0-preferences__kind__0": "select",
                "eventattendees_set-0-preferences__value__0": "vegetarian",
            }
        )
        data = {
            "eventattendees_set-TOTAL_FORMS": "1",
            "eventattendees_set-INITIAL_FORMS": "1",
            "eventattendees_set-MIN_NUM_FORMS": "0",
            "eventattendees_set-MAX_NUM_FORMS": "1000",
            # The title is required, so the admin re-renders the page with the
            # submitted answers instead of saving.
            "title": "",
            **row,
        }

        response = self.client.post(reverse("admin:events_event_change", args=[self.event.pk]), data)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="vegetarian" selected')
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences, {"Meal": "fish"})

    def test_child_event_attendee_uses_the_child_events_questions(self):
        child = Event.objects.create(
            title="Child Question Event",
            slug="child-question-event",
            author=self.admin_user,
            parent=self.event,
        )
        EventRegistrationForm.objects.create(event=child, name="Child question", type="text")
        EventAttendees.objects.create(
            event=self.event,
            original_event=child,
            user="Child Attendee",
            email="child-question@example.com",
            time_registered=timezone.now(),
            preferences={"Child question": "Svar"},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Child question")
        self.assertContains(response, 'value="Svar"')

    def test_answers_without_a_matching_question_are_marked_as_orphans(self):
        EventAttendees.objects.create(
            event=self.event,
            user="Orphan Answer",
            email="orphan-answer@example.com",
            time_registered=timezone.now(),
            preferences={"Removed question": "answer"},
        )
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:events_event_change", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Removed question")
        self.assertContains(response, "fältet finns inte längre")

    def test_registration_list_renders_boolean_preferences_as_icons(self):
        EventRegistrationForm.objects.create(
            event=self.event,
            name="Attending dinner",
            type="checkbox",
            public_info=True,
        )
        EventAttendees.objects.create(
            event=self.event,
            user="Boolean Preference",
            email="boolean-preference@example.com",
            time_registered=timezone.now(),
            preferences={"Attending dinner": True},
        )
        self.client.force_login(self.admin_user)

        with override_settings(STATIC_URL="/assets/"):
            response = self.client.get(reverse("admin:registration_list", args=[self.event.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'src="/assets/admin/img/icon-yes.svg"')
        self.assertContains(response, 'alt="True"')
        self.assertNotContains(response, "True</td>")

    def test_registration_list_returns_404_for_missing_event(self):
        self.client.force_login(self.admin_user)

        response = self.client.get(reverse("admin:registration_list", args=[999999]))

        self.assertEqual(response.status_code, 404)

    def test_registration_list_requires_event_and_attendee_view_permissions(self):
        staff_group = Group.objects.create(name='admin')
        staff_user = Member.objects.create_user(username='limited-event-admin', password='pwd')
        staff_user.groups.add(staff_group)
        staff_user.user_permissions.add(Permission.objects.get(codename='view_event'))
        self.client.force_login(staff_user)

        response = self.client.get(reverse("admin:registration_list", args=[self.event.pk]))

        self.assertEqual(response.status_code, 403)
        request = RequestFactory().get(reverse('admin:events_event_changelist'))
        request.user = staff_user
        list_display = admin.site._registry[Event].get_list_display(request)
        self.assertNotIn('get_attendee_count', list_display)
        self.assertNotIn('account_actions', list_display)

    def test_delete_participants_action_requires_attendee_delete_permission(self):
        staff_group = Group.objects.create(name='admin')
        staff_user = Member.objects.create_user(username='event-editor', password='pwd')
        staff_user.groups.add(staff_group)
        staff_user.user_permissions.add(
            Permission.objects.get(codename='view_event'),
            Permission.objects.get(codename='change_event'),
        )
        request = RequestFactory().get(reverse('admin:events_event_changelist'))
        request.user = staff_user
        event_admin = admin.site._registry[Event]

        self.assertNotIn('delete_participants', event_admin.get_actions(request))


class EventRegistrationFormValidationTests(TestCase):
    def setUp(self):
        self.author = Member.objects.create_user(username='question-author', password='pwd')
        self.event = Event.objects.create(title='Questions', slug='questions', author=self.author, sign_up=True)

    def test_rejects_reserved_question_names(self):
        for name in ('email', 'avec_email', 'signup_action'):
            with self.subTest(name=name):
                question = EventRegistrationForm(event=self.event, name=name, type='text')
                with self.assertRaises(ValidationError):
                    question.full_clean()

    def test_multiple_choice_options_are_normalized(self):
        question = EventRegistrationForm(
            event=self.event,
            name='Meal',
            type='select',
            choice_list=' fish, vegetarian ',
        )

        question.full_clean()
        question.save()

        self.assertEqual(question.get_choices(), ['fish', 'vegetarian'])
        self.assertEqual(
            list(self.event.make_registration_form().base_fields['Meal'].choices),
            [('fish', 'fish'), ('vegetarian', 'vegetarian')],
        )

    def test_choice_list_field_counts_separators_toward_length_limit(self):
        field = ChoiceListField(max_length=255)
        self.assertEqual(len(field.clean(['a' * 127, 'b' * 127])), 255)
        with self.assertRaises(ValidationError) as error:
            field.clean(['a' * 127, 'b' * 128])
        self.assertEqual(error.exception.error_list[0].code, 'max_length')

    def test_multiple_choice_requires_unique_nonempty_options(self):
        for choices in ('', 'fish,fish'):
            with self.subTest(choices=choices):
                question = EventRegistrationForm(
                    event=self.event,
                    name='Meal',
                    type='select',
                    choice_list=choices,
                )
                with self.assertRaises(ValidationError):
                    question.full_clean()

    def test_inline_formset_rejects_duplicate_question_names(self):
        formset_class = inlineformset_factory(
            Event,
            EventRegistrationForm,
            formset=EventRegistrationFormSet,
            fields=('name', 'type', 'choice_list'),
            extra=2,
        )
        formset = formset_class(
            instance=self.event,
            data={
                'eventregistrationform_set-TOTAL_FORMS': '2',
                'eventregistrationform_set-INITIAL_FORMS': '0',
                'eventregistrationform_set-MIN_NUM_FORMS': '0',
                'eventregistrationform_set-MAX_NUM_FORMS': '1000',
                'eventregistrationform_set-0-name': 'Meal',
                'eventregistrationform_set-0-type': 'text',
                'eventregistrationform_set-0-choice_list': '',
                'eventregistrationform_set-1-name': 'Meal',
                'eventregistrationform_set-1-type': 'text',
                'eventregistrationform_set-1-choice_list': '',
            },
        )

        self.assertFalse(formset.is_valid())
        self.assertIn('unika', str(formset.non_form_errors()))

    def test_unchanged_legacy_question_configuration_remains_editable(self):
        question = EventRegistrationForm.objects.create(
            event=self.event,
            name='',
            type='select',
            choice_list='',
        )
        question.required = True

        question.full_clean()

        self.assertTrue(question.required)

    def test_legacy_duplicate_names_do_not_block_unrelated_inline_edits(self):
        first = EventRegistrationForm.objects.create(event=self.event, name='Legacy', type='text')
        second = EventRegistrationForm.objects.create(event=self.event, name='Legacy', type='text')
        formset_class = inlineformset_factory(
            Event,
            EventRegistrationForm,
            formset=EventRegistrationFormSet,
            fields=('name', 'type', 'choice_list', 'required'),
            extra=0,
        )
        formset = formset_class(
            instance=self.event,
            data={
                'eventregistrationform_set-TOTAL_FORMS': '2',
                'eventregistrationform_set-INITIAL_FORMS': '2',
                'eventregistrationform_set-MIN_NUM_FORMS': '0',
                'eventregistrationform_set-MAX_NUM_FORMS': '1000',
                'eventregistrationform_set-0-id': str(first.pk),
                'eventregistrationform_set-0-name': 'Legacy',
                'eventregistrationform_set-0-type': 'text',
                'eventregistrationform_set-0-choice_list': '',
                'eventregistrationform_set-0-required': 'on',
                'eventregistrationform_set-1-id': str(second.pk),
                'eventregistrationform_set-1-name': 'Legacy',
                'eventregistrationform_set-1-type': 'text',
                'eventregistrationform_set-1-choice_list': '',
            },
        )

        self.assertTrue(formset.is_valid(), formset.errors)

    def test_child_registration_query_excludes_sibling_attendees(self):
        sibling = Event.objects.create(title='Sibling', slug='sibling', author=self.author, parent=self.event)
        child = Event.objects.create(title='Child', slug='child', author=self.author, parent=self.event)
        own_attendee = EventAttendees.objects.create(
            event=self.event,
            original_event=child,
            user='Own attendee',
            email='own@example.com',
        )
        EventAttendees.objects.create(
            event=self.event,
            original_event=sibling,
            user='Sibling attendee',
            email='sibling@example.com',
        )

        self.assertEqual(list(child.get_registrations()), [own_attendee])

    def test_validate_unique_email_scopes_to_the_child_event(self):
        sibling = Event.objects.create(title='Sibling', slug='sibling', author=self.author, parent=self.event)
        child = Event.objects.create(title='Child', slug='child', author=self.author, parent=self.event)
        EventAttendees.objects.create(
            event=self.event,
            original_event=child,
            user='Child attendee',
            email='shared@example.com',
        )

        with self.assertRaisesMessage(ValidationError, 'Det finns redan någon anmäld med denna email'):
            child.validate_unique_email('shared@example.com')

        sibling.validate_unique_email('shared@example.com')

    def test_attendee_cannot_reference_itself_or_another_event_as_avec(self):
        attendee = EventAttendees.objects.create(
            event=self.event,
            user='Avec attendee',
            email='avec-attendee@example.com',
        )
        attendee.avec_for = attendee
        with self.assertRaises(ValidationError):
            attendee.full_clean()

        other_event = Event.objects.create(title='Other', slug='other', author=self.author)
        other_attendee = EventAttendees.objects.create(
            event=other_event,
            user='Other attendee',
            email='other-attendee@example.com',
        )
        attendee.avec_for = other_attendee
        with self.assertRaises(ValidationError):
            attendee.full_clean()


class EventTitleShineTests(TestCase):
    """The title_shine checkbox adds the title-shine class on the list and detail page."""

    def setUp(self):
        cache.clear()  # /events/ caches its list fragment for 60 seconds
        self.admin_user = Member.objects.create_superuser(
            username="shine-admin",
            password="pwd",
            email="shine@example.com",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
        )
        upcoming = timezone.now() + timezone.timedelta(days=1)
        common = {
            "author": self.admin_user,
            "published_time": timezone.now() - timezone.timedelta(seconds=1),
            "event_date_start": upcoming,
            "event_date_end": upcoming,
        }
        self.shiny = Event.objects.create(title="Shiny", slug="shiny", title_shine=True, **common)
        self.plain = Event.objects.create(title="Plain", slug="plain", **common)

    def test_new_events_do_not_shine_by_default(self):
        self.assertFalse(self.plain.title_shine)

    def test_index_marks_only_ticked_events(self):
        response = self.client.get(reverse("events:index"))

        # One ticked event of two, so the class appears exactly once.
        self.assertContains(response, "title-shine", count=1)

    def test_detail_title_shines_when_ticked(self):
        self.assertContains(self.client.get(self.shiny.get_absolute_url()), '<h2 class="header title-shine">')
        self.assertContains(self.client.get(self.plain.get_absolute_url()), '<h2 class="header">')

    @override_settings(TITLE_SHINE_ENABLED=True)
    def test_admin_shows_the_checkbox_when_enabled(self):
        self.client.force_login(self.admin_user)

        self.assertContains(self.client.get(reverse("admin:events_event_add")), 'name="title_shine"')
        self.assertContains(
            self.client.get(reverse("admin:events_event_change", args=[self.plain.pk])), 'name="title_shine"'
        )

    @override_settings(TITLE_SHINE_ENABLED=False)
    def test_admin_hides_the_checkbox_when_disabled(self):
        self.client.force_login(self.admin_user)

        self.assertNotContains(self.client.get(reverse("admin:events_event_add")), 'name="title_shine"')
        self.assertNotContains(
            self.client.get(reverse("admin:events_event_change", args=[self.plain.pk])), 'name="title_shine"'
        )

    @override_settings(TITLE_SHINE_ENABLED=False)
    def test_disabled_admin_form_leaves_a_ticked_event_alone(self):
        request = RequestFactory().get("/admin/events/event/change/")
        request.user = self.admin_user
        form_class = admin.site._registry[Event].get_form(request, self.shiny, change=True)
        self.assertNotIn("title_shine", form_class.base_fields)

        # Resubmit the change form exactly as rendered, the way an editor saving
        # an unrelated edit would.
        unbound = form_class(instance=self.shiny)
        data = {}
        for name, field in unbound.fields.items():
            value = unbound[name].value()
            if isinstance(field.widget, forms.CheckboxInput):
                if value:
                    data[name] = "on"
            elif value is not None:
                formatted = field.widget.format_value(field.prepare_value(value))
                if isinstance(formatted, list):  # Select widgets format to a list
                    formatted = formatted[0] if formatted else ""
                data[name] = formatted or ""
        form = form_class(data=data, instance=self.shiny)
        form.user = self.admin_user
        self.assertTrue(form.is_valid(), form.errors)
        form.save(commit=False).save()

        self.shiny.refresh_from_db()
        self.assertTrue(self.shiny.title_shine)


class TranslationAdminRegressionTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.admin_user = Member.objects.create_superuser(
            username="translation-admin",
            password="pwd",
            email="translation-admin@example.com",
            membership_type=self.membership_type,
        )
        self.request_factory = RequestFactory()

    def test_news_change_page_renders_translation_fields(self):
        category = Category.objects.create(name="News Category", slug="news-category")
        post = Post.objects.create(
            title="Translated Post",
            slug="translated-post",
            author=self.admin_user,
            category=category,
        )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:news_post_change", args=[post.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="title_sv"')
        self.assertContains(response, 'name="content_sv"')

    def test_news_translation_form_uses_ckeditor_widget_for_content_fields(self):
        category = Category.objects.create(name="Widget Category", slug="widget-category")
        post = Post.objects.create(
            title="Widget Post",
            slug="widget-post",
            author=self.admin_user,
            category=category,
        )
        request = self.request_factory.get(reverse("admin:news_post_change", args=[post.pk]))
        request.user = self.admin_user

        form_class = admin.site._registry[Post].get_form(request, obj=post)

        self.assertIsInstance(form_class.base_fields["content_sv"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_en"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_fi"].widget, CKEditor5Widget)

    @override_settings(LANGUAGES=(("sv", "Svenska"), ("en", "English")))
    def test_news_translation_form_hides_inactive_language_fields(self):
        category = Category.objects.create(name="Date Category", slug="date-category")
        post = Post.objects.create(
            title="Date Post",
            slug="date-post",
            author=self.admin_user,
            category=category,
        )
        request = self.request_factory.get(reverse("admin:news_post_change", args=[post.pk]))
        request.user = self.admin_user

        form_class = admin.site._registry[Post].get_form(request, obj=post)

        self.assertIn("content_sv", form_class.base_fields)
        self.assertIn("content_en", form_class.base_fields)
        self.assertNotIn("content_fi", form_class.base_fields)

    def test_event_translation_form_uses_ckeditor_widget_for_content_fields(self):
        event = Event.objects.create(
            title="Widget Event",
            slug="widget-event",
            author=self.admin_user,
        )
        request = self.request_factory.get(reverse("admin:events_event_change", args=[event.pk]))
        request.user = self.admin_user

        form_class = admin.site._registry[Event].get_form(request, obj=event)

        self.assertIsInstance(form_class.base_fields["content_sv"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_en"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_fi"].widget, CKEditor5Widget)

    def test_staticpage_nav_inline_renders_translation_fields(self):
        nav = StaticPageNav.objects.create(category_name="Menu")
        StaticUrl.objects.create(
            category=nav,
            title="Link",
            url="/example",
            dropdown_element=10,
        )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:staticpages_staticpagenav_change", args=[nav.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="staticurl_set-0-title_sv"')
        self.assertContains(response, 'name="staticurl_set-0-title_en"')
        self.assertContains(response, 'name="staticurl_set-0-title_fi"')

    @override_settings(LANGUAGES=(("sv", "Svenska"), ("en", "English")))
    def test_staticpage_nav_inline_hides_inactive_language_fields(self):
        nav = StaticPageNav.objects.create(category_name="Menu")
        StaticUrl.objects.create(
            category=nav,
            title="Link",
            url="/example",
            dropdown_element=10,
        )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:staticpages_staticpagenav_change", args=[nav.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="staticurl_set-0-title_sv"')
        self.assertContains(response, 'name="staticurl_set-0-title_en"')
        self.assertNotContains(response, 'name="staticurl_set-0-title_fi"', status_code=200)

    def test_staticpage_change_page_renders_translation_fields(self):
        page = StaticPage.objects.create(
            title="About",
            slug="about",
        )

        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("admin:staticpages_staticpage_change", args=[page.pk]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="title_sv"')
        self.assertContains(response, 'name="content_sv"')

    def test_staticpage_translation_form_uses_ckeditor_widget_for_content_fields(self):
        page = StaticPage.objects.create(
            title="Widget Page",
            slug="widget-page",
        )
        request = self.request_factory.get(reverse("admin:staticpages_staticpage_change", args=[page.pk]))
        request.user = self.admin_user

        form_class = admin.site._registry[StaticPage].get_form(request, obj=page)

        self.assertIsInstance(form_class.base_fields["content_sv"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_en"].widget, CKEditor5Widget)
        self.assertIsInstance(form_class.base_fields["content_fi"].widget, CKEditor5Widget)


class EventCapacityTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="capacity-author",
            password="pwd",
            membership_type=self.membership_type,
        )

    def test_child_event_uses_parent_attendance_for_capacity(self):
        parent = Event.objects.create(
            title="Parent Event",
            slug="parent-event",
            author=self.author,
            sign_up_max_participants=0,
        )
        child = Event.objects.create(
            title="Child Event",
            slug="child-event",
            author=self.author,
            parent=parent,
            sign_up_max_participants=1,
        )
        EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user="Registered",
            email="child@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertTrue(child.event_is_full())
        self.assertFalse(parent.event_is_full())

    def test_remaining_places_subtracts_existing_registrations(self):
        event = Event.objects.create(
            title="Limited Event",
            slug="limited-event",
            author=self.author,
            sign_up_max_participants=3,
        )
        EventAttendees.objects.create(
            event=event,
            user="Registered",
            email="registered@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertEqual(event.remaining_places(), 2)

    def test_child_event_remaining_places_uses_parent_attendance(self):
        parent = Event.objects.create(
            title="Parent Capacity Event",
            slug="parent-capacity-event",
            author=self.author,
        )
        child = Event.objects.create(
            title="Child Capacity Event",
            slug="child-capacity-event",
            author=self.author,
            parent=parent,
            sign_up_max_participants=2,
        )
        EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user="Registered",
            email="child-capacity@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertEqual(child.remaining_places(), 1)

    def test_parent_event_allows_overflow_signup_when_full(self):
        event = Event.objects.create(
            title="Full Parent Event",
            slug="full-parent-event",
            author=self.author,
            sign_up_max_participants=1,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=timezone.now() + timezone.timedelta(days=1),
        )
        EventAttendees.objects.create(
            event=event,
            user="Registered",
            email="registered-full-parent@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        response = self.client.post(
            reverse("events:detail", args=[event.slug]),
            {
                "user": "Reserve",
                "email": "reserve-parent@example.com",
                "terms_accepted": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(event.get_registrations().count(), 2)

    def test_child_event_rejects_signup_when_full(self):
        parent = Event.objects.create(
            title="Full Child Parent Event",
            slug="full-child-parent-event",
            author=self.author,
        )
        child = Event.objects.create(
            title="Full Child Event",
            slug="full-child-event",
            author=self.author,
            parent=parent,
            sign_up_max_participants=1,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=timezone.now() + timezone.timedelta(days=1),
        )
        EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user="Registered",
            email="registered-full-child@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        response = self.client.post(
            reverse("events:detail", args=[child.slug]),
            {
                "user": "Blocked",
                "email": "blocked-child@example.com",
                "terms_accepted": "on",
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(parent.get_registrations().count(), 1)

    def test_detail_page_renders_remaining_places_not_total_capacity(self):
        event = Event.objects.create(
            title="Rendered Capacity Event",
            slug="rendered-capacity-event",
            author=self.author,
            sign_up_max_participants=8,
            sign_up_deadline=timezone.now() + timezone.timedelta(days=1),
            event_date_end=timezone.now() + timezone.timedelta(days=1),
        )
        EventAttendees.objects.create(
            event=event,
            user="Registered",
            email="rendered-capacity@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        with translation.override("sv"):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, "Det finns 7 platser kvar!")
        self.assertNotContains(response, "Det finns 8 platser kvar!")

    def test_full_parent_event_detail_page_keeps_form_and_shows_reserve_list_warning(self):
        event = Event.objects.create(
            title="Full Rendered Event",
            slug="full-rendered-event",
            author=self.author,
            sign_up_max_participants=1,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=timezone.now() + timezone.timedelta(days=1),
        )
        EventAttendees.objects.create(
            event=event,
            user="Registered",
            email="registered-rendered@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        with translation.override("sv"):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="user"')
        self.assertContains(response, 'name="email"')
        self.assertContains(response, "Evenemanget är tyvärr fullt")
        self.assertContains(response, "reservlistan")

    def test_full_child_event_detail_page_hides_form_and_shows_warning(self):
        parent = Event.objects.create(
            title="Full Child Parent Rendered",
            slug="full-child-parent-rendered",
            author=self.author,
        )
        child = Event.objects.create(
            title="Full Child Rendered",
            slug="full-child-rendered",
            author=self.author,
            parent=parent,
            sign_up_max_participants=1,
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=timezone.now() + timezone.timedelta(days=1),
        )
        EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user="Registered",
            email="registered-child-rendered@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        with translation.override("sv"):
            response = self.client.get(reverse("events:detail", args=[child.slug]))

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="user"')
        self.assertContains(response, "Evenemanget är tyvärr fullt")

    def test_capacity_child_signup_takes_row_lock_based_on_db_state(self):
        # The lock decision must come from a fresh database read, not the
        # caller's (possibly stale) event object: a capacity-limited child
        # requires the lock even if the caller's instance says otherwise.
        parent = Event.objects.create(title='Lock Parent', slug='lock-parent', author=self.author)
        child = Event.objects.create(
            title='Lock Child',
            slug='lock-child',
            author=self.author,
            parent=parent,
            sign_up_max_participants=2,
        )
        stale = Event(pk=child.pk, title='Lock Child', slug='lock-child', author_id=self.author.pk)

        real_select_for_update = QuerySet.select_for_update
        locked_kwargs = []

        def locked_side_effect(self, *args, **kwargs):
            locked_kwargs.append(kwargs)
            return real_select_for_update(self, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=locked_side_effect):
            with CaptureQueriesContext(connection) as ctx:
                register_event_signup(stale, {'user': 'Locked', 'email': 'locked@example.com', 'anonymous': False})

        # The locked re-read must actually go through select_for_update, not
        # just be a second unlocked read.
        self.assertEqual(locked_kwargs, [{'of': ('self',)}])

        event_selects = [
            q for q in ctx.captured_queries if q['sql'].startswith('SELECT') and '"events_event"' in q['sql']
        ]
        self.assertEqual(len(event_selects), 2, 'capacity-limited child must fresh-read then locked re-read')
        # SQLite ignores select_for_update entirely (no FOR UPDATE emitted),
        # so the row-lock SQL can only be asserted against a supporting
        # backend; the wraps assertion above covers every backend.
        if connection.vendor == 'postgresql':
            self.assertTrue(
                any('FOR UPDATE' in q['sql'] for q in event_selects),
                'the locked re-read must carry SELECT ... FOR UPDATE',
            )

    def test_avec_signup_reserves_both_attendee_numbers_at_once(self):
        event = Event.objects.create(title='Avec Numbers', slug='avec-numbers', author=self.author)

        with CaptureQueriesContext(connection) as ctx:
            result = register_event_signup(
                event,
                {
                    'user': 'Primary',
                    'email': 'primary@example.com',
                    'anonymous': False,
                    'avec': True,
                    'avec_user': 'Avec',
                    'avec_email': 'avec@example.com',
                    'avec_anonymous': False,
                },
            )

        counter_updates = [
            q for q in ctx.captured_queries if 'attendee_nr_counter' in q['sql'] and 'UPDATE' in q['sql']
        ]
        self.assertEqual(len(counter_updates), 1)
        self.assertEqual(result.attendee.attendee_nr, 10)
        self.assertEqual(result.avec_attendee.attendee_nr, 20)
        event.refresh_from_db()
        self.assertEqual(event.attendee_nr_counter, 20)

    def test_allocator_advances_past_explicit_attendee_number(self):
        event = Event.objects.create(title='Imported Numbers', slug='imported-numbers', author=self.author)
        EventAttendees.objects.create(
            event=event,
            attendee_nr=100,
            user='Imported',
            email='imported@example.com',
            time_registered=timezone.now(),
        )

        attendee = EventAttendees.objects.create(event=event, user='Next', email='next@example.com')

        self.assertEqual(attendee.attendee_nr, 110)
        event.refresh_from_db()
        self.assertEqual(event.attendee_nr_counter, 110)

    def test_allocator_normalizes_non_step_ten_number(self):
        event = Event.objects.create(title='Legacy Numbers', slug='legacy-numbers', author=self.author)
        EventAttendees.objects.create(
            event=event,
            attendee_nr=15,
            user='Legacy',
            email='legacy@example.com',
        )

        attendee = EventAttendees.objects.create(event=event, user='Next', email='next-legacy@example.com')

        self.assertEqual(attendee.attendee_nr, 20)

    def test_attendee_nr_collision_is_retried_for_mixed_version_rollout(self):
        event = Event.objects.create(title='Race Event', slug='race-event', author=self.author)
        real_save = EventAttendees.save
        attempts = {'n': 0}

        def flaky_save(instance, *args, **kwargs):
            attempts['n'] += 1
            if attempts['n'] == 1:
                cause = Exception('simulated unique violation')
                cause.diag = SimpleNamespace(constraint_name='unique_attendee_nr_per_event')
                raise IntegrityError('duplicate key value violates unique constraint') from cause
            return real_save(instance, *args, **kwargs)

        with patch.object(EventAttendees, 'save', autospec=True, side_effect=flaky_save):
            result = register_event_signup(event, {'user': 'Racer', 'email': 'racer@example.com', 'anonymous': False})

        self.assertEqual(attempts['n'], 2)
        self.assertEqual(result.attendee.attendee_nr, 10)

    def test_duplicate_email_still_reported_not_retried(self):
        # An IntegrityError on the (event, email) constraint is a user error
        # and must surface as such, never as an attendee_nr retry.
        parent = Event.objects.create(title='Dup Parent', slug='dup-parent', author=self.author)
        event = Event.objects.create(
            title='Dup Event',
            slug='dup-event',
            author=self.author,
            parent=parent,
        )

        register_event_signup(event, {'user': 'First', 'email': 'dup@example.com', 'anonymous': False})
        with self.assertRaises(EventSignupError) as ctx:
            register_event_signup(event, {'user': 'Dup', 'email': 'dup@example.com', 'anonymous': False})
        self.assertIn('Det finns redan någon anmäld med denna email', str(ctx.exception.message))

    def test_unexpected_integrity_error_is_not_reported_as_duplicate_email(self):
        event = Event.objects.create(title='Integrity Event', slug='integrity-event', author=self.author)
        cause = Exception('other check constraint')
        cause.diag = SimpleNamespace(constraint_name='some_other_constraint')

        with patch.object(EventAttendees, 'save', autospec=True) as save:
            save.side_effect = IntegrityError('check constraint failed')
            save.side_effect.__cause__ = cause
            with self.assertRaises(IntegrityError):
                register_event_signup(event, {'user': 'User', 'email': 'user@example.com', 'anonymous': False})

    def test_unlimited_event_signup_skips_the_row_lock(self):
        event = Event.objects.create(title='Unlocked', slug='unlocked', author=self.author)

        with CaptureQueriesContext(connection) as ctx:
            register_event_signup(event, {'user': 'Unlocked', 'email': 'unlocked@example.com', 'anonymous': False})

        event_selects = [
            q for q in ctx.captured_queries if q['sql'].startswith('SELECT') and '"events_event"' in q['sql']
        ]
        self.assertEqual(len(event_selects), 1, 'unlimited event must only fresh-read, no locked re-read')


class AttendeeNrMigrationTests(TransactionTestCase):
    # Unapplies and reapplies events migration 0025, so it cannot run inside a
    # shared transaction; TransactionTestCase keeps the other tests isolated.
    # serialized_rollback restores the migration-seeded rows (membership types
    # etc.) that truncation removes, so later TestCase tests keep working.
    serialized_rollback = True

    def test_0025_repairs_duplicate_attendee_nrs(self):
        author = Member.objects.create_user(
            username="mig-author",
            password="pwd",
            email="mig-author@example.com",
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0024_event_event_pub_end_idx')])
        old_apps = executor.loader.project_state([('events', '0024_event_event_pub_end_idx')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldAttendee = old_apps.get_model('events', 'EventAttendees')
        parent = OldEvent.objects.create(title='Mig Parent', slug='mig-parent', author_id=author.pk)
        child = OldEvent.objects.create(title='Mig Child', slug='mig-child', author_id=author.pk, parent_id=parent.pk)
        for user, email, nr in [
            ('A', 'a@example.com', 10),
            ('B', 'b@example.com', 10),
            ('C', 'c@example.com', 20),
            ('D', 'd@example.com', 10),
        ]:
            OldAttendee.objects.create(
                event_id=parent.pk,
                original_event_id=child.pk,
                user=user,
                email=email,
                attendee_nr=nr,
                time_registered=timezone.now(),
            )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0025_eventattendees_unique_attendee_nr_per_event')])
        new_apps = executor.loader.project_state([('events', '0025_eventattendees_unique_attendee_nr_per_event')]).apps
        NewAttendee = new_apps.get_model('events', 'EventAttendees')

        rows = list(NewAttendee.objects.filter(event_id=parent.pk).order_by('pk').values_list('user', 'attendee_nr'))
        self.assertEqual(rows, [('A', 10), ('B', 20), ('C', 40), ('D', 30)])
        display_order = list(
            NewAttendee.objects.filter(event_id=parent.pk).order_by('attendee_nr').values_list('user', flat=True)
        )
        self.assertEqual(display_order, ['A', 'B', 'D', 'C'], 'repair must preserve the pre-repair display order')

        # The constraint must now actually exist and reject a colliding insert.
        with self.assertRaises(IntegrityError):
            NewAttendee.objects.create(
                event_id=parent.pk,
                original_event_id=child.pk,
                user='E',
                email='e@example.com',
                attendee_nr=rows[0][1],
                time_registered=timezone.now(),
            )

    def test_0025_repairs_duplicates_at_the_smallint_ceiling(self):
        # PositiveSmallIntegerField tops out at 32767; a duplicate at the top
        # of the range leaves no step-10 slot above it, so the whole event is
        # compacted into a fresh monotonic sequence instead of writing an
        # out-of-range value.
        author = Member.objects.create_user(
            username="mig-ceiling-author",
            password="pwd",
            email="mig-ceiling-author@example.com",
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0024_event_event_pub_end_idx')])
        old_apps = executor.loader.project_state([('events', '0024_event_event_pub_end_idx')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldAttendee = old_apps.get_model('events', 'EventAttendees')
        parent = OldEvent.objects.create(title='Mig Ceiling Parent', slug='mig-ceiling-parent', author_id=author.pk)
        for user, nr in [('X', 32750), ('Y', 32760), ('Z', 32760)]:
            OldAttendee.objects.create(
                event_id=parent.pk,
                user=user,
                email=f'{user.lower()}@example.com',
                attendee_nr=nr,
                time_registered=timezone.now(),
            )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0025_eventattendees_unique_attendee_nr_per_event')])
        new_apps = executor.loader.project_state([('events', '0025_eventattendees_unique_attendee_nr_per_event')]).apps
        NewAttendee = new_apps.get_model('events', 'EventAttendees')

        rows = list(NewAttendee.objects.filter(event_id=parent.pk).order_by('pk').values_list('user', 'attendee_nr'))
        self.assertEqual(rows, [('X', 10), ('Y', 20), ('Z', 30)])

        with self.assertRaises(IntegrityError):
            NewAttendee.objects.create(
                event_id=parent.pk,
                user='W',
                email='w@example.com',
                attendee_nr=10,
                time_registered=timezone.now(),
            )

    def test_0025_repairs_three_duplicates_at_the_smallint_ceiling(self):
        # Compaction must handle more than two duplicates of the same ceiling
        # number: a naive "wrap to the lowest free slot" would leave the third
        # copy untouched and AddConstraint would still fail.
        author = Member.objects.create_user(
            username="mig-triple-author",
            password="pwd",
            email="mig-triple-author@example.com",
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0024_event_event_pub_end_idx')])
        old_apps = executor.loader.project_state([('events', '0024_event_event_pub_end_idx')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldAttendee = old_apps.get_model('events', 'EventAttendees')
        parent = OldEvent.objects.create(
            title='Mig Ceiling Triple Parent', slug='mig-ceiling-triple-parent', author_id=author.pk
        )
        for user, nr in [('X', 32750), ('Y', 32760), ('Z', 32760), ('W', 32760)]:
            OldAttendee.objects.create(
                event_id=parent.pk,
                user=user,
                email=f'{user.lower()}@example.com',
                attendee_nr=nr,
                time_registered=timezone.now(),
            )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0025_eventattendees_unique_attendee_nr_per_event')])
        new_apps = executor.loader.project_state([('events', '0025_eventattendees_unique_attendee_nr_per_event')]).apps
        NewAttendee = new_apps.get_model('events', 'EventAttendees')

        rows = list(NewAttendee.objects.filter(event_id=parent.pk).order_by('pk').values_list('user', 'attendee_nr'))
        self.assertEqual(rows, [('X', 10), ('Y', 20), ('Z', 30), ('W', 40)])

    def test_0025_keeps_unique_numbers_including_zero(self):
        # Only repeated numbers are renumbered; a unique attendee_nr of 0 is a
        # valid PositiveSmallIntegerField value and must be left alone.
        author = Member.objects.create_user(
            username="mig-zero-author",
            password="pwd",
            email="mig-zero-author@example.com",
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0024_event_event_pub_end_idx')])
        old_apps = executor.loader.project_state([('events', '0024_event_event_pub_end_idx')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldAttendee = old_apps.get_model('events', 'EventAttendees')
        parent = OldEvent.objects.create(title='Mig Zero Parent', slug='mig-zero-parent', author_id=author.pk)
        for user, nr in [('A', 0), ('B', 10), ('C', 10)]:
            OldAttendee.objects.create(
                event_id=parent.pk,
                user=user,
                email=f'{user.lower()}@example.com',
                attendee_nr=nr,
                time_registered=timezone.now(),
            )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0025_eventattendees_unique_attendee_nr_per_event')])
        new_apps = executor.loader.project_state([('events', '0025_eventattendees_unique_attendee_nr_per_event')]).apps
        NewAttendee = new_apps.get_model('events', 'EventAttendees')

        rows = list(NewAttendee.objects.filter(event_id=parent.pk).order_by('pk').values_list('user', 'attendee_nr'))
        self.assertEqual(rows, [('A', 0), ('B', 10), ('C', 20)])

    def test_0026_adds_counter_and_widens_attendee_number(self):
        author = Member.objects.create_user(
            username='mig-counter-author',
            password='pwd',
            email='mig-counter-author@example.com',
        )
        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0025_eventattendees_unique_attendee_nr_per_event')])
        old_apps = executor.loader.project_state([('events', '0025_eventattendees_unique_attendee_nr_per_event')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldAttendee = old_apps.get_model('events', 'EventAttendees')
        event = OldEvent.objects.create(title='Mig Counter', slug='mig-counter', author_id=author.pk)
        OldAttendee.objects.create(
            event_id=event.pk,
            user='Existing',
            email='existing@example.com',
            attendee_nr=32760,
            time_registered=timezone.now(),
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0026_event_attendee_nr_counter')])
        new_apps = executor.loader.project_state([('events', '0026_event_attendee_nr_counter')]).apps
        NewEvent = new_apps.get_model('events', 'Event')
        NewAttendee = new_apps.get_model('events', 'EventAttendees')

        self.assertEqual(NewEvent._meta.get_field('attendee_nr_counter').get_internal_type(), 'PositiveBigIntegerField')
        self.assertEqual(NewAttendee._meta.get_field('attendee_nr').get_internal_type(), 'PositiveBigIntegerField')
        self.assertEqual(NewEvent.objects.get(pk=event.pk).attendee_nr_counter, 0)
        self.assertEqual(NewAttendee.objects.get(event_id=event.pk).attendee_nr, 32760)


class SignupCancellingMigrationTests(TransactionTestCase):
    # Unapplies and reapplies events migration 0030, so it cannot run inside a
    # shared transaction. serialized_rollback restores the rows truncation
    # removes, as in AttendeeNrMigrationTests.
    serialized_rollback = True

    def test_0030_turns_self_cancellation_off_for_existing_events(self):
        # The field has defaulted to on since the beginning without anything
        # reading it, so leaving the stored values alone would switch
        # self-cancellation on for every event the moment this release ships.
        author = Member.objects.create_user(username='mig-cancelling-author', password='pwd')

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0029_event_event_date_start_idx_and_more')])
        old_apps = executor.loader.project_state([('events', '0029_event_event_date_start_idx_and_more')]).apps
        OldEvent = old_apps.get_model('events', 'Event')
        OldEvent.objects.create(title='Old on', slug='mig-cancelling-on', author_id=author.pk, sign_up_cancelling=True)
        OldEvent.objects.create(
            title='Old off', slug='mig-cancelling-off', author_id=author.pk, sign_up_cancelling=False
        )

        executor = MigrationExecutor(connection)
        executor.migrate([('events', '0030_signup_cancelling_opt_in')])
        new_apps = executor.loader.project_state([('events', '0030_signup_cancelling_opt_in')]).apps
        NewEvent = new_apps.get_model('events', 'Event')

        self.assertEqual(
            list(NewEvent.objects.order_by('slug').values_list('sign_up_cancelling', flat=True)),
            [False, False],
        )


class AttendeeNrConcurrencyTests(TransactionTestCase):
    # Real PostgreSQL coverage for atomic per-event number allocation and the
    # capacity lock. The wait is confirmed by polling pg_stat_activity on a
    # separate autocommit connection (PG 15+ caches stats snapshots inside a
    # transaction, so the holding connection could never observe it).
    # SQLite cannot run concurrent transactions, so these tests only run on
    # PostgreSQL (e.g. the dev stack's postgres via
    # DJANGO_SETTINGS_MODULE=core.settings.date). serialized_rollback restores
    # the migration-seeded rows (membership types etc.) that truncation
    # removes, so later TestCase tests keep working.
    serialized_rollback = True

    def setUp(self):
        self.author = Member.objects.create_user(
            username="concurrency-author",
            password="pwd",
            email="concurrency-author@example.com",
        )

    def _start_signup_thread(self, event, cleaned_data):
        outcome = {}

        def run():
            try:
                from django.db import connection as thread_connection

                thread_connection.force_debug_cursor = True
                with thread_connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    outcome['pid'] = cursor.fetchone()[0]
                outcome['result'] = register_event_signup(event, cleaned_data)
                outcome['queries'] = [q['sql'] for q in thread_connection.queries]
            except Exception as exc:
                outcome['error'] = exc
            finally:
                from django.db import connection as thread_connection

                thread_connection.close()

        thread = threading.Thread(target=run)
        thread.start()
        return thread, outcome

    def _poll_connection(self):
        # A fresh wrapper over the test database settings: the connection is
        # autocommit, so each pg_stat_activity read is its own transaction and
        # gets a fresh stats snapshot.
        from django.db.backends.postgresql.base import DatabaseWrapper

        return DatabaseWrapper(connection.settings_dict.copy(), alias='default')

    def _wait_for_lock(self, pid, poll_conn, timeout=15):
        # The poll targets the signup thread's exact backend PID: pg_stat_activity
        # snapshots are cached for the duration of a transaction (PG 15+
        # stats_fetch_consistency), so polling on the holding connection would
        # never see the wait, and a pid-scoped query cannot false-positive on
        # unrelated backends in the same database.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with poll_conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT count(*)
                    FROM pg_stat_activity
                    WHERE pid = %s
                      AND datname = current_database()
                      AND wait_event_type = 'Lock'
                    """,
                    [pid],
                )
                if cursor.fetchone()[0] > 0:
                    return True
            time.sleep(0.05)
        return False

    @skipUnless(connection.vendor == 'postgresql', 'requires PostgreSQL for concurrent transactions')
    def test_counter_update_serializes_without_signup_retry(self):
        parent = Event.objects.create(title='Race Parent', slug='race-parent-pg', author=self.author)
        event = Event.objects.create(title='Race Event', slug='race-event-pg', author=self.author, parent=parent)

        thread = None
        poll_conn = self._poll_connection()
        try:
            with transaction.atomic():
                Event.objects.filter(pk=parent.pk).update(attendee_nr_counter=10)
                thread, outcome = self._start_signup_thread(
                    event, {'user': 'Racer', 'email': 'racer@example.com', 'anonymous': False}
                )
                while 'pid' not in outcome and thread.is_alive():
                    time.sleep(0.01)
                blocked = self._wait_for_lock(outcome['pid'], poll_conn) if 'pid' in outcome else False
        finally:
            if thread is not None:
                thread.join(timeout=30)
            poll_conn.close()

        self.assertFalse(thread.is_alive(), 'signup thread must finish')
        self.assertNotIn('error', outcome, f'signup thread failed: {outcome.get("error")}')
        self.assertTrue(blocked, 'the allocator must wait for the event counter row')
        self.assertNotIn('ROLLBACK', outcome['queries'], 'atomic allocation must not retry the signup transaction')
        self.assertEqual(outcome['result'].attendee.attendee_nr, 20)
        parent.refresh_from_db()
        self.assertEqual(parent.attendee_nr_counter, 20)

    @skipUnless(connection.vendor == 'postgresql', 'requires PostgreSQL for concurrent transactions')
    def test_avec_reserves_two_numbers_in_one_counter_update(self):
        parent = Event.objects.create(title='Avec Parent', slug='avec-parent-pg', author=self.author)
        event = Event.objects.create(title='Avec Event', slug='avec-event-pg', author=self.author, parent=parent)

        thread = None
        poll_conn = self._poll_connection()
        try:
            with transaction.atomic():
                Event.objects.filter(pk=parent.pk).update(attendee_nr_counter=20)
                thread, outcome = self._start_signup_thread(
                    event,
                    {
                        'user': 'Racer',
                        'email': 'racer@example.com',
                        'anonymous': False,
                        'avec': True,
                        'avec_user': 'Plus One',
                        'avec_email': 'plus@example.com',
                        'avec_anonymous': False,
                    },
                )
                while 'pid' not in outcome and thread.is_alive():
                    time.sleep(0.01)
                blocked = self._wait_for_lock(outcome['pid'], poll_conn) if 'pid' in outcome else False
        finally:
            if thread is not None:
                thread.join(timeout=30)
            poll_conn.close()

        self.assertFalse(thread.is_alive(), 'signup thread must finish')
        self.assertNotIn('error', outcome, f'signup thread failed: {outcome.get("error")}')
        self.assertTrue(blocked, 'the allocator must wait for the event counter row')
        self.assertNotIn('ROLLBACK', outcome['queries'])
        self.assertEqual(outcome['result'].attendee.attendee_nr, 30)
        self.assertEqual(outcome['result'].avec_attendee.attendee_nr, 40)
        nrs = list(
            EventAttendees.objects.filter(event=parent).order_by('attendee_nr').values_list('attendee_nr', flat=True)
        )
        self.assertEqual(nrs, [30, 40])

    @skipUnless(connection.vendor == 'postgresql', 'requires PostgreSQL for concurrent transactions')
    def test_final_child_event_place_is_serialized_by_row_lock(self):
        # Two signups racing for the last remaining child-event place: the
        # locked re-read must serialize the capacity check on the child row,
        # so the second signup blocks while the lock is held and only one
        # attendee ends up occupying the final place. Without the lock the
        # second signup could pass the capacity check against a stale count
        # and oversubscribe the event.
        parent = Event.objects.create(title='Cap Parent', slug='cap-parent-pg', author=self.author)
        child = Event.objects.create(
            title='Cap Child',
            slug='cap-child-pg',
            author=self.author,
            parent=parent,
            sign_up_max_participants=1,
        )

        thread = None
        poll_conn = self._poll_connection()
        try:
            with transaction.atomic():
                # Hold the child's row lock; the signup's locked re-read must
                # block here instead of checking capacity against an
                # unlocked read.
                Event.objects.select_for_update().get(pk=child.pk)
                thread, outcome = self._start_signup_thread(
                    child, {'user': 'First', 'email': 'first@example.com', 'anonymous': False}
                )
                while 'pid' not in outcome and thread.is_alive():
                    time.sleep(0.01)
                blocked = self._wait_for_lock(outcome['pid'], poll_conn) if 'pid' in outcome else False
        finally:
            if thread is not None:
                thread.join(timeout=30)
            poll_conn.close()

        self.assertFalse(thread.is_alive(), 'signup thread must finish')
        self.assertNotIn('error', outcome, f'signup thread failed: {outcome.get("error")}')
        self.assertTrue(blocked, 'the signup must block on the child row lock until the hold is released')
        self.assertEqual(outcome['result'].attendee.attendee_nr, 10)
        self.assertEqual(EventAttendees.objects.filter(event=parent).count(), 1)
        self.assertEqual(child.remaining_places(), 0)

        with self.assertRaises(EventSignupError):
            register_event_signup(child, {'user': 'Second', 'email': 'second@example.com', 'anonymous': False})


@override_settings(CONTENT_VARIABLES={**settings.CONTENT_VARIABLES, "INTERNATIONAL_EVENT_SLUGS": ["intl-slug"]})
class EventFormBuilderTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="form-author",
            password="pwd",
            membership_type=self.membership_type,
        )
        self.event = Event.objects.create(
            title="International Event",
            slug="intl-slug",
            author=self.author,
            sign_up_avec=True,
        )
        EventRegistrationForm.objects.create(
            event=self.event,
            name="meal",
            type="select",
            choice_list='fish,veg',
            required=True,
            choice_number=10,
        )
        EventRegistrationForm.objects.create(
            event=self.event,
            name="notes",
            type="text",
            required=False,
            choice_number=20,
        )
        EventRegistrationForm.objects.create(
            event=self.event,
            name="hidden",
            type="checkbox",
            required=False,
            hide_for_avec=True,
            choice_number=30,
        )

    def test_dynamic_form_contains_expected_fields_and_labels(self):
        form_class = self.event.make_registration_form()
        form = form_class()

        expected_order = [
            "user",
            "email",
            "anonymous",
            "meal",
            "notes",
            "hidden",
            "terms_accepted",
            "avec",
            "avec_user",
            "avec_email",
            "avec_anonymous",
            "avec_meal",
            "avec_notes",
        ]
        self.assertEqual(list(form.base_fields.keys()), expected_order)
        self.assertEqual(form.base_fields["user"].label, "Nimi/Namn/Name")
        self.assertEqual(form.base_fields["anonymous"].label, "Anonyymi/Anonym/Anonymous")
        self.assertNotIn("avec_hidden", form.base_fields)
        self.assertTrue(self.event.require_registration_terms)

    def test_dynamic_form_omits_terms_field_when_disabled(self):
        self.event.require_registration_terms = False
        self.event.save()

        form_class = self.event.make_registration_form()
        form = form_class()

        self.assertNotIn("terms_accepted", form.base_fields)

    @override_settings(REGISTRATION_TERMS_ENABLED=False)
    def test_terms_field_absent_when_feature_disabled(self):
        form_class = self.event.make_registration_form()
        form = form_class()

        self.assertNotIn("terms_accepted", form.base_fields)

    def test_terms_field_falls_back_to_swedish_for_finnish_language(self):
        with translation.override("fi"):
            form_class = self.event.make_registration_form()
            form = form_class()

        terms_field = form.base_fields["terms_accepted"]
        self.assertIn("anmälningsvillkoren för evenemanget", str(terms_field.label))
        self.assertIn("Jämlikhetsplan", str(terms_field.help_text))

    def test_get_registration_form_returns_empty_queryset_when_no_questions(self):
        event = Event.objects.create(
            title="No Questions Event",
            slug="no-questions-event",
            author=self.author,
        )

        result = event.get_registration_form()

        self.assertFalse(result.exists())
        self.assertEqual(list(result), [])


class EventNumberingTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="number-author",
            password="pwd",
            membership_type=self.membership_type,
        )
        self.event = Event.objects.create(
            title="Numbered Event",
            slug="numbered-event",
            author=self.author,
        )

    def test_choice_numbers_increment_by_ten(self):
        first = EventRegistrationForm.objects.create(event=self.event, name="first")
        second = EventRegistrationForm.objects.create(event=self.event, name="second")
        self.assertEqual(first.choice_number, 10)
        self.assertEqual(second.choice_number, 20)

        first.delete()
        third = EventRegistrationForm.objects.create(event=self.event, name="third")
        self.assertEqual(third.choice_number, 30)

    def test_attendee_numbers_and_preferences(self):
        attendee1 = EventAttendees.objects.create(
            event=self.event,
            user="First",
            email="first@example.com",
            preferences=[],
            time_registered=None,
        )
        attendee2 = EventAttendees.objects.create(
            event=self.event,
            user="Second",
            email="second@example.com",
            preferences=[],
            time_registered=None,
        )
        self.assertEqual(attendee1.attendee_nr, 10)
        self.assertEqual(attendee2.attendee_nr, 20)

        attendee1.delete()
        attendee3 = EventAttendees.objects.create(
            event=self.event,
            user="Third",
            email="third@example.com",
            preferences=[],
            time_registered=None,
        )
        self.assertEqual(attendee3.attendee_nr, 30)
        self.assertEqual(attendee3.preferences, {})
        self.assertIsNotNone(attendee3.time_registered)

    def test_attendee_numbers_continue_past_smallint_range(self):
        EventAttendees.objects.create(
            event=self.event,
            attendee_nr=32770,
            user='Large Event Attendee',
            email='large@example.com',
        )

        attendee = EventAttendees.objects.create(
            event=self.event,
            user='Next Attendee',
            email='next-large@example.com',
        )

        self.assertEqual(attendee.attendee_nr, 32780)


class EventTemplateSelectionTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="template-author",
            password="pwd",
            membership_type=self.membership_type,
        )

    def test_title_based_template_selected(self):
        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/arsfest.html")

    def test_slug_based_template_selected(self):
        event = Event.objects.create(
            title="Generic",
            slug="baal",
            author=self.author,
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/baal_detail.html")

    def test_baal_template_uses_event_and_association_branding(self):
        event = Event.objects.create(
            title="Spring Ball",
            slug="spring-ball",
            author=self.author,
            template="events/baal_detail.html",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, "Spring Ball")
        self.assertContains(response, "HQKK_2.png")
        self.assertContains(response, "Kemistbaal")

    def test_wappmiddag_template_uses_event_and_association_branding(self):
        event = Event.objects.create(
            title="Spring Dinner",
            slug="spring-dinner",
            author=self.author,
            template="events/wappmiddag.html",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, "Spring Dinner")
        self.assertContains(response, 'class="header-logo"')
        self.assertContains(response, "ballong_black.png")
        self.assertNotContains(response, "Teknologwappmiddag")

    def test_selected_template_is_used_for_generic_event(self):
        event = Event.objects.create(
            title="Generic",
            slug="generic-selected-template",
            author=self.author,
            template="events/arsfest.html",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/arsfest.html")

    def test_selected_template_takes_precedence_over_legacy_mapping(self):
        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest-selected-template",
            author=self.author,
            template="events/wappmiddag.html",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/wappmiddag.html")

    def test_blank_template_uses_normal_detail_page_for_generic_event(self):
        event = Event.objects.create(
            title="Generic",
            slug="generic-default-template",
            author=self.author,
            template="",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/detail.html")

    def test_selected_arsfest_invalid_signup_uses_arsfest_template(self):
        event = Event.objects.create(
            title="Generic",
            slug="selected-arsfest-invalid",
            author=self.author,
            published_time=timezone.now(),
            sign_up_members=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_others=timezone.now() - timezone.timedelta(seconds=1),
            sign_up_deadline=(timezone.now() + timezone.timedelta(days=7)),
            template="events/arsfest.html",
        )
        invalid_content = {'user': 'person', 'email': 'invalid-email'}
        response = self.client.post(reverse("events:detail", args=[event.slug]), invalid_content)

        self.assertEqual(response.status_code, 400)
        self.assertTemplateUsed(response, "events/arsfest.html")

    def test_sf_arsfest_uses_sf_branding_not_date_fallback(self):
        sf_settings = importlib.import_module("core.settings.sf")

        event = Event.objects.create(
            title="SF:s Årsfest",
            slug="arsfest",
            author=self.author,
        )
        with override_settings(
            TEMPLATES=sf_settings.TEMPLATES,
            STATICFILES_DIRS=sf_settings.STATICFILES_DIRS,
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertTemplateUsed(response, "events/arsfest.html")
        self.assertContains(response, "SF_logo_Tran.svg")
        self.assertContains(response, "SF:s Årsfest")
        self.assertNotContains(response, "DaTe XXVII")
        self.assertNotContains(response, "albin.png")

    def test_sf_arsfest_uses_the_shared_tab_rules(self):
        sf_settings = importlib.import_module("core.settings.sf")

        with_signups = Event.objects.create(
            title="SF:s Årsfest",
            slug="sf-arsfest-with-signups",
            author=self.author,
            template="events/arsfest.html",
            sign_up=True,
        )
        without_signups = Event.objects.create(
            title="SF:s Årsfest",
            slug="sf-arsfest-without-signups",
            author=self.author,
            template="events/arsfest.html",
            sign_up=False,
        )
        with override_settings(
            TEMPLATES=sf_settings.TEMPLATES,
            STATICFILES_DIRS=sf_settings.STATICFILES_DIRS,
        ):
            signup_response = self.client.get(reverse("events:detail", args=[with_signups.slug]))
            info_response = self.client.get(reverse("events:detail", args=[without_signups.slug]))

        self.assertTemplateUsed(signup_response, "events/arsfest.html")
        self.assertContains(signup_response, 'data-nav="anmalan"')
        self.assertContains(signup_response, 'data-nav="attendee-list"')
        self.assertContains(info_response, 'data-nav="main"')
        self.assertNotContains(info_response, 'data-nav="anmalan"')
        self.assertNotContains(info_response, 'data-nav="attendee-list"')

    def test_common_arsfest_keeps_the_signup_tab(self):
        kk_settings = importlib.import_module("core.settings.kk")

        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
        )
        with override_settings(
            TEMPLATES=kk_settings.TEMPLATES,
            STATICFILES_DIRS=kk_settings.STATICFILES_DIRS,
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, 'data-nav="anmalan"')

    def test_every_arsfest_layout_follows_the_event_settings(self):
        layouts = (
            ("kk", "core.settings.kk"),
            ("sf", "core.settings.sf"),
            ("date", "core.settings.date"),
            ("biocum", "core.settings.biocum"),
            ("pulterit", "core.settings.pulterit"),
        )
        events = {
            "with-signups": Event.objects.create(
                title="Årsfest",
                slug="layout-with-signups",
                author=self.author,
                template="events/arsfest.html",
                sign_up=True,
            ),
            "without-signups": Event.objects.create(
                title="Årsfest",
                slug="layout-without-signups",
                author=self.author,
                template="events/arsfest.html",
                sign_up=False,
            ),
            "finished": Event.objects.create(
                title="Årsfest",
                slug="layout-finished",
                author=self.author,
                template="events/arsfest.html",
                sign_up=True,
                event_date_end=timezone.now() - timezone.timedelta(days=3),
            ),
            "with-registrations": Event.objects.create(
                title="Årsfest",
                slug="layout-with-registrations",
                author=self.author,
                template="events/arsfest.html",
                sign_up=False,
            ),
        }
        EventAttendees.objects.create(
            event=events["with-registrations"],
            user="Guest",
            email="layout-registration@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        expected_tabs = {
            "with-signups": (True, True),
            "without-signups": (False, False),
            "finished": (True, False),
            "with-registrations": (False, True),
        }

        for layout, module_name in layouts:
            settings_module = importlib.import_module(module_name)
            with override_settings(
                TEMPLATES=settings_module.TEMPLATES,
                STATICFILES_DIRS=settings_module.STATICFILES_DIRS,
            ):
                for event_name, event in events.items():
                    response = self.client.get(reverse("events:detail", args=[event.slug]))
                    has_signup_tab, has_attendee_tab = expected_tabs[event_name]
                    with self.subTest(layout=layout, event=event_name):
                        self.assertTemplateUsed(response, "events/arsfest.html")
                        if has_signup_tab:
                            self.assertContains(response, 'data-nav="anmalan"')
                            self.assertContains(response, 'id="sign-up"')
                        else:
                            self.assertNotContains(response, 'data-nav="anmalan"')
                            self.assertNotContains(response, 'id="sign-up"')
                        if has_attendee_tab:
                            self.assertContains(response, 'data-nav="attendee-list"')
                        else:
                            self.assertNotContains(response, 'data-nav="attendee-list"')

    def test_show_attendee_tab_ignores_a_siblings_registrations(self):
        parent = Event.objects.create(
            title="Årsfest",
            slug="attendee-tab-parent",
            author=self.author,
            sign_up=False,
        )
        child = Event.objects.create(
            title="Årsfest gäster",
            slug="attendee-tab-child",
            author=self.author,
            sign_up=False,
            parent=parent,
        )
        sibling = Event.objects.create(
            title="Årsfest personal",
            slug="attendee-tab-sibling",
            author=self.author,
            sign_up=False,
            parent=parent,
        )
        EventAttendees.objects.create(
            event=parent,
            original_event=sibling,
            user="Sibling Guest",
            email="sibling@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertFalse(child.show_attendee_tab())
        self.assertTrue(sibling.show_attendee_tab())

        EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user="Child Guest",
            email="child@example.com",
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertTrue(child.show_attendee_tab())

    def test_show_attendee_tab_follows_signups_registrations_and_event_age(self):
        without_signups = Event.objects.create(
            title="Info Page",
            slug="info-page",
            author=self.author,
            sign_up=False,
        )
        self.assertFalse(without_signups.show_attendee_tab())

        with_signups = Event.objects.create(
            title="Party",
            slug="party",
            author=self.author,
            sign_up=True,
        )
        self.assertTrue(with_signups.show_attendee_tab())

        EventAttendees.objects.create(
            event=without_signups,
            user="Guest",
            email="guest@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        self.assertTrue(without_signups.show_attendee_tab())

        finished = Event.objects.create(
            title="Finished Party",
            slug="finished-party",
            author=self.author,
            sign_up=True,
            event_date_end=timezone.now() - timezone.timedelta(days=3),
        )
        self.assertFalse(finished.show_attendee_tab())

    def test_arsfest_page_shows_both_tabs_when_signups_are_enabled(self):
        kk_settings = importlib.import_module("core.settings.kk")

        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
            sign_up=True,
        )
        with override_settings(
            TEMPLATES=kk_settings.TEMPLATES,
            STATICFILES_DIRS=kk_settings.STATICFILES_DIRS,
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, 'data-nav="anmalan"')
        self.assertContains(response, 'data-nav="attendee-list"')
        self.assertContains(response, 'id="sign-up"')

    def test_arsfest_page_without_signups_shows_no_registration_tabs(self):
        kk_settings = importlib.import_module("core.settings.kk")

        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
            sign_up=False,
        )
        with override_settings(
            TEMPLATES=kk_settings.TEMPLATES,
            STATICFILES_DIRS=kk_settings.STATICFILES_DIRS,
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, 'data-nav="main"')
        self.assertNotContains(response, 'data-nav="anmalan"')
        self.assertNotContains(response, 'data-nav="attendee-list"')
        self.assertNotContains(response, 'id="sign-up"')

    def test_arsfest_page_keeps_the_attendee_tab_for_editor_added_registrations(self):
        kk_settings = importlib.import_module("core.settings.kk")

        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
            sign_up=False,
        )
        EventAttendees.objects.create(
            event=event,
            user="Guest",
            email="guest@example.com",
            time_registered=timezone.now(),
            preferences={},
        )
        with override_settings(
            TEMPLATES=kk_settings.TEMPLATES,
            STATICFILES_DIRS=kk_settings.STATICFILES_DIRS,
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertNotContains(response, 'data-nav="anmalan"')
        self.assertContains(response, 'data-nav="attendee-list"')

    def test_date_arsfest_page_hides_registration_tabs_without_signups(self):
        event = Event.objects.create(
            title="Årsfest",
            slug="arsfest",
            author=self.author,
            sign_up=False,
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertContains(response, 'data-nav="main"')
        self.assertNotContains(response, 'data-nav="anmalan"')
        self.assertNotContains(response, 'data-nav="attendee-list"')

    def test_passcode_template_used_when_locked(self):
        event = Event.objects.create(
            title="Secret Event",
            slug="secret-event",
            author=self.author,
            passcode="secret",
        )
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertTemplateUsed(response, "events/event_passcode.html")

    def test_detail_page_renders_when_image_url_cannot_be_resolved(self):
        event = Event.objects.create(
            title="Broken Image Event",
            slug="broken-image-event",
            author=self.author,
            image="events/broken.jpg",
        )

        with patch(
            "django.db.models.fields.files.FieldFile.url",
            new_callable=PropertyMock,
            side_effect=RuntimeError("broken storage"),
        ):
            response = self.client.get(reverse("events:detail", args=[event.slug]))

        self.assertEqual(response.status_code, 200)


class EventBackgroundImageLayoutTests(TestCase):
    def setUp(self):
        self.membership_type = MembershipType.objects.get(pk=ORDINARY_MEMBER)
        self.author = Member.objects.create_user(
            username="background-author",
            password="pwd",
            membership_type=self.membership_type,
        )

    def _create_event(self, slug, **kwargs):
        return Event.objects.create(title="Background Event", slug=slug, author=self.author, **kwargs)

    def _get_detail(self, event):
        response = self.client.get(reverse("events:detail", args=[event.slug]))
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "events/detail.html")
        return response

    def test_existing_and_new_events_default_to_the_full_layout(self):
        field = Event._meta.get_field("background_image_layout")

        self.assertEqual(self._create_event("default-layout").background_image_layout, BackgroundImageLayout.FULL)
        # The previous release inserts into the shared database during a blue-green
        # deploy without knowing the column, so the default must live in the database too.
        self.assertEqual(field.db_default.value, BackgroundImageLayout.FULL)

    def test_full_layout_renders_a_viewport_sized_picture(self):
        event = self._create_event("full-layout", image="events/background.jpg")

        response = self._get_detail(event)

        self.assertContains(response, "events/css/background.css")
        self.assertContains(response, 'class="background-img event-bg event-bg--full"')
        self.assertContains(response, '<img class="event-bg__full" src="/media/events/background.jpg" alt="">')
        self.assertNotContains(response, "event-bg__side")
        self.assertNotContains(response, "event-bg__banner")
        # The picture is no longer injected into an inline stylesheet.
        self.assertNotContains(response, "background: url(")

    def test_sides_layout_renders_both_sides_and_a_narrow_screen_banner(self):
        event = self._create_event(
            "sides-layout",
            image="events/background.jpg",
            background_image_layout=BackgroundImageLayout.SIDES,
        )

        response = self._get_detail(event)
        html = response.content.decode()

        self.assertContains(response, 'class="background-img event-bg event-bg--sides"')
        self.assertIn("event-bg__side--left", html)
        self.assertIn("event-bg__side--right", html)
        self.assertIn('class="event-bg__banner"', html)
        self.assertEqual(html.count('src="/media/events/background.jpg"'), 3)
        self.assertNotIn("event-bg__full", html)
        # The banner sits above the title so narrow screens see it first.
        self.assertLess(html.index('class="event-bg__banner"'), html.index('<h2 class="header">'))

    def test_picture_colour_tints_the_page_background(self):
        event = self._create_event("tinted", image="events/background.jpg", background_image_color="#95283b")

        response = self._get_detail(event)

        self.assertContains(response, "event-bg--full event-bg--tinted")
        self.assertContains(response, 'style="--event-bg-color: #95283b"')

    def test_picture_without_colour_keeps_the_page_background(self):
        response = self._get_detail(self._create_event("untinted", image="events/background.jpg"))

        self.assertNotContains(response, "event-bg--tinted")
        self.assertNotContains(response, "--event-bg-color")

    def test_event_without_picture_renders_no_background_markup(self):
        event = self._create_event("no-background", background_image_layout=BackgroundImageLayout.SIDES)

        response = self._get_detail(event)

        self.assertContains(response, 'class="background-img"')
        self.assertNotContains(response, "events/css/background.css")
        self.assertNotContains(response, "event-bg")

    def test_unresolvable_picture_renders_the_page_without_background_markup(self):
        event = self._create_event("broken-background", image="events/missing.jpg")

        with patch(
            "django.db.models.fields.files.FieldFile.url",
            new_callable=PropertyMock,
            side_effect=ValueError("missing file"),
        ):
            response = self._get_detail(event)

        self.assertNotContains(response, "event-bg")
        self.assertContains(response, "Background Event")

    def test_editor_forms_offer_the_layout_choice(self):
        for form_class in (EventCreationForm, EventEditForm):
            with self.subTest(form=form_class.__name__):
                field = form_class.base_fields["background_image_layout"]
                self.assertEqual(
                    [value for value, _label in field.choices],
                    [BackgroundImageLayout.FULL, BackgroundImageLayout.SIDES],
                )

    def test_admin_add_page_shows_the_layout_choice(self):
        admin_user = Member.objects.create_superuser(
            username="background-admin",
            password="pwd",
            email="background-admin@example.com",
            membership_type=self.membership_type,
        )
        self.client.force_login(admin_user)

        response = self.client.get(reverse("admin:events_event_add"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="background_image_layout"')


class EventBackgroundImageResizeTests(TestCase):
    def setUp(self):
        media_root = tempfile.TemporaryDirectory()
        self.addCleanup(media_root.cleanup)
        media_override = override_settings(MEDIA_ROOT=media_root.name)
        media_override.enable()
        self.addCleanup(media_override.disable)
        self.author = Member.objects.create_user(
            username="resize-author",
            password="pwd",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
        )

    def _upload(self, size, image_format="JPEG", name="poster.jpg", mode="RGB", exif=None):
        buffer = BytesIO()
        options = {"exif": exif} if exif is not None else {}
        Image.new(mode, size, "navy").save(buffer, format=image_format, **options)
        return SimpleUploadedFile(name, buffer.getvalue())

    def _stored(self, upload, slug="resize-event"):
        event = Event.objects.create(title="Resize", slug=slug, author=self.author, image=upload)
        event.refresh_from_db()
        with event.image.open("rb"), Image.open(event.image) as stored:
            return event, stored.size, stored.format

    def test_large_landscape_photo_shrinks_to_1920_on_its_long_edge_keeping_its_shape(self):
        _event, size, image_format = self._stored(self._upload((4032, 3024)))

        self.assertEqual(size, (1920, 1440))
        self.assertEqual(image_format, "JPEG")

    def test_wide_and_portrait_pictures_are_limited_by_their_long_edge_without_cropping(self):
        self.assertEqual(self._stored(self._upload((3840, 1080)), "wide")[1], (1920, 540))
        # An A4 poster keeps enough height for the sides layout and the phone banner.
        self.assertEqual(self._stored(self._upload((2480, 3508)), "poster")[1], (1357, 1920))

    def test_picture_without_metadata_that_already_fits_is_stored_byte_for_byte(self):
        upload = self._upload((800, 600))
        original = upload.read()
        upload.seek(0)

        event, size, _format = self._stored(upload)

        self.assertEqual(size, (800, 600))
        with event.image.open("rb"):
            self.assertEqual(event.image.read(), original)

    def test_sideways_phone_photo_is_rotated_upright_before_resizing(self):
        exif = Image.Exif()
        exif[ExifTags.Base.Orientation] = 6  # stored sideways, display rotated 90 degrees

        _event, size, _format = self._stored(self._upload((2400, 1600), exif=exif))

        self.assertEqual(size, (1280, 1920))

    def test_location_and_other_metadata_are_removed_even_when_the_picture_already_fits(self):
        # Reported by review: small pictures were stored byte for byte, GPS position included.
        exif = Image.Exif()
        exif.get_ifd(ExifTags.IFD.GPSInfo).update({1: "N", 2: (60.0, 27.0, 0.0), 3: "E", 4: (22.0, 16.0, 0.0)})
        xmp = b'<x:xmpmeta xmlns:x="adobe:ns:meta/"><exif:GPSLatitude>60,27N</exif:GPSLatitude></x:xmpmeta>'
        uploads = {
            "small-gps": self._upload((800, 600), exif=exif),
            "large-gps": self._upload((4000, 3000), exif=exif),
            "small-xmp": self._raw_upload(Image.new("RGB", (800, 600), "navy"), "JPEG", "poster.jpg", xmp=xmp),
        }

        for slug, upload in uploads.items():
            with self.subTest(slug=slug):
                event, _size, image_format = self._stored(upload, slug)
                with event.image.open("rb"):
                    stored_bytes = event.image.read()
                with Image.open(BytesIO(stored_bytes)) as stored:
                    self.assertEqual(stored.getexif().get_ifd(ExifTags.IFD.GPSInfo), {})
                self.assertNotIn(b"GPSLatitude", stored_bytes)
                self.assertEqual(image_format, "JPEG")

    def test_transparent_png_stays_png(self):
        _event, size, image_format = self._stored(self._upload((3000, 1500), "PNG", "logo.png", mode="RGBA"))

        self.assertEqual(size, (1920, 960))
        self.assertEqual(image_format, "PNG")

    def test_formats_browsers_cannot_show_are_converted_to_jpeg(self):
        event, size, image_format = self._stored(self._upload((640, 480), "BMP", "scan.bmp"))

        self.assertEqual(size, (640, 480))
        self.assertEqual(image_format, "JPEG")
        self.assertTrue(event.image.name.endswith(".jpg"))

    def test_saving_an_event_again_does_not_reprocess_its_stored_picture(self):
        event, _size, _format = self._stored(self._upload((4032, 3024)))
        stored_name = event.image.name

        with patch("events.models.process_background_image") as fit:
            event.title = "Renamed"
            event.save()

        fit.assert_not_called()
        self.assertEqual(event.image.name, stored_name)

    def test_upload_records_the_dominant_colour_and_clearing_the_picture_resets_it(self):
        buffer = BytesIO()
        picture = Image.new("RGB", (400, 300), (40, 90, 160))
        picture.paste((240, 240, 240), (0, 0, 400, 40))  # a white band must not outvote the main colour
        picture.save(buffer, format="PNG")

        event, _size, _format = self._stored(SimpleUploadedFile("blue.png", buffer.getvalue()))

        self.assertEqual(event.background_image_color, "#285aa0")
        event.image = None
        event.save()
        self.assertEqual(event.background_image_color, "")

    def test_dominant_colour_ignores_transparent_pixels(self):
        buffer = BytesIO()
        logo = Image.new("RGBA", (300, 300), (0, 0, 0, 0))
        logo.paste((230, 180, 20, 255), (100, 100, 200, 200))
        logo.save(buffer, format="PNG")

        self.assertEqual(dominant_color(SimpleUploadedFile("logo.png", buffer.getvalue())), "#e6b414")
        self.assertEqual(dominant_color(SimpleUploadedFile("notes.txt", b"not an image")), "")

    def test_backfill_command_fills_missing_colours_only(self):
        uploaded, _size, _format = self._stored(self._upload((300, 200), "PNG", "navy.png"), "uploaded")
        Event.objects.filter(pk=uploaded.pk).update(background_image_color="")
        kept = Event.objects.create(
            title="Kept", slug="kept", author=self.author, image="events/kept.jpg", background_image_color="#123456"
        )
        missing = Event.objects.create(title="Missing", slug="missing", author=self.author, image="events/gone.jpg")
        out, err = StringIO(), StringIO()

        call_command("backfill_event_background_colors", "--dry-run", stdout=out, stderr=err)
        uploaded.refresh_from_db()
        self.assertEqual(uploaded.background_image_color, "")
        self.assertIn("Would update 1 event(s); 1 picture(s) could not be read.", out.getvalue())

        call_command("backfill_event_background_colors", stdout=StringIO(), stderr=StringIO())
        for event in (uploaded, kept, missing):
            event.refresh_from_db()
        self.assertEqual(uploaded.background_image_color, "#000080")  # navy test picture
        self.assertEqual(kept.background_image_color, "#123456")
        self.assertEqual(missing.background_image_color, "")
        self.assertIn("Skipped missing", err.getvalue())

    def test_backfill_leaves_a_picture_replaced_while_it_was_read_alone(self):
        event, _size, _format = self._stored(self._upload((300, 200), "PNG", "navy.png"))
        Event.objects.filter(pk=event.pk).update(background_image_color="")
        read_colour = Event.stored_background_picture_color

        def editor_replaces_the_picture_meanwhile(instance, *args):
            colour = read_colour(instance, *args)
            Event.objects.filter(pk=instance.pk).update(image="events/new.png", background_image_color="#ff0000")
            return colour

        out, err = StringIO(), StringIO()
        with patch.object(Event, "stored_background_picture_color", editor_replaces_the_picture_meanwhile):
            call_command("backfill_event_background_colors", stdout=out, stderr=err)

        event.refresh_from_db()
        self.assertEqual(event.background_image_color, "#ff0000")  # the new picture's colour survives
        self.assertIn("Skipped resize-event: picture changed while it was read", err.getvalue())
        self.assertIn("Updated 0 event(s)", out.getvalue())

    def test_animated_and_unreadable_files_are_left_alone(self):
        frames = [Image.new("RGB", (2500, 2500), colour) for colour in ("red", "blue")]
        buffer = BytesIO()
        frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:])

        self.assertEqual(process_background_image(SimpleUploadedFile("anim.gif", buffer.getvalue())), (None, "#ff0000"))
        self.assertEqual(process_background_image(SimpleUploadedFile("notes.txt", b"not an image")), (None, ""))

    def test_picture_libheif_cannot_decode_is_stored_as_uploaded_instead_of_failing_the_save(self):
        # pillow_heif raises RuntimeError for decode failures it does not map to
        # ValueError or EOFError; the admin returned a 500. Simulated, because libheif
        # turns the corrupt files we could build into ValueError or decodes them anyway.
        upload = self._upload((4000, 3000))
        with patch("events.images.ImageOps.exif_transpose", side_effect=RuntimeError("Decoding error")):
            event, size, _format = self._stored(upload)

        self.assertEqual(size, (4000, 3000))
        self.assertEqual(event.background_image_color, "")

    def _raw_upload(self, image, image_format, name, **options):
        buffer = BytesIO()
        image.save(buffer, format=image_format, **options)
        return SimpleUploadedFile(name, buffer.getvalue())

    def test_sixteen_bit_greyscale_is_scaled_instead_of_crashing_or_turning_white(self):
        # Reported by review: a large 16-bit PNG raised ValueError inside save().
        upload = self._raw_upload(Image.new("I;16", (2400, 1400), 30000), "PNG", "scan.png")

        event, size, image_format = self._stored(upload)

        self.assertEqual((size, image_format), ((1920, 1120), "PNG"))
        with event.image.open("rb"), Image.open(event.image) as stored:
            self.assertEqual(stored.getpixel((0, 0)), 117)  # 30000 / 256, not clipped to 255
        self.assertEqual(event.background_image_color, "#757575")

    def test_colour_profile_survives_resizing_unless_the_colour_space_changes(self):
        srgb = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        photo = self._raw_upload(Image.new("RGB", (4000, 3000), "teal"), "JPEG", "p3.jpg", icc_profile=srgb)
        cmyk = self._raw_upload(Image.new("CMYK", (4000, 3000)), "JPEG", "print.jpg", icc_profile=srgb)

        for upload, slug, expected in ((photo, "rgb-photo", srgb), (cmyk, "cmyk-photo", None)):
            with self.subTest(slug=slug):
                event, _size, _format = self._stored(upload, slug)
                with event.image.open("rb"), Image.open(event.image) as stored:
                    self.assertEqual(stored.info.get("icc_profile"), expected)

    def test_transparent_picture_in_a_converted_format_becomes_png(self):
        logo = Image.new("P", (2500, 1500), 0)
        logo.putpalette([0, 0, 0, 230, 180, 20] + [0, 0, 0] * 254)
        logo.paste(1, (1000, 500, 1500, 1000))
        upload = self._raw_upload(logo, "GIF", "logo.gif", transparency=0)

        event, size, image_format = self._stored(upload)

        self.assertEqual((size, image_format), ((1920, 1152), "PNG"))
        self.assertTrue(event.image.name.endswith(".png"))
        with event.image.open("rb"), Image.open(event.image) as stored:
            self.assertEqual(stored.getpixel((0, 0))[3], 0)  # still transparent, not a black box
        self.assertEqual(event.background_image_color, "#e6b414")

    def test_webp_keeps_lossless_or_lossy_compression(self):
        for lossless in (True, False):
            with self.subTest(lossless=lossless):
                upload = self._raw_upload(
                    Image.new("RGB", (3000, 2000), "red"), "WEBP", "poster.webp", lossless=lossless
                )
                event, _size, image_format = self._stored(upload, f"webp-{lossless}")
                with event.image.open("rb"):
                    chunk = event.image.read()[12:16]
                self.assertEqual((image_format, chunk), ("WEBP", b"VP8L" if lossless else b"VP8 "))

    def test_heic_from_an_iphone_is_stored_as_jpeg(self):
        heif = pillow_heif.from_pillow(Image.new("RGB", (2400, 1800), (90, 25, 140)))
        buffer = BytesIO()
        heif.save(buffer, quality=50)

        event, size, image_format = self._stored(SimpleUploadedFile("iphone.heic", buffer.getvalue()))

        self.assertEqual((size, image_format), ((1920, 1440), "JPEG"))
        self.assertTrue(event.image.name.endswith(".jpg"))

    def test_phone_jpeg_with_an_embedded_second_picture_is_still_resized(self):
        # Reported by review: Samsung and iPhone JPEGs often open as two-frame MPO, and
        # Pillow's is_animated is True for them, so they were stored untouched.
        photo = Image.new("RGB", (4000, 3000), "navy")
        upload = self._raw_upload(
            photo, "MPO", "phone.jpg", save_all=True, append_images=[Image.new("RGB", (640, 480))]
        )

        event, size, image_format = self._stored(upload)

        self.assertEqual((size, image_format), ((1920, 1440), "JPEG"))
        self.assertRegex(event.background_image_color, r"^#0[01]0080$")  # navy, give or take JPEG noise

    def test_multi_page_tiff_is_stored_from_its_first_page(self):
        pages = [Image.new("RGB", (3000, 2000), colour) for colour in ("teal", "red")]
        upload = self._raw_upload(pages[0], "TIFF", "scan.tif", save_all=True, append_images=pages[1:])

        event, size, image_format = self._stored(upload)

        self.assertEqual((size, image_format), ((1920, 1280), "JPEG"))
        self.assertEqual(event.background_image_color, "#008080")

    def test_thirty_two_bit_greyscale_brighter_than_sixteen_bit_is_scaled_to_its_brightest_pixel(self):
        scan = Image.new("I", (2400, 1400), 500_000)
        scan.paste(1_000_000, (1200, 0, 2400, 1400))

        event, _size, _format = self._stored(self._raw_upload(scan, "TIFF", "scan.tif"))

        with event.image.open("rb"), Image.open(event.image) as stored:
            self.assertEqual(stored.convert("L").getpixel((0, 0)), 127)  # half the brightest, not clipped to white
            self.assertEqual(stored.convert("L").getpixel((stored.width - 1, 0)), 255)

    def test_tint_follows_the_picture_the_page_shows(self):
        # A legacy local `image` wins over a newer `s3_image` in background_image_url.
        legacy, _size, _format = self._stored(self._upload((300, 200), "PNG", "legacy.png"), "legacy")
        self.assertEqual(legacy.background_image_color, "#000080")

        legacy.s3_image = SimpleUploadedFile("red.png", self._png_bytes((300, 200), "red"))
        legacy.save()
        self.assertEqual(legacy.background_image_color, "#000080")  # page still shows the navy `image`

        legacy.image = None
        legacy.save()
        self.assertEqual(legacy.background_image_color, "#ff0000")  # now the red `s3_image` shows

    def _png_bytes(self, size, colour):
        buffer = BytesIO()
        Image.new("RGB", size, colour).save(buffer, format="PNG")
        return buffer.getvalue()

    def test_update_fields_saves_the_colour_with_the_picture(self):
        event = Event.objects.create(title="Partial", slug="partial", author=self.author)

        event.image = SimpleUploadedFile("red.png", self._png_bytes((300, 200), "red"))
        event.save(update_fields=["image"])
        event.refresh_from_db()
        self.assertEqual(event.background_image_color, "#ff0000")

        with patch("events.models.process_background_image") as process:
            event.title = "Renamed"
            event.save(update_fields=iter(["title"]))
        process.assert_not_called()
        event.refresh_from_db()
        self.assertEqual(event.title, "Renamed")  # a generator is not used up before Django saves

    def test_update_fields_takes_pictures_it_does_not_save_from_the_database(self):
        # Reported by review: a pending `image` upload left out of update_fields was
        # processed and decided the colour, although the database never received it.
        event = Event.objects.create(title="Partial", slug="partial", author=self.author)
        event.image = SimpleUploadedFile("red.png", self._png_bytes((300, 200), "red"))
        event.s3_image = SimpleUploadedFile("navy.png", self._png_bytes((300, 200), "navy"))

        event.save(update_fields=["s3_image"])

        event.refresh_from_db()
        self.assertFalse(event.image)
        self.assertEqual(event.background_image_color, "#000080")  # the saved s3_image, not the red image


class EventRoutingTests(TestCase):
    def test_websocket_route_supports_hyphenated_slugs(self):
        match = websocket_urlpatterns[0].pattern.regex.fullmatch("ws/events/valentines-sitsit/")

        self.assertIsNotNone(match)
        self.assertEqual(match.group("event_name"), "valentines-sitsit")

    def test_websocket_route_accepts_optional_trailing_slash(self):
        with_slash = websocket_urlpatterns[0].pattern.regex.fullmatch("ws/events/valentines-sitsit/")
        without_slash = websocket_urlpatterns[0].pattern.regex.fullmatch("ws/events/valentines-sitsit")

        self.assertIsNotNone(with_slash)
        self.assertIsNotNone(without_slash)
        self.assertEqual(with_slash.group("event_name"), without_slash.group("event_name"))


class EventWebsocketUtilsTests(TestCase):
    class PublicInfo:
        def __init__(self, name):
            self.name = name

        def __str__(self):
            return self.name

    def test_ws_send_emits_messages_for_avec_signups(self):
        form = SimpleNamespace(
            cleaned_data={
                "user": "Primary",
                "email": "primary@example.com",
                "anonymous": False,
                "avec": True,
                "avec_user": "Guest",
                "avec_email": "guest@example.com",
                "meal": "veg",
            }
        )
        public_info = [self.PublicInfo("meal")]
        group_send = MagicMock()

        with (
            patch("events.websocket_utils.get_channel_layer", return_value=SimpleNamespace(group_send=group_send)),
            patch("events.websocket_utils.async_to_sync", side_effect=lambda func: func),
        ):
            ws_send("event-slug", form, public_info)

        self.assertEqual(group_send.call_count, 2)
        first_payload = group_send.call_args_list[0].args[1]
        second_payload = group_send.call_args_list[1].args[1]
        self.assertEqual(first_payload["data"]["fields"][0], ("user", "Primary"))
        self.assertEqual(second_payload["data"]["fields"][0], ("user", "Guest"))

    def test_ws_data_masks_anonymous_name_and_filters_public_info(self):
        form = SimpleNamespace(
            cleaned_data={
                "user": "Hidden",
                "anonymous": True,
                "allergies": "nuts",
            }
        )
        public_info = [self.PublicInfo("allergies")]

        with translation.override("fi"):
            payload = ws_data(form, public_info)

        with translation.override("fi"):
            anonymous_label = gettext("Anonymt")
        self.assertEqual(payload["data"]["fields"][0], ("user", anonymous_label))
        self.assertEqual(payload["data"]["fields"][1], ("allergies", "nuts"))


class EventRegistrationManagementDeadlineTests(TestCase):
    """When the change and cancel page still has something to do."""

    def setUp(self):
        self.author = Member.objects.create_user(
            username="manage-deadline-author",
            password="pwd",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
        )

    def _event(self, **overrides):
        values = {
            'title': 'Deadline event',
            'slug': f'deadline-event-{Event.objects.count()}',
            'author': self.author,
            'sign_up_cancelling': True,
            'sign_up_deadline': timezone.now() + timezone.timedelta(days=2),
            'sign_up_cancelling_deadline': timezone.now() + timezone.timedelta(days=3),
            'event_date_end': timezone.now() + timezone.timedelta(days=10),
        }
        values.update(overrides)
        return Event.objects.create(**values)

    def test_change_ends_at_the_registration_deadline(self):
        deadline = timezone.now() + timezone.timedelta(days=2)
        event = self._event(sign_up_deadline=deadline)
        self.assertEqual(event.registration_change_deadline(), deadline)
        self.assertTrue(event.registration_change_is_open())
        self.assertFalse(event.registration_change_is_open(deadline + timezone.timedelta(seconds=1)))

    def test_cancel_deadline_extends_past_the_registration_deadline(self):
        deadline = timezone.now() + timezone.timedelta(days=3)
        event = self._event(sign_up_cancelling_deadline=deadline)
        self.assertEqual(event.registration_cancel_deadline(), deadline)
        self.assertTrue(event.registration_cancel_is_open())

    def test_cancel_deadline_may_close_before_the_registration_deadline(self):
        # A sitz that orders catering on Wednesday stops accepting
        # cancellations on Wednesday even though signup runs until Thursday.
        cancel_deadline = timezone.now() + timezone.timedelta(days=1)
        event = self._event(
            sign_up_deadline=timezone.now() + timezone.timedelta(days=2),
            sign_up_cancelling_deadline=cancel_deadline,
        )
        self.assertEqual(event.registration_cancel_deadline(), cancel_deadline)
        self.assertTrue(event.registration_cancel_is_open())
        self.assertFalse(event.registration_cancel_is_open(cancel_deadline + timezone.timedelta(seconds=1)))
        self.assertTrue(event.registration_change_is_open())

    def test_cancel_switch_turns_cancelling_off(self):
        event = self._event(sign_up_cancelling=False)
        self.assertIsNone(event.registration_cancel_deadline())
        self.assertFalse(event.registration_cancel_is_open())
        self.assertTrue(event.registration_change_is_open())

    def test_cancelling_is_off_by_default(self):
        event = Event.objects.create(
            title='Default event',
            slug='default-event',
            author=self.author,
            sign_up_deadline=timezone.now() + timezone.timedelta(days=2),
            event_date_end=timezone.now() + timezone.timedelta(days=10),
        )
        self.assertFalse(event.sign_up_cancelling)
        self.assertIsNone(event.registration_cancel_deadline())
        self.assertTrue(event.registration_change_is_open())

    def test_cancelling_without_its_own_deadline_follows_the_change_deadline(self):
        event = self._event(sign_up_cancelling_deadline=None)
        self.assertEqual(event.registration_cancel_deadline(), event.registration_change_deadline())

    def test_a_new_event_does_not_carry_a_cancelling_timestamp(self):
        # The model used to default the field to "now", so a board that ticked
        # Avanmalning and left the field alone closed cancellation before the
        # event was even saved. Blank now means "follow the signup deadline".
        event = Event.objects.create(
            title='Blank deadline event',
            slug='blank-deadline-event',
            author=self.author,
            sign_up_deadline=timezone.now() + timezone.timedelta(days=2),
            event_date_end=timezone.now() + timezone.timedelta(days=10),
        )
        self.assertIsNone(event.sign_up_cancelling_deadline)

        event.sign_up_cancelling = True
        event.save()
        self.assertEqual(event.registration_cancel_deadline(), event.registration_change_deadline())

    def test_event_end_bounds_both_windows(self):
        end = timezone.now() + timezone.timedelta(days=1)
        event = self._event(
            event_date_end=end,
            sign_up_deadline=end + timezone.timedelta(days=5),
            sign_up_cancelling_deadline=end + timezone.timedelta(days=5),
        )
        self.assertEqual(event.registration_change_deadline(), end)
        self.assertEqual(event.registration_cancel_deadline(), end)
        self.assertFalse(event.registration_change_is_open(end + timezone.timedelta(seconds=1)))

    def test_management_deadline_is_the_later_window(self):
        cancelling_deadline = timezone.now() + timezone.timedelta(days=3)
        event = self._event(sign_up_cancelling_deadline=cancelling_deadline)
        self.assertEqual(event.registration_management_deadline(), cancelling_deadline)

    def test_management_stays_open_while_cancelling_is(self):
        event = self._event(
            sign_up_deadline=timezone.now() - timezone.timedelta(hours=1),
            sign_up_cancelling_deadline=timezone.now() + timezone.timedelta(hours=1),
        )
        self.assertFalse(event.registration_change_is_open())
        self.assertTrue(event.registration_cancel_is_open())
        self.assertTrue(event.registration_management_is_open())


class EventSignupManagementTests(TestCase):
    """The change and cancel flow linked from the event page."""

    def setUp(self):
        cache.clear()
        self.author = Member.objects.create_user(
            username="manage-author",
            password="pwd",
            membership_type=MembershipType.objects.get(pk=ORDINARY_MEMBER),
        )
        self.event = self._create_event()

    def _create_event(self, **overrides):
        values = {
            'title': 'Manage event',
            'slug': 'manage-event',
            'author': self.author,
            'sign_up_members': timezone.now() - timezone.timedelta(minutes=5),
            'sign_up_others': timezone.now() - timezone.timedelta(minutes=5),
            'sign_up_deadline': timezone.now() + timezone.timedelta(days=7),
            'sign_up_cancelling': True,
            'sign_up_cancelling_deadline': timezone.now() + timezone.timedelta(days=7),
            'event_date_start': timezone.now() + timezone.timedelta(days=10),
            'event_date_end': timezone.now() + timezone.timedelta(days=11),
        }
        values.update(overrides)
        return Event.objects.create(**values)

    def _register(self, email='person@test.com', user='Person', event=None, preferences=None, **kwargs):
        return EventAttendees.objects.create(
            event=event or self.event,
            user=user,
            email=email,
            time_registered=timezone.now(),
            preferences=preferences or {},
            **kwargs,
        )

    def _request_url(self, event=None):
        return reverse('events:signup_manage_request', args=[(event or self.event).slug])

    def _manage_url(self, attendee, event=None):
        event = event or self.event
        return reverse('events:signup_manage', args=[event.slug, make_manage_token(event, attendee)])

    def _post_request(self, email, event=None):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(self._request_url(event), {'email': email})

    def _send_links(self, email, event=None):
        """Run the task the request queued, the way the worker would."""
        send_signup_management_email((event or self.event).pk, email, 'http://testserver')

    def test_event_page_links_to_the_management_page(self):
        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertContains(response, self._request_url())

    def test_management_link_disappears_when_nothing_is_left_to_do(self):
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_cancelling_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.save()
        response = self.client.get(reverse('events:detail', args=[self.event.slug]))
        self.assertNotContains(response, self._request_url())

    def test_request_page_renders_the_email_form(self):
        response = self.client.get(self._request_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="email"')
        self.assertContains(response, self.event.title)

    @patch('events.tasks.send_signup_management_email.delay')
    def test_request_queues_the_same_task_for_a_known_and_an_unknown_address(self, mock_task):
        attendee = self._register()
        known = self._post_request(attendee.email)
        unknown = self._post_request('nobody@test.com')
        self.assertRedirects(known, self._request_url() + '?sent=1', fetch_redirect_response=False)
        self.assertEqual(known['Location'], unknown['Location'])
        self.assertEqual(
            [call.args[:3] for call in mock_task.call_args_list],
            [
                (self.event.pk, attendee.email, 'http://testserver'),
                (self.event.pk, 'nobody@test.com', 'http://testserver'),
            ],
        )

    def test_the_mail_carries_a_link_that_opens_the_signup(self):
        attendee = self._register()
        with patch('events.tasks.send_email_task.delay') as mock_delay:
            self._send_links(attendee.email)
        mock_delay.assert_called_once()
        _subject, body, _from, recipients = mock_delay.call_args.args
        self.assertEqual(recipients, [attendee.email])
        token_pattern = rf'/events/{re.escape(self.event.slug)}/change/([^/\s"]+)/'
        body_tokens = re.findall(token_pattern, body)
        html_tokens = re.findall(token_pattern, mock_delay.call_args.kwargs['html_message'])
        self.assertTrue(body_tokens)
        self.assertEqual(set(body_tokens), set(html_tokens))
        self.assertEqual(read_manage_token(body_tokens[0]), (self.event.pk, attendee.pk, attendee.email))

    def test_unknown_address_gets_the_same_answer_and_no_mail(self):
        response = self._post_request('nobody@test.com')
        self.assertRedirects(response, self._request_url() + '?sent=1', fetch_redirect_response=False)
        with patch('events.tasks.send_email_task.delay') as mock_delay:
            self._send_links('nobody@test.com')
        mock_delay.assert_not_called()
        sent_page = self.client.get(self._request_url(), {'sent': '1'})
        self.assertNotContains(sent_page, 'name="email"')
        self.assertContains(sent_page, self.event.title)

    @patch('events.tasks.send_signup_management_email.delay')
    def test_invalid_address_is_a_form_error(self, mock_task):
        response = self._post_request('not-an-address')
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'name="email"', status_code=400)
        mock_task.assert_not_called()

    @override_settings(TURNSTILE_SECRET_KEY='secret')
    @patch('events.views.validate_captcha')
    @patch('events.tasks.send_signup_management_email.delay')
    def test_request_requires_captcha(self, mock_task, mock_validate_captcha):
        mock_validate_captcha.return_value = False
        attendee = self._register()
        response = self._post_request(attendee.email)
        self.assertEqual(response.status_code, 400)
        mock_task.assert_not_called()

        mock_validate_captcha.return_value = True
        response = self._post_request(attendee.email)
        self.assertEqual(response.status_code, 302)
        mock_task.assert_called_once()

    @override_settings(TURNSTILE_SECRET_KEY='secret')
    @patch('events.views.validate_captcha')
    @patch('events.tasks.send_signup_management_email.delay')
    def test_failed_captcha_does_not_spend_the_address_limit(self, mock_task, mock_validate_captcha):
        attendee = self._register()
        mock_validate_captcha.return_value = False
        for _ in range(MANAGE_REQUEST_EMAIL_LIMIT + 1):
            self._post_request(attendee.email)
        self.assertEqual(mock_task.call_count, 0)

        mock_validate_captcha.return_value = True
        response = self._post_request(attendee.email)
        self.assertEqual(response.status_code, 302)
        mock_task.assert_called_once()

    @override_settings(TURNSTILE_SECRET_KEY='secret')
    @patch('events.views.validate_captcha', return_value=False)
    @patch('events.tasks.send_signup_management_email.delay')
    def test_junk_submissions_cannot_close_the_page_for_everyone(self, mock_task, mock_captcha):
        # The event ceiling used to be spent before Turnstile, so a script could
        # use up the whole budget with captcha-less POSTs and lock the page for
        # every participant until the window turned over.
        with patch('events.signup_management.MANAGE_REQUEST_EVENT_LIMIT', 2):
            for index in range(5):
                self._post_request(f'junk{index}@test.com')
            mock_captcha.return_value = True
            response = self._post_request('person@test.com')

        self.assertEqual(response.status_code, 302)
        mock_task.assert_called_once()

    @override_settings(TURNSTILE_SECRET_KEY='secret')
    @patch('events.views.validate_captcha', return_value=False)
    def test_failed_captcha_does_not_create_a_session(self, _mock_captcha):
        attendee = self._register()
        self.client.cookies.clear()
        before = Session.objects.count()
        for _ in range(3):
            self._post_request(attendee.email)
        self.assertEqual(Session.objects.count(), before)

    def test_legacy_list_preferences_do_not_break_the_page(self):
        EventRegistrationForm.objects.create(event=self.event, name='meal', type='text')
        attendee = self._register()
        EventAttendees.objects.filter(pk=attendee.pk).update(preferences=[])
        response = self.client.get(self._manage_url(attendee))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="meal"')

    def test_question_without_a_type_is_not_offered(self):
        EventRegistrationForm.objects.create(event=self.event, name='broken', type=None)
        attendee = self._register()
        response = self.client.get(self._manage_url(attendee))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="broken"')
        response = self.client.post(self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person'})
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))

    def test_manage_page_is_not_cached(self):
        attendee = self._register()
        response = self.client.get(self._manage_url(attendee))
        self.assertIn('no-store', response.headers.get('Cache-Control', ''))

    @patch('events.tasks.send_signup_management_email.delay')
    def test_address_rate_limit_stops_repeated_mails(self, mock_task):
        attendee = self._register()
        statuses = [self._post_request(attendee.email).status_code for _ in range(MANAGE_REQUEST_EMAIL_LIMIT + 1)]
        self.assertEqual(statuses[-1], 429)
        self.assertEqual(mock_task.call_count, MANAGE_REQUEST_EMAIL_LIMIT)

    @patch('events.tasks.send_signup_management_email.delay')
    def test_session_rate_limit_stops_repeated_requests(self, _mock_task):
        # The first verified request has no session yet and only creates the
        # cookie; the cap counts the requests after it.
        statuses = [
            self._post_request(f'nobody{index}@test.com').status_code
            for index in range(MANAGE_REQUEST_SESSION_LIMIT + 2)
        ]
        self.assertEqual(statuses[-2], 302)
        self.assertEqual(statuses[-1], 429)

    @patch('events.tasks.send_signup_management_email.delay')
    def test_closed_management_hides_the_form_and_sends_nothing(self, mock_task):
        attendee = self._register()
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_cancelling = False
        self.event.sign_up_cancelling_deadline = None
        self.event.save()
        page = self.client.get(self._request_url())
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'name="email"')
        response = self.client.post(self._request_url(), {'email': attendee.email})
        self.assertEqual(response.status_code, 410)
        mock_task.assert_not_called()

    def test_management_pages_need_a_published_event(self):
        attendee = self._register()
        url = self._manage_url(attendee)
        self.event.unpublish()
        self.assertEqual(self.client.get(self._request_url()).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_management_pages_need_sign_up_enabled(self):
        attendee = self._register()
        url = self._manage_url(attendee)
        self.event.sign_up = False
        self.event.save()
        self.assertEqual(self.client.get(self._request_url()).status_code, 404)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_redirecting_event_has_no_management_pages(self):
        attendee = self._register()
        self.event.redirect_link = 'https://example.com/'
        self.event.save()
        self.assertEqual(self.client.get(self._request_url()).status_code, 404)
        self.assertEqual(self.client.get(self._manage_url(attendee)).status_code, 404)

    def test_management_pages_require_login_for_members_only_events(self):
        attendee = self._register()
        self.event.members_only = True
        self.event.save()
        response = self.client.get(self._request_url())
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('members:login'), response['Location'])
        response = self.client.get(self._manage_url(attendee))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('members:login'), response['Location'])

    def test_manage_page_shows_the_signup(self):
        attendee = self._register()
        response = self.client.get(self._manage_url(attendee))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, attendee.user)
        self.assertContains(response, attendee.email)
        self.assertContains(response, 'value="cancel"')

    def test_opening_the_link_changes_nothing(self):
        attendee = self._register()
        self.client.get(self._manage_url(attendee))
        self.assertTrue(EventAttendees.objects.filter(pk=attendee.pk).exists())

    def test_tampered_link_is_gone(self):
        attendee = self._register()
        token = make_manage_token(self.event, attendee)
        tampered = token[:-1] + ('A' if token[-1] != 'A' else 'B')
        url = reverse('events:signup_manage', args=[self.event.slug, tampered])
        self.assertEqual(self.client.get(url).status_code, 410)

    def test_removed_signup_has_no_manage_page(self):
        attendee = self._register()
        url = self._manage_url(attendee)
        attendee.delete()
        self.assertEqual(self.client.get(url).status_code, 410)

    def test_link_from_another_event_is_rejected(self):
        self._register()
        other = self._create_event(title='Other manage event', slug='other-manage-event')
        other_attendee = self._register(email='other@test.com', event=other)
        url = reverse('events:signup_manage', args=[self.event.slug, make_manage_token(other, other_attendee)])
        self.assertEqual(self.client.get(url).status_code, 410)

    def test_management_token_expires_at_the_deadline(self):
        attendee = self._register()
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_cancelling_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.save()
        self.assertIsNone(read_manage_token(make_manage_token(self.event, attendee)))

    def test_expired_link_is_gone(self):
        attendee = self._register()
        url = self._manage_url(attendee)
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_cancelling_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.save()
        self.assertEqual(self.client.get(url).status_code, 410)

    @patch('events.views.update_event_registration', return_value=None)
    def test_save_after_a_cancel_elsewhere_is_gone(self, _mock_update):
        attendee = self._register()
        response = self.client.post(self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person'})
        self.assertEqual(response.status_code, 410)

    def test_update_reports_a_signup_removed_meanwhile(self):
        attendee = self._register()
        attendee.delete()
        self.assertIsNone(update_event_registration(self.event, attendee, {'user': 'Person', 'anonymous': False}))

    def test_owner_can_change_details_and_answers(self):
        EventRegistrationForm.objects.create(
            event=self.event, name='meal', type='select', choice_list='fish,veg', required=False
        )
        attendee = self._register(preferences={'meal': 'fish'})
        response = self.client.post(
            self._manage_url(attendee),
            {'signup_action': 'save', 'user': 'New name', 'anonymous': 'on', 'meal': 'veg'},
            follow=True,
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        attendee.refresh_from_db()
        self.assertEqual(attendee.user, 'New name')
        self.assertTrue(attendee.anonymous)
        self.assertEqual(attendee.preferences['meal'], 'veg')
        self.assertContains(response, 'uppdaterats')

    def test_required_answer_blocks_the_save(self):
        EventRegistrationForm.objects.create(event=self.event, name='allergy', type='text', required=True)
        attendee = self._register(preferences={'allergy': 'nuts'})
        response = self.client.post(self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person'})
        self.assertEqual(response.status_code, 400)
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences['allergy'], 'nuts')

    def test_answers_to_removed_questions_survive_a_change(self):
        EventRegistrationForm.objects.create(event=self.event, name='meal', type='text')
        attendee = self._register(preferences={'deleted': 'keep me', 'meal': 'fish'})
        self.client.post(self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person', 'meal': 'veg'})
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences, {'deleted': 'keep me', 'meal': 'veg'})

    def test_cancelling_removes_the_signup_and_its_partner(self):
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        response = self.client.post(self._manage_url(primary), {'signup_action': 'cancel'}, follow=True)
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        self.assertFalse(EventAttendees.objects.filter(pk=primary.pk).exists())
        self.assertFalse(EventAttendees.objects.filter(pk=partner.pk).exists())

    def test_partner_can_cancel_only_themselves(self):
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        self.client.post(self._manage_url(partner), {'signup_action': 'cancel'})
        self.assertTrue(EventAttendees.objects.filter(pk=primary.pk).exists())
        self.assertFalse(EventAttendees.objects.filter(pk=partner.pk).exists())

    def test_cancel_closed_keeps_the_signup(self):
        self.event.sign_up_cancelling = False
        self.event.save()
        attendee = self._register()
        url = self._manage_url(attendee)
        response = self.client.post(url, {'signup_action': 'cancel'})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        self.assertTrue(EventAttendees.objects.filter(pk=attendee.pk).exists())
        self.assertContains(self.client.get(url), 'Avanmälningen är stängd')

    def test_change_closed_but_cancel_open(self):
        self.event.sign_up_deadline = timezone.now() - timezone.timedelta(minutes=1)
        self.event.sign_up_cancelling_deadline = timezone.now() + timezone.timedelta(days=1)
        self.event.save()
        attendee = self._register()
        url = self._manage_url(attendee)
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'value="save"')
        self.assertContains(page, 'value="cancel"')

        response = self.client.post(url, {'signup_action': 'save', 'user': 'Changed'})
        self.assertRedirects(response, url, fetch_redirect_response=False)
        attendee.refresh_from_db()
        self.assertEqual(attendee.user, 'Person')

        self.client.post(url, {'signup_action': 'cancel'})
        self.assertFalse(EventAttendees.objects.filter(pk=attendee.pk).exists())

    def test_primary_can_edit_the_partner_signup(self):
        EventRegistrationForm.objects.create(event=self.event, name='meal', type='text')
        primary = self._register(email='primary@test.com', preferences={'meal': 'fish'})
        partner = self._register(
            email='partner@test.com', user='Partner', avec_for=primary, preferences={'meal': 'veg'}
        )
        response = self.client.post(
            self._manage_url(primary),
            {
                'signup_action': 'save',
                'user': 'Person',
                'avec_user': 'Partner Two',
                'avec_meal': 'meat',
            },
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        partner.refresh_from_db()
        self.assertEqual(partner.user, 'Partner Two')
        self.assertEqual(partner.preferences['meal'], 'meat')

    def test_partner_address_is_not_editable(self):
        # The partner's address is what their own link is bound to, so the
        # primary cannot rewrite it, and a stale form cannot put an address back
        # after an admin corrected or cleared it.
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        self.assertNotContains(self.client.get(self._manage_url(primary)), 'name="avec_email"')

        response = self.client.post(
            self._manage_url(primary),
            {'signup_action': 'save', 'user': 'Person', 'avec_user': 'Partner', 'avec_email': 'new@test.com'},
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        partner.refresh_from_db()
        self.assertEqual(partner.email, 'partner@test.com')

    def test_partner_page_does_not_edit_the_primary(self):
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        page = self.client.get(self._manage_url(partner))
        self.assertNotContains(page, 'name="avec_user"')
        self.assertContains(page, primary.user)

    def test_another_events_signup_gets_no_link(self):
        other = self._create_event(title='Other manage event', slug='other-manage-event')
        self._register(email='other@test.com', event=other)
        with patch('events.tasks.send_email_task.delay') as mock_delay:
            self._send_links('other@test.com')
        mock_delay.assert_not_called()

    def test_child_event_signup_is_managed_under_the_child_slug(self):
        parent = self._create_event(title='Parent manage event', slug='parent-manage-event')
        child = self._create_event(title='Child manage event', slug='child-manage-event', parent=parent)
        attendee = EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user='Child signup',
            email='child@test.com',
            time_registered=timezone.now(),
            preferences={},
        )
        url = reverse('events:signup_manage', args=[child.slug, make_manage_token(child, attendee)])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_parent_slug_does_not_manage_a_child_signup(self):
        parent = self._create_event(title='Parent manage event', slug='parent-manage-event')
        child = self._create_event(title='Child manage event', slug='child-manage-event', parent=parent)
        attendee = EventAttendees.objects.create(
            event=parent,
            original_event=child,
            user='Child signup',
            email='child@test.com',
            time_registered=timezone.now(),
            preferences={},
        )
        with patch('events.tasks.send_email_task.delay') as mock_delay:
            self._send_links('child@test.com', event=parent)
        mock_delay.assert_not_called()
        # Signed for the parent, so the token itself passes and only the
        # manageable-registration lookup can reject the child row.
        parent_url = reverse('events:signup_manage', args=[parent.slug, make_manage_token(parent, attendee)])
        self.assertEqual(self.client.get(parent_url).status_code, 410)

    def test_partner_from_a_sibling_child_event_is_not_this_signups_partner(self):
        # Child events share the parent's attendee rows, so a partner written
        # for another child looks like this signup's partner unless the
        # original event is compared too.
        parent = self._create_event(title='Parent manage event', slug='parent-manage-event')
        first = self._create_event(title='First child', slug='first-child', parent=parent)
        second = self._create_event(title='Second child', slug='second-child', parent=parent)
        primary = EventAttendees.objects.create(
            event=parent,
            original_event=first,
            user='First signup',
            email='first@test.com',
            time_registered=timezone.now(),
            preferences={},
        )
        sibling = EventAttendees.objects.create(
            event=parent,
            original_event=second,
            user='Second signup',
            email='second@test.com',
            avec_for=primary,
            time_registered=timezone.now(),
            preferences={},
        )

        self.assertIsNone(get_avec_for(primary))
        page = self.client.get(reverse('events:signup_manage', args=[first.slug, make_manage_token(first, primary)]))
        self.assertNotContains(page, 'name="avec_user"')
        self.assertNotContains(page, sibling.user)

    def test_a_partner_must_belong_to_the_same_child_event(self):
        parent = self._create_event(title='Parent manage event', slug='parent-manage-event')
        first = self._create_event(title='First child', slug='first-child', parent=parent)
        second = self._create_event(title='Second child', slug='second-child', parent=parent)
        primary = EventAttendees.objects.create(
            event=parent,
            original_event=first,
            user='First signup',
            email='first@test.com',
            time_registered=timezone.now(),
            preferences={},
        )
        sibling = EventAttendees(
            event=parent,
            original_event=second,
            user='Second signup',
            email='second@test.com',
            avec_for=primary,
            time_registered=timezone.now(),
            preferences={},
        )

        with self.assertRaises(ValidationError):
            sibling.full_clean()

    def test_parent_still_manages_its_own_signup(self):
        parent = self._create_event(title='Parent manage event', slug='parent-manage-event')
        attendee = EventAttendees.objects.create(
            event=parent,
            original_event=None,
            user='Parent signup',
            email='parent@test.com',
            time_registered=timezone.now(),
            preferences={},
        )
        url = reverse('events:signup_manage', args=[parent.slug, make_manage_token(parent, attendee)])
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_partner_page_hides_questions_hidden_from_avec(self):
        EventRegistrationForm.objects.create(event=self.event, name='open', type='text')
        EventRegistrationForm.objects.create(event=self.event, name='secret', type='text', hide_for_avec=True)
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        page = self.client.get(self._manage_url(partner))
        self.assertContains(page, 'name="open"')
        self.assertNotContains(page, 'name="secret"')

    def test_parent_save_keeps_answers_hidden_from_avec(self):
        EventRegistrationForm.objects.create(event=self.event, name='open', type='text')
        EventRegistrationForm.objects.create(event=self.event, name='secret', type='text', hide_for_avec=True)
        primary = self._register(email='primary@test.com', preferences={'secret': 'keep'})
        partner = self._register(
            email='partner@test.com', user='Partner', avec_for=primary, preferences={'secret': 'keep'}
        )
        response = self.client.post(
            self._manage_url(primary),
            {
                'signup_action': 'save',
                'user': 'Person',
                'avec_user': 'Partner',
            },
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        partner.refresh_from_db()
        self.assertEqual(partner.preferences['secret'], 'keep')

    @patch('events.tasks.send_signup_management_email.delay')
    def test_event_rate_limit_backstops_cookie_less_requests(self, mock_task):
        statuses = []
        with patch('events.signup_management.MANAGE_REQUEST_EVENT_LIMIT', 2):
            for index in range(3):
                self.client.cookies.clear()
                statuses.append(self._post_request(f'nobody{index}@test.com').status_code)
        self.assertEqual(statuses[-1], 429)
        self.assertEqual(mock_task.call_count, 2)

    @override_settings(TRUST_CLOUDFLARE_CLIENT_IP=True)
    @patch('events.tasks.send_signup_management_email.delay')
    def test_trusted_client_address_is_rate_limited(self, _mock_task):
        # Behind Cloudflare, REMOTE_ADDR is the proxy, so the per-visitor cap
        # only means anything once the deployment trusts CF-Connecting-IP.
        with patch('events.signup_management.MANAGE_REQUEST_IP_LIMIT', 1):
            first = self.client.post(
                self._request_url(), {'email': 'one@test.com'}, headers={'cf-connecting-ip': '203.0.113.7'}
            )
            self.client.cookies.clear()
            second = self.client.post(
                self._request_url(), {'email': 'two@test.com'}, headers={'cf-connecting-ip': '203.0.113.7'}
            )
        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 429)

    @patch('events.tasks.send_signup_management_email.delay')
    def test_client_address_is_ignored_when_the_deployment_does_not_trust_it(self, _mock_task):
        with patch('events.signup_management.MANAGE_REQUEST_IP_LIMIT', 1):
            statuses = [
                self.client.post(
                    self._request_url(),
                    {'email': f'person{index}@test.com'},
                    headers={'cf-connecting-ip': '203.0.113.7'},
                ).status_code
                for index in range(2)
            ]
        self.assertEqual(statuses, [302, 302])

    @override_settings(TRUST_CLOUDFLARE_CLIENT_IP=True)
    @patch('events.tasks.send_signup_management_email.delay')
    def test_malformed_client_address_is_ignored(self, _mock_task):
        with patch('events.signup_management.MANAGE_REQUEST_IP_LIMIT', 1):
            statuses = [
                self.client.post(
                    self._request_url(),
                    {'email': f'person{index}@test.com'},
                    headers={'cf-connecting-ip': 'not-an-address'},
                ).status_code
                for index in range(2)
            ]
        self.assertEqual(statuses, [302, 302])

    def test_partner_may_leave_a_required_question_unanswered(self):
        # The signup form never required an answer from the partner, so a
        # required question the partner skipped must not block the primary from
        # changing their own name. The browser submits the empty partner field.
        EventRegistrationForm.objects.create(event=self.event, name='allergy', type='text', required=True)
        primary = self._register(email='primary@test.com', preferences={'allergy': 'nuts'})
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        response = self.client.post(
            self._manage_url(primary),
            {
                'signup_action': 'save',
                'user': 'Person',
                'allergy': 'nuts',
                'avec_user': 'Partner Two',
                'avec_allergy': '',
            },
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        partner.refresh_from_db()
        self.assertEqual(partner.user, 'Partner Two')
        self.assertEqual(partner.preferences.get('allergy', ''), '')

    def test_partner_can_change_its_own_name_without_answering_a_required_question(self):
        EventRegistrationForm.objects.create(event=self.event, name='allergy', type='text', required=True)
        primary = self._register(email='primary@test.com', preferences={'allergy': 'nuts'})
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        response = self.client.post(self._manage_url(partner), {'signup_action': 'save', 'user': 'New name'})
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        partner.refresh_from_db()
        self.assertEqual(partner.user, 'New name')

    def test_renamed_select_choice_keeps_the_stored_answer(self):
        # A renamed option used to fall back to the first choice on the next
        # save, which also changed the price billing read from the answer.
        question = EventRegistrationForm.objects.create(
            event=self.event, name='meal', type='select', choice_list='fish,veg', required=True
        )
        attendee = self._register(preferences={'meal': 'fish'})
        question.choice_list = 'meat,veg'
        question.save()

        page = self.client.get(self._manage_url(attendee))
        self.assertContains(page, 'value="fish" selected')

        response = self.client.post(
            self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person', 'meal': 'fish'}
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences['meal'], 'fish')

    def test_optional_select_offers_an_empty_choice(self):
        # Without an empty option the browser submits the first choice, so a
        # save that had nothing to do with this question would invent an answer.
        EventRegistrationForm.objects.create(event=self.event, name='meal', type='select', choice_list='fish,veg')
        attendee = self._register()

        page = self.client.get(self._manage_url(attendee))
        self.assertContains(page, '<option value=""')

        response = self.client.post(self._manage_url(attendee), {'signup_action': 'save', 'user': 'Person', 'meal': ''})
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        attendee.refresh_from_db()
        self.assertEqual(attendee.preferences['meal'], '')

    def test_a_question_named_action_does_not_cancel_the_signup(self):
        # The form's own control has a reserved name, so an answer to a question
        # called "action" cannot be read as the cancel button.
        EventRegistrationForm.objects.create(event=self.event, name='action', type='text')
        attendee = self._register(preferences={'action': 'cancel'})

        response = self.client.post(
            self._manage_url(attendee),
            {'signup_action': 'save', 'user': 'Person', 'action': 'cancel'},
        )
        self.assertRedirects(response, reverse('events:detail', args=[self.event.slug]))
        self.assertTrue(EventAttendees.objects.filter(pk=attendee.pk).exists())

    def test_corrected_address_makes_the_old_link_stale(self):
        attendee = self._register()
        url = self._manage_url(attendee)
        EventAttendees.objects.filter(pk=attendee.pk).update(email='corrected@test.com')
        self.assertEqual(self.client.get(url).status_code, 410)

    def test_signups_differing_only_in_case_each_get_a_link(self):
        upper = self._register(email='Person@test.com')
        lower = self._register(email='person@test.com', user='Other')
        with patch('events.tasks.send_email_task.delay') as mock_delay:
            self._send_links('person@test.com')

        self.assertEqual(mock_delay.call_count, 2)
        self.assertEqual([call.args[3] for call in mock_delay.call_args_list], [[upper.email], [lower.email]])
        tokens = [
            re.findall(rf'/events/{re.escape(self.event.slug)}/change/([^/\s"]+)/', call.args[1])[0]
            for call in mock_delay.call_args_list
        ]
        self.assertNotEqual(tokens[0], tokens[1])

    def test_deleting_a_primary_removes_its_partner(self):
        # An orphaned partner row would be treated as a primary everywhere else
        # and shown the questions that were hidden from it at signup.
        primary = self._register(email='primary@test.com')
        partner = self._register(email='partner@test.com', user='Partner', avec_for=primary)
        primary.delete()
        self.assertFalse(EventAttendees.objects.filter(pk=partner.pk).exists())

    def test_a_cancellation_made_by_the_owner_is_logged(self):
        attendee = self._register()
        with self.assertLogs('date', 'INFO') as logs:
            self.client.post(self._manage_url(attendee), {'signup_action': 'cancel'})
        self.assertTrue(any('cancelled by its owner' in line for line in logs.output))

    def _invoice(self, attendee):
        return EventInvoice.objects.create(
            participant=attendee,
            invoice_number=4242,
            reference_number='1234567',
            invoice_date=timezone.localdate(),
            due_date=timezone.localdate(),
            amount=25.0,
            currency='EUR',
        )

    def test_cancel_is_refused_when_the_signup_has_an_invoice(self):
        # An invoice is a financial record, so a signup that has one is the
        # board's to cancel in admin, not something the participant deletes
        # together with the bill.
        attendee = self._register()
        invoice = self._invoice(attendee)
        url = self._manage_url(attendee)

        response = self.client.post(url, {'signup_action': 'cancel'}, follow=True)

        self.assertRedirects(response, url)
        self.assertTrue(EventAttendees.objects.filter(pk=attendee.pk).exists())
        self.assertTrue(EventInvoice.objects.filter(pk=invoice.pk).exists())
        self.assertContains(response, gettext('Din anmälan har fakturerats och kan därför inte tas bort här.'))
        association_email = settings.CONTENT_VARIABLES.get('ASSOCIATION_EMAIL', '')
        self.assertContains(
            response,
            gettext('Kontakta styrelsen via %(email)s om du vill avanmäla dig.') % {'email': association_email},
        )

    def test_invoice_note_falls_back_to_no_board_address(self):
        attendee = self._register()
        self._invoice(attendee)

        with self.settings(CONTENT_VARIABLES={**settings.CONTENT_VARIABLES, 'ASSOCIATION_EMAIL': ''}):
            page = self.client.get(self._manage_url(attendee))

        self.assertContains(page, gettext('Kontakta styrelsen om du vill avanmäla dig.'))

    def test_manage_page_hides_the_cancel_form_when_the_signup_has_an_invoice(self):
        attendee = self._register()
        self._invoice(attendee)

        page = self.client.get(self._manage_url(attendee))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, gettext('Din anmälan har fakturerats och kan därför inte tas bort här.'))
        self.assertNotContains(page, 'value="cancel"')
