"""Score clusters against sections, assign each to one section per feed, cut to size."""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta
from functools import lru_cache
from typing import Optional

from .config import Config, Feed, Section
from .models import Cluster, Item, Scored

KEYWORD_CAP = 10
TOPICAL_BONUS = 3
RECENCY_DIVISOR = {"news": 12, "search": 12, "discovered": 12, "paper": 24, "blog": 48, "official": 48}


@lru_cache(maxsize=None)
def term_re(term: str) -> re.Pattern:
    # Short acronyms with capitals (ICE, OPT, Fed, Meta, CM) match case-sensitively so
    # they don't hit ordinary words ("ice", "opt", "fed"). Longer terms ignore case.
    flags = 0 if (len(term) <= 5 and any(c.isupper() for c in term)) else re.IGNORECASE
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", flags)


def matches(term: str, text: str) -> bool:
    return bool(term_re(term).search(text))


def pick_primary(items: list[Item], weights: dict[str, float]) -> Item:
    return max(items, key=lambda it: (weights.get(it.source_id, 0), it.upvotes, not it.via_search, it.published))


MONEY_RE = re.compile(r"[$€£]\s?(\d+(?:\.\d+)?)\s?(billion|bn|million|mn|M|B)\b", re.IGNORECASE)


def money_bonus(text: str) -> float:
    """Score boost by round size: $10M → 0, $100M → +1.5, $1B → +3 (capped at +4; tiny rounds go negative)."""
    amounts = []
    for num, unit in MONEY_RE.findall(text):
        millions = float(num) * (1000 if unit.lower() in ("billion", "bn", "b") else 1)
        amounts.append(millions)
    if not amounts:
        return 0.0
    return max(-2.0, min(4.0, 1.5 * math.log10(max(max(amounts), 0.1)) - 1.5))


def kind_window(cfg: Config, kind: str) -> float:
    return float((cfg.settings.get("windows_hours") or {}).get(kind, 36))


