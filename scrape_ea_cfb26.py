#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import csv
import time
import re
import sys
import argparse
from collections import deque
from urllib.parse import urljoin
import requests
from requests.adapters import HTTPAdapter, Retry
from bs4 import BeautifulSoup

BASE = "https://www.ea.com"
ROOT = "https://www.ea.com/games/ea-sports-college-football/ratings"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")

# -------------------- Attribute whitelist (prevents junk columns) --------------------
ATTRS = {
    "General": [
        "Speed", "Acceleration", "Strength", "Agility", "Awareness",
        "Jumping", "Injury", "Stamina", "Toughness",
    ],
    "Ballcarrier": [
        "Carrying", "Break Tackle", "Trucking", "Change Of Direction",
        "BC Vision", "Stiff Arm", "Spin Move", "Juke Move", "Break Sack",
    ],
    "Blocking": [
        "Run Block", "Pass Block", "Impact Blocking",
        "Run Block Power", "Run Block Finesse",
        "Pass Block Power", "Pass Block Finesse", "Lead Block",
    ],
    "Passing": [
        "Throw Power", "Throw Under Pressure",
        "Throw Accuracy Short", "Throw Accuracy Mid", "Throw Accuracy Deep",
        "Throw on the Run", "Play Action",
    ],
    "Defense": [
        "Tackle", "Power Moves", "Finesse Moves", "Block Shedding",
        "Pursuit", "Play Recognition", "Man Coverage", "Zone Coverage",
        "Hit Power", "Press",
    ],
    "Receiving": [
        "Catching", "Spectacular Catch", "Catch In Traffic",
        "Short Route Running", "Medium Route Running", "Deep Route Running",
    ],
    "Kicking": [
        "Kick Power", "Kick Accuracy", "Kick Return",
    ],
}
SECTION_ORDER = ["General", "Ballcarrier", "Blocking", "Passing", "Defense", "Receiving", "Kicking"]

# -------------------- Location mappings --------------------
STATE_ABBREV = {
    "Alabama":"AL","Alaska":"AK","Arizona":"AZ","Arkansas":"AR",
    "California":"CA","Colorado":"CO","Connecticut":"CT","Delaware":"DE",
    "Florida":"FL","Georgia":"GA","Hawaii":"HI","Idaho":"ID","Illinois":"IL",
    "Indiana":"IN","Iowa":"IA","Kansas":"KS","Kentucky":"KY","Louisiana":"LA",
    "Maine":"ME","Maryland":"MD","Massachusetts":"MA","Michigan":"MI","Minnesota":"MN",
    "Mississippi":"MS","Missouri":"MO","Montana":"MT","Nebraska":"NE","Nevada":"NV",
    "New Hampshire":"NH","New Jersey":"NJ","New Mexico":"NM","New York":"NY",
    "North Carolina":"NC","North Dakota":"ND","Ohio":"OH","Oklahoma":"OK","Oregon":"OR",
    "Pennsylvania":"PA","Rhode Island":"RI","South Carolina":"SC","South Dakota":"SD",
    "Tennessee":"TN","Texas":"TX","Utah":"UT","Vermont":"VT","Virginia":"VA",
    "Washington":"WA","West Virginia":"WV","Wisconsin":"WI","Wyoming":"WY",
    "District Of Columbia":"DC","Washington D.C.":"DC","Washington DC":"DC"
}
PROVINCE_ABBREV = {
    "Alberta":"AB","British Columbia":"BC","Manitoba":"MB","New Brunswick":"NB","Newfoundland and Labrador":"NL",
    "Nova Scotia":"NS","Ontario":"ON","Prince Edward Island":"PE","Quebec":"QC","Saskatchewan":"SK",
    "Northwest Territories":"NT","Nunavut":"NU","Yukon":"YT"
}

# -------------------- HTTP helpers --------------------
def make_session():
    s = requests.Session()
    s.headers.update({"User-Agent": UA})
    retries = Retry(
        total=5, connect=5, read=5,
        backoff_factor=0.6,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=frozenset(["GET"]),
        raise_on_status=False,
    )
    s.mount("https://", HTTPAdapter(max_retries=retries))
    s.mount("http://", HTTPAdapter(max_retries=retries))
    return s

