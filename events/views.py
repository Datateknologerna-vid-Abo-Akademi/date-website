import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.views import redirect_to_login
from django.db import transaction
from django.http import Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.generic import DetailView, FormView, ListView, View

from core.utils import validate_captcha

from .forms import EventAttendeeChangeForm, PasscodeForm, SignupManagementRequestForm
from .models import Event
from .registration import (
    EventSignupError,
    cancel_event_registration,
    get_public_registration_questions,
    register_event_signup,
    update_event_registration,
)
from .signup_management import (
    get_avec_for,
    manage_request_is_rate_limited,
    normalised_email,
    read_manage_token,
    request_base_url,
)
from .tasks import queue_signup_management_email
from .websocket_utils import ws_send

logger = logging.getLogger('date')

EVENT_TEMPLATES_BY_TITLE = {
    'årsfest': 'events/arsfest.html',
    'årsfest 2026': 'events/arsfest.html',
    'årsfest gäster': 'events/arsfest.html',
    'biologica vii': 'events/arsfest.html',
    '100 baal': 'events/kk100_detail.html',
    'baal': 'events/baal_detail.html',
    'tomtejakt': 'events/tomtejakt.html',
    'wappmiddag': 'events/wappmiddag.html',
}

EVENT_TEMPLATES_BY_SLUG = {
    'baal': 'events/baal_detail.html',
    'tomtejakt': 'events/tomtejakt.html',
    'wappmiddag': 'events/wappmiddag.html',
    'arsfest': 'events/arsfest.html',
    'arsfest_stipendiater': 'events/arsfest.html',
    'arsfest26': 'events/arsfest.html',
}


class IndexView(ListView):
    model = Event
    template_name = 'events/index.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        events = Event.objects.published().exclude(slug="").exclude(slug__isnull=True).order_by('event_date_start')
        today = timezone.now()
        context['event_list'] = events.filter(event_date_end__gte=today)
        context['past_events'] = events.filter(event_date_end__lte=today).reverse()
        return context


