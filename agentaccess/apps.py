from django.apps import AppConfig
from django.utils.translation import gettext_lazy as _


class AgentAccessConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'agentaccess'
    verbose_name = _('Agent Access')

    def ready(self):
        from . import checks  # noqa: F401