def soup_get(session, url, timeout=30, soft_fail_statuses=None):
    """
    GET a URL and return BeautifulSoup(doc).
    If response status is in soft_fail_statuses, return None instead of raising.
    """
    r = session.get(url, timeout=timeout)
    if soft_fail_statuses and r.status_code in soft_fail_statuses:
        return None
    r.raise_for_status()
    return BeautifulSoup(r.text, "html.parser")

def clean(s): return re.sub(r"\s+", " ", (s or "")).strip()

# -------------------- URL patterns --------------------
PLAYER_HREF_SUB = "/ratings/player-ratings/"
TEAM_HREF_SUB = "/ratings/teams-ratings/"

# -------------------- Extractors --------------------
def extract_player_links(soup):
    out = []
    for a in soup.select('a[href*="/ratings/player-ratings/"]'):
        href = a.get("href") or ""
        if PLAYER_HREF_SUB in href:
            out.append(urljoin(BASE, href))
    return out

def extract_team_links(soup):
    out = []
    for a in soup.select('a[href*="/ratings/teams-ratings/"]'):
        href = a.get("href") or ""
        if TEAM_HREF_SUB in href:
            out.append(urljoin(BASE, href))
    return out

def extract_player_id(url):
    m = re.search(r"/(\d+)(?:\D*)$", url)
    return m.group(1) if m else None

def team_slug_from_url(team_base):
    """
    team_base like .../ratings/teams-ratings/miami/52
    -> slug 'miami', id '52'
    """
    parts = [p for p in team_base.strip("/").split("/") if p]
    if len(parts) >= 2:
        team_id = parts[-1]
        team_slug = parts[-2]
    else:
        team_id = parts[-1] if parts else ""
        team_slug = ""
    return team_slug, team_id

def team_name_from_slug(slug):
    # Best-effort pretty name from slug
    if not slug:
        return "Unknown Team"
    return " ".join(w.capitalize() for w in slug.replace("-", " ").split())

# -------------------- Paged walker --------------------
def crawl_paged_listing(session, base_url, throttle, item_extractor, seen_page_urls,
                        max_dry=8, soft_fail=None, log_prefix=""):
    """
    Generic ?page=N walker for a listing.
    - base_url is page 1; adds ?page=2,3,... until max_dry consecutive empty/soft-failed pages.
    - item_extractor(soup) -> list of absolute URLs
    - yields extracted URLs
    """
    if soft_fail is None:
        soft_fail = {404, 410, 429, 500, 502, 503, 504}

    dry = 0
    page = 1
    while True:
        url = base_url if page == 1 else f"{base_url}?page={page}"
        if url in seen_page_urls:
            page += 1
            continue
        seen_page_urls.add(url)

        soup = soup_get(session, url, soft_fail_statuses=soft_fail)
        if soup is None:
            dry += 1
        else:
            items = item_extractor(soup)
            if items:
                dry = 0
                for u in items:
                    yield u
            else:
                dry += 1

        if log_prefix and page % 5 == 0:
            print(f"{log_prefix} {base_url} page={page}")

        if dry >= max_dry:
            break

        page += 1
        time.sleep(throttle)