def score(cfg: Config, sec: Section, cl: Cluster, now: datetime) -> tuple[Optional[Scored], str]:
    """Return (Scored, "") or (None, reason it was dropped)."""
    # Sources may keep items longer for a slow section elsewhere; each section only
    # considers items inside its own window.
    in_sec = [it for it in cl.items if it.source_id in sec.source_ids
              and now - it.published <= timedelta(hours=sec.window_hours or kind_window(cfg, it.kind))]
    if not in_sec:
        return None, "not from this section's sources (within its window)"
    if sec.vetted_only:
        # Search results from unknown outlets only count when a vetted outlet covers the story too.
        if not any(cfg.item_vetted(it) for it in cl.items):
            return None, "no vetted outlet"
        vetted_in_sec = [it for it in in_sec if cfg.item_vetted(it)]
        if vetted_in_sec:
            in_sec = vetted_in_sec
    if sec.exclude_titles:
        lead = max(in_sec, key=lambda it: cfg.sources[it.source_id].weight).title
        for rx in sec.exclude_titles:
            if rx.search(lead):
                return None, "low-value format"
    titles, snippets = cl.text()
    # Exclude/require look only at this section's own articles, so one stray related
    # article on a grouped story can't knock the story out of (or into) the section.
    own = Cluster(in_sec).text()
    own_text = own[0] + "\n" + own[1]
    for t in sec.exclude:
        if matches(t, own_text):
            return None, f"excluded by '{t}'"
    if sec.require_any and not any(matches(t, own_text) for t in sec.require_any):
        return None, "no required term"

    kw = 0.0
    hit_terms = []
    for term, w in sec.include.items():
        if matches(term, titles):
            kw += 2 * w
            hit_terms.append(term)
        elif snippets and matches(term, snippets):
            kw += w
            hit_terms.append(term)
    kw = min(kw, KEYWORD_CAP)
    on_topic = kw > 0 or any(cfg.sources[it.source_id].topical for it in in_sec)
    # Penalties look at this section's own articles (headline x1, snippet x0.5).
    penalty = 0.0
    for term, w in sec.penalize.items():
        if matches(term, own[0]):
            penalty += w
            hit_terms.append("-" + term)
        elif own[1] and matches(term, own[1]):
            penalty += w / 2
    kw -= penalty

    weights = {it.source_id: cfg.sources[it.source_id].weight for it in in_sec}
    primary = pick_primary(in_sec, weights)
    topical = TOPICAL_BONUS if any(cfg.sources[it.source_id].topical for it in in_sec) else 0
    source = max(weights.values())
    coverage = 1.5 * math.log(max(len(cl.outlets), 1))
    divisor = RECENCY_DIVISOR.get(primary.kind, 12)
    if sec.window_hours:  # stretch the age penalty to match a longer window
        divisor *= max(1.0, sec.window_hours / kind_window(cfg, primary.kind))
    age_h = max((now - max(it.published for it in in_sec)).total_seconds() / 3600, 0)
    recency = -age_h / divisor
    upvotes = 0.0
    if primary.kind == "paper":
        best = max(it.upvotes for it in cl.items)
        upvotes = math.log1p(best) if best else -1.5  # arXiv-only papers need to earn their place
    if not on_topic:  # popularity can't carry a story into a section it has nothing to do with
        coverage, upvotes = 0.0, min(upvotes, 0.0)
    money = money_bonus(titles) if sec.money_bonus else 0.0
    total = kw + topical + source + coverage + recency + upvotes + money
    parts = {"keyword": round(kw, 2), "topical": topical, "source": source, "coverage": round(coverage, 2),
             "recency": round(recency, 2), "upvotes": round(upvotes, 2), "money": round(money, 2), "terms": hit_terms}
    s = Scored(cluster=cl, section_key=sec.key, score=round(total, 2), primary=primary, parts=parts)
    if total < sec.min_score:
        return None, f"score {total:.1f} < min {sec.min_score:g}"
    return s, ""


def bucket(kind: str) -> str:
    return {"paper": "papers", "blog": "analysis"}.get(kind, "news")


def tag_for(feed: Feed, cl: Cluster) -> Optional[str]:
    if not feed.tags:
        return None
    titles, snippets = cl.text()
    text = titles + "\n" + snippets + "\n" + " ".join(cl.outlets)  # outlet names identify single-sport sites
    best, best_n = None, 0
    for tag, terms in feed.tags.items():
        n = sum(2 if matches(t, titles) else 1 for t in terms if matches(t, text))
        if n > best_n:
            best, best_n = tag, n
    return best or "other"


def candidates(cfg: Config, feed: Feed, clusters: list[Cluster], now: datetime) -> dict[str, dict[str, list[Scored]]]:
    """Every story that qualifies for this feed, placed in its best section → {section: {bucket: [...]}} (uncut)."""
    best: dict[int, Scored] = {}
    for idx, cl in enumerate(clusters):
        for sec in feed.sections:
            s, _ = score(cfg, sec, cl, now)
            if s and (idx not in best or s.score > best[idx].score):
                best[idx] = s
    out: dict[str, dict[str, list[Scored]]] = {sec.id: {"news": [], "analysis": [], "papers": []} for sec in feed.sections}
    for s in best.values():
        s.tag = tag_for(feed, s.cluster)
        out[s.section_key.split(".", 1)[1]][bucket(s.primary.kind)].append(s)
    for sec in feed.sections:
        for lst in out[sec.id].values():
            lst.sort(key=lambda s: s.score, reverse=True)
    return out


