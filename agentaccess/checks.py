from urllib.parse import urlsplit

from django.conf import settings
from django.core import checks


@checks.register(checks.Tags.security)
def check_mcp_configuration(app_configs, **kwargs):
    messages = []
    if not getattr(settings, 'MCP_ENABLED', False):
        return messages

    resource_url = (getattr(settings, 'MCP_RESOURCE_URL', '') or '').strip()
    if not resource_url:
        messages.append(
            checks.Error(
                'MCP_ENABLED is True but MCP_RESOURCE_URL is not configured.',
                hint='Set MCP_RESOURCE_URL to the canonical endpoint URL, e.g. https://example.com/mcp.',
                id='agentaccess.E001',
            )
        )
        return messages

    parsed = urlsplit(resource_url)
    allowed_schemes = ('https', 'http') if settings.DEBUG else ('https',)
    if parsed.scheme not in allowed_schemes or not parsed.netloc:
        messages.append(
            checks.Error(
                f'MCP_RESOURCE_URL ({resource_url!r}) must be an absolute URL using {" or ".join(allowed_schemes)}.',
                hint='Configure MCP_RESOURCE_URL as https://<host>/mcp without a trailing slash.',
                id='agentaccess.E002',
            )
        )
    if resource_url.endswith('/'):
        messages.append(
            checks.Error(
                f'MCP_RESOURCE_URL ({resource_url!r}) must not have a trailing slash.',
                hint='Remove the trailing slash so the resource identifier is https://<host>/mcp.',
                id='agentaccess.E003',
            )
        )
    return messages
