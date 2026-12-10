from django import forms
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from .models import DEFAULT_TOKEN_TTL_DAYS, MAX_TOKEN_TTL_DAYS


class PersonalTokenCreateForm(forms.Form):
    name = forms.CharField(
        label=_('Namn'),
        max_length=120,
        help_text=_('Ett beskrivande namn, till exempel Claude Code eller Cursor.'),
        widget=forms.TextInput(attrs={'class': 'form-control'}),
    )
    ttl_days = forms.IntegerField(
        label=_('Giltighetstid (dagar)'),
        min_value=1,
        max_value=MAX_TOKEN_TTL_DAYS,
        initial=DEFAULT_TOKEN_TTL_DAYS,
        help_text=format_lazy(
            _('Standard är {default_days} dagar, högst {max_days} dagar.'),
            default_days=DEFAULT_TOKEN_TTL_DAYS,
            max_days=MAX_TOKEN_TTL_DAYS,
        ),
        widget=forms.NumberInput(attrs={'class': 'form-control'}),
    )
    scopes = forms.MultipleChoiceField(
        label=_('Behörighetsområden'),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        error_messages={
            'required': _('Välj minst ett behörighetsområde.'),
            'invalid_choice': _('Du kan inte ge alla valda behörighetsområden. Välj bland alternativen som visas.'),
        },
    )

    def __init__(self, *args, available_scopes: set[str], **kwargs):
        super().__init__(*args, **kwargs)
        self.available_scopes = available_scopes
        field = self.fields['scopes']
        assert isinstance(field, forms.MultipleChoiceField)
        field.choices = [(scope, scope) for scope in sorted(available_scopes)]
