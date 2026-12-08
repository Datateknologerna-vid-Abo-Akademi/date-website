from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.test import TestCase
from django.utils import timezone

from ads.models import AdUrl
from agentaccess.admin_bridge import ToolExecutionError, build_all_tool_specs, execute_tool_sync
from agentaccess.auth import ResolvedToken
from agentaccess.models import PersonalToken
from agentaccess.privacy import HandleContext, sanitize_arguments_for_audit, serialize_instance
from attendance.models import AttendanceChange, AttendanceEvent, AttendancePoll
from booking.models import Booking, Room
from ctf.models import Ctf, Flag
from events.models import Event
from members.models import Member, MembershipType
from news.models import Category, Post
from polls.models import Question, Vote
from publications.models import PublicationCollection


class BridgePolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        kind = MembershipType.objects.create(name='Synthetic account type')
        cls.actor = Member.objects.create(
            username='bridge-editor', membership_type=kind, is_active=True, is_superuser=True
        )
        cls.token, _ = PersonalToken.mint(member=cls.actor, name='Synthetic editor', scopes=['read:news'])

    def call(self, name, arguments, *scopes):
        context = HandleContext(self.token.handle_key, self.actor, personal_token=self.token)
        resolved = ResolvedToken('personal', self.actor, frozenset(scopes), 'Synthetic client', 'test', context)
        return execute_tool_sync(resolved=resolved, tool_name=name, arguments=arguments)

    def assert_denied(self, code, name, arguments, *scopes):
        with self.assertRaises(ToolExecutionError) as error:
            self.call(name, arguments, *scopes)
        self.assertEqual(error.exception.code, code)
        return error.exception

    def test_unreviewed_model_registered_in_admin_stays_hidden(self):
        admin.site.register(Vote)
        self.addCleanup(admin.site.unregister, Vote)
        self.assertNotIn('polls_vote_list', build_all_tool_specs())
        self.assertNotIn('polls_vote_delete', build_all_tool_specs())
        context = HandleContext(self.token.handle_key, self.actor, personal_token=self.token)
        self.assertEqual(serialize_instance(Vote(pk=1), context), {})

    def test_only_reviewed_poll_search_paths_are_used(self):
        Question.objects.create(question_text='Synthetic agenda')
        model_admin = admin.site.get_model_admin(Question)
        with patch.object(model_admin, 'get_search_results', side_effect=AssertionError('Do not use admin search')):
            result, *_ = self.call('polls_question_list', {'search': 'agenda'}, 'read:polls')
        self.assertEqual(result['count'], 1)
        self.assertNotIn('voters', result['items'][0])

    def test_event_and_flag_secrets_are_not_serialized(self):
        event = Event.objects.create(
            title='Synthetic event', author=self.actor, slug='fixture-event', passcode='fixture'
        )
        event_result, *_ = self.call('events_event_get', {'id': event.pk}, 'read:events')
        self.assertEqual(event_result['item']['title'], 'Synthetic event')
        self.assertNotIn('passcode', event_result['item'])
        ctf = Ctf.objects.create(title='Synthetic CTF', slug='fixture-ctf')
        flag = Flag.objects.create(
            ctf=ctf, title='Puzzle', slug='fixture-flag', flag='fixture', solution='Fixture notes'
        )
        flag_result, *_ = self.call('ctf_flag_get', {'id': flag.pk}, 'read:ctf')
        self.assertEqual(flag_result['item']['title'], 'Puzzle')
        self.assertNotIn('flag', flag_result['item'])
        self.assertNotIn('solution', flag_result['item'])
        specs = build_all_tool_specs()
        self.assertNotIn('ctf_flag_create', specs)
        self.assertNotIn('flag', specs['ctf_flag_update'].tool.input_schema['properties']['data']['properties'])
        self.assert_denied(
            'validation_failed', 'ctf_flag_update', {'id': flag.pk, 'data': {'flag': 'fixture'}}, 'write:ctf'
        )
        result, *_ = self.call('ctf_flag_update', {'id': flag.pk, 'data': {'title': 'Updated puzzle'}}, 'write:ctf')
        self.assertEqual(result['changed_fields'], ['title'])
        flag.refresh_from_db()
        self.assertEqual(flag.flag, 'fixture')

    def test_vetted_booking_payload_excludes_submitter_text_and_audit_pk(self):
        room = Room.objects.create(name='Synthetic room')
        start = timezone.now() + timedelta(days=1)
        booking = Booking.objects.create(
            room=room,
            author=self.actor,
            start=start,
            end=start + timedelta(hours=1),
            title='Synthetic submitter text',
            description='Synthetic note',
        )
        result, _, _, ref, _ = self.call('booking_booking_get', {'id': booking.pk}, 'read:booking')
        self.assertEqual(result['item']['room_id'], room.pk)
        self.assertNotIn('title', result['item'])
        self.assertNotIn('description', result['item'])
        self.assertTrue(result['item']['author_handle'].startswith('m_'))
        self.assertRegex(ref, r'^h_[0-9a-f]{12}$')
        self.assertEqual(self.token.handle_mappings.get(handle=ref).target_pk, str(booking.pk))

    def test_models_without_search_reject_search(self):
        spec = build_all_tool_specs()['attendance_nonmemberattendee_list']
        self.assertNotIn('search', spec.tool.input_schema['properties'])
        self.assert_denied('validation_failed', spec.name, {'search': 'fixture'}, 'read:attendance')

    def test_sanitizer_only_records_bounded_metadata(self):
        args = {
            'search': 'Synthetic query',
            'cursor': 'Synthetic cursor',
            'handle': 'm_001122334455',
            'id': 42,
            'slug': 'Synthetic slug',
            'arbitrary text key': 'Synthetic top-level value',
            'data': {'arbitrary nested key': ['Synthetic nested value'], 'company_url': 'https://example.test'},
        }
        self.assertEqual(
            json.loads(sanitize_arguments_for_audit(args)),
            {
                'search_provided': True,
                'cursor_provided': True,
                'data_field_count': 2,
            },
        )
        self.assertEqual(
            json.loads(sanitize_arguments_for_audit({'data': dict.fromkeys(map(str, range(130)))})),
            {
                'data_field_count': 100,
            },
        )

    def test_nominal_schema_uses_add_and_change_forms_and_rejects_object_omission(self):
        ad = AdUrl.objects.create(ad_url='https://example.test/a.png', company_url='https://example.test')
        model_admin = admin.site.get_model_admin(AdUrl)
        get_form = model_admin.get_form

        def form_for_request(request, obj=None, change=False, **kwargs):
            original = get_form(request, obj, change=change, **kwargs)

            class ScopedForm(original):
                def __init__(self, *args, **form_kwargs):
                    super().__init__(*args, **form_kwargs)
                    if change:
                        if obj is None:
                            self.fields['company_url'].disabled = True
                        else:
                            self.fields.pop('company_url', None)

            return ScopedForm

        with patch.object(model_admin, 'get_form', side_effect=form_for_request):
            specs = build_all_tool_specs()
            add = specs['ads_adurl_create'].tool.input_schema['properties']['data']
            change = specs['ads_adurl_update'].tool.input_schema['properties']['data']
            self.assertIn('company_url', add['properties'])
            self.assertEqual(add['required'], ['ad_url'])
            self.assertNotIn('company_url', change['properties'])
            self.assertFalse(change['additionalProperties'])
            error = self.assert_denied(
                'validation_failed',
                'ads_adurl_update',
                {'id': ad.pk, 'data': {'company_url': 'https://example.test/new'}},
                'write:ads',
            )
            self.assertNotIn('company_url', error.message)
            self.assertEqual(error.details, {})
        ad.refresh_from_db()
        self.assertEqual(ad.company_url, 'https://example.test')

    def test_changes_reflect_admin_form_normalization_and_identical_values(self):
        ad = AdUrl.objects.create(ad_url='https://example.test/a.png', company_url='https://example.test')
        payload, *_ = self.call(
            'ads_adurl_update',
            {'id': ad.pk, 'data': {'ad_url': ad.ad_url, 'company_url': '  https://example.test  '}},
            'write:ads',
        )
        self.assertEqual(payload['changed_fields'], [])
        self.assertIn('no fields', LogEntry.objects.latest('id').change_message)
        payload, *_ = self.call(
            'ads_adurl_update',
            {'id': ad.pk, 'data': {'ad_url': 'https://example.test/b.png'}},
            'write:ads',
        )
        self.assertEqual(payload['changed_fields'], ['ad_url'])
        ad.refresh_from_db()
        self.assertEqual(ad.company_url, 'https://example.test')

    def test_staticpage_reports_no_change_for_slug_lookup_and_same_title(self):
        self.call(
            'staticpages_staticpage_create',
            {'slug': 'fixture-page', 'title_sv': 'Fixture page'},
            'write:staticpages',
        )
        payload, *_ = self.call(
            'staticpages_staticpage_update',
            {'slug': 'fixture-page', 'title_sv': 'Fixture page'},
            'write:staticpages',
        )
        self.assertEqual(payload['changed_fields'], [])

    def test_personal_cascade_is_denied_without_changing_rows_or_log(self):
        meeting = AttendanceEvent.objects.create(title='Fixture meeting', start_datetime=timezone.now(), slug='meeting')
        change = AttendanceChange.objects.create(event=meeting, user=self.actor, type=AttendanceChange.Type.ENTER)
        self.assert_denied(
            'permission_denied', 'attendance_attendanceevent_delete', {'id': meeting.pk}, 'delete:attendance'
        )
        self.assertTrue(AttendanceChange.objects.filter(pk=change.pk).exists())
        self.assertTrue(AttendanceEvent.objects.filter(pk=meeting.pk).exists())
        self.assertFalse(LogEntry.objects.exists())

    def test_protected_cascade_is_denied(self):
        meeting = AttendanceEvent.objects.create(title='Fixture meeting', start_datetime=timezone.now(), slug='meeting')
        poll = Question.objects.create(question_text='Synthetic agenda')
        AttendancePoll.objects.create(event=meeting, question=poll)
        self.assert_denied(
            'validation_failed', 'attendance_attendanceevent_delete', {'id': meeting.pk}, 'delete:attendance'
        )
        self.assertTrue(AttendanceEvent.objects.filter(pk=meeting.pk).exists())

    def test_cross_app_cascade_requires_delete_scope_and_preserves_allowed_path(self):
        kind = MembershipType.objects.create(name='Unused fixture type')
        collection = PublicationCollection.objects.create(title='Synthetic collection', slug='fixture-collection')
        collection.allowed_membership_types.add(kind)
        error = self.assert_denied(
            'insufficient_scope', 'members_membershiptype_delete', {'id': kind.pk}, 'delete:members'
        )
        self.assertEqual(error.details, {'required_scope': 'delete:publications'})
        self.assertTrue(collection.allowed_membership_types.filter(pk=kind.pk).exists())
        payload, *_ = self.call(
            'members_membershiptype_delete',
            {'id': kind.pk},
            'delete:members',
            'delete:publications',
        )
        self.assertTrue(payload['deleted'])
        self.assertFalse(MembershipType.objects.filter(pk=kind.pk).exists())
        self.assertFalse(collection.allowed_membership_types.exists())

    def test_cascade_obeys_related_admin_queryset(self):
        category = Category.objects.create(name='Fixture category', slug='fixture-category')
        post = Post.objects.create(category=category, author=self.actor, title='Fixture post', slug='fixture-post')
        model_admin = admin.site.get_model_admin(Post)
        with patch.object(model_admin, 'get_queryset', return_value=Post.objects.none()):
            self.assert_denied('permission_denied', 'news_category_delete', {'id': category.pk}, 'delete:news')
        self.assertTrue(Post.objects.filter(pk=post.pk).exists())
        payload, *_ = self.call('news_category_delete', {'id': category.pk}, 'delete:news')
        self.assertTrue(payload['deleted'])
        self.assertFalse(Post.objects.filter(pk=post.pk).exists())

    def test_custom_on_delete_is_denied_without_running_it(self):
        category = Category.objects.create(name='Fixture category', slug='fixture-category')
        on_delete = Post._meta.get_field('category').remote_field
        with patch.object(on_delete, 'on_delete') as custom:
            self.assert_denied('permission_denied', 'news_category_delete', {'id': category.pk}, 'delete:news')
        custom.assert_not_called()
        self.assertTrue(Category.objects.filter(pk=category.pk).exists())

    def test_delete_locks_base_row_without_select_for_update_on_annotated_admin_queryset(self):
        collection = PublicationCollection.objects.create(title='Grouped collection', slug='grouped-collection')
        model_admin = admin.site.get_model_admin(PublicationCollection)
        original_get_queryset = model_admin.get_queryset

        class NoForUpdateQuerySetProxy:
            def __init__(self, qs):
                self._qs = qs

            def __getattr__(self, name):
                if name == 'select_for_update':
                    raise AssertionError('Do not apply select_for_update to annotated/joined ModelAdmin queryset')
                attr = getattr(self._qs, name)
                if callable(attr):

                    def wrapped(*args, **kwargs):
                        result = attr(*args, **kwargs)
                        return NoForUpdateQuerySetProxy(result) if hasattr(result, 'select_for_update') else result

                    return wrapped
                return attr

            def __iter__(self):
                return iter(self._qs)

        def guarded_get_queryset(request):
            return NoForUpdateQuerySetProxy(original_get_queryset(request))

        with patch.object(model_admin, 'get_queryset', side_effect=guarded_get_queryset):
            payload, *_ = self.call(
                'publications_publicationcollection_delete', {'id': collection.pk}, 'delete:publications'
            )
        self.assertTrue(payload['deleted'])
        self.assertFalse(PublicationCollection.objects.filter(pk=collection.pk).exists())
