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

from django.urls import path, re_path
from django.views.generic.base import RedirectView
from . import views
from .persona_switch import persona_switch_urlpatterns
from .views_admin import moderation_console

urlpatterns = [
    path('', views.home, name='home'),
    path('dashboard', views.dashboard, name='dashboard'),
    path('desk/moderation/', moderation_console, name='moderation_console'),
    path('feed', views.FeedView.as_view(), name='feed'),
    path('notifications/', views.NotificationsView.as_view(), name='notifications'),
    path('gallery', views.GalleryView.as_view(), name='gallery'),
    path('shorts/', RedirectView.as_view(url='/gallery?type=shorts', permanent=False), name='shorts'),
    path('bookmarks/', views.BookmarksView.as_view(), name='bookmarks'),
    path('api/bookmarks/toggle/', views.api_toggle_bookmark, name='api_toggle_bookmark'),
    path('api/bookmarks/ids/', views.api_bookmark_ids, name='api_bookmark_ids'),
    re_path(
        r"^profile/(?P<npub>[a-zA-Z0-9_@.:[\]-]+)/?$",
        views.ProfileView.as_view(),
        name="profile",
    ),
    path('chat/', views.chat_redirect_view, name='chat'),
    re_path(r'^chat/?$', views.chat_redirect_view),
    path('api/relays', views.api_relays, name='api_relays'),
    path('api/feed', views.api_feed, name='api_feed'),
    path('api/profile/<str:identifier>/notes/', views.api_profile_notes, name='api_profile_notes'),
    path('api/search/', views.api_search, name='api_search'),
    path('api/translate/', views.api_translate, name='api_translate'),
    path('api/contacts/follow/', views.api_toggle_follow, name='api_contacts_follow'),
    path('api/profile/save/', views.api_save_profile, name='api_save_profile'),
    path('api/profile/sync-from-link/', views.api_sync_profile_from_link, name='api_sync_profile_from_link'),
    re_path(r"^api/vote/?$", views.api_cast_vote, name="api_cast_vote"),
    path("api/moderation/flag/", views.api_report_flag, name="api_report_flag"),
    path("api/moderation/appeal/", views.api_submit_appeal, name="api_submit_appeal"),

    path('api/media/upload/', views.api_blossom_upload_proxy, name='media_upload_proxy'),
    path('api/blossom/proxy/', views.api_blossom_upload_proxy, name='api_blossom_proxy'),
    path('api/gallery', views.api_gallery, name='api_gallery'),
    path('api/credentials/issue/', views.IssueCredentialView.as_view(), name='api_issue_credential'),
    path('api/config/', views.node_config, name='node_config'),
    path('api/backup/export/', views.api_backup_export, name='api_backup_export'),
    path('api/backup/import/', views.api_backup_import, name='api_backup_import'),
    path('api/auth/sync-keys/', views.api_sync_keys, name='api_sync_keys'),
    path('api/account/graduation-ack/', views.api_graduation_ack, name='api_graduation_ack'),
    path('api/notes/publish/', views.api_publish_note, name='api_publish_note'),
    path('api/notes/interact/', views.api_interact_note, name='api_interact_note'),
    path('api/contacts/', views.api_get_contacts, name='api_get_contacts'),
    path('.well-known/nostr.json', views.nip05_well_known, name='nip05_well_known'),
]

urlpatterns += [
    re_path(
        r"^@(?P<handle>[a-z0-9_-]{3,32})(?:\[(?P<disc>\d+)\])?/?$",
        views.ProfileView.as_view(),
        name="link_deck",
    ),
    path("u/<str:did_key>/", views.LinkDeckView.as_view(), name="link_deck_did"),
    path("api/deck/handle", views.api_deck_handle, name="api_deck_handle"),
    re_path(r"^api/deck/items/?$", views.api_deck_items, name="api_deck_items"),
    re_path(r"^api/deck/items/(?P<pk>\d+)/?$", views.api_deck_item_detail, name="api_deck_item_detail"),
    path("api/deck/reorder", views.api_deck_reorder, name="api_deck_reorder"),
]

urlpatterns += persona_switch_urlpatterns(on_persona_switched=views._ensure_wun_link_deck)

