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


from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from ..views import attach_quoted_notes, process_into_feed, fetch_profile_data
from .helpers import make_event, VALID_PUBKEY_HEX



class ProcessIntoFeedTest(TestCase):
    """process_into_feed must never crash and must correctly structure events.

    process_into_feed returns a dict: {"roots": [...], "replies": {...}, ...}
    All tests access result["roots"] for the root-level feed list.
    """

    def setUp(self):
        self.pk = VALID_PUBKEY_HEX

    def _roots(self, events, **kwargs):
        """Helper: call process_into_feed and return the roots list."""
        return process_into_feed(events, **kwargs)["roots"]

    def test_empty_events_returns_empty_roots(self):
        result = process_into_feed({})
        self.assertEqual(result["roots"], [])

    def test_empty_events_with_max_items_zero(self):
        result = process_into_feed({}, max_items=0)
        self.assertEqual(result["roots"], [])

    def test_kind_1_appears_in_feed(self):
        events = {"e1": make_event("e1", 1, content="hello world")}
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "e1")
        self.assertEqual(roots[0]["content"], "hello world")
        self.assertEqual(roots[0]["reactions"], [])
        self.assertEqual(roots[0]["replies"], [])

    def test_kind_1063_has_media_fields(self):
        events = {
            "e1": make_event("e1", 1063, tags=[
                ["url", "http://127.0.0.1:9000/img.png"],
                ["m", "image/png"],
                ["dim", "800x600"],
                ["thumb", "http://127.0.0.1:9000/thumb.png"],
                ["alt", "example image"],
            ])
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        item = roots[0]
        self.assertEqual(item["file_url"], "http://127.0.0.1:9000/img.png")
        self.assertEqual(item["mime_type"], "image/png")
        self.assertEqual(item["dimensions"], "800x600")
        self.assertEqual(item["thumbnail_url"], "http://127.0.0.1:9000/thumb.png")
        self.assertEqual(item["alt_text"], "example image")

    def test_kind_1063_sovereign_flag_sets_true_for_127_0_0_1(self):
        events = {
            "e1": make_event("e1", 1063, tags=[
                ["url", "http://127.0.0.1:9000/img.png"],
            ])
        }
        roots = self._roots(events)
        self.assertTrue(roots[0]["is_sovereign"])

    def test_kind_1063_sovereign_flag_false_for_external_url(self):
        events = {
            "e1": make_event("e1", 1063, tags=[
                ["url", "https://cdn.example.com/img.png"],
            ])
        }
        roots = self._roots(events)
        self.assertFalse(roots[0]["is_sovereign"])

    def test_kind_1063_sovereign_flag_false_no_url(self):
        events = {"e1": make_event("e1", 1063, content="file attachment")}
        roots = self._roots(events)
        self.assertFalse(roots[0]["is_sovereign"])

    def test_reaction_grouped_under_parent(self):
        events = {
            "parent": make_event("parent", 1, content="parent note"),
            "r1": make_event("r1", 7, content="+", tags=[["e", "parent"]]),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(len(roots[0]["reactions"]), 1)
        self.assertEqual(roots[0]["reactions"][0]["id"], "r1")

    def test_reaction_without_parent_dropped(self):
        events = {
            "r1": make_event("r1", 7, content="+", tags=[["e", "nonexistent_parent"]]),
            "parent": make_event("parent", 1, content="parent note"),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "parent")
        self.assertEqual(len(roots[0]["reactions"]), 0)

    def test_reply_grouped_under_parent(self):
        events = {
            "parent": make_event("parent", 1, content="parent note"),
            "c1": make_event("c1", 1111, content="reply", tags=[["e", "parent", "reply"]]),
        }
        result = process_into_feed(events)
        self.assertEqual(len(result["roots"]), 1)
        self.assertEqual(result["roots"][0]["id"], "parent")
        self.assertEqual(len(result["roots"][0]["replies"]), 1)
        self.assertEqual(result["roots"][0]["replies"][0]["id"], "c1")

    def test_orphan_reply_still_appears_as_root(self):
        events = {
            "c1": make_event("c1", 1111, content="orphan comment", tags=[["e", "nonexistent_parent"]]),
        }
        result = process_into_feed(events)
        # Orphan Kind 1111 should appear as a root
        self.assertTrue(len(result["roots"]) >= 1)
        ids = {r["id"] for r in result["roots"]}
        self.assertIn("c1", ids)

    def test_reaction_dedup_by_pubkey(self):
        events = {
            "parent": make_event("parent", 1, content="parent note"),
            "r1": make_event("r1", 7, content="+", tags=[["e", "parent"]]),
            "r2": make_event("r2", 7, pubkey=VALID_PUBKEY_HEX, content="+", tags=[["e", "parent"]]),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots[0]["reactions"]), 1)

    def test_max_items_truncates_output(self):
        events = {
            f"e{i}": make_event(f"e{i}", 1, content=f"note {i}", created_at=1000000 + i)
            for i in range(10)
        }
        roots = self._roots(events, max_items=3)
        self.assertEqual(len(roots), 3)

    def test_events_sorted_by_created_at_desc(self):
        events = {
            "old": make_event("old", 1, content="old note", created_at=100),
            "mid": make_event("mid", 1, content="mid note", created_at=200),
            "new": make_event("new", 1, content="new note", created_at=300),
        }
        roots = self._roots(events, max_items=10)
        self.assertEqual(roots[0]["id"], "new")
        self.assertEqual(roots[1]["id"], "mid")
        self.assertEqual(roots[2]["id"], "old")

    def test_profile_enrichment_sets_author_name_and_avatar(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        profiles = {
            VALID_PUBKEY_HEX: {
                "display_name": "Alice",
                "name": "alice",
                "picture": "http://example.com/avatar.png",
            }
        }
        roots = self._roots(events, profiles=profiles)
        self.assertEqual(roots[0]["author_name"], "Alice")
        self.assertEqual(roots[0]["author_avatar"], "https://example.com/avatar.png")


    def test_profile_enrichment_falls_back_to_name(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        profiles = {
            VALID_PUBKEY_HEX: {
                "name": "bob",
                "picture": "",
            }
        }
        roots = self._roots(events, profiles=profiles)
        self.assertEqual(roots[0]["author_name"], "bob")

    def test_profile_enrichment_empty_when_no_profile(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        roots = self._roots(events, profiles={})
        self.assertEqual(roots[0]["author_name"], "")
        self.assertEqual(roots[0]["author_avatar"], "")

    def test_none_profiles_does_not_crash(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        roots = self._roots(events, profiles=None)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["author_name"], "")

    def test_malformed_missing_pubkey(self):
        events = {"e1": {"id": "e1", "kind": 1, "content": "no pubkey", "tags": [], "created_at": 1000}}
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["pubkey"], "")

    def test_missing_tags_field_does_not_crash(self):
        events = {"e1": {"id": "e1", "kind": 1, "pubkey": self.pk, "content": "no tags", "created_at": 1000}}
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["tags"], [])

    def test_kind_0_profile_events_ignored(self):
        events = {
            "note": make_event("note", 1, content="real note"),
            "profile": make_event("profile", 0, content='{"name":"test"}'),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "note")

    def test_kind_7_with_multiple_parents(self):
        events = {
            "p1": make_event("p1", 1, content="parent one"),
            "p2": make_event("p2", 1063, tags=[["url", "http://example.com/img.png"]]),
            "r1": make_event("r1", 7, content="+", tags=[["e", "p1"]]),
            "r2": make_event("r2", 7, content="+", tags=[["e", "p2"]]),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 2)
        p1 = next(i for i in roots if i["id"] == "p1")
        p2 = next(i for i in roots if i["id"] == "p2")
        self.assertEqual(len(p1["reactions"]), 1)
        self.assertEqual(len(p2["reactions"]), 1)
        self.assertEqual(p1["reactions"][0]["id"], "r1")
        self.assertEqual(p2["reactions"][0]["id"], "r2")

    def test_mixed_kinds_includes_kind_1_1063_and_orphan_1111(self):
        events = {
            "note": make_event("note", 1, content="text note"),
            "media": make_event("media", 1063, tags=[["url", "http://example.com/img.png"]]),
            "orphan": make_event("orphan", 1111, content="orphan", tags=[["e", "missing"]]),
        }
        result = process_into_feed(events)
        ids = {i["id"] for i in result["roots"]}
        self.assertIn("note", ids)
        self.assertIn("media", ids)
        self.assertIn("orphan", ids)

    def test_npub_field_is_populated(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        roots = self._roots(events)
        self.assertIn("npub", roots[0])
        self.assertIsInstance(roots[0]["npub"], str)
        self.assertTrue(len(roots[0]["npub"]) > 0)

    # --- Poll governance tests (Kind 30023 / 1112) ---

    def test_kind_30023_appears_in_feed(self):
        events = {"poll": make_event("poll", 30023, content="Test Poll?")}
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "poll")
        self.assertEqual(roots[0]["kind"], 30023)

    def test_kind_30023_extracts_poll_options(self):
        events = {
            "poll": make_event("poll", 30023, content="Favorite color?", tags=[
                ["option", "Red"],
                ["option", "Blue"],
                ["option", "Green"],
            ])
        }
        roots = self._roots(events)
        self.assertEqual(roots[0]["poll_options"], ["Red", "Blue", "Green"])

    def test_kind_30023_no_options_returns_empty_list(self):
        events = {"poll": make_event("poll", 30023, content="No options?")}
        roots = self._roots(events)
        self.assertEqual(roots[0]["poll_options"], [])

    def test_kind_30023_extracts_scope_tags(self):
        events = {
            "poll": make_event("poll", 30023, content="Scope poll?", tags=[
                ["option", "Yes"],
                ["geohash", "9q8yy"],
                ["org", "iyou"],
                ["expires", "20261201"],
            ])
        }
        roots = self._roots(events)
        self.assertEqual(roots[0]["poll_scope_geohash"], "9q8yy")
        self.assertEqual(roots[0]["poll_scope_org"], "iyou")
        self.assertEqual(roots[0]["poll_closes_at"], "20261201")

    def test_kind_30023_extracts_poll_docket_id(self):
        events_docket = {
            "poll": make_event("poll1", 30023, content="Docket poll?", tags=[
                ["option", "Yes"],
                ["docket", "dkc-ordinance-2026-09"],
            ])
        }
        roots1 = self._roots(events_docket)
        self.assertEqual(roots1[0]["poll_docket_id"], "dkc-ordinance-2026-09")

        events_poly = {
            "poll": make_event("poll2", 30023, content="Poly id poll?", tags=[
                ["option", "Yes"],
                ["poly_id", "poly-referendum-42"],
            ])
        }
        roots2 = self._roots(events_poly)
        self.assertEqual(roots2[0]["poll_docket_id"], "poly-referendum-42")

    def test_kind_30023_renders_poly_audit_link(self):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        rf = RequestFactory()
        events = {
            "poll": make_event("poll_eid_123", 30023, content="Shall ordinance 101 pass?", tags=[
                ["option", "Aye"],
                ["option", "Nay"],
                ["docket", "docket-ordinance-101"],
            ])
        }
        note = self._roots(events)[0]

        # 1. With active geographic scope
        req_geo = rf.get("/")
        req_geo.user = AnonymousUser()
        req_geo.geographic_scope = "dkc.il.us"
        html_geo = render_to_string("includes/_thread_post.html", {
            "note": note,
            "request": req_geo,
            "POLY_BASE_DOMAIN": "poly.iyou.me",
        }, request=req_geo)
        self.assertIn("Inspect Ballot & Merkle Audit in Poly", html_geo)
        self.assertIn("https://dkc.il.us.poly.iyou.me/dockets/docket-ordinance-101/", html_geo)

        # 2. Without geographic scope (global mesh)
        req_global = rf.get("/")
        req_global.user = AnonymousUser()
        req_global.geographic_scope = ""
        html_global = render_to_string("includes/_thread_post.html", {
            "note": note,
            "request": req_global,
            "POLY_BASE_DOMAIN": "poly.iyou.me",
        }, request=req_global)
        self.assertIn("https://poly.iyou.me/dockets/docket-ordinance-101/", html_global)

    def test_kind_30023_extracts_fidelity_min(self):
        events = {
            "poll": make_event("poll_fid", 30023, content="Civic Poll", tags=[
                ["option", "Yes"],
                ["option", "No"],
                ["fidelity_min", "2"],
                ["geo", "dkc.il.us"],
            ])
        }
        roots = self._roots(events)
        self.assertEqual(roots[0]["poll_fidelity_min"], 2)
        self.assertEqual(roots[0]["poll_scope_geohash"], "dkc.il.us")

    def test_kind_30023_renders_poll_vote_form_fidelity_and_scope_attributes(self):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        rf = RequestFactory()
        events = {
            "poll": make_event("poll_gated", 30023, content="Gated Municipal Measure", tags=[
                ["option", "Approve"],
                ["option", "Reject"],
                ["fidelity_min", "2"],
                ["geohash", "dp3wm"],
            ])
        }
        note = self._roots(events)[0]

        req = rf.get("/")
        req.user = AnonymousUser()
        req.geographic_scope = "dkc.il.us"

        html = render_to_string("includes/_thread_post.html", {
            "note": note,
            "request": req,
            "user_pubkey": "a" * 64,
            "POLY_BASE_DOMAIN": "poly.iyou.me",
        }, request=req)

        self.assertIn('class="poll-vote-form', html)
        self.assertIn('data-poll-fidelity="2"', html)
        self.assertIn('data-poll-scope="dp3wm"', html)

    def test_is_renderable_note_kind_30023_empty_content(self):
        from apps.core.nip10 import is_renderable_note

        # 1. Kind 30023 with empty content but title tag -> True
        event_title = {
            "kind": 30023,
            "content": "   ",
            "tags": [["title", "Civic Ordinance 101"], ["option", "Yes"], ["option", "No"]],
        }
        self.assertTrue(is_renderable_note(event_title))

        # 2. Kind 30023 with empty content and poll_options -> True
        event_options = {
            "kind": 30023,
            "content": "",
            "poll_options": ["Option A", "Option B"],
        }
        self.assertTrue(is_renderable_note(event_options))

        # 3. Kind 30023 with empty content and option tags -> True
        event_opt_tags = {
            "kind": 30023,
            "content": "",
            "tags": [["option", "Approve"]],
        }
        self.assertTrue(is_renderable_note(event_opt_tags))

        # 4. Kind 30023 with empty content and neither title nor options -> False
        event_blank = {
            "kind": 30023,
            "content": "",
            "tags": [],
        }
        self.assertFalse(is_renderable_note(event_blank))

    def test_fetch_thread_fetches_kind_1112_and_populates_votes(self):
        from apps.core.views import fetch_thread

        poll_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        voter1_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        voter2_pk = "0000000000000000000000000000000000000000000000000000000000000002"
        commenter_pk = "1111111111111111111111111111111111111111111111111111111111111111"

        poll_event = make_event("civic_poll_hero", 30023, pubkey=poll_pk, content="County library bond?", tags=[
            ["title", "County Library Bond"],
            ["option", "Yes"],
            ["option", "No"],
            ["d", "docket-library-bond"],
            ["docket", "dkc-ordinance-2026-09"],
        ])
        comment_event = make_event("comment_1", 1111, pubkey=commenter_pk, content="I support this", tags=[
            ["e", "civic_poll_hero", "", "root"],
            ["p", poll_pk, "", "reply"],
        ])
        vote1 = make_event("vote_1", 1112, pubkey=voter1_pk, content='{"selection": "Yes"}', tags=[
            ["e", "civic_poll_hero"],
            ["vote", "Yes"],
        ])
        vote2 = make_event("vote_2", 1112, pubkey=voter2_pk, content='{"selection": "Yes"}', tags=[
            ["e", "civic_poll_hero"],
            ["vote", "Yes"],
        ])

        recorded_queries = []
        def mock_relay_req(filter_obj, **kwargs):
            recorded_queries.append(filter_obj)
            if filter_obj.get("ids") == ["civic_poll_hero"]:
                return {"civic_poll_hero": poll_event}
            if "#e" in filter_obj and "civic_poll_hero" in filter_obj["#e"]:
                if 1112 in filter_obj.get("kinds", []):
                    return {
                        "comment_1": comment_event,
                        "vote_1": vote1,
                        "vote_2": vote2,
                    }
                return {}
            return {}

        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            result = fetch_thread("civic_poll_hero")

        descendant_queries = [q for q in recorded_queries if "#e" in q and 1112 in q.get("kinds", [])]
        self.assertTrue(len(descendant_queries) >= 1)
        self.assertIn(1112, descendant_queries[0]["kinds"])

        hero = result["thread_root"]
        self.assertIsNotNone(hero)
        self.assertEqual(hero["id"], "civic_poll_hero")
        self.assertEqual(len(hero.get("votes", [])), 2)
        self.assertEqual(hero.get("total_votes"), 2)
        self.assertEqual(hero.get("vote_counts", {}).get("Yes"), 2)
        self.assertEqual(len(hero.get("replies", [])), 1)
        self.assertEqual(hero["replies"][0]["id"], "comment_1")

    def test_parse_nip10_tags_and_tree_fallback_a_tag(self):
        from apps.core.nip10 import parse_nip10_tags, build_thread_tree

        a_tag = ["a", "30023:3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d:docket-abc"]
        root_id, parent_id, marker, mention_ids, reply_to_pk = parse_nip10_tags([a_tag])
        self.assertEqual(root_id, "30023:3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d:docket-abc")
        self.assertEqual(parent_id, "30023:3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d:docket-abc")

        poll_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        events = {
            "poll_root": make_event("poll_root", 30023, pubkey=poll_pk, content="Park tax referendum?", tags=[
                ["d", "docket-abc"],
                ["option", "Support"],
                ["option", "Oppose"],
            ]),
            "comment_a": make_event("comment_a", 1111, content="Strongly support!", tags=[
                a_tag,
            ]),
        }
        tree = build_thread_tree(events)
        self.assertEqual(len(tree["roots"]), 1)
        self.assertEqual(tree["roots"][0]["id"], "poll_root")
        self.assertEqual(len(tree["roots"][0]["replies"]), 1)
        self.assertEqual(tree["roots"][0]["replies"][0]["id"], "comment_a")

    def test_kind_1112_vote_grouped_under_parent_poll(self):
        events = {
            "poll": make_event("poll", 30023, content="Test poll?", tags=[["option", "A"]]),
            "vote": make_event("vote", 1112, content="poll-vote", tags=[["e", "poll"]]),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "poll")
        self.assertIn("votes", roots[0])
        self.assertEqual(len(roots[0]["votes"]), 1)
        self.assertEqual(roots[0]["votes"][0]["id"], "vote")

    def test_kind_1112_vote_dropped_without_parent(self):
        events = {
            "vote": make_event("vote", 1112, content="poll-vote", tags=[["e", "nonexistent"]]),
            "poll": make_event("poll", 30023, content="Real poll?", tags=[["option", "A"]]),
        }
        roots = self._roots(events)
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "poll")
        self.assertEqual(roots[0].get("votes", []), [])

    def test_mixed_kinds_includes_poll(self):
        events = {
            "note": make_event("note", 1, content="text"),
            "poll": make_event("poll", 30023, content="Poll?", tags=[["option", "A"]]),
        }
        result = process_into_feed(events)
        ids = {i["id"] for i in result["roots"]}
        self.assertEqual(ids, {"note", "poll"})

    def test_external_relay_note_author_did_is_empty(self):
        external_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        events = {"ext": make_event("ext", 1, pubkey=external_pk, content="external note")}
        roots = self._roots(events)
        self.assertEqual(roots[0]["author_did"], "")
        self.assertNotIn("did:iyou:", roots[0]["author_did"])

    def test_nip05_and_lud16_populated_from_profile(self):
        events = {"e1": make_event("e1", 1, content="valid note")}
        profiles = {
            VALID_PUBKEY_HEX: {
                "display_name": "JB",
                "nip05": "jb55@jb55.com",
                "lud16": "jb55@zbd.gg",
            }
        }
        roots = self._roots(events, profiles=profiles)
        self.assertEqual(roots[0]["nip05"], "jb55@jb55.com")
        self.assertEqual(roots[0]["lud16"], "jb55@zbd.gg")

    def test_sovereign_registered_user_resolves_author_did(self):
        from django.contrib.auth.models import User
        from apps.core.models import UserLinkDeck

        user = User.objects.create_user(username="did:key:z6MkuG2validuser", first_name="Sovereign")
        UserLinkDeck.objects.create(user=user, handle="validuser", nostr_pubkey=VALID_PUBKEY_HEX)
        events = {"e1": make_event("e1", 1, pubkey=VALID_PUBKEY_HEX, content="valid note")}
        roots = self._roots(events)
        self.assertEqual(roots[0]["author_did"], "did:key:z6MkuG2validuser")

    def test_nip10_thread_tree_preserves_parent_and_reply_to_metadata(self):
        from apps.core.nip10 import build_thread_tree

        parent_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        raw_events = {
            "root_post": make_event("root_post", 1, pubkey=parent_pk, content="Root post content"),
            "reply_post": make_event("reply_post", 1111, pubkey=VALID_PUBKEY_HEX, content="Reply content", tags=[
                ["e", "root_post", "", "root"],
                ["e", "root_post", "", "reply"],
                ["p", parent_pk, "", "reply"],
            ]),
        }
        profiles = {
            parent_pk: {"display_name": "SovereignParent", "name": "parent"},
        }
        tree = build_thread_tree(raw_events, profiles=profiles)
        self.assertEqual(len(tree["roots"]), 1)
        root = tree["roots"][0]
        self.assertEqual(root["id"], "root_post")
        self.assertEqual(root["reply_count"], 1)
        self.assertEqual(len(root["replies"]), 1)

        reply = root["replies"][0]
        self.assertEqual(reply["id"], "reply_post")
        self.assertEqual(reply["parent_id"], "root_post")
        self.assertEqual(reply["root_id"], "root_post")
        self.assertEqual(reply["reply_to_pubkey"], parent_pk)
        self.assertEqual(reply["reply_to_name"], "SovereignParent")
        self.assertTrue(reply["reply_to_npub"].startswith("npub1"))

    def test_kind_1_with_reply_marker_recognized_as_reply(self):
        from apps.core.nip10 import build_thread_tree

        raw_events = {
            "root_note": make_event("root_note", 1, content="Top note"),
            "k1_reply": make_event("k1_reply", 1, content="Kind 1 reply", tags=[
                ["e", "root_note", "", "reply"],
            ]),
        }
        tree = build_thread_tree(raw_events)
        self.assertEqual(len(tree["roots"]), 1)
        root = tree["roots"][0]
        self.assertEqual(root["id"], "root_note")
        self.assertEqual(len(root["replies"]), 1)
        self.assertEqual(root["replies"][0]["id"], "k1_reply")
        self.assertEqual(root["replies"][0]["parent_id"], "root_note")

    def test_sanitize_media_url_upgrades_http_to_https(self):
        from apps.core.nip10 import sanitize_media_url

        self.assertEqual(sanitize_media_url("http://cdn.iyou.me/image.png"), "https://cdn.iyou.me/image.png")
        self.assertEqual(sanitize_media_url("https://cdn.iyou.me/image.png"), "https://cdn.iyou.me/image.png")
        # Localhost / 127.0.0.1 stays http
        self.assertEqual(sanitize_media_url("http://127.0.0.1:9003/blob"), "http://127.0.0.1:9003/blob")
        self.assertEqual(sanitize_media_url(""), "")

    def test_fetch_thread_hero_reconstruction_with_ancestors_and_direct_replies(self):
        from apps.core.views import fetch_thread

        parent_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        hero_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        child_pk = "0000000000000000000000000000000000000000000000000000000000000002"

        raw_events = {
            "grandparent": make_event("grandparent", 1, pubkey=parent_pk, content="Grandparent root"),
            "parent_post": make_event("parent_post", 1111, pubkey=parent_pk, content="Parent note", tags=[
                ["e", "grandparent", "", "root"],
                ["e", "grandparent", "", "reply"],
                ["p", parent_pk, "", "reply"],
            ]),
            "hero_note": make_event("hero_note", 1111, pubkey=hero_pk, content="Hero note being inspected", tags=[
                ["e", "grandparent", "", "root"],
                ["e", "parent_post", "", "reply"],
                ["p", parent_pk, "", "reply"],
            ]),
            "direct_child": make_event("direct_child", 1111, pubkey=child_pk, content="Direct child of hero", tags=[
                ["e", "grandparent", "", "root"],
                ["e", "hero_note", "", "reply"],
                ["p", hero_pk, "", "reply"],
            ]),
            "sub_child": make_event("sub_child", 1111, pubkey=child_pk, content="Sub-reply under direct child", tags=[
                ["e", "grandparent", "", "root"],
                ["e", "direct_child", "", "reply"],
                ["p", child_pk, "", "reply"],
            ]),
        }

        with patch("apps.core.views.relay_req", return_value=raw_events):
            result = fetch_thread("hero_note")

        hero = result["thread_root"]
        self.assertEqual(hero["id"], "hero_note")
        self.assertEqual(len(result["ancestors"]), 2)
        self.assertEqual(result["ancestors"][0]["id"], "grandparent")
        self.assertEqual(result["ancestors"][1]["id"], "parent_post")

        # Direct replies to hero
        self.assertEqual(len(hero["replies"]), 1)
        self.assertEqual(hero["replies"][0]["id"], "direct_child")
        # Sub-reply count under direct_child
        self.assertEqual(hero["replies"][0]["reply_count"], 1)

    def test_fetch_thread_resolves_multi_hop_ancestors(self):
        from apps.core.views import fetch_thread

        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        g_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"
        m_pk = "0000000000000000000000000000000000000000000000000000000000000002"
        t_pk = "1111111111111111111111111111111111111111111111111111111111111111"

        raw_events = {
            "root_post": make_event("root_post", 1, pubkey=root_pk, content="Root"),
            "grand_reply": make_event("grand_reply", 1111, pubkey=g_pk, content="Hop 1", tags=[
                ["e", "root_post", "", "root"],
                ["e", "root_post", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "intermediate": make_event("intermediate", 1111, pubkey=m_pk, content="Hop 2", tags=[
                ["e", "root_post", "", "root"],
                ["e", "grand_reply", "", "reply"],
                ["p", g_pk, "", "reply"],
            ]),
            "deep_target": make_event("deep_target", 1111, pubkey=t_pk, content="Deep target", tags=[
                ["e", "root_post", "", "root"],
                ["e", "intermediate", "", "reply"],
                ["p", m_pk, "", "reply"],
            ]),
        }

        with patch("apps.core.views.relay_req", return_value=raw_events):
            result = fetch_thread("deep_target")

        self.assertEqual(result["thread_root"]["id"], "deep_target")
        self.assertEqual(
            [a["id"] for a in result["ancestors"]],
            ["root_post", "grand_reply", "intermediate"],
        )

    def test_fetch_thread_resolves_five_level_lineage_in_topological_order(self):
        from apps.core.views import fetch_thread

        root_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        other_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"

        # Story: root -> level1 -> level2 -> level3 -> deep_target (4 ancestors,
        # 5 levels deep). The raw_events dict is intentionally out of order and
        # timestamps climb down the chain; the ancestor ladder must come back
        # root-first/chronologically and stay NIP-10 topological.
        raw_events = {
            "level2": make_event("level2", 1111, pubkey=other_pk, created_at=300000, content="Hop 2", tags=[
                ["e", "root_post", "", "root"],
                ["e", "level1", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "deep_target": make_event("deep_target", 1111, pubkey=other_pk, created_at=500000, content="Deep target", tags=[
                ["e", "root_post", "", "root"],
                ["e", "level3", "", "reply"],
                ["p", other_pk, "", "reply"],
            ]),
            "root_post": make_event("root_post", 1, pubkey=root_pk, created_at=100000, content="Root"),
            "level3": make_event("level3", 1111, pubkey=other_pk, created_at=400000, content="Hop 3", tags=[
                ["e", "root_post", "", "root"],
                ["e", "level2", "", "reply"],
                ["p", other_pk, "", "reply"],
            ]),
            "level1": make_event("level1", 1111, pubkey=root_pk, created_at=200000, content="Hop 1", tags=[
                ["e", "root_post", "", "root"],
                ["e", "root_post", "", "reply"],
                ["p", root_pk, "", "reply"],
            ]),
            "kind7_like_root": make_event("kind7_like_root", 7, pubkey=other_pk, created_at=600000, content="+", tags=[
                ["e", "root_post", "", "root"],
            ]),
        }

        with patch("apps.core.views.relay_req", return_value=raw_events):
            result = fetch_thread("deep_target")

        self.assertEqual(result["thread_root"]["id"], "deep_target")
        ancestor_ids = [a["id"] for a in result["ancestors"]]
        self.assertEqual(
            ancestor_ids,
            ["root_post", "level1", "level2", "level3"],
        )

        # Chronological ladder: created_at strictly ascending root -> hero, and
        # every ancestor except the first is a direct child of its predecessor.
        timestamps = [a.get("created_at_ts") or 0 for a in result["ancestors"]]
        self.assertEqual(timestamps, sorted(timestamps))
        self.assertEqual(timestamps[0], 100000)
        self.assertEqual(timestamps[-1], 400000)
        for index, ancestor in enumerate(result["ancestors"][1:], start=1):
            self.assertEqual(ancestor.get("parent_id"), result["ancestors"][index - 1]["id"])
        self.assertEqual(result["ancestors"][0].get("parent_id"), "")

        # Phase 16.2: social engagement counts attached to every resolved ancestor
        self.assertEqual(result["ancestors"][0]["like_count"], 1)
        self.assertIn("repost_count", result["ancestors"][0])
        self.assertIn("reply_count", result["ancestors"][2])

    def test_fetch_thread_ancestor_ladder_hits_depth_safety_bound(self):
        from apps.core.views import fetch_thread

        chain = {}
        prev = "root_cap"
        chain["root_cap"] = make_event("root_cap", 1, created_at=9000, content="Cap root")
        for hop in range(1, 10):
            eid = f"cap_hop_{hop}"
            chain[eid] = make_event(eid, 1111, created_at=9000 + hop, content=f"Cap hop {hop}", tags=[
                ["e", prev, "", "reply"],
            ])
            prev = eid
        chain["cap_target"] = make_event("cap_target", 1111, created_at=9910, content="Cap target", tags=[
            ["e", "cap_hop_9", "", "reply"],
        ])

        with patch("apps.core.views.relay_req", return_value=chain):
            result = fetch_thread("cap_target")

        # MAX_ANCESTOR_DEPTH = 8: the ladder truncates at the safety bound and
        # preserves lineage order among the kept hops.
        ancestors = result["ancestors"]
        self.assertEqual(len(ancestors), 8)
        self.assertEqual(ancestors[0]["id"], "cap_hop_2")
        self.assertEqual(ancestors[-1]["id"], "cap_hop_9")
        for index, ancestor in enumerate(ancestors[1:], start=1):
            self.assertEqual(ancestor.get("parent_id"), ancestors[index - 1]["id"])

    def test_kind_1_extracts_embedded_image_and_video_urls(self):
        from apps.core.nip10 import extract_media_from_note

        note = {
            "kind": 1,
            "content": "Check out this visual\nhttps://cdn.iyou.me/pic.png\nAnd video https://cdn.iyou.me/clip.mp4",
            "tags": [],
        }
        enriched = extract_media_from_note(note)
        attachments = enriched.get("media_attachments", [])
        self.assertEqual(len(attachments), 2)
        self.assertEqual(attachments[0]["type"], "image")
        self.assertEqual(attachments[0]["url"], "https://cdn.iyou.me/pic.png")
        self.assertEqual(attachments[1]["type"], "video")
        self.assertEqual(attachments[1]["url"], "https://cdn.iyou.me/clip.mp4")
        self.assertEqual(enriched["display_content"], "Check out this visual\nAnd video")

    def test_kind_1063_populates_media_attachments_from_nip94_tags(self):
        from apps.core.nip10 import extract_media_from_note

        note = {
            "kind": 1063,
            "content": "Blossom file upload",
            "tags": [
                ["url", "http://cdn.iyou.me/image.jpg"],
                ["m", "image/jpeg"],
                ["dim", "1920x1080"],
                ["thumb", "http://cdn.iyou.me/thumb.jpg"],
                ["alt", "Mountain landscape"],
                ["x", "abc123hash"],
            ],
        }
        enriched = extract_media_from_note(note)
        attachments = enriched.get("media_attachments", [])
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0]["type"], "image")
        self.assertEqual(attachments[0]["url"], "https://cdn.iyou.me/image.jpg")
        self.assertEqual(attachments[0]["dim"], "1920x1080")
        self.assertEqual(attachments[0]["thumb"], "https://cdn.iyou.me/thumb.jpg")
        self.assertEqual(attachments[0]["alt"], "Mountain landscape")
        self.assertEqual(attachments[0]["hash"], "abc123hash")
        self.assertEqual(enriched["media_url"], "https://cdn.iyou.me/image.jpg")

    def test_process_into_feed_deduplicates_duplicate_event_ids(self):
        from apps.core.views import process_into_feed

        e1 = make_event("dup_1", 1, content="Original note", created_at=1700000000)
        e1_dup = make_event("dup_1", 1, content="Duplicate note copy", created_at=1700000000)
        e2 = make_event("dup_2", 1, content="Second note", created_at=1700000100)

        # Pass as list with duplicates
        raw_list = [e1, e1_dup, e2]
        feed = process_into_feed(raw_list)
        roots = feed["roots"]
        self.assertEqual(len(roots), 2)
        root_ids = [r["id"] for r in roots]
        self.assertEqual(len(root_ids), len(set(root_ids)))
        self.assertIn("dup_1", root_ids)
        self.assertIn("dup_2", root_ids)

    def test_build_thread_tree_deduplicates_duplicate_events_and_replies(self):
        from apps.core.nip10 import build_thread_tree

        root_ev = make_event("root_1", 1, content="Root post")
        reply_ev1 = make_event("reply_1", 1111, content="Reply", tags=[["e", "root_1", "", "reply"]])
        reply_ev1_dup = make_event("reply_1", 1111, content="Duplicate reply", tags=[["e", "root_1", "", "reply"]])

        raw_events = [root_ev, root_ev, reply_ev1, reply_ev1_dup]
        tree = build_thread_tree(raw_events)
        self.assertEqual(len(tree["roots"]), 1)
        self.assertEqual(tree["roots"][0]["id"], "root_1")
        self.assertEqual(len(tree["roots"][0]["replies"]), 1)
        self.assertEqual(tree["roots"][0]["replies"][0]["id"], "reply_1")

    def test_root_reply_counter_fallback_when_unset(self):
        from apps.core.nip10 import build_thread_tree
        from apps.core.views import process_into_feed

        root_ev = make_event("root_rep_1", 1, content="Root post")
        reply_1 = make_event("reply_rep_1", 1111, content="Reply 1", tags=[["e", "root_rep_1", "", "reply"]])
        reply_2 = make_event("reply_rep_2", 1111, content="Reply 2", tags=[["e", "root_rep_1", "", "reply"]])

        tree = build_thread_tree([root_ev, reply_1, reply_2])
        self.assertEqual(tree["roots"][0]["reply_count"], 2)

        feed = process_into_feed([root_ev, reply_1, reply_2])
        self.assertEqual(feed["roots"][0]["reply_count"], 2)

    def test_attach_reply_counts_tallies_e_tags_accurately(self):
        from apps.core.views import attach_reply_counts

        notes = [
            {"id": "note_alpha", "content": "Root A", "replies": []},
            {"id": "note_beta", "content": "Root B", "replies": []},
            {"id": "note_gamma", "content": "Root C", "replies": []},
        ]

        reply_events = {
            "rep_1": make_event("rep_1", 1, content="reply to alpha", tags=[["e", "note_alpha"]]),
            "rep_2": make_event("rep_2", 1111, content="another reply to alpha", tags=[["e", "note_alpha"]]),
            "rep_3": make_event("rep_3", 1, content="reply to beta", tags=[["e", "note_beta"]]),
        }

        with patch("apps.core.views.relay_req", return_value=reply_events):
            result = attach_reply_counts(notes)

        self.assertEqual(result[0]["reply_count"], 2)
        self.assertEqual(result[1]["reply_count"], 1)
        self.assertEqual(result[2]["reply_count"], 0)


    def test_attach_reaction_counts_tallies_kind_7_accurately(self):
        from apps.core.views import attach_reaction_counts

        notes = [
            {"id": "note_alpha", "content": "Root A"},
            {"id": "note_beta", "content": "Root B"},
            {"id": "note_gamma", "content": "Root C"},
        ]

        reaction_events = {
            "like_1": make_event("like_1", 7, content="+", tags=[["e", "note_alpha"]]),
            "like_2": make_event("like_2", 7, content="❤️", tags=[["e", "note_alpha"]]),
            "like_3": make_event("like_3", 7, content="", tags=[["e", "note_beta"]]),
            "dislike_1": make_event("dislike_1", 7, content="-", tags=[["e", "note_alpha"]]),
            "like_other": make_event("like_other", 7, content="+", tags=[["e", "note_unknown"]]),
        }

        with patch("apps.core.views.relay_req", return_value=reaction_events):
            result = attach_reaction_counts(notes)

        self.assertEqual(result[0]["like_count"], 2)
        self.assertEqual(result[1]["like_count"], 1)
        self.assertEqual(result[2]["like_count"], 0)


    def test_attach_reaction_counts_respects_existing_like_count(self):
        from apps.core.views import attach_reaction_counts

        notes = [{"id": "note_a", "content": "Root A", "like_count": 5}]
        reaction_events = {
            "like_1": make_event("like_1", 7, content="+", tags=[["e", "note_a"]]),
        }

        with patch("apps.core.views.relay_req", return_value=reaction_events):
            result = attach_reaction_counts(notes)

        self.assertEqual(result[0]["like_count"], 5)

    def test_attach_reaction_counts_empty_notes_returns_unchanged(self):
        from apps.core.views import attach_reaction_counts

        with patch("apps.core.views.relay_req", return_value={}) as mock_req:
            result = attach_reaction_counts([])
        self.assertEqual(result, [])
        mock_req.assert_not_called()


class RelayPoolAndFailoverTests(TestCase):
    """Tests for dynamic relay pooling, autonomous failover, and NIP-65 ingestion."""

    def test_relay_req_failover_when_primary_fails(self):
        from apps.core.views import relay_req

        events_fallback = {"e1": make_event("e1", 1, content="Recovered via fallback relay")}

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            if "relay.iyou.me" in relay_url:
                raise ConnectionError("Primary upstream down")
            return events_fallback

        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            result = relay_req(
                {"kinds": [1]},
                relay_urls=["wss://relay.iyou.me", "wss://nos.lol"]
            )

        self.assertEqual(result, events_fallback)

    def test_relay_req_returns_empty_dict_if_all_fail(self):
        from apps.core.views import relay_req

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            raise TimeoutError("All relays unreachable")

        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            result = relay_req(
                {"kinds": [1]},
                relay_urls=["wss://relay.iyou.me", "wss://relay.damus.io"]
            )

        self.assertEqual(result, {})

    def test_fetch_user_nip65_relays_parsing(self):
        from apps.core.views import fetch_user_nip65_relays

        nip65_event = make_event(
            "nip65_1",
            10002,
            pubkey="test_pk",
            tags=[
                ["r", "wss://relay.damus.io", "read"],
                ["r", "wss://relay.primal.net", "write"],
                ["r", "wss://nos.lol"],
            ]
        )

        with patch("apps.core.views.relay_req", return_value={"nip65_1": nip65_event}):
            res = fetch_user_nip65_relays("test_pk")

        self.assertIn("wss://relay.damus.io", res["read"])
        self.assertNotIn("wss://relay.damus.io", res["write"])

        self.assertIn("wss://relay.primal.net", res["write"])
        self.assertNotIn("wss://relay.primal.net", res["read"])

        self.assertIn("wss://nos.lol", res["read"])
        self.assertIn("wss://nos.lol", res["write"])

        self.assertEqual(len(res["all"]), 3)

    def test_fetch_user_nip65_relays_empty_pubkey(self):
        from apps.core.views import fetch_user_nip65_relays

        res = fetch_user_nip65_relays("")
        self.assertEqual(res, {"read": [], "write": [], "all": []})

    def test_fetch_unified_feed_handles_relay_outage_gracefully(self):
        from apps.core.views import fetch_unified_feed

        with patch("apps.core.views.relay_req", return_value={}):
            feed = fetch_unified_feed()

        self.assertEqual(feed["roots"], [])
        self.assertEqual(feed["total_replies"], 0)


class FeedRelayHealthWidgetLayoutTest(TestCase):
    """Relay health indicator relocation contract.

    The mesh status widget lives at the top of the discovery rail
    (`templates/includes/_feed_right_rail.html`) in main feed mode — it must
    no longer render above the top post composer.
    """

    def _get_feed(self):
        with patch("apps.core.views.relay_req", return_value={}):
            return self.client.get(reverse("feed"))

    def test_feed_renders_relay_health_widget_in_discovery_rail(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="relay-health-widget"')
        self.assertContains(response, "TRENDING TOPICS")

    def test_feed_composer_has_no_relay_health_indicator_above_it(self):
        response = self._get_feed()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="relay-health-widget"')
        self.assertNotContains(response, 'id="relay-health-indicator"')
        self.assertNotContains(response, 'id="relay-health-dot"')
        self.assertNotContains(response, 'id="relay-health-text"')


class FeedSanitizerTests(TestCase):
    """Heuristic noise / NIP-36 content-warning sanitizer contract."""

    def test_machine_noise_events_dropped_from_feed(self):
        clean = make_event("clean_card", 1, content="Just a friendly note from the grid")
        json_noise = make_event("noise_json", 1, content='{"device":"sensor-7","ts":1700000000,"payload":{"temp":22.4}}')
        trace_noise = make_event(
            "noise_trace",
            1,
            content='Traceback (most recent call last):\n  File "main.py", line 4, in <module>\n    boom()',
        )
        hex_noise = make_event("noise_hex", 1, content="a3b7" * 60)
        b64_noise = make_event("noise_b64", 1, content="U29tZSBiaW5hcnkgYmxvYiBkYXRhIGhlcmUgdGhhdCBpcyBxdWl0ZSBsb25nIGFuZCBuZWVkcyBwYXJzaW5nIGNhcmVmdWxseTk4ODc2NTQzMjE=")

        feed = process_into_feed(
            {
                "clean_card": clean,
                "noise_json": json_noise,
                "noise_trace": trace_noise,
                "noise_hex": hex_noise,
                "noise_b64": b64_noise,
            }
        )

        roots = feed["roots"]
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "clean_card")

    def test_quoted_raw_json_noise_dropped(self):
        """attach_quoted_notes runs after the main sanitizer, so it must re-gate.

        Quoted events are attached post-filter; without an explicit check a raw
        JSON telemetry ping rode into quote cards even in production.
        """
        noise = make_event("quote_noise", 1, content='{"type":"presence","ts":1700000000}')
        clean = make_event("quote_clean", 1, content="a genuine quoted observation")
        beacon = make_event(
            "quote_beacon",
            1,
            content="",
            tags=[["t", "p2p-beacon"]],
        )

        def fake_relay_req(filter_obj, **kwargs):
            if "ids" in filter_obj:
                return {"quote_noise": noise, "quote_clean": clean, "quote_beacon": beacon}
            return {}

        roots = [
            {"id": "r1", "kind": 1, "pubkey": VALID_PUBKEY_HEX, "npub": "npub1root",
             "quoted_id": "quote_noise", "content": "root one", "created_at_epoch": 1700000000},
            {"id": "r2", "kind": 1, "pubkey": VALID_PUBKEY_HEX, "npub": "npub1root",
             "quoted_id": "quote_clean", "content": "root two", "created_at_epoch": 1700000000},
            {"id": "r3", "kind": 1, "pubkey": VALID_PUBKEY_HEX, "npub": "npub1root",
             "quoted_id": "quote_beacon", "content": "root three", "created_at_epoch": 1700000000},
        ]

        with patch("apps.core.views.relay_req", side_effect=fake_relay_req):
            result = attach_quoted_notes(roots)

        # Raw JSON telemetry: dropped, leaving the empty dict the template guards on.
        self.assertEqual(result[0]["quoted_note"], {})
        # Empty P2P discovery beacon: dropped.
        self.assertEqual(result[2]["quoted_note"], {})
        # Human note survives the gate.
        self.assertEqual(result[1]["quoted_note"]["id"], "quote_clean")
        self.assertEqual(result[1]["quoted_note"]["content"], "a genuine quoted observation")

    def test_roster_telemetry_and_hex_dumps_dropped_as_noise(self):
        clean_note = make_event("clean_human", 1, content="Hello mesh peers, welcome to iyou_wun!")
        roster_note1 = make_event("roster_1", 1, content='{"channel:__roster": ["3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"]}')
        roster_note2 = make_event("roster_2", 1, content="channel:__roster telemetry ping active")
        hex_unbroken = make_event("hex_dump_128", 1, content="a" * 128)
        repeated_hex = make_event(
            "hex_repeated_64",
            1,
            content="3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d\n32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245\n0000000000000000000000000000000000000000000000000000000000000001",
        )

        feed = process_into_feed(
            {
                "clean_human": clean_note,
                "roster_1": roster_note1,
                "roster_2": roster_note2,
                "hex_dump_128": hex_unbroken,
                "hex_repeated_64": repeated_hex,
            }
        )

        roots = feed["roots"]
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["id"], "clean_human")

    def test_nip36_content_warning_flags_and_reasons_parsed(self):
        tagged_with_reason = make_event(
            "cw_1",
            1,
            content="Medical imagery ahead",
            tags=[["content-warning", "Medical imagery"]],
        )
        tagged_no_reason = make_event("cw_2", 1, content="risky post", tags=[["content-warning"]])
        marker_note = make_event("cw_3", 1, content="check this out #nsfw link hero")
        french_note = make_event("cw_4", 1, content="Bonjour le monde", tags=[["lang", "fr"]])

        feed = process_into_feed(
            {
                "cw_1": tagged_with_reason,
                "cw_2": tagged_no_reason,
                "cw_3": marker_note,
                "cw_4": french_note,
            }
        )

        by_id = {r["id"]: r for r in feed["roots"]}

        self.assertTrue(by_id["cw_1"]["has_content_warning"])
        self.assertEqual(by_id["cw_1"]["warning_reason"], "Medical imagery")

        self.assertTrue(by_id["cw_2"]["has_content_warning"])
        self.assertEqual(by_id["cw_2"]["warning_reason"], "Sensitive Content")

        self.assertTrue(by_id["cw_3"]["has_content_warning"])
        self.assertEqual(by_id["cw_3"]["warning_reason"], "Sensitive Content")

        self.assertFalse(by_id["cw_4"]["has_content_warning"])
        self.assertFalse(by_id["cw_4"]["warning_reason"])
        self.assertEqual(by_id["cw_4"]["lang"], "fr")

    def test_sanitize_defaults_lang_to_en(self):
        from apps.core.nip10 import sanitize_event_content

        result = sanitize_event_content(make_event("plain", 1, content="plain note"))
        self.assertTrue(result["is_valid"])
        self.assertEqual(result["lang"], "en")
        self.assertFalse(result["has_content_warning"])

    def test_detect_language_parses_tags_and_heuristics(self):
        from apps.core.nip10 import detect_language

        # 1. NIP-01 explicit tag
        tagged_de = {"tags": [["lang", "de"]], "content": "Guten Morgen"}
        self.assertEqual(detect_language(tagged_de), "de")

        tagged_es_regional = {"tags": [["lang", "es-MX"]], "content": "Hola amigos"}
        self.assertEqual(detect_language(tagged_es_regional), "es")

        # 2. Japanese kana heuristic
        ja_note = {"tags": [], "content": "こんにちは、ノストラ！"}
        self.assertEqual(detect_language(ja_note), "ja")

        # 3. Chinese Han characters heuristic
        zh_note = {"tags": [], "content": "去中心化网络开发"}
        self.assertEqual(detect_language(zh_note), "zh")

        # 4. Cyrillic heuristic
        ru_note = {"tags": [], "content": "Привет, суверенная сеть!"}
        self.assertEqual(detect_language(ru_note), "ru")

        # 5. Arabic heuristic
        ar_note = {"tags": [], "content": "مرحبا بكم في شبكة نوستر"}
        self.assertEqual(detect_language(ar_note), "ar")

        # 6. Spanish markers in Latin prose
        es_note1 = {"tags": [], "content": "¡Hola! ¿Cómo estás hoy en la red?"}
        self.assertEqual(detect_language(es_note1), "es")
        es_note2 = {"tags": [], "content": "Muchas gracias por el apoyo sovereign"}
        self.assertEqual(detect_language(es_note2), "es")

        # 7. Default English Latin prose
        en_note = {"tags": [], "content": "Decentralized mesh networks empower digital sovereignty."}
        self.assertEqual(detect_language(en_note), "en")


class AttachSocialCountsTests(TestCase):
    """Unified batch social-counts (replies, reposts, reactions) contract."""

    def test_attach_social_counts_tallies_kind7_reactions_and_kind1_replies(self):
        from apps.core.views import attach_social_counts

        notes = [
            {"id": "root_a", "content": "Root A", "replies": []},
            {"id": "root_b", "content": "Root B", "replies": []},
        ]

        events = {
            "like_1": make_event("like_1", 7, content="+", tags=[["e", "root_a"]]),
            "like_2": make_event("like_2", 7, content="❤️", tags=[["e", "root_a"]]),
            "like_b": make_event("like_b", 7, content="+", tags=[["e", "root_b"]]),
            "dislike": make_event("dislike", 7, content="-", tags=[["e", "root_a"]]),
            "reply": make_event("reply", 1, content="reply!", tags=[["e", "root_a"]]),
            "repost": make_event("repost", 6, content="", tags=[["e", "root_b"]]),
        }

        with patch("apps.core.views.relay_req", return_value=events):
            result = attach_social_counts(notes)

        self.assertEqual(result[0]["like_count"], 2)
        self.assertEqual(result[0]["reactions_count"], 2)
        self.assertEqual(result[0]["reply_count"], 1)
        self.assertEqual(result[0]["repost_count"], 0)

        self.assertEqual(result[1]["like_count"], 1)
        self.assertEqual(result[1]["reply_count"], 0)
        self.assertEqual(result[1]["repost_count"], 1)

    def test_attach_social_counts_empty_notes_returns_unchanged(self):
        from apps.core.views import attach_social_counts

        with patch("apps.core.views.relay_req", return_value={}) as mock_req:
            result = attach_social_counts([])
        self.assertEqual(result, [])
        mock_req.assert_not_called()

    def test_parse_nip10_tags_positional_and_unmarked_tags(self):
        from apps.core.nip10 import parse_nip10_tags

        # Single unmarked e-tag
        r1, p1, m1, mentions1, _ = parse_nip10_tags([["e", "event_root_only"]])
        self.assertEqual(r1, "event_root_only")
        self.assertEqual(p1, "event_root_only")
        self.assertIsNone(m1)

        # Two unmarked e-tags (positional: first=root, second=parent)
        r2, p2, m2, mentions2, _ = parse_nip10_tags([["e", "first_root"], ["e", "second_parent"]])
        self.assertEqual(r2, "first_root")
        self.assertEqual(p2, "second_parent")

        # Three unmarked e-tags (first=root, last=parent, middle=mention)
        r3, p3, m3, mentions3, _ = parse_nip10_tags([["e", "first_root"], ["e", "middle_mention"], ["e", "last_parent"]])
        self.assertEqual(r3, "first_root")
        self.assertEqual(p3, "last_parent")
        self.assertEqual(mentions3, ["first_root", "middle_mention", "last_parent"])

    def test_nip18_quote_tag_parsing(self):
        from apps.core.nip10 import parse_nip18_quote_tags

        quoted_id = "ab" * 32
        quoted_pubkey = "cd" * 32

        # NIP-18 ["q", event_id, relay, pubkey]
        qid, qpk = parse_nip18_quote_tags(
            [["q", quoted_id, "wss://relay.iyou.me", quoted_pubkey]]
        )
        self.assertEqual(qid, quoted_id)
        self.assertEqual(qpk, quoted_pubkey)

        # No q tag → empty
        qid2, qpk2 = parse_nip18_quote_tags([["e", "some_thread"]], content="just text")
        self.assertEqual(qid2, "")
        self.assertEqual(qpk2, "")

        # NIP-27 nostr:note1 URI in content
        import bech32
        eid_bytes = bytes.fromhex("ab" * 32)
        note_uri = "nostr:" + bech32.bech32_encode(
            "note", bech32.convertbits(eid_bytes, 8, 5)
        )
        qid3, _ = parse_nip18_quote_tags([], content="see here " + note_uri + " for context")
        self.assertEqual(qid3, "ab" * 32)

    def test_quote_composer_attaches_nip18_tags(self):
        # Mirrors the tag payload the JS composer builds for a quote repost.
        quoted_id = "22cd" * 16
        quoted_pubkey = "33ef" * 16
        tags = [
            ["q", quoted_id, "wss://relay.iyou.me", quoted_pubkey],
            ["p", quoted_pubkey],
        ]

        from apps.core.nip10 import parse_nip18_quote_tags

        qid, qpk = parse_nip18_quote_tags(tags)
        # NIP-18 q-tag must be well-formed and round-trip the quoted reference
        self.assertEqual(qid, quoted_id)
        self.assertEqual(qpk, quoted_pubkey)
        self.assertEqual(tags[0][0], "q")
        self.assertEqual(tags[0][2], "wss://relay.iyou.me")
        self.assertEqual(tags[1][0], "p")

    def test_note_enrichment_decorates_iyou_native_and_mesh_badges(self):
        from django.contrib.auth.models import User
        from apps.core.models import UserLinkDeck
        from apps.core.nip10 import _enrich_root

        native_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        mesh_pk = "b1c6d3f8a2e94c705d2a97c13b6f4e283ad0f19c64e8b527a3d7f6c0e12ab845"

        native_user = User.objects.create_user(username=native_pk)
        UserLinkDeck.objects.create(user=native_user, handle="native", is_public=True)

        profiles = {
            native_pk: {"nip05": ""},
            mesh_pk: {"nip05": "jack@fiatjef.com"},
        }
        ts = lambda x: x  # noqa: E731

        # iyou-native debt is decided by the ecosystem envelope (origin/tags),
        # matching how relay_req stamps feed events, not by DB registration.
        native_note = _enrich_root(
            {"pubkey": native_pk, "id": "a1", "content": "hi", "tags": [], "created_at": 0,
             "_relay_sources": ["ws://127.0.0.1:9003"], "_primary_relay": "ws://127.0.0.1:9003"},
            1, profiles, ts,
        )
        mesh_note = _enrich_root(
            {"pubkey": mesh_pk, "id": "a2", "content": "yo", "tags": [], "created_at": 0,
             "_relay_sources": ["wss://relay.nostr.band"], "_primary_relay": "wss://relay.nostr.band"},
            1, profiles, ts,
        )

        # Platform-sourced note -> [ ⚡ iyou ] native badge
        self.assertTrue(native_note["is_iyou_native"])
        self.assertFalse(native_note["has_nip05"])
        # External mesh peer with a verified NIP-05 -> [ 🏷️ ] badge, not native
        self.assertFalse(mesh_note["is_iyou_native"])
        self.assertTrue(mesh_note["has_nip05"])

    def test_fetch_thread_includes_indexing_fallback_relays_for_ancestors(self):
        from apps.core.views import fetch_thread

        target = make_event("target_reply", 1, content="Hero reply", tags=[
            ["e", "missing_parent_id", "", "reply"],
        ])
        parent = make_event("missing_parent_id", 1, content="Recovered ancestor note")

        captured_relays = []

        def mock_relay_req(filter_obj, relay_urls=None, timeout=10, deadline=None, settle_timeout=None):
            if "ids" in filter_obj and "target_reply" in filter_obj["ids"]:
                return {"target_reply": target}
            if "ids" in filter_obj and "missing_parent_id" in filter_obj["ids"]:
                captured_relays.extend(relay_urls or [])
                return {"missing_parent_id": parent}
            return {}

        with patch("apps.core.views.relay_req", side_effect=mock_relay_req):
            result = fetch_thread("target_reply", relay_urls=["wss://relay.iyou.me"])

        from django.conf import settings

        self.assertIn("wss://relay.iyou.me", captured_relays)
        self.assertIn(settings.LOCAL_RELAY_URL, captured_relays)
        self.assertNotIn("wss://relay.nostr.band", captured_relays)
        self.assertNotIn("wss://purplepag.es", captured_relays)
        self.assertEqual(len(result["ancestors"]), 1)
        self.assertEqual(result["ancestors"][0]["id"], "missing_parent_id")

    def test_calculate_trending_tags_aggregates_real_counts(self):
        from apps.core.views import calculate_trending_tags

        events = [
            {
                "id": "note1",
                "pubkey": "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
                "content": "Excited about #nostr and #bitcoin development!",
                "tags": [["t", "nostr"], ["t", "#Mesh"], ["t", "bitcoin"]],
            },
            {
                "id": "note2",
                "pubkey": "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
                "content": "Another update regarding #nostr protocol.",
                "tags": [["t", "NOSTR"]],
            },
            {
                "id": "note3",
                "pubkey": "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245",
                "content": "Global wine notes with #wine and #bitcoin",
                "tags": [["t", "wine"]],
            },
        ]

        global_tags, iyou_tags = calculate_trending_tags(events)

        # Real frequencies: case-insensitive #t tags collapse, leading '#' is stripped.
        self.assertEqual(global_tags[0]["name"], "#nostr")
        self.assertEqual(global_tags[0]["count"], 2)
        self.assertEqual(global_tags[0]["display_count"], "2 notes")
        self.assertEqual(global_tags[0]["tag_slug"], "nostr")

        names = [t["name"] for t in global_tags]
        self.assertIn("#bitcoin", names)
        self.assertIn("#mesh", names)
        self.assertIn("#wine", names)
        mesh_item = next(t for t in global_tags if t["name"] == "#mesh")
        self.assertEqual(mesh_item["count"], 1)
        self.assertEqual(mesh_item["display_count"], "1 note")

        # Exact integer counters only — never mock magnitudes ("1.2k").
        self.assertTrue(all(isinstance(t["count"], int) for t in global_tags))
        self.assertTrue(all("k" not in t["display_count"] for t in global_tags))

        # No iyou pubkeys provided -> no iyou-scoped tags at all.
        self.assertEqual(iyou_tags, [])

    def test_calculate_trending_tags_isolates_iyou_pubkeys(self):
        from apps.core.views import calculate_trending_tags

        alice_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        bob_pk = "32e1827635450ebb3c5a7d12c1f8e7b2b514439ac10a67eef3d9fd9c5c68e245"

        events = [
            {"id": "note1", "pubkey": alice_pk, "content": "", "tags": [["t", "sovereign"]]},
            {"id": "note2", "pubkey": alice_pk, "content": "", "tags": [["t", "mesh"]]},
            {"id": "note3", "pubkey": bob_pk, "content": "", "tags": [["t", "mesh"]]},
        ]

        global_tags, iyou_tags = calculate_trending_tags(events, iyou_pubkeys={alice_pk})

        # Global scope aggregates across every author.
        global_map = {t["name"]: t for t in global_tags}
        self.assertEqual(global_map["#mesh"]["count"], 2)
        self.assertEqual(global_map["#sovereign"]["count"], 1)

        # iyou scope tallies ONLY tags authored by members of iyou_pubkeys.
        iyou_map = {t["name"]: t for t in iyou_tags}
        self.assertEqual(iyou_map["#sovereign"]["count"], 1)
        self.assertEqual(iyou_map["#mesh"]["count"], 1)
        self.assertTrue(all(t["tag_slug"] in ("sovereign", "mesh") for t in iyou_tags))

    def test_enrich_image_grid_caps_deck_at_four_and_counts_total(self):
        from apps.core.views import enrich_image_grid

        note = {
            "id": "grid_note",
            "media_attachments": [
                {"type": "image", "url": f"https://cdn.iyou.me/g{i}.png"}
                for i in range(6)
            ],
        }
        enrich_image_grid(note)
        self.assertEqual(note["image_attachments_total"], 6)
        self.assertEqual(len(note["image_attachments"]), 4)

        # Non-images are excluded from the grid
        mixed = {
            "media_attachments": [
                {"type": "image", "url": "https://cdn.iyou.me/a.png"},
                {"type": "video", "url": "https://cdn.iyou.me/v.mp4"},
                {"type": "image", "url": "https://cdn.iyou.me/b.png"},
                {"type": "image", "url": "https://cdn.iyou.me/c.png"},
                {"type": "image", "url": "https://cdn.iyou.me/d.png"},
                {"type": "image", "url": "https://cdn.iyou.me/e.png"},
            ],
        }
        enrich_image_grid(mixed)
        self.assertEqual(mixed["image_attachments_total"], 5)
        self.assertEqual(len(mixed["image_attachments"]), 4)
        self.assertTrue(all(m["type"] == "image" for m in mixed["image_attachments"]))


class FeedModerationContractTest(TestCase):
    """Verifies that feed notes carry author and id metadata required for self-moderation."""

    def test_feed_notes_contain_moderation_identifiers(self):
        events = {
            "mod1": make_event(
                "mod1",
                1,
                pubkey="3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
                content="Self-moderation target post",
            ),
        }
        res = process_into_feed(events)
        self.assertEqual(len(res["roots"]), 1)
        root = res["roots"][0]
        self.assertEqual(root["id"], "mod1")
        self.assertEqual(root["pubkey"], "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d")
        self.assertTrue(root["npub"].startswith("npub1"))

class FeedPhase24Test(TestCase):
    """Phase 24 tests: iyou circle scoping and expanded NIP-36 sensitive content detection."""

    def test_nip36_expanded_sensitive_tags_flagged_properly(self):
        from apps.core.nip10 import detect_content_warning, parse_content_warning, build_thread_tree, sanitize_event_content

        # Tag types
        self.assertEqual(detect_content_warning({"tags": [["content-warning", "NSFW"]]}), (True, "NSFW"))
        self.assertEqual(detect_content_warning({"tags": [["nsfw"]]}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"tags": [["sensitive"]]}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"tags": [["nudity"]]}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"tags": [["l", "ISO-3166-1", "US", "content-warning"]]}), (True, "Sensitive Content"))
        self.assertEqual(parse_content_warning({"tags": [["content-warning", "spoiler"]]}), (True, "spoiler"))

        # Hashtag / inline content markers
        self.assertEqual(detect_content_warning({"content": "Check out this art #nsfw"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Contains #sensitive materials"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Warning: #18+ content inside"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Explicit #adult scene"}), (True, "Sensitive Content"))

        # Clean content
        self.assertEqual(detect_content_warning({"content": "Hello nostr world", "tags": []}), (False, ""))

        # Verify enrichment
        e = make_event("cw_note_1", 1, content="Sensitive post", tags=[["nsfw"]])
        tree = build_thread_tree([e])
        self.assertEqual(len(tree["roots"]), 1)
        root = tree["roots"][0]
        self.assertTrue(root["has_content_warning"])
        self.assertEqual(root["warning_reason"], "Sensitive Content")

        classifier = sanitize_event_content(e)
        self.assertTrue(classifier["has_content_warning"])
        self.assertEqual(classifier["warning_reason"], "Sensitive Content")

    def test_iyou_circle_returns_empty_when_no_registered_pubkeys(self):
        from apps.core.views import fetch_text_notes, fetch_unified_feed

        # When authors list is empty []
        notes = fetch_text_notes(authors=[])
        self.assertEqual(notes, [])

        feed = fetch_unified_feed(authors=[])
        self.assertEqual(feed["roots"], [])
        self.assertEqual(feed["replies"], {})

    def test_detect_language_expanded_scripts_and_stopwords(self):
        from apps.core.nip10 import detect_language

        # Thai script
        self.assertEqual(detect_language("สวัสดีครับ ยินดีที่ได้รู้จัก"), "th")
        self.assertEqual(detect_language({"content": "ทดสอบระบบภาษาไทย"}), "th")

        # French stop words / markers
        self.assertEqual(detect_language("Bonjour tout le monde"), "fr")
        self.assertEqual(detect_language({"content": "Merci beaucoup avec nous pour cette opportunité"}), "fr")

        # Italian stop words
        self.assertEqual(detect_language("Ciao a tutti, come state?"), "it")
        self.assertEqual(detect_language({"content": "Grazie a tutti, sono molto felice con questo progetto"}), "it")

        # German stop words / markers
        self.assertEqual(detect_language("Guten Morgen, danke für alles"), "de")
        self.assertEqual(detect_language({"content": "Schöne Grüße aus Deutschland"}), "de")

        # Spanish
        self.assertEqual(detect_language("¡Hola mundo nostr! ¿Cómo estás?"), "es")
        self.assertEqual(detect_language({"content": "Gracias por todos los mensajes, hasta luego"}), "es")

        # Portuguese
        self.assertEqual(detect_language("Olá amigos, obrigado por tudo, você está bem?"), "pt")

        # Japanese, Chinese, Korean, Cyrillic, Arabic, Greek, Hebrew
        self.assertEqual(detect_language("こんにちは、ノストラ！"), "ja")
        self.assertEqual(detect_language("你好，欢迎来到去中心化社交网络"), "zh")
        self.assertEqual(detect_language("안녕하세요 노스트라"), "ko")
        self.assertEqual(detect_language("Привет мир ностр"), "ru")
        self.assertEqual(detect_language("مرحبا بالعالم"), "ar")
        self.assertEqual(detect_language("Γειά σου κόσμε"), "el")
        self.assertEqual(detect_language("שלום עולם"), "he")

        # Default English
        self.assertEqual(detect_language("Hello nostr world, hope everyone is doing well"), "en")

        # Tag overrides content
        self.assertEqual(detect_language({"tags": [["lang", "fr"]], "content": "Hello world"}), "fr")
        self.assertEqual(detect_language({"tags": [["lang", "es-ES"]], "content": "Hello world"}), "es")

    def test_thread_post_omits_generic_mesh_badge(self):
        pk = "c" * 64
        event = make_event("mesh_test_note_1", 1, pubkey=pk, content="Public relay note test", tags=[])
        with patch("apps.core.views.relay_req", return_value={"e1": event}):
            response = self.client.get(reverse("feed") + "?circle=global")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Public relay note test")
        self.assertNotContains(response, "🌐 Mesh")

    def test_default_landing_circle_is_iyou(self):
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value={"3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"}) as mock_get_iyou:
            with patch("apps.core.views.relay_req", return_value={}):
                response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["selected_circle"], "iyou")
        self.assertTrue(mock_get_iyou.called)

    def test_feed_view_backfills_deck_pubkey_from_session(self):
        from django.contrib.auth.models import User
        from apps.core.models import UserLinkDeck

        deck_pk = "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d"
        owner = User.objects.create_user(username=f"did:iyou:0x{deck_pk}")
        deck = UserLinkDeck.objects.create(user=owner, handle="feedblankdeck")
        self.assertEqual(deck.nostr_pubkey, "")
        self.client.force_login(owner)
        session = self.client.session
        session["nostr_pubkey_hex"] = deck_pk
        session.save()

        with patch("apps.core.views.relay_req", return_value={}):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["user_pubkey"], deck_pk)
        deck.refresh_from_db()
        self.assertEqual(deck.nostr_pubkey, deck_pk)

    def test_detect_content_warning_flags_nip36_and_heuristics(self):
        from apps.core.nip10 import detect_content_warning, sanitize_event_content, build_thread_tree

        # --- NIP-36 tag parsing ---
        self.assertEqual(detect_content_warning({"tags": [["content-warning", "spoilers"]]}), (True, "spoilers"))
        self.assertEqual(detect_content_warning({"tags": [["nsfw"]]}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"tags": [["sensitive"]]}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"tags": [["nudity"]]}), (True, "Sensitive Content"))

        # Tags annotate the event dict in place for downstream consumers.
        tagged = {"tags": [["content-warning", "adult"]]}
        self.assertTrue(detect_content_warning(tagged)[0])
        self.assertTrue(tagged.get("has_content_warning"))
        self.assertEqual(tagged.get("content_warning_reason"), "adult")

        # --- Heuristic regex matching over raw content ---
        self.assertEqual(detect_content_warning({"content": "Watch the full video on onlyfans"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Check out my nsfw art"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Live webcam girl streaming now"}), (True, "Sensitive Content"))
        self.assertEqual(detect_content_warning({"content": "Buy viagra online cheap"}), (True, "Sensitive Content"))

        # Explicit male-model / label spam variants.
        self.assertEqual(detect_content_warning({"content": "❌ Porn spam free cam dump"}), (True, "Sensitive Content"))

        # --- Clean content stays unflagged ---
        self.assertEqual(detect_content_warning({"content": "Morning coffee and a nice hike", "tags": []}), (False, ""))
        self.assertEqual(detect_content_warning({"content": "Shipping a new relay today", "tags": []}), (False, ""))
        self.assertFalse(detect_content_warning({"content": "Shipping a new relay today"})[0])

        # --- End-to-end enrichment: flagged + reason surfaced on the note ---
        flagged = make_event("cw_heur_1", 1, content="Explicit nsfw material", tags=[])
        tree = build_thread_tree([flagged])
        self.assertEqual(len(tree["roots"]), 1)
        self.assertTrue(tree["roots"][0]["has_content_warning"])
        self.assertEqual(tree["roots"][0]["warning_reason"], "Sensitive Content")

        # sanitize_event_content classifier stays consistent
        classifier = sanitize_event_content({"content": "free cam adult stream"})
        self.assertTrue(classifier["has_content_warning"])
        self.assertEqual(classifier["warning_reason"], "Sensitive Content")

        # Contextual non-warning use of the word "tag" must NOT trip.
        self.assertEqual(detect_content_warning({"content": "Here is the tag list for this note"}), (False, ""))