class EventDetailView(DetailView):
    model = Event
    template_name = 'events/detail.html'
    PASSCODE_SESSION_KEY = 'event_passcode_status'

    def _get_resolved_template(self, event):
        if event.template:
            return event.template
        title_template = EVENT_TEMPLATES_BY_TITLE.get(event.title.lower())
        if title_template:
            return title_template
        return EVENT_TEMPLATES_BY_SLUG.get(event.slug)

    def _requires_member_login(self, request):
        return self.object.members_only and not request.user.is_authenticated

    def _has_valid_passcode_session(self, request):
        passcode_status = request.session.get(self.PASSCODE_SESSION_KEY, {})
        return bool(passcode_status.get(str(self.object.pk)))

    def _user_is_active_member(self, user):
        if not user.is_authenticated or not hasattr(user, "get_active_subscription"):
            return False
        return user.get_active_subscription() is not None

    def _user_is_commodore(self, user):
        if not user.is_authenticated:
            return False
        return user.groups.filter(name="commodore").exists()

    def _get_next_signup_time(self, *, is_authenticated, is_active_member, is_commodore):
        if is_commodore:
            return None
        if is_authenticated and is_active_member:
            return self.object.sign_up_members or self.object.sign_up_others
        return self.object.sign_up_others or self.object.sign_up_members

    def _get_registration_state(self, request):
        is_authenticated = request.user.is_authenticated
        is_active_member = self._user_is_active_member(request.user)
        is_commodore = self._user_is_commodore(request.user)
        open_for_members = self.object.registration_is_open_members()
        open_for_others = self.object.registration_is_open_others()
        registration_closed = self.object.registration_past_due()
        can_register_now = self.object.sign_up and (
            is_commodore or open_for_others or (is_authenticated and is_active_member and open_for_members)
        )
        next_signup_time = None
        if self.object.sign_up and not registration_closed and not can_register_now:
            next_signup_time = self._get_next_signup_time(
                is_authenticated=is_authenticated,
                is_active_member=is_active_member,
                is_commodore=is_commodore,
            )

        return {
            "can_register_now": can_register_now,
            "registration_closed": registration_closed,
            "next_signup_time": next_signup_time,
        }

    def get(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self._requires_member_login(request):
            return redirect_to_login(request.get_full_path())
        external_link = self.object.redirect_link
        if external_link:
            return redirect(external_link)
        context = self.get_context_data(object=self.object)
        return self.render_to_response(context)

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self._requires_member_login(request):
            return redirect_to_login(request.get_full_path())
        passcode_response = self.handle_passcode(request)
        if passcode_response:
            return passcode_response
        return self.handle_event_signup(request)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = kwargs.pop('form', None)
        if self.object.passcode and not self._has_valid_passcode_session(self.request):
            form = PasscodeForm
        if form:
            context['form'] = form
        else:
            context['form'] = self.object.make_registration_form()
        context.update(self._get_registration_state(self.request))
        return context

    def get_template_names(self):
        event = self.get_context_data().get('event')
        event_title = event.title.lower()
        logger.debug(event_title)
        # Will return a 500 response to client if the template is not found
        resolved_template = self._get_resolved_template(event)
        if resolved_template:
            return resolved_template

        if self.object.passcode and not self._has_valid_passcode_session(self.request):
            return ['events/event_passcode.html']
        return [self.template_name]

    def form_valid(self, form):
        try:
            result = register_event_signup(self.object, form.cleaned_data)
        except EventSignupError as exc:
            form.add_error(exc.field, exc.message)
            return self.form_invalid(form)

        logger.info(f"User {self.request.user} signed up with name: {form.cleaned_data['user']}")
        self.schedule_signup_side_effects(form, result.attendee)
        return self.redirect_after_signup()

    def form_invalid(self, form):
        event = self.get_context_data().get('event')
        template = self._get_resolved_template(event) or self.template_name
        return render(self.request, template, self.get_context_data(form=form), status=400)

    def handle_passcode(self, request):
        if self.object.passcode and not self._has_valid_passcode_session(request):
            if self.object.passcode == request.POST.get('passcode'):
                passcode_status = request.session.get(self.PASSCODE_SESSION_KEY, {})
                passcode_status[str(self.object.pk)] = True
                request.session[self.PASSCODE_SESSION_KEY] = passcode_status
                return self.render_to_response(self.get_context_data())
            else:
                return render(
                    request,
                    'events/event_passcode.html',
                    self.get_context_data(passcode_error='invalid passcode'),
                    status=401,
                )
        return None

    def handle_event_signup(self, request):
        if not self.object.sign_up:
            return HttpResponseForbidden()

        if self._get_registration_state(request)["can_register_now"]:
            form = self.object.make_registration_form()(data=request.POST)

            # CAPTCHA validation if applicable
            if self.object.captcha:
                captcha_response = request.POST.get('cf-turnstile-response', '')
                if not validate_captcha(captcha_response):
                    return self.form_invalid(form)

            if form.is_valid():
                return self.process_signup_form(form, request)

            return self.form_invalid(form)
        return HttpResponseForbidden()

    def process_signup_form(self, form, request):
        return self.form_valid(form)

    def schedule_signup_side_effects(self, form, attendee):
        if not settings.TEST:
            public_info = get_public_registration_questions(self.object)
            slug = self.object.parent.slug if self.object.parent else self.object.slug
            transaction.on_commit(lambda: ws_send(slug, form, public_info))

        if "event_billing" in settings.EXPERIMENTAL_FEATURES and 'billing' in settings.INSTALLED_APPS:
            logger.debug("Handling event billing")
            from billing.handlers import handle_event_billing

            transaction.on_commit(lambda: handle_event_billing(attendee))

    def redirect_after_signup(self):
        event = self.get_context_data().get('event')
        if self._get_resolved_template(event) == 'events/arsfest.html':
            return redirect(f"{reverse('events:detail', args=[event.slug])}#/attendee-list")
        return redirect(reverse('events:detail', args=[event.slug]))


def _get_manageable_event(slug):
    """The event a change or cancel page belongs to, with the signup page's gates.

    Signup has to be on, a redirecting event has no page of its own, and an
    event that required login to sign up still requires it here. A passcode is
    not asked for again: the link in the mail is the credential, and it is
    stronger than one shared word.
    """
    event = get_object_or_404(Event.objects.published(), slug=slug)
    if not event.sign_up or event.redirect_link:
        raise Http404
    return event


class EventSignupManageRequestView(FormView):
    """Ask where to send the link that opens a signup.

    The page never says whether the address is registered. A mail goes out only
    for a real signup, and everybody else sees the same "check your inbox".
    """

    template_name = 'events/signup_manage_request.html'
    form_class = SignupManagementRequestForm

    def dispatch(self, request, *args, **kwargs):
        self.event = _get_manageable_event(kwargs['slug'])
        if self.event.members_only and not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['event'] = self.event
        context['management_open'] = self.event.registration_management_is_open()
        context['sent'] = self.request.GET.get('sent') == '1'
        context['deadline'] = self.event.registration_management_deadline()
        return context

    def render_page(self, form, status=200):
        return self.render_to_response(self.get_context_data(form=form), status=status)

    def form_valid(self, form):
        if not self.event.registration_management_is_open():
            return self.render_page(form, status=410)
        captcha_response = self.request.POST.get('cf-turnstile-response', '')
        if not validate_captcha(captcha_response):
            form.add_error(None, _('Verifieringen misslyckades. Försök igen.'))
            return self.form_invalid(form)
        if manage_request_is_rate_limited(self.request, self.event, form.cleaned_data['email']):
            self.rate_limited = True
            form.add_error(None, _('För många förfrågningar just nu. Försök igen om en stund.'))
            return self.form_invalid(form)
        # Queued for every submission, matching or not. Whether the address has
        # a signup is decided in the task, so a registered and an unregistered
        # address take the same path here and cannot be told apart by how long
        # the answer takes.
        queue_signup_management_email(
            self.event,
            form.cleaned_data['email'],
            request_base_url(self.request),
            get_language(),
        )
        return redirect(f"{reverse('events:signup_manage_request', args=[self.event.slug])}?sent=1")

    def form_invalid(self, form):
        return self.render_page(form, status=429 if getattr(self, 'rate_limited', False) else 400)


def _signup_invoices(attendee):
    """The billing rows attached to this signup, if billing is installed.

    An issued invoice is a financial record, so a signup that has one cannot be
    cancelled from the manage page: the participant is sent to the board, which
    cancels in admin after deciding what happens to the bill. Billing is not
    installed for every association, hence the attribute check.
    """
    related = getattr(attendee, 'eventinvoice_set', None)
    if related is None:
        return []
    return list(related.all())


@method_decorator(never_cache, name='dispatch')
class EventSignupManageView(View):
    """Show, change or cancel one signup, using the signed link from the mail."""

    template_name = 'events/signup_manage.html'

    def dispatch(self, request, *args, **kwargs):
        self.event = _get_manageable_event(kwargs['slug'])
        self.token = kwargs['token']
        if self.event.members_only and not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        payload = read_manage_token(kwargs['token'])
        if payload is None or payload[0] != self.event.pk:
            return self.render_invalid()
        attendee = self.event.get_manageable_registrations().filter(pk=payload[1]).first()
        if attendee is None:
            return self.render_invalid()
        if normalised_email(attendee.email) != payload[2]:
            # The address in the link is the one the mail went to. An admin who
            # corrected it since means the person that mail reached is no longer
            # the identity on the row.
            return self.render_invalid()
        if not self.event.registration_management_is_open():
            return self.render_invalid()
        self.attendee = attendee
        self.avec = get_avec_for(attendee)
        return super().dispatch(request, *args, **kwargs)

    def render_invalid(self):
        return render(self.request, 'events/signup_manage_invalid.html', {'event': self.event}, status=410)

    def redirect_to_form(self):
        # Built from the route, not from request.get_full_path(): the request
        # path is user supplied, and a redirect to it is an open redirect.
        return redirect(reverse('events:signup_manage', args=[self.event.slug, self.token]))

    def get(self, request, *args, **kwargs):
        return self.render_form(EventAttendeeChangeForm(self.event, self.attendee, self.avec))

    def post(self, request, *args, **kwargs):
        if request.POST.get('signup_action') == 'cancel':
            return self.cancel(request)
        return self.save(request)

    def cancel(self, request):
        if not self.event.registration_cancel_is_open():
            messages.error(request, _('Avanmälningen är stängd.'))
            return self.redirect_to_form()
        if _signup_invoices(self.attendee):
            # An invoice is a financial record, so a signup that has one is not
            # the participant's to delete: the board cancels it in admin after
            # deciding what happens to the bill.
            messages.error(request, _('Din anmälan har fakturerats och kan därför inte tas bort här.'))
            return self.redirect_to_form()
        signup_pk, signup_name = self.attendee.pk, self.attendee.user
        if cancel_event_registration(self.attendee):
            # Nothing else records a cancellation the participant made
            # themselves, and the board needs it when a place moves up the
            # waiting list or a bill has to be corrected.
            logger.info(
                'Signup %s (%s) for event %s was cancelled by its owner',
                signup_pk,
                signup_name,
                self.event.slug,
            )
        messages.success(request, _('Din anmälan har tagits bort.'))
        return redirect(self.event.get_absolute_url())

    def save(self, request):
        if not self.event.registration_change_is_open():
            messages.error(request, _('Det går inte längre att ändra anmälan.'))
            return self.redirect_to_form()
        form = EventAttendeeChangeForm(self.event, self.attendee, self.avec, data=request.POST)
        if not form.is_valid():
            return self.render_form(form, status=400)
        updated = update_event_registration(self.event, self.attendee, form.cleaned_data, avec=self.avec)
        if updated is None:
            return self.render_invalid()
        messages.success(request, _('Din anmälan har uppdaterats.'))
        return redirect(self.event.get_absolute_url())

    def render_form(self, form, status=200):
        context = {
            'event': self.event,
            'attendee': self.attendee,
            'avec': self.avec,
            'form': form,
            'can_change': self.event.registration_change_is_open(),
            'can_cancel': self.event.registration_cancel_is_open(),
            'has_invoice': bool(_signup_invoices(self.attendee)),
            'association_email': getattr(settings, 'CONTENT_VARIABLES', {}).get('ASSOCIATION_EMAIL', ''),
            'change_deadline': self.event.registration_change_deadline(),
            'cancel_deadline': self.event.registration_cancel_deadline(),
        }
        return render(self.request, self.template_name, context, status=status)
