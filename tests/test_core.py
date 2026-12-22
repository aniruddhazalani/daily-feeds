"""Run with: python -m unittest discover tests"""
import unittest
from datetime import datetime, timedelta, timezone

from feeds import config
from feeds.filter import canonical_url, cluster_items, filter_items
from feeds.group import group_stories
from feeds.models import Cluster, Item, Scored
from feeds.rank import balance, matches, score

NOW = datetime(2026, 10, 20, 0, 0, tzinfo=timezone.utc)


def item(title, url="https://example.com/a", source_id="bbc_world", kind="news", hours_old=1, outlet="BBC World"):
    return Item(title=title, url=url, outlet=outlet, domain="example.com", source_id=source_id, kind=kind,
                published=NOW - timedelta(hours=hours_old))


class TermMatching(unittest.TestCase):
    def test_short_acronyms_are_case_sensitive(self):
        self.assertTrue(matches("ICE", "ICE raids in Chicago"))
        self.assertFalse(matches("ICE", "Ice hockey final"))
        self.assertFalse(matches("Fed", "fed up with delays"))

    def test_word_boundaries_and_symbols(self):
        self.assertTrue(matches("OPEC+", "OPEC+ agrees to raise output"))
        self.assertTrue(matches("H-1B", "New H-1B fee rule"))
        self.assertFalse(matches("war", "Warsaw summit"))


class Urls(unittest.TestCase):
    def test_canonical_url_strips_tracking_and_amp(self):
        self.assertEqual(canonical_url("http://www.x.com/story/amp/?utm_source=t&id=3"), "https://x.com/story?id=3")


class Clustering(unittest.TestCase):
    def test_same_story_merges_and_different_story_does_not(self):
        a = item("Fed holds interest rates steady and signals two cuts next year", url="https://a.com/1")
        b = item("Fed holds interest rates steady, signals two cuts next year", url="https://b.com/2", outlet="Reuters")
        c = item("ECB raises rates for the first time since 2023 amid inflation", url="https://c.com/3")
        clusters = cluster_items([a, b, c])
        self.assertEqual(sorted(len(cl.items) for cl in clusters), [1, 2])


