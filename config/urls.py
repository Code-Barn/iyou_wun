# Copyright (C) 2026 David Byers dba Byers Brands
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path
from django.views.generic.base import RedirectView

from apps.core.auth_pkce import (
    PKCEOIDCAuthenticationCallbackView,
    PKCEOIDCAuthenticationRequestView,
    PKCEOIDCLogoutView,
    PKCEOIDCOfflineFallbackView,
)
from apps.core import views
from django.views.i18n import set_language

urlpatterns = [
    path('favicon.ico', RedirectView.as_view(url='/static/img/logo_square.png', permanent=True)),
    path('static/favicon.ico', RedirectView.as_view(url='/static/img/logo_square.png', permanent=True)),
    path('apple-touch-icon.png', RedirectView.as_view(url='/static/img/logo_square.png', permanent=True)),
    path('admin/', admin.site.urls),
    path(".well-known/nostr.json", views.nip05_well_known, name="nip05_well_known"),
    path('oidc/authenticate/', PKCEOIDCAuthenticationRequestView.as_view(), name='oidc_authentication_init'),
    path('oidc/callback/', PKCEOIDCAuthenticationCallbackView.as_view(), name='oidc_authentication_callback'),
    path('oidc/logout/', PKCEOIDCLogoutView.as_view(), name='oidc_logout'),
    path('oidc/offline-verify/', PKCEOIDCOfflineFallbackView.as_view(), name='oidc_offline_verify'),
    path('accounts/logout/', PKCEOIDCLogoutView.as_view(), name='logout'),
    path('logout/', PKCEOIDCLogoutView.as_view()),
    path('i18n/setlanguage/', set_language, name='set_language_alias'),
    path('i18n/', include('django.conf.urls.i18n')),
    path('', include('apps.core.urls')),
]

handler400 = "apps.core.views.handler400"
handler403 = "apps.core.views.handler403"
handler404 = "apps.core.views.handler404"
handler500 = "apps.core.views.handler500"