# -------------------- TEAM-ONLY DISCOVERY (mirrors UI filter) --------------------
def discover_players_by_team_only(session, throttle=0.6, expected_teams=136):
    """
    Discover players by TEAM ONLY.
    - Seed teams from Ratings root pagination.
    - Crawl each team roster pages for player links.
    - While team discovery is ongoing, DO NOT add NEW teams once expected_teams is reached.
    - After finishing each team, print that team's player count (max is 105).
    Returns: dict {player_id: player_profile_url}, set(team_bases)
    """
    seen_page_urls = set()
    team_bases = set()
    team_queue = deque()

    # Seed: teams found on ROOT pages (stop seeding once we hit expected_teams)
    print("  [disc] discovering teams from Ratings root ...")
    for team_url in crawl_paged_listing(
        session, ROOT, throttle,
        item_extractor=extract_team_links,
        seen_page_urls=seen_page_urls,
        log_prefix="[disc:root]"
    ):
        base = team_url.split("?")[0]
        if base not in team_bases:
            team_bases.add(base)
            team_queue.append(base)
            if expected_teams and len(team_bases) >= expected_teams:
                print(f"  [disc] reached expected team count during seeding: {len(team_bases)}")
                break

    print(f"  [disc] initial teams found: {len(team_bases)} (target {expected_teams})")

    player_urls = {}
    seen_pids_global = set()
    discovered_players = 0
    t0 = time.time()

    while team_queue:
        team_base = team_queue.popleft()
        slug, tid = team_slug_from_url(team_base)
        team_display = f"{team_name_from_slug(slug)} (id={tid})" if tid else team_name_from_slug(slug)

        # Per-team unique counter (do not rely on global dedupe for this count)
        per_team_pids = set()

        # 1) Crawl this team's roster pages for player links
        for player_url in crawl_paged_listing(
            session, team_base, throttle,
            item_extractor=extract_player_links,
            seen_page_urls=seen_page_urls,
            log_prefix="[disc:team]"
        ):
            pid = extract_player_id(player_url)
            if not pid:
                continue

            # Track per-team count
            if pid not in per_team_pids:
                per_team_pids.add(pid)

            # Track global dedupe
            if pid not in seen_pids_global:
                seen_pids_global.add(pid)
                if pid not in player_urls:
                    player_urls[pid] = player_url
                    discovered_players += 1
                    if discovered_players % 200 == 0:
                        elapsed = time.time() - t0
                        per_min = discovered_players / max(elapsed / 60.0, 1e-6)
                        print(f"    [disc] players discovered (global): {discovered_players} (~{per_min:.0f}/min)")

        # 2) Optionally harvest *additional* team links from this page,
        #    BUT do not enqueue new teams if we've already hit expected_teams.
        if not expected_teams or len(team_bases) < expected_teams:
            soup = soup_get(session, team_base, soft_fail_statuses={404,410,429,500,502,503,504})
            if soup:
                for t in extract_team_links(soup):
                    base = t.split("?")[0]
                    if base not in team_bases:
                        team_bases.add(base)
                        team_queue.append(base)
                        if expected_teams and len(team_bases) >= expected_teams:
                            print(f"  [disc] reached expected team count: {len(team_bases)}")
                            break

        # 3) After finishing this team, print per-team player count
        per_team_count = len(per_team_pids)
        cap_note = " (⚠ exceeds 105!)" if per_team_count > 105 else ""
        print(f"  [team] {team_display} — players discovered: {per_team_count} (cap=105){cap_note}")

        # courteous pause between teams
        time.sleep(throttle)

    print(f"  [disc] total distinct teams discovered: {len(team_bases)} (target {expected_teams})")
    return player_urls, team_bases

# -------------------- Player page parsing --------------------
def parse_name_from_h1(h1_text):
    t = clean(h1_text)
    t = t.split(" EA SPORTS", 1)[0]
    return clean(t)

def parse_height_in_inches(page_text):
    m = re.search(r"Height\s+(\d+)'\s*(\d+)", page_text)
    if not m: return None
    return int(m.group(1)) * 12 + int(m.group(2))

def split_hometown(hometown_raw):
    """
    Return (hometown, state, country).
    - Use first chunk as city, last chunk as region tail.
    - Map U.S. states -> (XX, USA), Canadian provinces -> (XX, Canada),
      otherwise state=tail (as-is) and country="International".
    """
    if not hometown_raw:
        return None, None, None
    parts = [p.strip() for p in hometown_raw.split(",") if p.strip()]
    if len(parts) == 1:
        return parts[0], None, None
    city = parts[0]
    tail = parts[-1]
    if tail in STATE_ABBREV:
        return city, STATE_ABBREV[tail], "USA"
    if tail in PROVINCE_ABBREV:
        return city, PROVINCE_ABBREV[tail], "Canada"
    u = tail.upper()
    if u in {"USA","U.S.A.","UNITED STATES","UNITED STATES OF AMERICA"}:
        return city, None, "USA"
    if u == "CANADA":
        return city, None, "Canada"
    return city, tail, "International"

