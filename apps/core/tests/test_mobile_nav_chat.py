from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import TestCase
from django.urls import reverse

User = get_user_model()


class MobileNavChatAndNotificationCoordinationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="did:key:z6Mkmobilenavtestuser")

    def test_mobile_bottom_dock_chat_button_wiring(self):
        template = Template(
            '{% load static %}{% include "includes/_mobile_bottom_dock.html" %}'
        )
        context = Context({"user": self.user})
        rendered = template.render(context)

        # 1. Has explicit id mobile-nav-chat-btn
        self.assertIn('id="mobile-nav-chat-btn"', rendered)

        # 2. Points to https://chat.iyou.me fallback
        self.assertIn('href="https://chat.iyou.me"', rendered)

        # 3. Intercepts left-clicks and calls window.IyouChatDock.toggle()
        self.assertIn("!event.metaKey && !event.ctrlKey && event.button === 0", rendered)
        self.assertIn("window.IyouChatDock.toggle", rendered)
        self.assertIn("event.preventDefault()", rendered)
        self.assertIn("this.dataset.dockBound", rendered)
        self.assertIn("touch-action: manipulation", rendered)

        # 4. Contains unread numeric pill
        self.assertIn('id="mobile-chat-unread-pill"', rendered)

    def test_base_template_dock_embed_offset_and_coordination(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        content = response.content.decode("utf-8")

        # 1. Dock embed is cache-busted, has data-mobile-bottom-offset="0px", and passes auth hint
        self.assertIn("dock_embed.js?v=20261208", content)
        self.assertIn('data-mobile-bottom-offset="0px"', content)
        self.assertIn('data-user-authenticated="true"', content)

        # 2. Explicit DOMContentLoaded touch/click listener binding for #mobile-nav-chat-btn
        self.assertIn("mobileChatBtn.dataset.dockBound = '1'", content)
        self.assertIn("mobileChatBtn.style.touchAction = 'manipulation'", content)
        self.assertIn("mobileChatBtn.addEventListener('click'", content)
        self.assertNotIn("data-iyou-chat-dock", content)

        # 3. Listens for iyou:chat:state and closes notification drawer & styles mobile chat button
        self.assertIn("iyou:chat:state", content)
        self.assertIn("closeNotificationDrawer", content)
        self.assertIn("mobile-nav-chat-btn", content)

        # 4. Listens for iyou:chat:unread_update and updates mobile-chat-unread-pill
        self.assertIn("iyou:chat:unread_update", content)
        self.assertIn("mobile-chat-unread-pill", content)

    def test_legacy_link_deck_template_removed_and_profile_uses_base_dock(self):
        from django.conf import settings

        self.assertFalse((settings.BASE_DIR / "templates" / "link_deck.html").exists())
        profile_src = (settings.BASE_DIR / "templates" / "profile.html").read_text()
        self.assertIn('{% extends "base.html" %}', profile_src)
        base_src = (settings.BASE_DIR / "templates" / "base.html").read_text()
        self.assertIn("dock_embed.js?v=20261208", base_src)
        self.assertIn('data-mobile-bottom-offset="0px"', base_src)
        self.assertIn("data-user-authenticated=", base_src)

    def test_mobile_css_only_hides_desktop_dock_bar_not_wrapper(self):
        import re

        from django.conf import settings

        legacy_hidden_selectors = (
            "body.has-mobile-bottom-nav #iyou-chat-dock,",
            "body.has-mobile-bottom-nav #iyou-chat-dock{",
            "#iyou-chat-dock-root",
            "#iyou-chat-dock-panel",
            "[data-iyou-chat-dock]",
            ".iyou-chat-dock",
            "#floating-chat-dock",
            "#floating-chat-root",
        )
        for rel_path in (
            settings.BASE_DIR / "static" / "css" / "input.css",
            settings.BASE_DIR / "static" / "css" / "output.css",
            settings.BASE_DIR / "templates" / "includes" / "_ecosystem_bar.html",
        ):
            src = re.sub(r"/\*.*?\*/", "", rel_path.read_text(), flags=re.DOTALL)
            self.assertIn("#iyou-chat-dock-bar", src, f"{rel_path} must hide #iyou-chat-dock-bar on mobile")
            for forbidden in legacy_hidden_selectors:
                self.assertNotIn(
                    forbidden,
                    src,
                    f"{rel_path} must not contain legacy mobile hide selector {forbidden!r}",
                )

    def test_notification_manager_closes_chat_dock_on_open(self):
        from django.conf import settings
        js_file = settings.BASE_DIR / "static" / "js" / "notification_manager.js"
        content = js_file.read_text()

        # openDrawer must close window.IyouChatDock if present
        self.assertIn("NotificationManager.prototype.openDrawer", content)
        self.assertIn("window.IyouChatDock.close", content)