def finalize(cfg: Config, feed: Feed, cands: dict[str, dict[str, list[Scored]]],
             continuing: Optional[dict] = None, ratings: Optional[dict] = None,
             unrated_ok: Optional[set] = None) -> dict[str, dict[str, list[Scored]]]:
    """Apply impact ratings and storyline detection, then balance and cut each list to size.

    ratings:    {rating key: {"impact": 1-5, ...}}  (see impact.py). In a rated feed, low-impact stories
                move to a collapsed "low" list and the rest are ordered by impact first, rule score
                second. Unrated stories are dropped, except those in `unrated_ok`: stories whose
                rating batch failed, which fall back to rules and sort below the rated ones.
    continuing: {id(cluster): {"day": N, "major": bool, ...}}. Continuing headlines without a major
                development move to a compact "developing" list instead of taking a slot.
    """
    icfg = cfg.settings.get("impact") or {}
    hide_below = int(icfg.get("hide_below", 3))
    in_rated_set = feed.id in (icfg.get("feeds") or [])
    rated_feed = bool(ratings) and in_rated_set
    # Outside the India tab, at most N India-angle stories per section; and at most N per outlet.
    rcfg = cfg.settings.get("regional_focus") or {}
    regional_cap = None if feed.id == rcfg.get("feed") else rcfg.get("max_per_section_elsewhere")
    outlet_cap = icfg.get("max_per_outlet") if in_rated_set else None
    out: dict[str, dict[str, list[Scored]]] = {}
    for sec in feed.sections:
        limits = {"news": sec.max_items, "analysis": sec.max_analysis, "papers": sec.max_papers}
        out[sec.id] = {"developing": [], "low": []}
        lists: dict[str, list[Scored]] = {}
        for b, lst in cands[sec.id].items():
            lst = list(lst)
            if rated_feed:
                kept = []
                for s in lst:
                    k = rating_key(s)
                    r = ratings.get(k)
                    s.rating = r
                    if r is None and k not in (unrated_ok or set()):
                        continue
                    if r and r["impact"] < hide_below:
                        out[sec.id]["low"].append(s)
                        continue
                    kept.append(s)
                lst = sorted(kept, key=lambda s: (impact_level(s), s.score), reverse=True)
            if b == "news" and continuing:
                fresh = []
                for s in lst:
                    c = continuing.get(id(s.cluster))
                    s.continuing = c
                    if c and not c["major"]:
                        out[sec.id]["developing"].append(s)
                    else:
                        fresh.append(s)
                lst = fresh
                del out[sec.id]["developing"][8:]
            lists[b] = lst
        # Each list is capped before it is cut to size, so a dropped story's slot goes to the next one.
        shown: list[Scored] = []
        for b in ("news", "analysis", "papers"):
            lst = lists[b]
            if b != "papers":
                lst = _capped(lst, regional_cap, lambda s: "regional" if is_regional(cfg, s) else None, shown)
                # Official sources are exempt: a lab's or ministry's own posts are what the section is for.
                lst = _capped(lst, outlet_cap, lambda s: None if s.primary.kind == "official" else s.primary.outlet.lower(), shown)
                if feed.balance:
                    lst = balance(cfg, lst, limits[b])
            out[sec.id][b] = lst[:limits[b]]
            shown += out[sec.id][b]
        low = out[sec.id]["low"]
        low.sort(key=lambda s: (s.rating["impact"], s.score), reverse=True)
        del low[15:]
    return out


def impact_level(s: Scored) -> float:
    """Sort key: Claude's impact rating; unrated stories sit just below a 3."""
    return s.rating["impact"] if s.rating else 2.5


def _capped(lst: list[Scored], cap: Optional[int], key, shown: list[Scored]) -> list[Scored]:
    """Drop stories once `cap` of the same key are used up. key(s) is None for exempt stories.

    `shown` is what the section already displays, so headlines that were cut for size never use
    up the allowance of the analysis list below them.
    """
    if cap is None:
        return lst
    used: dict[str, int] = {}
    for s in shown:
        if key(s):
            used[key(s)] = used.get(key(s), 0) + 1
    kept = []
    for s in lst:
        k = key(s)
        if k:
            used[k] = used.get(k, 0) + 1
            if used[k] > int(cap):
                continue
        kept.append(s)
    return kept