class IsRenderableNoteTest(TestCase):
    """Phase 26: Feed Sanitization & P2P Discovery Noise Gate Tests."""

    def test_is_renderable_note_drops_empty_content_without_media(self):
        """Notes with content: "" and no media tags return False."""
        from ..nip10 import is_renderable_note
        event = {"id": "e1", "kind": 1, "content": "", "tags": []}
        self.assertFalse(is_renderable_note(event))

    def test_is_renderable_note_allows_empty_content_with_media_tag(self):
        """Notes with content: "" but [["imeta", ...]] return True."""
        from ..nip10 import is_renderable_note
        event = {"id": "e1", "kind": 1, "content": "", "tags": [["imeta", "url", "https://example.com/image.png"]]}
        self.assertTrue(is_renderable_note(event))

    def test_is_renderable_note_allows_kind6_repost_with_emptied_content(self):
        """NIP-18 kind 6 reposts carry their target in an 'e' tag; empty content must not suppress them."""
        from ..nip10 import is_renderable_note
        event = {"id": "e6", "kind": 6, "content": "", "tags": [["e", "abc123", "wss://relay.primal.net", "root"]]}
        self.assertTrue(is_renderable_note(event))

    def test_is_renderable_note_drops_barren_kind6_repost_without_target(self):
        from ..nip10 import is_renderable_note
        event = {"id": "e6b", "kind": 6, "content": "", "tags": []}
        self.assertFalse(is_renderable_note(event))

    def test_is_renderable_note_drops_p2p_discovery_beacons(self):
        """Notes with ["t", "miasma-peer"] or ["multiaddr", "..."] return False even if non-empty."""
        from ..nip10 import is_renderable_note
        # Test miasma-peer tag
        event1 = {"id": "e1", "kind": 1, "content": "Discovery beacon", "tags": [["t", "miasma-peer"]]}
        self.assertFalse(is_renderable_note(event1))
        # Test p2p-beacon tag
        event2 = {"id": "e2", "kind": 1, "content": "Another beacon", "tags": [["t", "p2p-beacon"]]}
        self.assertFalse(is_renderable_note(event2))
        # Test relay-ping tag
        event3 = {"id": "e3", "kind": 1, "content": "Ping", "tags": [["t", "relay-ping"]]}
        self.assertFalse(is_renderable_note(event3))
        # Test node-discovery tag
        event4 = {"id": "e4", "kind": 1, "content": "Node discovery", "tags": [["t", "node-discovery"]]}
        self.assertFalse(is_renderable_note(event4))
        # Test multiaddr tag
        event5 = {"id": "e5", "kind": 1, "content": "Multiaddr", "tags": [["multiaddr", "/ip4/1.2.3.4/tcp/1234"]]}
        self.assertFalse(is_renderable_note(event5))
        # Test peer_addr tag
        event6 = {"id": "e6", "kind": 1, "content": "Peer addr", "tags": [["peer_addr", "1.2.3.4"]]}
        self.assertFalse(is_renderable_note(event6))
        # Test peer_id tag
        event7 = {"id": "e7", "kind": 1, "content": "Peer id", "tags": [["peer_id", "abc123"]]}
        self.assertFalse(is_renderable_note(event7))

    def test_fetch_unified_feed_omits_non_renderable_events(self):
        """Simulates an incoming batch containing discovery events and verifies they are excluded."""
        from ..views import fetch_unified_feed
        from unittest.mock import patch
        from .helpers import make_event

        # Create a mix of renderable and non-renderable events
        renderable_event = make_event("r1", 1, content="Hello world")
        p2p_beacon_event = make_event("b1", 1, content="", tags=[["t", "miasma-peer"]])
        empty_no_media_event = make_event("e1", 1, content="")
        media_event = make_event("m1", 1, content="", tags=[["imeta", "url", "https://example.com/image.png"]])

        # Mock relay_req to return our test events
        test_events = {
            "r1": renderable_event,
            "b1": p2p_beacon_event,
            "e1": empty_no_media_event,
            "m1": media_event,
        }

        with patch("apps.core.views.relay_req", return_value=test_events):
            feed_data = fetch_unified_feed(limit=50)

        # Only renderable events should be in the feed
        # renderable_event (r1) and media_event (m1) should be present
        # p2p_beacon_event (b1) and empty_no_media_event (e1) should be filtered out
        root_ids = [r["id"] for r in feed_data["roots"]]
        self.assertIn("r1", root_ids)
        self.assertIn("m1", root_ids)
        self.assertNotIn("b1", root_ids)
        self.assertNotIn("e1", root_ids)

    def test_fetch_unified_feed_merges_author_and_tag_queries_by_id(self):
        """Phase 7: inclusive iyou circle merges the authors query with a #t
        tag query and dedupes strictly by event id."""
        from ..views import fetch_unified_feed
        from unittest.mock import patch
        from .helpers import make_event

        author_only = make_event("author_note_1", 1, content="From an ecosystem author", pubkey="pk1")
        tagged_only = make_event("tagged_note_1", 1, content="Client-tagged companion frame", tags=[["client", "iyou"]])
        duplicate = make_event("dup_note_1", 1, content="Author note seen in both queries")

        author_events = {"author_note_1": author_only, "dup_note_1": duplicate}
        tagged_events = {"tagged_note_1": tagged_only, "dup_note_1": duplicate}

        def fake_relay_req(filt, **kwargs):
            if filt.get("#t") == ["iyou"]:
                return tagged_events
            return author_events

        with patch("apps.core.views.relay_req", side_effect=fake_relay_req):
            feed_data = fetch_unified_feed(authors=["pk1"], tags={"t": ["iyou"]}, limit=50)

        root_ids = [r["id"] for r in feed_data["roots"]]
        self.assertIn("author_note_1", root_ids)
        self.assertIn("tagged_note_1", root_ids)
        # The overlapping duplicate event appears exactly once.
        self.assertEqual(root_ids.count("dup_note_1"), 1)


