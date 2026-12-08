from django.urls import path

from . import views

app_name = 'agentaccess'

urlpatterns = [
    path('', views.TokenListAndMintView.as_view(), name='tokens'),
    path('tokens/<int:pk>/revoke/', views.PersonalTokenRevokeView.as_view(), name='token_revoke'),
    path('oauth-tokens/<int:pk>/revoke/', views.OAuthTokenRevokeView.as_view(), name='oauth_token_revoke'),
    path('handles/', views.HandleMappingListView.as_view(), name='handles'),
]
