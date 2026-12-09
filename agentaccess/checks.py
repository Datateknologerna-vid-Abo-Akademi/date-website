from urllib.parse import urlsplit

from django.conf import settings
from django.core import checks

from .auth import get_mcp_resource_url


@checks.register(checks.Tags.security)
def check_mcp_configuration(app_configs, **kwargs):
    messages = []
    if not getattr(settings, 'MCP_ENABLED', False):
        return messages

    raw_url = getattr(settings, 'MCP_RESOURCE_URL', '')
    if not isinstance(raw_url, str) or not raw_url.strip():
        messages.append(
            checks.Error(
                'MCP_ENABLED is True but MCP_RESOURCE_URL is not configured.',
                hint='Set MCP_RESOURCE_URL to the canonical endpoint URL, e.g. https://example.com/mcp.',
                id='agentaccess.E001',
            )
        )
        return messages

    if raw_url.endswith('/'):
        messages.append(
            checks.Error(
                f'MCP_RESOURCE_URL ({raw_url!r}) must not have a trailing slash.',
                hint='Remove the trailing slash so the resource identifier is https://<host>/mcp.',
                id='agentaccess.E003',
            )
        )
        return messages

    canonical = get_mcp_resource_url()
    allowed_schemes = ('https', 'http') if settings.DEBUG else ('https',)
    if not canonical or urlsplit(canonical).scheme not in allowed_schemes:
        messages.append(
            checks.Error(
                f'MCP_RESOURCE_URL ({raw_url!r}) must be a canonical URL using {" or ".join(allowed_schemes)} '
                'without query, fragment, userinfo, or whitespace.',
                hint='Configure MCP_RESOURCE_URL as https://<host>/mcp without a trailing slash.',
                id='agentaccess.E002',
            )
        )
    return messages