@lru_cache(maxsize=None)
def _regional_re(terms: tuple) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])(" + "|".join(re.escape(t) for t in terms) + r")(?![A-Za-z0-9])")


def is_regional(cfg: Config, s: Scored) -> bool:
    """True if the story's own headline/snippet is about the regional focus (e.g. India)."""
    rcfg = cfg.settings.get("regional_focus") or {}
    terms = tuple(rcfg.get("markers") or ())
    if not terms:
        return False
    text = s.primary.title + " " + (s.primary.snippet or "")
    return bool(_regional_re(terms).search(text))


def story_key(s: Scored) -> str:
    """Stable id for a story across runs."""
    titles = sorted({it.title.lower() for it in s.cluster.items})
    return titles[0][:160]


def rating_key(s: Scored) -> str:
    """Cache key for a rating. Includes the feed: whether a story belongs is judged per feed."""
    return f"{s.section_key.split('.', 1)[0]}|{story_key(s)}"


def rank_feed(cfg: Config, feed: Feed, clusters: list[Cluster], now: datetime) -> dict[str, dict[str, list[Scored]]]:
    """→ {section_id: {"news": [...], "analysis": [...], "papers": [...], "developing": [...]}}"""
    return finalize(cfg, feed, candidates(cfg, feed, clusters, now))


OPPOSITE = {"left": "right", "right": "left"}


def balance(cfg: Config, ranked: list[Scored], limit: int) -> list[Scored]:
    """Pick up to `limit` items, best first, without letting left or right pull ahead.

    When the next-best item would put its side two ahead of the other, we first look for
    the same story from an outlet on the other side (and show that outlet instead), then
    for the best other qualifying story from the other side. If neither exists, the item
    is taken anyway: balance never drops news, it only reorders and swaps outlets.
    A story only gives way to another of the same impact, so a 3 never outranks a 4; the
    left/right count carries over, so lower levels make up for any imbalance above them.
    Center and unrated outlets don't count either way.
    """
    pool = list(ranked)
    picked: list[Scored] = []
    count = {"left": 0, "right": 0}
    while pool and len(picked) < limit:
        cand = pool[0]
        lean = cfg.lean(cand.primary.domain)
        if lean in OPPOSITE and count[lean] - count[OPPOSITE[lean]] >= 1:
            want = OPPOSITE[lean]
            same_story = [it for it in cand.cluster.items if cfg.lean(it.domain) == want]
            if same_story:
                cand.primary = max(same_story, key=lambda it: (cfg.sources[it.source_id].weight, it.published))
                lean = want
            else:
                level = impact_level(cand)
                other = next((s for s in pool if impact_level(s) == level and cfg.lean(s.primary.domain) == want), None)
                if other:
                    cand, lean = other, want
        pool.remove(cand)
        picked.append(cand)
        if lean in count:
            count[lean] += 1
    return picked


def explain(cfg: Config, key: str, clusters: list[Cluster], now: datetime) -> None:
    sec = cfg.section(key)
    feed = next(f for f in cfg.feeds if f.id == sec.feed_id)
    ranked = rank_feed(cfg, feed, clusters, now)[sec.id]
    shown = {id(s.cluster) for b in ranked.values() for s in b}
    rows = []
    for cl in clusters:
        if not any(it.source_id in sec.source_ids for it in cl.items):
            continue
        s, reason = score(cfg, sec, cl, now)
        title = cl.items[0].title[:90]
        if s:
            status = "SHOWN" if id(cl) in shown else "cut/other section"
            rows.append((s.score, f"{s.score:6.1f}  {status:17}  {title}\n        {s.parts}  [{s.primary.outlet}]"))
        else:
            rows.append((-99, f"{'-':>6}  {reason:17}  {title}"))
    rows.sort(key=lambda r: r[0], reverse=True)
    print(f"\n== {key}: {len(rows)} candidates ==")
    for _, line in rows:
        print(line)
