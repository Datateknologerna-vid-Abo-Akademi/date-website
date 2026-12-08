from django import forms
from django.utils.translation import gettext_lazy as _

from .models import DEFAULT_TOKEN_TTL_DAYS, MAX_TOKEN_TTL_DAYS
from .scopes import get_all_scope_descriptions


class PersonalTokenCreateForm(forms.Form):
    name = forms.CharField(
        label=_('Namn'),
        max_length=120,
        help_text=_('Ett beskrivande namn, till exempel Claude Code eller Cursor.'),
    )
    ttl_days = forms.IntegerField(
        label=_('Giltighetstid (dagar)'),
        min_value=1,
        max_value=MAX_TOKEN_TTL_DAYS,
        initial=DEFAULT_TOKEN_TTL_DAYS,
        help_text=_('Standard är 90 dagar, högst 365 dagar.'),
    )
    scopes = forms.MultipleChoiceField(
        label=_('Behörighetsområden'),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        error_messages={'required': _('Välj minst ett behörighetsområde.')},
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        scope_map = get_all_scope_descriptions()
        self.fields['scopes'].choices = [(scope, desc) for scope, desc in sorted(scope_map.items())]