class LanguageDetectionCalibrationTest(TestCase):
    """Phase 27: Language Detection Calibration Tests."""

    def test_detect_language_classifies_ascii_tech_posts_as_english(self):
        """Asserts Hacker News, URLs, and code snippets return 'en'."""
        from ..nip10 import detect_language
        
        # ASCII tech post with URLs
        tech_post = "Check out this new Nostr client at https://github.com/nostr/nostr and https://nostr.net"
        self.assertEqual(detect_language(tech_post), "en")
        
        # ASCII with mentions
        mention_post = "Hey @user1 @user2 check out this relay wss://relay.damus.io"
        self.assertEqual(detect_language(mention_post), "en")
        
        # ASCII with code snippets
        code_post = "The fix is: `npm install -g nostr-relay` and then `relay start`"
        self.assertEqual(detect_language(code_post), "en")
        
        # ASCII nostr URI
        nostr_uri_post = "This is a note reference: nostr:note1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqwqqqqq"
        self.assertEqual(detect_language(nostr_uri_post), "en")
        
        # Pure ASCII text
        ascii_text = "This is a simple English text without any special characters."
        self.assertEqual(detect_language(ascii_text), "en")

    def test_detect_language_classifies_cjk_and_accents_correctly(self):
        """Asserts Japanese, Thai, Spanish, and German samples resolve to expected codes."""
        from ..nip10 import detect_language
        
        # Japanese text
        self.assertEqual(detect_language("こんにちは、ノストラ！"), "ja")
        self.assertEqual(detect_language("日本語のテスト"), "ja")
        
        # Thai text
        self.assertEqual(detect_language("สวัสดีชาวโลก"), "th")
        
        # Spanish text with accents
        self.assertEqual(detect_language("¡Hola mundo! ¿Cómo estás?"), "es")
        
        # German text with umlauts
        self.assertEqual(detect_language("Guten Morgen! Wie geht es dir? äöü"), "de")
        
        # French text
        self.assertEqual(detect_language("Bonjour le monde! Comment ça va?"), "fr")
        
        # Chinese text
        self.assertEqual(detect_language("你好，世界！"), "zh")
        
        # Cyrillic text
        self.assertEqual(detect_language("Привет, мир!"), "ru")


