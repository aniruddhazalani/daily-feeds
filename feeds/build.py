"""`python -m feeds build`: the daily pipeline."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta, timezone
from itertools import zip_longest
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from . import discover, impact, rank, render
from .config import DATA_DIR, Config, load_discovered
from .fetch import fetch_all
from .filter import cluster_items, filter_items, load_seen, save_seen, seen_keys
from .group import group_stories, match_previous
from .models import Scored

log = logging.getLogger(__name__)
SNAPSHOT_DIR = DATA_DIR / "days"


MAX_RELATED = 10


def related_json(cfg: Config, s: Scored) -> list[dict]:
    """Other articles on the same story: one row per distinct outlet + headline, best sources first."""
    p = s.primary
    seen = {p.url, (p.outlet.lower(), p.title.lower())}
    rows = []
    for it in sorted(s.cluster.items, key=lambda it: (-cfg.sources[it.source_id].weight if it.source_id in cfg.sources else 0,
                                                       -it.published.timestamp())):
        key = (it.outlet.lower(), it.title.lower())
        if it.url in seen or key in seen:
            continue
        seen |= {it.url, key}
        rows.append({"title": it.title, "url": it.url, "outlet": it.outlet, "lean": cfg.lean(it.domain),
                     "published": it.published.isoformat(), "paywall": it.paywall})
    return rows


def item_json(cfg: Config, s: Scored) -> dict:
    p = s.primary
    related = related_json(cfg, s)
    # Google News items have no snippet; borrow one from another article on the same story.
    snippet = p.snippet or next((it.snippet for it in s.cluster.items if it.snippet), "")
    label = s.rating["label"] if s.rating else None
    if label == "in-depth" and not snippet and rank.bucket(p.kind) == "news":
        label = "news"  # judged from an ordinary outlet's headline alone: too thin for the badge
    return {
        "title": p.title,
        "url": p.url,
        "outlet": p.outlet,
        "kind": "new" if p.discovered else p.kind,
        "published": p.published.isoformat(),
        "snippet": snippet,
        "related": related[:MAX_RELATED],
        "related_more": max(0, len(related) - MAX_RELATED),
        "outlets": len(s.cluster.outlets),
        "paywall": p.paywall,
        "lean": cfg.lean(p.domain),
        "score": s.score,
        "tag": s.tag,
        "upvotes": max(it.upvotes for it in s.cluster.items),
        "impact": s.rating["impact"] if s.rating else None,
        "impact_label": label,
        "why": s.rating["why"] if s.rating else None,
        "story_day": s.continuing["day"] if s.continuing else 1,
        "earlier": s.continuing["title"] if s.continuing else None,
    }


def previous_stories(today: str, lookback_days: int) -> list[dict]:
    """Headline stories shown on the previous few days (not today), for storyline matching."""
    start = (date.fromisoformat(today) - timedelta(days=lookback_days)).isoformat()
    out = []
    for f in sorted(SNAPSHOT_DIR.glob("*.json")) if SNAPSHOT_DIR.exists() else []:
        if not (start <= f.stem < today):
            continue
        d = json.loads(f.read_text())
        for fe in d["feeds"]:
            for sec in fe["sections"]:
                for i in sec.get("news", []) + sec.get("developing", []):
                    text = " ".join([i["title"]] + [r["title"] for r in i.get("related", [])])
                    out.append({"text": text, "title": i["title"], "date": d["date"],
                                "day": i.get("story_day", 1), "outlets": i.get("outlets", 1)})
    return out


def continuing_stories(cfg: Config, clusters: list, today: str) -> dict[int, dict]:
    """{id(cluster): {"day", "major", "title", "date"}} for stories that continue an earlier storyline."""
    dcfg = cfg.settings.get("developing") or {}
    if not dcfg.get("enabled", True):
        return {}
    prev = previous_stories(today, int(dcfg.get("lookback_days", 3)))
    matches = match_previous(clusters, prev, similarity=float(dcfg.get("similarity", 0.4)),
                             min_shared=int(dcfg.get("min_shared", 3)))
    out = {}
    by_id = {id(c): c for c in clusters}
    for cid, p in matches.items():
        outlets_now = len(by_id[cid].outlets)
        # A big jump in coverage means a real new development: keep it in the main list.
        major = outlets_now >= max(2 * p["outlets"], p["outlets"] + 5)
        day = p["day"] + (date.fromisoformat(today) - date.fromisoformat(p["date"])).days
        out[cid] = {"day": day, "major": major, "title": p["title"], "date": p["date"]}
    log.info("developing: %d of %d stories continue an earlier storyline", len(out), len(clusters))
    return out


def stories_to_rate(cfg: Config, cands: dict, cache: dict[str, dict]) -> tuple[list[tuple[Scored, str]], int]:
    """Pick the candidates Claude should judge → (stories in section order, how many the ceiling cut).

    Each section list gets a number of slots, filled by rule score. Stories already rated low
    don't take a slot. `max_new_per_build` bounds the new ratings (they use the owner's Claude
    plan); when it binds, slots are handed out one per section list in turn so none starves.
    """
    icfg = cfg.settings.get("impact") or {}
    per = icfg.get("per_section") or {"news": 20, "analysis": 10, "papers": 10}
    hide_below = int(icfg.get("hide_below", 3))
    picked: list[tuple[str, list[Scored]]] = []
    for feed in cfg.feeds:
        if feed.id not in (icfg.get("feeds") or []):
            continue
        for sec in feed.sections:
            for b, lst in cands[feed.id][sec.id].items():
                slots = int(sec.rate.get(b, per.get(b, 10)))
                per_outlet = sec.rate.get(f"{b}_per_outlet")
                take: list[Scored] = []
                outlets: dict[str, int] = {}
                for s in lst:
                    if len(take) >= slots:
                        break
                    r = cache.get(rank.rating_key(s))
                    if r and r["impact"] < hide_below:
                        continue
                    name = s.primary.outlet.lower()
                    if per_outlet and outlets.get(name, 0) >= int(per_outlet):
                        continue
                    outlets[name] = outlets.get(name, 0) + 1
                    take.append(s)
                picked.append((f"{feed.title} › {sec.title}", take))

    new = [[s for s in take if rank.rating_key(s) not in cache] for _, take in picked]
    total, ceiling = sum(map(len, new)), int(icfg.get("max_new_per_build", 0))
    cut_ids: set[int] = set()
    if ceiling and total > ceiling:
        by_turn = [s for turn in zip_longest(*new) for s in turn if s is not None]
        cut_ids = {id(s) for s in by_turn[ceiling:]}
        log.info("impact: ceiling of %d new ratings cut %d stories", ceiling, len(cut_ids))
    return [(s, where) for where, take in picked for s in take if id(s) not in cut_ids], len(cut_ids)


def top_stories(cfg: Config, candidates: list[tuple[Scored, str, str]], rated: bool = True) -> list[dict]:
    """The day's biggest stories across every feed (headlines only, no repeats).

    With ratings: only impact 4+, however few that is, then one unrated (sports) story last.
    Without them (Claude unavailable): the most widely covered stories, so the tab isn't empty.
    """
    tcfg = cfg.settings.get("top_stories") or {}
    count, min_outlets = int(tcfg.get("count", 15)), int(tcfg.get("min_outlets", 3))
    best: dict[int, tuple[Scored, str, str]] = {}
    for s, where, anchor in candidates:  # a story can be shown in two feeds; keep its best placement
        held = best.get(id(s.cluster))
        if held is None or (rank.impact_level(s), s.score) > (rank.impact_level(held[0]), held[0].score):
            best[id(s.cluster)] = (s, where, anchor)
    ranked = sorted((t for t in best.values() if len(t[0].cluster.outlets) >= min_outlets),
                    key=lambda t: (rank.impact_level(t[0]), len(t[0].cluster.outlets), t[0].score), reverse=True)
    per_feed = tcfg.get("max_from_feed") or {}
    taken: dict[str, int] = {}

    def allowed(anchor: str) -> bool:
        fid = anchor.split("-", 1)[0]
        if fid in per_feed and taken.get(fid, 0) >= int(per_feed[fid]):
            return False
        taken[fid] = taken.get(fid, 0) + 1
        return True

    if rated:
        min_impact = int(tcfg.get("min_impact", 4))
        rated_feeds = (cfg.settings.get("impact") or {}).get("feeds") or []
        extra = [t for t in ranked if t[2].split("-", 1)[0] not in rated_feeds][:int(tcfg.get("unrated_slots", 1))]
        picked = [t for t in ranked if t[0].rating and t[0].rating["impact"] >= min_impact and allowed(t[2])]
        picked = picked[:count - len(extra)] + extra
    else:
        picked = [t for t in ranked if allowed(t[2])][:count]
    return [{**item_json(cfg, s), "where": where, "anchor": anchor} for s, where, anchor in picked]


def under_the_radar(cfg: Config, candidates: list[tuple[Scored, str, str]], exclude: set) -> list[dict]:
    """High-impact stories that only one or two outlets covered: the niche signals Top stories misses."""
    ucfg = (cfg.settings.get("top_stories") or {}).get("under_the_radar") or {}
    if not ucfg:
        return []
    count, max_outlets = int(ucfg.get("count", 6)), int(ucfg.get("max_outlets", 2))
    min_impact = int(ucfg.get("min_impact", 4))
    per_feed = ucfg.get("max_from_feed") or {}
    seen, taken, out = set(exclude), {}, []
    for s, where, anchor in sorted(candidates, key=lambda t: ((t[0].rating or {}).get("impact", 0), t[0].score),
                                   reverse=True):
        r = s.rating or {}
        fid = anchor.split("-", 1)[0]
        if (id(s.cluster) in seen or r.get("impact", 0) < min_impact or len(s.cluster.outlets) > max_outlets
                or (fid in per_feed and taken.get(fid, 0) >= int(per_feed[fid]))):
            continue
        seen.add(id(s.cluster))
        taken[fid] = taken.get(fid, 0) + 1
        out.append({**item_json(cfg, s), "where": where, "anchor": anchor})
        if len(out) >= count:
            break
    return out


def run(cfg: Config, explain: Optional[str] = None, discover_sources: bool = True, save: bool = True, out: str = "site") -> int:
    tz = ZoneInfo(cfg.settings.get("timezone", "UTC"))
    now = datetime.now(timezone.utc)
    today = now.astimezone(tz).date().isoformat()

    results = fetch_all(cfg)
    items = [it for r in results.values() for it in r.items]
    seen = load_seen()
    kept, fstats = filter_items(cfg, items, seen, today, now)
    clusters = cluster_items(kept, float(cfg.settings.get("dedupe_threshold", 88)))
    grouping = cfg.settings.get("story_grouping") or {}
    if grouping.get("enabled", True):
        clusters = group_stories(clusters, similarity=float(grouping.get("similarity", 0.4)),
                                 min_shared=int(grouping.get("min_shared", 2)),
                                 max_hours_apart=float(grouping.get("max_hours_apart", 48)))
    log.info("items: %d fetched → %d kept (%s) → %d stories", len(items), len(kept), fstats, len(clusters))

    if explain:
        rank.explain(cfg, explain, clusters, now)
        return 0

    cands = {feed.id: rank.candidates(cfg, feed, clusters, now) for feed in cfg.feeds}
    continuing = continuing_stories(cfg, clusters, today)
    ratings: dict[str, dict] = {}
    rating = {"enabled": impact.enabled(cfg), "attempted": 0, "succeeded": 0, "cut": 0}
    mostly_rated = False  # enough of what we sent has a rating, new or cached, to rank Top stories by it
    unrated_ok: set[str] = set()
    if rating["enabled"]:
        to_rate, rating["cut"] = stories_to_rate(cfg, cands, impact.cached(cfg))
        ratings, done = impact.rate(cfg, to_rate, continuing, save=save)
        rating.update(done)
        # Stories sent for rating that came back unrated (a failed batch) fall back to rules.
        # Stories the ceiling cut were never sent, so they stay out.
        sent = {rank.rating_key(s) for s, _ in to_rate}
        unrated_ok = sent - set(ratings)
        mostly_rated = bool(ratings) and len(unrated_ok) * 2 <= len(sent)

    feeds_out = []
    shown_sources: set[str] = set()
    top_candidates: list[tuple[Scored, str, str]] = []  # (story, "Feed › Section", anchor)
    radar_candidates: list[tuple[Scored, str, str]] = []
    for feed in cfg.feeds:
        ranked = rank.finalize(cfg, feed, cands[feed.id], continuing, ratings, unrated_ok)
        sections = []
        for sec in feed.sections:
            buckets = ranked[sec.id]
            top_candidates += [(s, f"{feed.title} › {sec.title}", f"{feed.id}-{sec.id}") for s in buckets["news"]]
            radar_candidates += [(s, f"{feed.title} › {sec.title}", f"{feed.id}-{sec.id}")
                                 for s in buckets["news"] + buckets["analysis"] + buckets["papers"]]
            for b, lst in buckets.items():
                if b == "low":  # collapsed and unread by default: don't mark as already shown
                    continue
                for s in lst:
                    shown_sources |= s.cluster.source_ids
                    for it in s.cluster.items:
                        for k in seen_keys(it):
                            seen.setdefault(k, today)
            sec_out = {"id": sec.id, "title": sec.title,
                       **{b: [item_json(cfg, s) for s in lst] for b, lst in buckets.items()}}
            if feed.balance:
                shown = sec_out["news"] + sec_out["analysis"] + sec_out["developing"]
                sec_out["leans"] = {l: sum(1 for i in shown if i["lean"] == l) for l in ("left", "center", "right")}
            sections.append(sec_out)
        tags = sorted({i["tag"] for sec in sections for b in ("news", "analysis", "papers") for i in sec[b] if i["tag"]})
        feeds_out.append({"id": feed.id, "title": feed.title, "tags": tags, "sections": sections,
                          "analysis_label": feed.analysis_label})

    top = top_stories(cfg, top_candidates, rated=mostly_rated)
    top_ids = {id(s.cluster) for s, _, _ in top_candidates if any(t["url"] == s.primary.url for t in top)}
    radar = under_the_radar(cfg, radar_candidates, top_ids)

    if discover_sources and (cfg.settings.get("discovery") or {}).get("enabled", True):
        new_sources = discover.update(cfg, results, kept, clusters, shown_sources, today, now, save=save)
    else:
        new_sources = discover.report(cfg, load_discovered(), today)

    problems, fallbacks = [], []
    for sid, r in sorted(results.items()):
        src = cfg.sources[sid]
        if r.error or not r.items:
            problems.append({"id": sid, "name": src.name or sid, "error": r.error or "no items"})
        elif r.fallback:
            fallbacks.append({"id": sid, "name": src.name or sid, "error": r.fallback})

    snapshot = {
        "date": today,
        "generated_at": now.isoformat(),
        "timezone": str(tz),
        "site_title": cfg.settings.get("site_title", "Daily Feeds"),
        "top": top,
        "radar": radar,
        "feeds": feeds_out,
        "new_sources": new_sources,
        "problems": problems,
        "fallbacks": fallbacks,
        "rated": bool(ratings),
        "rating": rating,
        "stats": {"sources": len(results), "sources_ok": len(results) - len(problems), "items": len(items),
                  "kept": len(kept), "stories": len(clusters), "rated": rating["succeeded"],
                  "shown": sum(len(sec[b]) for f in feeds_out for sec in f["sections"] for b in ("news", "analysis", "papers"))},
    }

    if save:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        (SNAPSHOT_DIR / f"{today}.json").write_text(json.dumps(snapshot, indent=1, ensure_ascii=False))
        save_seen(seen, today, int(cfg.settings.get("seen_days", 14)))
        keep_from = (date.fromisoformat(today) - timedelta(days=int(cfg.settings.get("archive_days", 60)))).isoformat()
        for f in SNAPSHOT_DIR.glob("*.json"):
            if f.stem < keep_from:
                f.unlink()

    snapshots = sorted(SNAPSHOT_DIR.glob("*.json")) if SNAPSHOT_DIR.exists() else []
    days = [json.loads(f.read_text()) for f in snapshots]
    if not save or not any(d["date"] == today for d in days):
        days = [d for d in days if d["date"] != today] + [snapshot]
    render.render_site(Path(out), days, int(cfg.settings.get("show_first", 5)), cfg.settings.get("refresh"))
    log.info("rendered %d stories across %d feeds → %s/index.html", snapshot["stats"]["shown"], len(feeds_out), out)
    return 0