def parse_player_page(session, url, throttle=0.4, retries=2):
    """
    Fetch a player page and parse bio + attribute sections.
    Retries a couple times on transient failures.
    """
    last_err = None
    for attempt in range(retries + 1):
        try:
            soup = soup_get(session, url)
            break
        except Exception as e:
            last_err = e
            time.sleep(0.8 * (attempt + 1))
    else:
        raise last_err

    h1 = soup.find("h1")
    title = parse_name_from_h1(h1.get_text(" ")) if h1 else None
    text = clean(soup.get_text(" "))

    m_ovr = re.search(r"\b(\d{2,3})\s+OVR\b", text)
    overall = int(m_ovr.group(1)) if m_ovr else None

    def after(label):
        m = re.search(
            rf"{label}\s+(.+?)(?:\s+(?:Team|Height|Jersey|Redshirt|School Year|Hometown|General|Ballcarrier|Blocking|Passing|Defense|Receiving|Kicking|Similar Players)\b|$)",
            text
        )
        return clean(m.group(1)) if m else None

    team = after("Team")
    position = after("Position")
    height_in = parse_height_in_inches(text)

    def simple(label):
        m = re.search(rf"{label}\s+([^\n]+?)(?:\s+[A-Z][a-z]|$)", text)
        return clean(m.group(1)) if m else None

    jersey = simple("Jersey Number")
    redshirt = simple("Redshirt Status")
    school_year = simple("School Year")

    hometown_raw = simple("Hometown")
    hometown, state, country = split_hometown(hometown_raw)

    attrs = {}
    for i, sec in enumerate(SECTION_ORDER):
        next_candidates = SECTION_ORDER[i+1:] + ["Jersey Number", "Similar Players"]
        boundary = "|".join(re.escape(h) for h in next_candidates) if next_candidates else r"$"
        m = re.search(rf"{sec}\s+(.+?)(?:\s+(?:{boundary})\b|$)", text)
        if not m: continue
        chunk = m.group(1)
        allowed = set(ATTRS.get(sec, []))
        for k, v in re.findall(r"([A-Za-z' \-/]+?)\s(\d{1,2})\b", chunk):
            k = clean(k)
            if k not in allowed: continue
            attrs[f"{sec}:{k}"] = int(v)

    data = {
        "name": title,
        "team": team,
        "position": position,
        "overall": overall,
        "height_in": height_in,
        "jersey_number": jersey,
        "redshirt_status": redshirt,
        "school_year": school_year,
        "hometown": hometown,
        "state": state,
        "country": country,
        "player_url": url,
    }
    data.update(attrs)
    time.sleep(throttle)
    return data

# -------------------- Main --------------------
def main():
    ap = argparse.ArgumentParser(description="Scrape EA CFB 26 player ratings via Team filter (no conferences).")
    ap.add_argument("--out", default="ea_cfb26_player_ratings.csv", help="Output CSV filename")
    ap.add_argument("--throttle", type=float, default=0.5, help="Seconds to sleep between requests")
    ap.add_argument("--limit", type=int, default=0, help="Optional limit on number of players to scrape (0 = all)")
    ap.add_argument("--expected-teams", type=int, default=136, help="Expected number of distinct teams before stopping team discovery")
    args = ap.parse_args()

    session = make_session()

    # 1) Discover players by TEAM ONLY (with per-team counts)
    print("[1/3] Discovering teams & players via Team filter only ...")
    player_urls, team_bases = discover_players_by_team_only(
        session, throttle=args.throttle, expected_teams=args.expected_teams
    )
    print(f"  -> teams discovered: {len(team_bases)} (target {args.expected-teams if hasattr(args,'expected-teams') else args.expected_teams})")
    total = len(player_urls)
    print(f"  -> player URLs discovered: {total}")

    # 2) Scrape player pages
    print("[2/3] Scraping player pages ...")
    rows, all_fields = [], set()
    t1 = time.time()
    for i, (pid, url) in enumerate(player_urls.items(), 1):
        if args.limit and i > args.limit:
            break
        try:
            d = parse_player_page(session, url, throttle=args.throttle)
            rows.append(d)
            all_fields.update(d.keys())
        except Exception as e:
            print(f"[WARN] Failed {url}: {e}", file=sys.stderr)

        # progress
        done = i if not args.limit else min(i, args.limit)
        if (done % 200 == 0) or (done == total) or (args.limit and done == args.limit):
            elapsed = time.time() - t1
            pct = (done / total * 100.0) if total else 0.0
            per_min = done / max(elapsed / 60.0, 1e-6)
            eta_min = ((total - done) / per_min) if per_min > 0 else 0
            print(f"  scraped: {done}/{total} ({pct:.1f}%)  ~{per_min:.0f}/min  ETA ~{eta_min:.1f} min")

    # 3) Write CSV
    print("[3/3] Writing CSV ...")
    core = ["name","team","position","overall","height_in",
            "jersey_number","redshirt_status","school_year",
            "hometown","state","country","player_url"]
    attrs = sorted([f for f in all_fields if f not in core])
    fieldnames = core + attrs

    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in rows:
            w.writerow(r)

    print(f"Done. Wrote {len(rows)} players → {args.out}")

if __name__ == "__main__":
    main()