class ApiFeedIyouCircleTests(TestCase):
    def test_api_feed_iyou_returns_empty_and_no_more_without_ecosystem_keys(self):
        # Strict membership: with no registered ecosystem keys the iyou circle
        # issues no authors scope and no inclusive #t: iyou tag query, so
        # external tag-only frames never surface.
        with patch("apps.core.views.get_ecosystem_pubkeys", return_value=set()), patch("apps.core.views.relay_req", return_value={}) as mock_relay:
            response = self.client.get("/api/feed?circle=iyou")
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertTrue(data.get("success"))
            self.assertEqual(data.get("notes"), [])
            self.assertFalse(data.get("has_more"))
            self.assertTrue(mock_relay.called)
            self.assertEqual(len(mock_relay.call_args_list), 1)
            main_filter = mock_relay.call_args_list[0][0][0]
            self.assertNotIn("#t", main_filter)


class StrictIyouCircleMembershipTests(TestCase):
    """Identity Translation Service: strict ecosystem membership + card decoration."""

    def setUp(self):
        from django.contrib.auth import get_user_model
        from django.core.cache import cache

        cache.clear()
        self.member_user = get_user_model().objects.create_user(
            username="did:key:z6Mkstrictmember"
        )
        self.member_pk = "55" * 32

    def test_iyou_circle_includes_envelope_notes_and_excludes_bare_external(self):
        from apps.core.models import UserLinkDeck

        UserLinkDeck.objects.create(
            user=self.member_user, handle="strictmember", display_name="Strict Member"
        )
        # Not registered on this node: qualifies only via the envelope filter.
        external_pk = "c" * 64
        external_relay = ["wss://relay.nostr.band"]
        relay_events = {
            "native_note": make_event(
                "native_note", 1, pubkey=self.member_pk,
                content="hello from the ecosystem",
                tags=[["t", "sovereign"]],
            ),
            "external_iyou_tag": make_event(
                "external_iyou_tag", 1, pubkey=external_pk,
                content="external #iyou envelope note",
                tags=[["t", "iyou"]],
                relay_sources=external_relay,
            ),
            "external_bare": make_event(
                "external_bare", 1, pubkey=external_pk,
                content="bare external note with no envelope",
                tags=[],
                relay_sources=external_relay,
            ),
        }

        # api_feed JSON: envelope membership keeps native + #iyou-tagged notes,
        # and drops the bare external note. No authors scope at query time.
        with patch("apps.core.views.relay_req", return_value=relay_events) as mock_relay:
            response = self.client.get(reverse("api_feed") + "?circle=iyou")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        note_ids = [n["id"] for n in data.get("notes", [])]
        self.assertIn("native_note", note_ids)
        self.assertIn("external_iyou_tag", note_ids)
        self.assertNotIn("external_bare", note_ids)
        main_filter = mock_relay.call_args_list[0][0][0]
        self.assertNotIn("authors", main_filter)
        self.assertNotIn("#t", main_filter)

        # FeedView SSR: the bare external note never renders in the iyou circle.
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "hello from the ecosystem")
        self.assertContains(response, "external #iyou envelope note")
        self.assertNotContains(response, "bare external note with no envelope")

    def test_note_decorates_link_deck_identity(self):
        from apps.core.models import UserLinkDeck

        UserLinkDeck.objects.create(
            user=self.member_user,
            handle="deckhero",
            display_name="Deck Hero",
            avatar_url="https://cdn.iyou.me/deckhero.png",
            nostr_pubkey=self.member_pk,
        )
        relay_events = {
            "id_note": make_event("id_note", 1, pubkey=self.member_pk, content="signed by deck hero"),
        }

        # api_feed JSON exposes the canonical deck-backed identity keys.
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("api_feed"))
        self.assertEqual(response.status_code, 200)
        note = response.json()["notes"][0]
        self.assertEqual(note["author_display_name"], "Deck Hero")
        self.assertEqual(note["author_handle"], "deckhero")
        self.assertTrue(note["is_ecosystem_member"])
        self.assertEqual(note["author_url"], "/@deckhero")

        # FeedView SSR renders the real name and handle on the note card.
        with patch("apps.core.views.relay_req", return_value=relay_events):
            response = self.client.get(reverse("feed"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Deck Hero")
        self.assertContains(response, "@deckhero")
        self.assertContains(response, 'href="/@deckhero"')


class EcosystemEnvelopeTests(TestCase):
    """is_ecosystem_envelope: notes qualify for the iyou circle via tags or
    platform-relay origin — not via DB registration."""

    def setUp(self):
        from apps.core.nip10 import is_ecosystem_envelope

        self.is_ecosystem_envelope = is_ecosystem_envelope

    def test_envelope_accepted_via_iyou_hashtag(self):
        self.assertTrue(self.is_ecosystem_envelope({"tags": [["t", "iyou"]]}))
        self.assertTrue(self.is_ecosystem_envelope({"tags": [["t", "IYOU"]]}))
        self.assertFalse(self.is_ecosystem_envelope({"tags": [["t", "other"]]}))

    def test_envelope_accepted_via_client_tags(self):
        self.assertTrue(self.is_ecosystem_envelope({"tags": [["client", "iyou"]]}))
        self.assertTrue(self.is_ecosystem_envelope({"tags": [["client", "iyou_wun"]]}))
        self.assertTrue(self.is_ecosystem_envelope({"tags": [["client", "omni_social", "1.2.0"]]}))
        self.assertFalse(self.is_ecosystem_envelope({"tags": [["client", "damus"]]}))

    def test_envelope_accepted_via_platform_relay_origin(self):
        from apps.core.tests.helpers import PLATFORM_LOCAL_RELAY

        local = make_event("origin_local", 1, content="from local relay")
        self.assertEqual(local["_primary_relay"], PLATFORM_LOCAL_RELAY)
        self.assertTrue(self.is_ecosystem_envelope(local))

        remote = make_event(
            "origin_remote", 1, content="from remote relay",
            relay_sources=["wss://relay.nostr.band"],
        )
        self.assertFalse(self.is_ecosystem_envelope(remote))

        # A remote-sourced event that arrived on the platform edge still counts.
        edge = make_event(
            "origin_edge", 1, content="via relay.iyou.me",
            relay_sources=["wss://relay.nostr.band", "wss://relay.iyou.me"],
        )
        self.assertTrue(self.is_ecosystem_envelope(edge))

    def test_envelope_rejected_for_bare_external_event(self):
        self.assertFalse(self.is_ecosystem_envelope({"tags": []}))
        self.assertFalse(self.is_ecosystem_envelope({"tags": [["t", "bitcoin"], ["client", "damus"]]}))


class Phase45RelayDeadlineTests(TestCase):
    def test_relay_req_respects_deadline_with_dead_relays(self):
        """Pass mock relays that time out and assert relay_req returns within 4.0 seconds without hanging."""
        import time
        from apps.core.views import relay_req

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            time.sleep(min(timeout, 0.3))
            return {}

        deadline = time.time() + 0.8
        start = time.time()
        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            events = relay_req(
                {"kinds": [1]},
                relay_urls=["wss://r1", "wss://r2", "wss://r3", "wss://r4", "wss://r5", "wss://r6", "wss://r7"],
                timeout=2.5,
                deadline=deadline,
            )
        elapsed = time.time() - start
        self.assertEqual(events, {})
        self.assertLess(elapsed, 4.0)

    def test_relay_req_aggregates_events_across_multiple_responsive_relays(self):
        """Verify relay_req aggregates events returned by all responsive sockets concurrently."""
        from apps.core.views import relay_req

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            if "r1" in relay_url:
                return {"e1": {"id": "e1", "content": "from r1"}}
            elif "r2" in relay_url:
                return {"e2": {"id": "e2", "content": "from r2"}}
            elif "r3" in relay_url:
                raise ConnectionError("r3 down")
            return {}

        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            events = relay_req(
                {"kinds": [1]},
                relay_urls=["wss://r1", "wss://r2", "wss://r3"],
                timeout=1.0,
            )
        self.assertIn("e1", events)
        self.assertIn("e2", events)
        self.assertEqual(len(events), 2)


class Phase1DiagnosticProvenanceTests(TestCase):
    def test_relay_req_accumulates_relay_sources_across_sockets(self):
        """Verify that duplicate events returned by multiple relays accumulate all seen URLs in _relay_sources."""
        from apps.core.views import relay_req

        def mock_connect(relay_url, sub_id, filter_obj, timeout):
            if "r1" in relay_url:
                return {"e1": {"id": "e1", "content": "from r1"}}
            elif "r2" in relay_url:
                return {"e1": {"id": "e1", "content": "from r2 duplicate"}}
            return {}

        with patch("apps.core.views._connect_relay", side_effect=mock_connect):
            events = relay_req(
                {"kinds": [1]},
                relay_urls=["wss://r1", "wss://r2"],
                timeout=1.0,
            )
        self.assertIn("e1", events)
        sources = events["e1"].get("_relay_sources", [])
        self.assertIn("wss://r1", sources)
        self.assertIn("wss://r2", sources)
        self.assertEqual(len(sources), 2)
        self.assertIn(events["e1"].get("_primary_relay"), ["wss://r1", "wss://r2"])

    def test_dev_mode_preserves_blocked_notes_with_filter_status(self):
        """Verify that api_feed with ?dev=1 preserves machine noise events and flags them with BLOCKED status."""
        from apps.core.views import api_feed
        from django.test import RequestFactory
        import json

        rf = RequestFactory()
        req_dev = rf.get("/api/feed?dev=1")
        req_dev.user = None

        noise_event = {
            "id": "noise1",
            "kind": 1,
            "pubkey": "3bf0c63fcb93463407af97a5e5ee64fa883d107ef9e558472c4eb9aaaefa459d",
            "created_at": 1700000000,
            "content": "{\"telemetry\": true, \"payload\": 123}",
            "tags": [],
        }

        with patch("apps.core.views.relay_req", return_value={"noise1": noise_event}):
            resp = api_feed(req_dev)

        data = json.loads(resp.content.decode("utf-8"))
        self.assertTrue(data["success"])
        notes = data["notes"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["id"], "noise1")
        self.assertEqual(notes[0]["_filter_status"]["status"], "BLOCKED")
        self.assertEqual(notes[0]["_filter_status"]["rule"], "machine_noise:raw_json")

        # In non-dev mode (?dev=0 or omitted), noise must be dropped
        req_normal = rf.get("/api/feed")
        req_normal.user = None
        with patch("apps.core.views.relay_req", return_value={"noise1": noise_event}):
            resp_normal = api_feed(req_normal)
        data_normal = json.loads(resp_normal.content.decode("utf-8"))
        self.assertEqual(len(data_normal["notes"]), 0)

    def test_iyou_circle_includes_hashtag_notes(self):
        """Verify that events with ['t', 'iyou'] or ['client', 'iyou'] receive is_iyou_circle = True."""
        from apps.core.nip10 import has_iyou_tag
        from apps.core.views import process_into_feed

        self.assertTrue(has_iyou_tag([["t", "iyou"]]))
        self.assertTrue(has_iyou_tag([["client", "iyou"]]))
        self.assertFalse(has_iyou_tag([["t", "other"]]))

        event = {
            "id": "iyou_tagged_note",
            "kind": 1,
            "pubkey": "1" * 64,
            "created_at": 1700000000,
            "content": "Hello ecosystem #iyou",
            "tags": [["t", "iyou"]],
        }
        feed = process_into_feed({"iyou_tagged_note": event})
        self.assertEqual(len(feed["roots"]), 1)
        self.assertTrue(feed["roots"][0]["is_iyou_circle"])


class Phase2FrontendDiagnosticTests(TestCase):
    def test_feed_ssr_renders_diagnostic_pill_and_blocked_drawer_in_dev_mode(self):
        """Verify that in dev mode, feed.html renders the diagnostic pill and blocked drawer for flagged notes."""
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser

        rf = RequestFactory()
        request = rf.get("/feed?dev=1")
        request.user = AnonymousUser()

        blocked_note = {
            "id": "blocked1",
            "kind": 1,
            "pubkey": "a" * 64,
            "npub": "npub1test",
            "author_name": "Alice",
            "content": "{\"telemetry\": true}",
            "created_at_epoch": 1700000000,
            "created_at": 1700000000,
            "primary_relay": "wss://relay.damus.io",
            "filter_status": {
                "status": "BLOCKED",
                "rule": "machine_noise:raw_json",
                "description": "Raw JSON payload",
            },
            "is_iyou_native": False,
            "is_iyou_circle": False,
        }

        html = render_to_string("feed.html", {
            "notes": [blocked_note],
            "feed_mode": "main",
            "dev_mode": True,
            "request": request,
        }, request=request)

        self.assertIn("dev-diagnostic-pill", html)
        self.assertIn("relay.damus.io", html)
        self.assertIn("machine_noise:raw_json", html)
        self.assertIn("border-dashed", html)
        self.assertIn("data-is-blocked=\"true\"", html)
        self.assertIn("toggleBlockedJsonDrawer", html)

    def test_feed_ssr_renders_iyou_hashtag_notes_with_is_iyou_true(self):
        """Verify that notes with is_iyou_circle=True render data-is-iyou='true' on the card."""
        from django.template.loader import render_to_string
        from django.test import RequestFactory
        from django.contrib.auth.models import AnonymousUser

        rf = RequestFactory()
        request = rf.get("/feed")
        request.user = AnonymousUser()

        iyou_note = {
            "id": "note_iyou",
            "kind": 1,
            "pubkey": "b" * 64,
            "npub": "npub1test2",
            "author_name": "Bob",
            "content": "Hello #iyou",
            "created_at_epoch": 1700000000,
            "created_at": 1700000000,
            "primary_relay": "wss://nos.lol",
            "filter_status": {
                "status": "PASS",
                "rule": None,
                "description": "Passed all content filters",
            },
            "is_iyou_native": False,
            "is_iyou_circle": True,
        }

        html = render_to_string("feed.html", {
            "notes": [iyou_note],
            "feed_mode": "main",
            "request": request,
        }, request=request)

        self.assertIn("data-is-iyou=\"true\"", html)


class AuthorSublineRenderTests(TestCase):
    """The @handle subline must not repeat the display name.

    resolve_author_identity falls back to deck.handle when display_name is
    blank, so author_display_name and author_handle are frequently identical,
    which rendered as "primary_identity_9e7db757 @primary_identity_9e7db757".
    """

    SUBLINE_SPAN = 'class="text-xs text-slate-400 font-mono truncate hidden sm:inline"'

    def _render(self, **overrides):
        from datetime import datetime

        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        request = RequestFactory().get("/feed")
        request.user = AnonymousUser()

        note = {
            "id": "subline_note",
            "kind": 1,
            "pubkey": "ab" * 32,
            "npub": "npub1subline",
            "author_display_name": "primary_identity_9e7db757",
            "author_handle": "primary_identity_9e7db757",
            "author_name": "",
            "content": "hello mesh",
            "created_at": datetime(2023, 11, 14, 22, 13, 20),
            "created_at_epoch": 1700000000,
            "tags": [],
            "replies": [],
        }
        note.update(overrides)
        return render_to_string(
            "includes/_thread_post.html", {"note": note, "request": request}, request=request
        )

    def test_subline_hidden_when_handle_equals_display_name(self):
        html = self._render()

        self.assertNotIn(self.SUBLINE_SPAN, html)
        self.assertIn("primary_identity_9e7db757", html)

    def test_subline_shown_when_handle_differs_from_display_name(self):
        html = self._render(author_display_name="Zork", author_handle="zorkhandle")

        self.assertIn("Zork", html)
        self.assertIn(self.SUBLINE_SPAN, html)
        self.assertIn("@zorkhandle", html)

    def test_subline_hidden_when_no_registered_handle(self):
        """Kind-0-only authors have no deck handle; do not fall back to the npub.

        Asserts on the header subline span specifically. `@npub1subline` still
        appears in the pre-existing kebab moderation menu (Mute/Block), which is
        a separate fallback chain and out of scope here.
        """
        html = self._render(author_handle="", author_display_name="Zork Sifter")

        self.assertIn("Zork Sifter", html)
        self.assertNotIn(self.SUBLINE_SPAN, html)

    def test_subline_hidden_when_handle_equals_author_name_and_display_name_blank(self):
        """The unknown-author gap: display_name is blank, so the primary line
        falls back to author_name -- and the handle repeats that exact string.

        Before the guard, this rendered "alice @alice" in the header for every
        author whose Kind 0 profile carries a name but no deck display name.
        """
        html = self._render(author_display_name="", author_name="alice", author_handle="alice")

        # The primary still resolves to the author name ...
        self.assertIn("alice", html)
        # ... but the header subline must not repeat it. Asserted on the subline
        # span: the kebab moderation menu (Mute @alice / Block @alice) is a
        # separate fallback chain, out of scope here.
        self.assertNotIn(self.SUBLINE_SPAN, html)

    def test_primary_falls_back_to_author_name_when_display_name_blank(self):
        """Guarding the subline must not suppress the primary identity line."""
        html = self._render(author_display_name="", author_name="alice", author_handle="alice")

        self.assertIn("alice", html)
        self.assertNotIn("primary_identity_9e7db757", html)

    def test_subline_shown_when_handle_distinct_from_both_name_fields(self):
        html = self._render(
            author_display_name="Zork", author_name="Zork Raw", author_handle="zorkhandle"
        )

        self.assertIn("Zork", html)
        self.assertIn(self.SUBLINE_SPAN, html)
        self.assertIn("@zorkhandle", html)


class FetchProfileDataCivicPollsTest(TestCase):
    def setUp(self):
        self.pubkey = VALID_PUBKEY_HEX

    @patch("apps.core.views.relay_req")
    def test_fetch_profile_data_queries_kind_30023_and_populates_posts(self, mock_relay_req):
        """fetch_profile_data queries Kind 30023 events and populates them into profile['posts']."""
        from django.conf import settings

        poll_event = make_event(
            "poll_civic_30023",
            30023,
            pubkey=self.pubkey,
            tags=[
                ["d", "docket-ordinance-42"],
                ["title", "Civic Ordinance 42 Proposal"],
                ["option", "Approve"],
                ["option", "Reject"],
                ["geo", "dkc.il.us"],
            ],
            content="",
        )

        def side_effect(filter_obj, relay_urls=None):
            kinds = filter_obj.get("kinds", [])
            # Assert local relay is in relay_urls
            local_relay = getattr(settings, "LOCAL_RELAY_URL", "ws://127.0.0.1:9003")
            if local_relay and relay_urls:
                self.assertIn(local_relay, relay_urls)

            if 0 in kinds:
                return {}
            if 30023 in kinds:
                # Assert 30023 is queried alongside 1 and 1063
                self.assertIn(1, kinds)
                self.assertIn(1063, kinds)
                self.assertIn(30023, kinds)
                return {"poll_civic_30023": poll_event}
            if 1111 in kinds:
                return {}
            return {}

        mock_relay_req.side_effect = side_effect

        profile = fetch_profile_data(self.pubkey)

        # Assert relay_req was called with 30023
        self.assertTrue(
            any(30023 in call_args[0][0].get("kinds", []) for call_args in mock_relay_req.call_args_list)
        )

        # Assert author who created only Kind 30023 polls has posts populated
        self.assertGreater(profile["post_count"], 0)
        self.assertEqual(len(profile["posts"]), 1)
        post = profile["posts"][0]
        self.assertEqual(post["id"], "poll_civic_30023")
        self.assertEqual(post["kind"], 30023)
        self.assertTrue(post.get("is_proposal"))
        self.assertEqual(post.get("poll_options"), ["Approve", "Reject"])



class IyouFileComposerRenderTests(TestCase):
    """Compact keyhole-floppy iyou_file trigger in the "Post to Nostr" composer."""

    def _render_feed(self):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        request = RequestFactory().get("/feed")
        request.user = AnonymousUser()
        return render_to_string(
            "feed.html",
            {
                "notes": [],
                "feed_mode": "main",
                "user_pubkey": "a" * 64,
                "request": request,
            },
            request=request,
        )

    def test_composer_renders_compact_icon_only_keyhole_floppy_trigger(self):
        import re

        html = self._render_feed()
        match = re.search(r'<button[^>]*id="btn-attach-encrypted-file"[\s\S]*?</button>', html)
        self.assertIsNotNone(match, "#btn-attach-encrypted-file must render in the composer toolbar")
        button = match.group(0)
        self.assertIn('type="button"', button)
        self.assertIn(
            'class="p-2 rounded-lg text-slate-500 hover:text-cyan-600 dark:text-slate-400 '
            'dark:hover:text-cyan-400 hover:bg-slate-100 dark:hover:bg-slate-800 transition shrink-0"',
            button,
        )
        self.assertIn('title="Attach Encrypted File (iyou_file)"', button)
        self.assertIn('aria-label="Attach Encrypted File"', button)
        self.assertIn('class="w-5 h-5"', button)
        self.assertIn('viewBox="0 0 24 24"', button)
        self.assertIn('d="M5 3h11l5 5v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z"', button)
        self.assertIn('<circle cx="12" cy="14.5" r="4.25"/>', button)
        # Compact icon-only: no inline text label and no duplicate paperclip.
        self.assertNotIn("<span", button)
        self.assertNotIn("📎", button)

    def test_composer_renders_staged_encrypted_file_chip_container(self):
        html = self._render_feed()
        self.assertIn('id="staged-encrypted-file-chip"', html)
        self.assertIn('data-role="staged-encrypted-file-chip"', html)


class IyouFileTransferCardRenderTests(TestCase):
    """Zero-knowledge iyou_file transfer cards in server-rendered thread posts."""

    SHA256 = "ab" * 32
    FRAGMENT = "Zm9vYmFyLWRlay1mcmFnbWVudA"

    def _render_thread(self, content):
        from django.contrib.auth.models import AnonymousUser
        from django.template.loader import render_to_string
        from django.test import RequestFactory

        request = RequestFactory().get("/feed")
        request.user = AnonymousUser()
        note = {
            "id": "iyou_file_note",
            "kind": 1,
            "pubkey": "a" * 64,
            "npub": "npub1iyoufile",
            "author_name": "Vault Peer",
            "content": content,
            "created_at": 1700000000,
            "created_at_epoch": 1700000000,
            "tags": [["t", "iyou-file"]],
            "replies": [],
        }
        return render_to_string(
            "includes/_thread_post.html", {"note": note, "request": request}, request=request
        )

    @staticmethod
    def _visible_text(html):
        import re

        return re.sub(r"<[^>]*>", " ", html)

    def test_production_share_url_renders_card_without_dek_leak(self):
        url = f"https://file.iyou.me/d/{self.SHA256}#{self.FRAGMENT}"
        html = self._render_thread(f"Backup attached: {url}")

        self.assertIn('data-role="iyou-file-card"', html)
        self.assertIn(f'data-sha256="{self.SHA256}"', html)
        self.assertIn("Encrypted File Transfer", html)
        self.assertIn("iyou_file", html)
        self.assertIn("Zero-Knowledge E2EE", html)
        self.assertIn("SHA-256 abababababab\u2026ababab", html)
        self.assertIn("Open &amp; Decrypt", html)
        self.assertIn(f'href="https://file.iyou.me/d/{self.SHA256}#{self.FRAGMENT}"', html)
        self.assertIn('target="_blank" rel="noopener noreferrer"', html)

        # The #<dek> fragment may only live inside the href attribute.
        card = html[html.index('data-role="iyou-file-card"'):]
        card = card[: card.index("</a></div>") + len("</a></div>")]
        self.assertEqual(card.count(self.FRAGMENT), 1)
        self.assertNotIn(self.FRAGMENT, self._visible_text(card))
        self.assertNotIn(self.FRAGMENT, self._visible_text(html))

    def test_loopback_share_url_with_trailing_slash_renders_card(self):
        url = f"http://127.0.0.1:8033/d/{self.SHA256}/#{self.FRAGMENT}"
        html = self._render_thread(url)

        self.assertIn('data-role="iyou-file-card"', html)
        self.assertIn("127.0.0.1:8033", html)
        self.assertNotIn(self.FRAGMENT, self._visible_text(html))

    def test_non_iyou_file_origin_does_not_render_card(self):
        url = f"https://example.com/d/{self.SHA256}#{self.FRAGMENT}"
        html = self._render_thread(url)

        self.assertNotIn('data-role="iyou-file-card"', html)
        self.assertIn("example.com", html)


class IyouFileTemplateFilterTests(TestCase):
    def test_filter_returns_input_unchanged_without_share_link(self):
        from apps.core.templatetags.iyou_file_tags import iyou_file_cards

        raw = "<b>plain</b> note with https://example.com/file.txt"
        self.assertEqual(iyou_file_cards(raw), raw)

    def test_filter_escapes_surrounding_text_but_keeps_card(self):
        from apps.core.templatetags.iyou_file_tags import iyou_file_cards

        sha = "cd" * 32
        url = f"https://file.iyou.me/d/{sha}#c2VjcmV0"
        html = str(iyou_file_cards(f"<script>alert(1)</script> {url}"))
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn('data-role="iyou-file-card"', html)
        self.assertIn(url, html)
