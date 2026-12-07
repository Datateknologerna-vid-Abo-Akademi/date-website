from django.test import TestCase, override_settings

from members.forms import MemberCreationForm, SignUpForm
from members.models import FRESHMAN, ORDINARY_MEMBER, MembershipType
from members.provisioning import provision_membership_access

# The hf variant offers the association's two member categories, with the
# ordinary one preselected. Mirrors the settings in core/settings/hf.py so the
# suite does not depend on which variant it runs under.
HF_SETTINGS = {
    'MEMBERSHIP_TYPE_NAMES': ('Gulnäbb', 'Ordinarie medlem'),
    'MEMBERS_SIGNUP_DEFAULT_MEMBERSHIP_TYPE': 'Ordinarie medlem',
    'SF_ROLE_PERMISSION_SCOPES': {
        'styrelse': 'all_except_members',
        'webbansvarig': 'all',
        'admin': 'all',
    },
}


@override_settings(**HF_SETTINGS)
class HFSignupMembershipTypeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        MembershipType.objects.update_or_create(name='Gulnäbb', defaults={'permission_profile': FRESHMAN})
        MembershipType.objects.update_or_create(
            name='Ordinarie medlem', defaults={'permission_profile': ORDINARY_MEMBER}
        )

    def test_signup_offers_both_association_types(self):
        form = SignUpForm()
        self.assertEqual(
            set(form.fields['membership_type'].queryset.values_list('name', flat=True)),
            {'Gulnäbb', 'Ordinarie medlem'},
        )

    def test_signup_preselects_the_ordinary_type(self):
        ordinary = MembershipType.objects.get(name='Ordinarie medlem')
        self.assertEqual(SignUpForm().fields['membership_type'].initial, ordinary.pk)

    def test_admin_member_creation_form_offers_the_same_types(self):
        ordinary = MembershipType.objects.get(name='Ordinarie medlem')
        form = MemberCreationForm()
        self.assertEqual(
            set(form.fields['membership_type'].queryset.values_list('name', flat=True)),
            {'Gulnäbb', 'Ordinarie medlem'},
        )
        self.assertEqual(form.fields['membership_type'].initial, ordinary.pk)

    def test_provisioning_keeps_each_type_on_its_own_profile(self):
        provision_membership_access()
        self.assertEqual(MembershipType.objects.get(name='Gulnäbb').permission_profile, FRESHMAN)
        self.assertEqual(MembershipType.objects.get(name='Ordinarie medlem').permission_profile, ORDINARY_MEMBER)

    @override_settings(MEMBERS_SIGNUP_DEFAULT_MEMBERSHIP_TYPE=None)
    def test_without_the_setting_the_form_keeps_the_model_default(self):
        self.assertEqual(SignUpForm().fields['membership_type'].initial, FRESHMAN)