class Filtering(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def test_seen_yesterday_is_dropped_but_seen_today_is_kept(self):
        it = item("Some headline about world politics today")
        key = "u:" + canonical_url(it.url)
        kept, _ = filter_items(self.cfg, [it], {key: "2026-10-19"}, "2026-10-20", NOW)
        self.assertEqual(kept, [])
        kept, _ = filter_items(self.cfg, [it], {key: "2026-10-20"}, "2026-10-20", NOW)
        self.assertEqual(kept, [it])

    def test_old_news_and_job_posts_are_dropped(self):
        old = item("Ceasefire talks resume in Cairo", hours_old=72)
        job = item("Staff Engineer, Autonomy (R5682) at Shield AI")
        kept, stats = filter_items(self.cfg, [old, job], {}, "2026-10-20", NOW)
        self.assertEqual(kept, [])
        self.assertEqual(stats["window"], 1)
        self.assertEqual(stats["junk"], 1)


class Scoring(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def test_relevant_story_scores_and_excluded_story_drops(self):
        sec = self.cfg.section("finance.oil")
        good, _ = score(self.cfg, sec, Cluster([item("Brent crude jumps as OPEC+ cuts output", source_id="eia", kind="official")]), NOW)
        self.assertIsNotNone(good)
        bad, reason = score(self.cfg, sec, Cluster([item("Olive oil prices hit record as crude costs rise", source_id="eia", kind="official")]), NOW)
        self.assertIsNone(bad)
        self.assertIn("excluded", reason)

    def test_slow_section_keeps_older_stories_but_others_do_not(self):
        # bis_press feeds both central_banks (normal window) and dedollarization (7 days).
        old = Cluster([item("BIS report on mBridge and cross-border payments in yuan and rupee", source_id="bis_press",
                            kind="official", hours_old=200)])
        older_than_week, _ = score(self.cfg, self.cfg.section("finance.dedollarization"), old, NOW)
        self.assertIsNone(older_than_week)
        four_days = Cluster([item("BIS report on mBridge and cross-border payments in yuan and rupee", source_id="gn_dedollar",
                                  kind="search", hours_old=96)])
        slow, _ = score(self.cfg, self.cfg.section("finance.dedollarization"), four_days, NOW)
        self.assertIsNotNone(slow)
        news = Cluster([item("Fed holds interest rates, signals cuts", source_id="gn_rates", kind="search", hours_old=96)])
        normal, reason = score(self.cfg, self.cfg.section("finance.central_banks"), news, NOW)
        self.assertIsNone(normal)
        self.assertIn("window", reason)

    def test_item_from_unlisted_source_is_not_a_candidate(self):
        sec = self.cfg.section("finance.oil")
        s, reason = score(self.cfg, sec, Cluster([item("Brent crude jumps", source_id="cricinfo")]), NOW)
        self.assertIsNone(s)


class Balance(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def scored(self, title, domain, score, extra=()):
        it = item(title, url=f"https://{domain}/{abs(hash(title))}")
        it.domain = domain
        cl = Cluster([it, *extra])
        return Scored(cluster=cl, section_key="politics.world", score=score, primary=it)

    def test_lean_lookup_includes_subdomains(self):
        self.assertEqual(self.cfg.lean("www.theguardian.com"), "left")
        self.assertEqual(self.cfg.lean("moxie.foxnews.com"), "right")
        self.assertEqual(self.cfg.lean("timesofindia.indiatimes.com"), "center")
        self.assertIsNone(self.cfg.lean("example.com"))

    def test_left_cannot_run_ahead_when_right_stories_exist(self):
        ranked = [self.scored("Left story one about the summit", "theguardian.com", 10),
                  self.scored("Left story two about the summit", "aljazeera.com", 9),
                  self.scored("Left story three about the summit", "theguardian.com", 8),
                  self.scored("Right story one about the summit", "foxnews.com", 5)]
        picked = balance(self.cfg, ranked, 3)
        self.assertEqual([self.cfg.lean(s.primary.domain) for s in picked], ["left", "right", "left"])

    def test_same_story_is_shown_from_the_other_side_when_possible(self):
        fox = item("Summit ends without deal on Ukraine", url="https://foxnews.com/x")
        fox.domain = "foxnews.com"
        ranked = [self.scored("Left story one about the summit", "theguardian.com", 10),
                  self.scored("Summit ends without deal on Ukraine", "aljazeera.com", 9, extra=[fox])]
        picked = balance(self.cfg, ranked, 2)
        self.assertEqual(picked[1].primary.domain, "foxnews.com")

    def test_nothing_is_dropped_when_only_one_side_covers_the_news(self):
        ranked = [self.scored(f"Left story number {i} about the vote", "theguardian.com", 10 - i) for i in range(4)]
        self.assertEqual(len(balance(self.cfg, ranked, 4)), 4)


class StoryGrouping(unittest.TestCase):
    FILLER = [  # a realistic background so word rarity (IDF) behaves like a real day
        "Fed holds interest rates steady as inflation cools", "Oil prices climb on Middle East supply fears",
        "India beat Zimbabwe to sweep T20 series", "Arsenal edge Everton in late thriller",
        "Tesla begins production of Optimus robot", "Election Commission announces Bihar poll dates",
        "Trump says Ukraine must make a deal with Russia", "Trump signs order on federal hiring freeze",
        "Nvidia launches new open models for agents", "Monsoon withdraws from northwest India",
        "Bank of Japan keeps policy unchanged", "Brent crude settles above $110 a barrel",
    ]

    def grouped(self, titles):
        items = [item(t, url=f"https://site{i}.com/a", outlet=f"Outlet {i}") for i, t in enumerate(titles + self.FILLER)]
        return group_stories([Cluster([it]) for it in items], similarity=0.4)

    def group_of(self, groups, title):
        return next(g for g in groups if any(it.title == title for it in g.items))

    def test_same_story_with_different_headlines_is_grouped(self):
        a = "England manager Sarina Wiegman signs contract extension"
        b = "Sarina Wiegman signs new England contract until 2029"
        groups = self.grouped([a, b])
        self.assertEqual({it.title for it in self.group_of(groups, a).items}, {a, b})

    def test_stories_sharing_only_a_common_name_stay_apart(self):
        a = "Trump says Ukraine must make a deal with Russia"
        b = "Trump signs order on federal hiring freeze"
        groups = self.grouped([])
        self.assertNotIn(b, {it.title for it in self.group_of(groups, a).items})

    def test_articles_days_apart_are_not_grouped(self):
        a = item("Sarina Wiegman signs contract extension with England", url="https://a.com/1", hours_old=1)
        b = item("Sarina Wiegman signs new England contract until 2029", url="https://b.com/2", hours_old=80)
        filler = [item(t, url=f"https://f{i}.com") for i, t in enumerate(self.FILLER)]
        groups = group_stories([Cluster([x]) for x in [a, b, *filler]], similarity=0.4, max_hours_apart=48)
        self.assertEqual(len(self.group_of(groups, a.title).items), 1)


class Impact(unittest.TestCase):
    FAKE = """#!/usr/bin/env python3
import json, re, sys
rs = [{"id": int(m.group(1)), "impact": 1 if "slams" in l else 5, "label": "rhetoric" if "slams" in l else "news",
       "why": "test"} for l in sys.stdin.read().splitlines() for m in [re.match(r"\\[(\\d+)\\]", l)] if m]
print(json.dumps({"type": "result", "is_error": False, "result": "", "structured_output": {"ratings": rs}}))
"""

    def setUp(self):
        import os, tempfile
        from feeds import impact
        self.cfg = config.load(with_discovered=False)
        self.cfg.settings["impact"] = {**self.cfg.settings.get("impact", {}), "batch_size": 2, "parallel": 1}
        self.tmp = tempfile.TemporaryDirectory()
        self.old_path, self.old_cache = os.environ["PATH"], impact.CACHE_PATH
        impact.CACHE_PATH = __import__("pathlib").Path(self.tmp.name) / "ratings.json"

    def tearDown(self):
        import os
        from feeds import impact
        os.environ["PATH"], impact.CACHE_PATH = self.old_path, self.old_cache
        self.tmp.cleanup()

    def fake_cli(self, body):
        import os, stat
        path = os.path.join(self.tmp.name, "claude")
        with open(path, "w") as f:
            f.write(body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
        os.environ["PATH"] = self.tmp.name + os.pathsep + self.old_path

    def stories(self):
        a = Scored(cluster=Cluster([item("Cabinet approves new semiconductor mission", url="https://a.com/1")]),
                   section_key="india.changes", score=8, primary=None)
        b = Scored(cluster=Cluster([item("Leader slams rival over remark at rally", url="https://b.com/2")]),
                   section_key="india.politics", score=8, primary=None)
        c = Scored(cluster=Cluster([item("RBI holds repo rate steady at policy meeting", url="https://c.com/3")]),
                   section_key="finance.central_banks", score=8, primary=None)
        for s in (a, b, c):
            s.primary = s.cluster.items[0]
        return [(a, "India › Governance"), (b, "India › Politics"), (c, "Finance › Central banks")]

    def test_ratings_are_parsed_cached_and_reused(self):
        from feeds import impact
        from feeds.rank import rating_key
        self.fake_cli(self.FAKE)
        stories = self.stories()
        rated, done = impact.rate(self.cfg, stories, {}, save=True)
        self.assertEqual(rated[rating_key(stories[0][0])]["impact"], 5)
        self.assertEqual(rated[rating_key(stories[1][0])]["label"], "rhetoric")
        self.assertEqual(done, {"attempted": 3, "succeeded": 3})
        self.fake_cli("#!/bin/sh\nexit 1\n")  # a broken CLI: cached ratings must still be used
        again, done = impact.rate(self.cfg, stories, {}, save=False)
        self.assertEqual((len(again), done["attempted"]), (3, 0))

    def test_failing_cli_leaves_stories_unrated(self):
        from feeds import impact
        self.fake_cli("#!/bin/sh\necho 'OAuth access token is invalid' >&2\nexit 1\n")
        self.assertEqual(impact.rate(self.cfg, self.stories(), {}, save=False), ({}, {"attempted": 3, "succeeded": 0}))

    def test_same_as_keeps_only_valid_same_feed_unchained_links(self):
        from feeds.impact import _resolve_same_as
        rated = {0: {}, 1: {"same_as": 0}, 2: {"same_as": 1}, 3: {"same_as": 0}, 4: {"same_as": 9}, 5: {"same_as": 5}}
        _resolve_same_as(rated, ["india|a", "india|b", "india|c", "ai|d", "india|e", "india|f"])
        self.assertEqual({i: r.get("same_as") for i, r in rated.items()},
                         {0: None, 1: "india|a", 2: None, 3: None, 4: None, 5: None})


class RatedRanking(unittest.TestCase):
    def test_unrated_filler_dropped_low_impact_collapsed_failed_batches_kept(self):
        from feeds.rank import finalize, rating_key
        cfg = config.load(with_discovered=False)
        feed = next(f for f in cfg.feeds if f.id == "ai")
        sec = feed.sections[0]

        def story(title, sc):
            it = item(title, url=f"https://x.com/{abs(hash(title))}")
            return Scored(cluster=Cluster([it]), section_key=sec.key, score=sc, primary=it)

        high, low, filler, failed = (story("Frontier lab releases new model", 9), story("Minor seed round closes", 8),
                                     story("Unrated filler story here", 7), story("Story from a failed batch", 6))
        cands = {s.id: {"news": [], "analysis": [], "papers": []} for s in feed.sections}
        cands[sec.id]["news"] = [high, low, filler, failed]
        ratings = {rating_key(high): {"impact": 5, "label": "news", "why": "x"},
                   rating_key(low): {"impact": 1, "label": "minor", "why": "y"}}
        out = finalize(cfg, feed, cands, None, ratings, unrated_ok={rating_key(failed)})[sec.id]
        self.assertEqual([s.primary.title for s in out["news"]], ["Frontier lab releases new model", "Story from a failed batch"])
        self.assertEqual([s.primary.title for s in out["low"]], ["Minor seed round closes"])


class AgreedWithCritic(unittest.TestCase):
    """Behaviour settled in the December 2026 review (see PLAN.md)."""

    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def story(self, title, impact=None, sc=5.0, outlets=1, outlet="Outlet", section="ai.llms", kind="news", domain="x.com"):
        items = []
        for i in range(outlets):
            it = item(title, url=f"https://{domain}/{i}/{abs(hash(title))}", outlet=outlet if i == 0 else f"{outlet} {i}", kind=kind)
            it.domain = domain
            items.append(it)
        s = Scored(cluster=Cluster(items), section_key=section, score=sc, primary=items[0])
        s.rating = {"impact": impact, "label": "news", "why": "w"} if impact else None
        return s

    def test_every_trusted_source_passes_the_vetted_only_filter(self):
        # arXiv papers vanished for seven weeks because their domain wasn't on a list.
        open_searches = {"uber_eng"}  # no site: filter, so judged by the outlet's domain
        for sec in self.cfg.sections():
            for sid in sec.source_ids if sec.vetted_only else []:
                src = self.cfg.sources[sid]
                if src.kind != "search" and sid not in open_searches:
                    it = item("Some paper or post title", source_id=sid, kind=src.kind)
                    it.domain = "never-listed.example"
                    self.assertTrue(self.cfg.item_vetted(it), sid)
        paper, _ = score(self.cfg, self.cfg.section("ai.recsys"), Cluster([
            item("Sequential recommendation with semantic IDs and collaborative filtering", source_id="arxiv_ir", kind="paper")]), NOW)
        self.assertIsNotNone(paper)

    def test_open_google_searches_do_not_vouch_for_any_outlet(self):
        self.assertFalse(self.cfg.sources["pettis"].vouches_for_items)
        self.assertFalse(self.cfg.sources["gn_ai_funding"].vouches_for_items)

    def test_popularity_alone_does_not_carry_a_story_into_an_unrelated_section(self):
        many = [item("Russia and Ukraine step up attacks despite ceasefire", source_id="semafor", url=f"https://s{i}.com/x",
                     outlet=f"Outlet {i}") for i in range(12)]
        s, _ = score(self.cfg, self.cfg.section("ai.robotics"), Cluster(many), NOW)
        self.assertIsNone(s)

    def test_ratings_are_kept_per_feed(self):
        from feeds.rank import rating_key
        a, b = self.story("Chip export bill passes", section="ai.labs"), self.story("Chip export bill passes", section="politics.world")
        self.assertNotEqual(rating_key(a), rating_key(b))

    def cands(self, feed_id, sec_id, news=(), analysis=()):
        feed = next(f for f in self.cfg.feeds if f.id == feed_id)
        c = {s.id: {"news": [], "analysis": [], "papers": []} for s in feed.sections}
        c[sec_id].update(news=list(news), analysis=list(analysis))
        return feed, c

    def test_higher_impact_always_ranks_first_even_with_balance(self):
        from feeds.rank import finalize, rating_key
        news = [self.story(f"World story number {i} about events", imp, sc, section="politics.world", outlet=f"O{i}", domain=dom)
                for i, (imp, sc, dom) in enumerate([(3, 20, "foxnews.com"), (4, 1, "theguardian.com"), (5, 2, "theguardian.com"),
                                                    (4, 3, "theguardian.com"), (3, 19, "foxnews.com"), (3, 5, "theguardian.com")])]
        feed, c = self.cands("politics", "world", news)
        out = finalize(self.cfg, feed, c, None, {rating_key(s): s.rating for s in news})["world"]["news"]
        self.assertEqual([s.rating["impact"] for s in out], [5, 4, 4, 3, 3, 3])
        # Three left-leaning stories came first on merit, so the right-leaning 3s are next.
        self.assertEqual([self.cfg.lean(s.primary.domain) for s in out[3:]], ["right", "right", "left"])

    def test_one_outlet_cannot_flood_a_section_but_official_sources_can(self):
        from feeds.rank import finalize, rating_key
        blog = [self.story(f"Law blog post number {i} on visas", 4, 9 - i, outlet="Law Blog") for i in range(6)]
        lab = [self.story(f"Lab post number {i} on models", 4, 3, outlet="Anthropic", kind="official") for i in range(5)]
        feed, c = self.cands("ai", "llms", blog + lab)
        out = finalize(self.cfg, feed, c, None, {rating_key(s): s.rating for s in blog + lab})["llms"]["news"]
        names = [s.primary.outlet for s in out]
        self.assertEqual((names.count("Law Blog"), names.count("Anthropic")), (3, 5))

    def test_headlines_cut_for_size_do_not_use_up_the_caps(self):
        # The critic's case: hidden 3s once deleted two 5-rated essays. Finance isn't balanced,
        # which matters: balancing also trims the list and would mask the bug.
        from feeds.rank import finalize, rating_key
        news = [self.story(f"World headline number {i} today", 4, 30 - i, section="finance.fiscal", outlet=f"O{i}") for i in range(12)]
        news += [self.story(f"India headline number {i} today", 3, 9, section="finance.fiscal", outlet=f"P{i}") for i in range(2)]
        news += [self.story(f"Policy headline number {i} today", 3, 8, section="finance.fiscal", outlet="Foreign Policy") for i in range(3)]
        essays = [self.story("India and the new world order", 5, section="finance.fiscal", outlet="CSIS", kind="blog"),
                  self.story("How wars end and why", 5, section="finance.fiscal", outlet="Foreign Policy", kind="blog")]
        feed, c = self.cands("finance", "fiscal", news, essays)
        out = finalize(self.cfg, feed, c, None, {rating_key(s): s.rating for s in news + essays})["fiscal"]
        self.assertEqual((len(out["news"]), len(out["analysis"])), (12, 2))

    def test_navigation_pages_are_junk(self):
        kept, _ = filter_items(self.cfg, [item("Tags | Middle East and Africa"), item("PDF | Polish core inflation holds")], {}, "2026-10-20", NOW)
        self.assertEqual(kept, [])

    def test_rater_is_told_when_it_only_has_a_headline(self):
        from feeds.impact import _line
        s = self.story("Chip export bill passes the House")
        self.assertIn("(headline only)", _line(0, s, "AI", self.cfg, None))
        s.primary.snippet = "Lawmakers voted on Monday."
        self.assertNotIn("(headline only)", _line(0, s, "AI", self.cfg, None))

    def test_ratings_from_before_per_feed_keys_are_dropped(self):
        import json, pathlib, tempfile
        from feeds import impact
        old, today = impact.CACHE_PATH, datetime.now().date().isoformat()
        with tempfile.TemporaryDirectory() as d:
            impact.CACHE_PATH = pathlib.Path(d) / "r.json"
            impact.CACHE_PATH.write_text(json.dumps({"old style": {"impact": 4, "date": today}, "ai|new": {"impact": 4, "date": today}}))
            try:
                self.assertEqual(list(impact.cached(self.cfg)), ["ai|new"])
            finally:
                impact.CACHE_PATH = old

    def empty_cands(self):
        return {f.id: {s.id: {"news": [], "analysis": [], "papers": []} for s in f.sections} for f in self.cfg.feeds}

    def test_rejected_stories_do_not_use_rating_slots(self):
        from feeds.build import stories_to_rate
        from feeds.rank import rating_key
        c = self.empty_cands()
        c["ai"]["llms"]["news"] = lst = [self.story(f"Model story number {i}", sc=50 - i) for i in range(40)]
        cache = {rating_key(s): {"impact": 2} for s in lst[:10]}
        picked, cut = stories_to_rate(self.cfg, c, cache)
        self.assertEqual([s for s, _ in picked], lst[10:40])
        self.assertEqual(cut, 0)

    def test_world_analysis_spreads_slots_across_outlets(self):
        from feeds.build import stories_to_rate
        c = self.empty_cands()
        c["politics"]["world"]["analysis"] = [self.story(f"Essay {i} on power", sc=50 - i, section="politics.world",
                                                         outlet="FDD" if i < 10 else f"Think tank {i}", kind="blog") for i in range(30)]
        picked, _ = stories_to_rate(self.cfg, c, {})
        self.assertEqual(sum(s.primary.outlet == "FDD" for s, _ in picked), 2)

    def test_ceiling_is_shared_fairly_and_cut_stories_are_not_sent(self):
        from feeds.build import stories_to_rate
        self.cfg.settings["impact"]["max_new_per_build"] = 10
        c = self.empty_cands()
        c["ai"]["llms"]["news"] = [self.story(f"Model story number {i}", sc=50 - i) for i in range(30)]
        c["ai"]["robotics"]["news"] = [self.story(f"Robot story number {i}", sc=9 - i, section="ai.robotics") for i in range(4)]
        picked, cut = stories_to_rate(self.cfg, c, {})
        where = [w for _, w in picked]
        self.assertEqual((len(picked), cut), (10, 24))
        self.assertEqual(sum("Robotics" in w for w in where), 4)
        self.assertEqual(where, sorted(where, key=where.index))  # still grouped by section

    def test_top_stories_needs_impact_4_and_survives_a_day_without_ratings(self):
        from feeds.build import top_stories
        big, mid = self.story("Major law passes parliament today", 5, outlets=4), self.story("Routine rate commentary today", 3, outlets=9)
        sports = [self.story(f"Derby result number {i} tonight", None, outlets=20, section="football.top") for i in range(2)]
        c = [(big, "Politics", "politics-world"), (mid, "Finance", "finance-oil")] + [(s, "Football", "football-top") for s in sports]
        self.assertEqual([t["title"] for t in top_stories(self.cfg, c)], [big.primary.title, sports[0].primary.title])
        for s, _, _ in c:
            s.rating = None
        self.assertGreaterEqual(len(top_stories(self.cfg, c, rated=False)), 3)

    def test_top_stories_uses_the_placement_with_the_higher_rating(self):
        from feeds.build import top_stories
        off = self.story("Chip export bill passes the House", 2, sc=9.9, outlets=5, section="ai.ads_social")
        right = Scored(cluster=off.cluster, section_key="politics.world", score=5, primary=off.primary,
                       rating={"impact": 5, "label": "news", "why": "w"})
        top = top_stories(self.cfg, [(off, "AI", "ai-ads_social"), (right, "Politics", "politics-world")])
        self.assertEqual([t["where"] for t in top], ["Politics"])

    def test_in_depth_badge_needs_text_unless_the_source_is_long_form(self):
        from feeds.build import item_json
        headline, essay = self.story("Why the war economy matters now", 4), self.story("The end of postwar Japan today", 4, kind="blog")
        for s in (headline, essay):
            s.rating["label"] = "in-depth"
        self.assertEqual((item_json(self.cfg, headline)["impact_label"], item_json(self.cfg, essay)["impact_label"]), ("news", "in-depth"))

    def test_feed_links_must_be_web_links(self):
        from feeds.fetch import parse_feed
        xml = b"""<rss version="2.0"><channel><title>T</title>
          <item><title>A normal story headline</title><link>https://ok.com/1</link></item>
          <item><title>A hostile story headline</title><link>javascript:alert(1)</link></item></channel></rss>"""
        res = parse_feed(self.cfg.sources["bbc_world"], xml, NOW)
        self.assertEqual([i.url for i in res.items], ["https://ok.com/1"])


class WholeBuild(unittest.TestCase):
    """build.run end to end with canned news and a stand-in claude, on good and bad days."""
    CLI = """#!/usr/bin/env python3
import json, os, re, sys
lines = sys.stdin.read().splitlines()
rule = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "rule")).read()
if rule == "dead" or (rule == "half" and "Finance" not in lines[0] and "Politics" not in lines[0]):
    sys.exit("401 OAuth access token is invalid")
rs = [{"id": int(re.match(r"\\[(\\d+)\\]", l).group(1)), "impact": 4, "label": "news", "why": "t"} for l in lines]
print(json.dumps({"is_error": False, "structured_output": {"ratings": rs}}))
"""

    def setUp(self):
        import os, pathlib, tempfile
        from unittest import mock
        from feeds import build, impact
        from feeds.fetch import FetchResult
        self.dir = tempfile.TemporaryDirectory()
        root = self.root = pathlib.Path(self.dir.name)
        (root / "claude").write_text(self.CLI)
        (root / "claude").chmod(0o755)
        self.cfg = config.load(with_discovered=False)
        self.cfg.settings["impact"].update(batch_size=10, parallel=1, fallback_models=[])
        now = datetime.now(timezone.utc) - timedelta(hours=1)
        words = ["amber", "birch", "cobalt", "dahlia", "ember", "fjord", "garnet", "hazel", "indigo", "juniper"]
        def results(cfg):
            res = {}
            for sid, text in (("bbc_world", "Ceasefire summit in {0} region ends with {1} treaty"), ("techcrunch_ai", "New LLM {0} beats GPT on {1} benchmark"),
                              ("oilprice", "OPEC crude oil output from {0} field hits {1} record"), ("bbc_football", "Premier League side {0} beat {1} rovers")):
                rows = [item(text.format(w.title(), words[-i - 1].title() + sid[:3]), url=f"https://{sid}.com/{w}", source_id=sid, outlet=sid)
                        for i, w in enumerate(words)]
                rows += [Item(**{**r.__dict__, "url": f"{r.url}/{k}", "outlet": f"{r.outlet} {k}"}) for r in rows for k in range(3)]
                for r in rows:
                    r.published = now
                res[sid] = FetchResult(sid, items=rows)
            return res
        ps = [mock.patch.object(build, "fetch_all", results), mock.patch.object(build, "SNAPSHOT_DIR", root / "days"),
              mock.patch.object(build, "load_seen", dict), mock.patch.object(build, "save_seen", lambda *a, **k: None),
              mock.patch.object(impact, "CACHE_PATH", root / "ratings.json"),
              mock.patch.dict(os.environ, {"PATH": f"{root}{os.pathsep}{os.environ['PATH']}", "GITHUB_ACTIONS": "", "FEEDS_NO_IMPACT": ""})]
        for p in ps:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.dir.cleanup)

    def build(self, rule):
        import json
        from feeds import build
        (self.root / "rule").write_text(rule)
        build.run(self.cfg, discover_sources=False, save=True, out=str(self.root / "site"))
        day = json.loads(next((self.root / "days").glob("*.json")).read_text())
        return day, (self.root / "site" / "index.html").read_text()

    def shown(self, day):
        return {f["id"]: sum(len(s[b]) for s in f["sections"] for b in ("news", "analysis", "papers")) for f in day["feeds"]}

    def test_good_day(self):
        day, html = self.build("fine")
        self.assertEqual(day["rating"]["succeeded"], day["rating"]["attempted"])
        self.assertNotIn("new impact ratings failed", html)
        self.assertTrue(all(t["impact"] == 4 for t in day["top"][:-1]))
        self.assertTrue(day["top"][-1]["where"].startswith("Football"))

    def test_dead_token_still_gives_a_full_page_and_says_so(self):
        day, html = self.build("dead")
        self.assertIn("new impact ratings failed", html)
        self.assertTrue(all(self.shown(day)[f] > 0 for f in ("politics", "finance", "ai", "football")))
        self.assertGreater(len(day["top"]), 5)

    def test_partial_failure_is_reported_and_loses_no_section(self):
        day, html = self.build("half")
        r = day["rating"]
        self.assertTrue(0 < r["succeeded"] < r["attempted"])
        self.assertIn(f"{r['attempted'] - r['succeeded']} of {r['attempted']} new impact ratings failed", html)
        self.assertGreater(self.shown(day)["ai"], 0)
        self.assertTrue(all(t["impact"] or t["where"].startswith("Football") for t in day["top"]))

    def test_cached_ratings_are_still_used_when_new_ones_fail(self):
        import json
        self.build("fine")
        cache = json.loads((self.root / "ratings.json").read_text())
        for k in list(cache)[:4]:
            del cache[k]
        (self.root / "ratings.json").write_text(json.dumps(cache))
        day, html = self.build("dead")
        self.assertIn("4 of 4 new impact ratings failed", html)
        self.assertTrue(all(t["impact"] == 4 for t in day["top"][:-1]))  # Top is still ranked by impact


class Guard(unittest.TestCase):
    def at(self, h, m=0, day=20):
        from feeds.guard import IST
        return datetime(2026, 12, day, h, m, tzinfo=IST)

    def decide(self, now, last, event="schedule", force=False):
        from feeds.guard import decide
        return decide(event, force, now, last)[:2]

    def test_schedule(self):
        yesterday = self.at(4, day=19)
        self.assertEqual(self.decide(self.at(1), yesterday), (True, 2 * 3600))       # waits for 03:00
        self.assertEqual(self.decide(self.at(4), yesterday), (True, 0))
        self.assertEqual(self.decide(self.at(22), yesterday), (True, 0))             # very late still builds
        self.assertEqual(self.decide(self.at(22), self.at(3, 10)), (False, 0))
        self.assertEqual(self.decide(self.at(4), self.at(1)), (True, 0))             # a 1 AM refresh isn't today's page

    def test_check_sleeps_until_three_but_build_does_not(self):
        import os, tempfile
        from unittest import mock
        from feeds import guard
        for stage, sleeps in (("check", 1), ("build", 0)):
            with tempfile.NamedTemporaryFile("r") as out, mock.patch.object(guard, "decide", lambda *a: (True, 900, "x")), \
                    mock.patch.object(guard.time, "sleep") as nap, mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out.name}):
                guard.main(stage)
                self.assertEqual((nap.call_count, out.read()), (sleeps, "run=true\n"))

    def test_manual(self):
        self.assertEqual(self.decide(self.at(9), self.at(8, 30), "workflow_dispatch"), (False, 0))
        self.assertEqual(self.decide(self.at(9), self.at(8, 30), "workflow_dispatch", True), (True, 0))
        self.assertEqual(self.decide(self.at(1), self.at(4, day=19), "workflow_dispatch"), (True, 0))  # never sleeps


class RegionalFocus(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def story(self, title, sc=5.0, outlets=1, impact=None):
        items = [item(title, url=f"https://o{i}.com/{abs(hash(title))}", outlet=f"Outlet {i}") for i in range(outlets)]
        s = Scored(cluster=Cluster(items), section_key="ai.funding", score=sc, primary=items[0])
        s.rating = {"impact": impact, "label": "news", "why": "w"} if impact else None
        return s

    def test_google_news_edition_is_global_except_india_only_searches(self):
        self.assertEqual(self.cfg.sources["gn_india_governance"].region, "IN")
        self.assertEqual(self.cfg.sources["gn_h1b"].region, "")  # used by Politics, so global edition

    def test_india_stories_capped_per_section_outside_the_india_tab(self):
        from feeds.rank import finalize
        for feed_id, sec_id, expected in (("ai", "funding", 3), ("india", "changes", 5)):
            feed = next(f for f in self.cfg.feeds if f.id == feed_id)
            stories = ([self.story(f"Indian startup {i} raises funding in Bengaluru", sc=9 - i) for i in range(4)]
                       + [self.story("Mistral raises $2B Series D", sc=1)])
            for i, s in enumerate(stories):
                s.primary.outlet = f"Outlet {i}"
            c = {s.id: {"news": [], "analysis": [], "papers": []} for s in feed.sections}
            c[sec_id]["news"] = stories
            self.assertEqual(len(finalize(self.cfg, feed, c)[sec_id]["news"]), expected)

    def test_under_the_radar_picks_high_impact_low_coverage(self):
        from feeds.build import under_the_radar
        niche = self.story("Regulator quietly approves first open-weight model export licence", outlets=1, impact=5)
        big = self.story("Fed holds rates as expected by markets", outlets=12, impact=5)
        minor = self.story("Small startup launches newsletter tool", outlets=1, impact=2)
        picked = under_the_radar(self.cfg, [(s, "AI › Funding", "ai-funding") for s in (niche, big, minor)], set())
        self.assertEqual([p["title"] for p in picked], [niche.primary.title])


class RulesAndStorylines(unittest.TestCase):
    def setUp(self):
        self.cfg = config.load(with_discovered=False)

    def test_bigger_funding_rounds_score_higher(self):
        from feeds.rank import money_bonus
        self.assertGreater(money_bonus("raises $1.5B Series E"), money_bonus("raises $100 million"))
        self.assertGreater(money_bonus("raises $100 million"), money_bonus("raises $5 million seed"))
        self.assertEqual(money_bonus("no amount here"), 0)

    def test_rhetoric_ranks_below_substance(self):
        sec = self.cfg.section("india.politics")
        rhetoric, _ = score(self.cfg, sec, Cluster([item("Amit Shah slams Congress, takes dig at Rahul Gandhi over remarks",
                                                         source_id="ie_political_pulse")]), NOW)
        substance, _ = score(self.cfg, sec, Cluster([item("Election Commission announces Bihar assembly election dates",
                                                          source_id="ie_political_pulse")]), NOW)
        self.assertGreater(substance.score, rhetoric.score if rhetoric else 0)

    def test_continuing_storyline_is_recognised(self):
        from feeds.group import match_previous
        today = [Cluster([item("Evacuations begin in Oleshky under Russia-Ukraine ceasefire brokered by Melania Trump")])]
        prev = [{"text": "Ceasefire negotiated by Melania Trump holds in Russia-occupied Oleshky", "title": "x",
                 "date": "2026-10-28", "day": 1, "outlets": 3},
                {"text": "Fed holds interest rates steady as inflation cools", "title": "y", "date": "2026-10-28",
                 "day": 1, "outlets": 3}]
        filler = [Cluster([item(t, url=f"https://f{i}.com")]) for i, t in enumerate(StoryGrouping.FILLER)]
        m = match_previous(today + filler, prev, similarity=0.4, min_shared=3)
        self.assertEqual(m.get(id(today[0]))["title"], "x")


if __name__ == "__main__":
    unittest.main()
