from django.urls import path

from . import oauth

app_name = 'oauth2_provider'

metadata_urlpatterns = [
    path(
        '.well-known/oauth-authorization-server',
        oauth.AgentOAuthServerMetadataView.as_view(),
        name='oauth-server-metadata',
    ),
    path(
        '.well-known/oauth-authorization-server/<path:issuer_path>',
        oauth.AgentOAuthServerMetadataView.as_view(),
        name='oauth-server-metadata-issuer',
    ),
    path(
        '.well-known/oauth-protected-resource',
        oauth.AgentOAuthProtectedResourceMetadataView.as_view(),
        name='oauth-resource-metadata',
    ),
    path(
        '.well-known/oauth-protected-resource/<path:resource_path>',
        oauth.AgentOAuthProtectedResourceMetadataView.as_view(),
        name='oauth-resource-metadata-path',
    ),
]

urlpatterns = [
    *metadata_urlpatterns,
    path('o/authorize/', oauth.AgentAuthorizationView.as_view(), name='authorize'),
    path('o/token/', oauth.AgentTokenView.as_view(), name='token'),
    path('o/revoke_token/', oauth.AgentRevokeTokenView.as_view(), name='revoke-token'),
    path('o/register/', oauth.AgentDynamicClientRegistrationView.as_view(), name='dcr-register'),
    path(
        'o/register/<str:client_id>/',
        oauth.AgentDynamicClientRegistrationManagementView.as_view(),
        name='dcr-register-management',
    ),
]
