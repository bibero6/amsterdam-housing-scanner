#!/usr/bin/env python3
"""
Amsterdam housing scanner.

Reads watchlist.csv, checks each site for NEW rental listings,
and sends a Telegram message when one appears.

You never need to edit this file. To add a site, add a row to watchlist.csv.

Usage:
  python3 scanner.py           # normal run
  python3 scanner.py --test    # just send a test message to Telegram
"""

import csv
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
WATCHLIST = os.path.join(HERE, "watchlist.csv")
SEEN_FILE = os.path.join(HERE, "seen.json")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "nl-NL,nl;q=0.9,en;q=0.8",
}

PRICE_RE = re.compile(r"[€]\s*([\d.]{3,10})")
AREA_LABELLED_RE = re.compile(r"[Ww]oonoppervlakte\s*(\d{2,3})")
AREA_RE = re.compile(r"(\d{2,3})\s*m[²2]")
ROOMS_RE = re.compile(r"(?<![\d.,])(\d{1,2})\s*[Kk]amers?\b")
HASH_RE = re.compile(r"^[0-9a-f]{16,}$")

# A listing already let, or withdrawn. No point waking his phone for it.
# \bverhuurd\b on its own catches sites that just stamp the card "Verhuurd"
# without a sentence. The word boundary stops it matching "verhuurder"
# (landlord), which appears all over these pages in a harmless sense.
DEAD_MARKERS = (
    re.compile(r"\bverhuurd\b", re.I),
    re.compile(r"niet meer reageren", re.I),
    re.compile(r"\bvergeven\b", re.I),
)
# Still worth knowing about - you can join the waiting list.
UNDER_OFFER_MARKERS = (
    re.compile(r"aangeboden aan een kandidaat", re.I),
    re.compile(r"onder optie", re.I),
    re.compile(r"in optie", re.I),
)

CITY_SLUGS = {
    "amsterdam": "Amsterdam", "s-gravenhage": "Den Haag", "den-haag": "Den Haag",
    "amstelveen": "Amstelveen", "haarlem": "Haarlem", "zaandam": "Zaandam",
    "diemen": "Diemen", "almere": "Almere", "utrecht": "Utrecht",
    "rotterdam": "Rotterdam", "leiden": "Leiden", "delft": "Delft",
    "eindhoven": "Eindhoven", "breda": "Breda", "tilburg": "Tilburg",
    "groningen": "Groningen", "maastricht": "Maastricht", "enschede": "Enschede",
    "dordrecht": "Dordrecht", "zoetermeer": "Zoetermeer", "rijswijk": "Rijswijk",
    "schiedam": "Schiedam", "vianen": "Vianen", "hilversum": "Hilversum",
    "weesp": "Weesp", "purmerend": "Purmerend", "hoofddorp": "Hoofddorp",
}

DISTRICT_SLUGS = {"centrum", "noord", "oost", "west", "zuid", "zuidoost",
                  "nieuw", "westpoort"}

MAX_ALERTS_PER_RUN = 12

# Each new listing's own page is opened to fill in what the overview cards
# leave out (size, service costs, move-in date, WWS points). Capped so one
# busy run can't take forever.
MAX_DETAIL_FETCHES = 20

# Amsterdam Centraal, for the "how far out is this" line.
CENTRAAL = (52.37910, 4.90025)
GEOCODE_URL = "https://api.pdok.nl/bzk/locatieserver/search/v3_1/free"
UNIT_SUFFIX_RE = re.compile(r"^(\d+)")


def normalise_for_geocoder(address):
    """'Ottho Heldringstraat 3B40, Amsterdam' -> 'Ottho Heldringstraat 3 Amsterdam'.
    The geocoder knows buildings, not individual flats, so the unit letters
    only confuse it."""
    if not address:
        return None
    street_part = address.split(",")[0].strip()
    city = address.split(",")[1].strip() if "," in address else "Amsterdam"
    bits = street_part.split()
    if bits:
        m = UNIT_SUFFIX_RE.match(bits[-1])
        if m:
            bits[-1] = m.group(1)
    return " ".join(bits) + " " + city


def geocode(address):
    """(lat, lon) from the Dutch government's address service, or None.
    Never raises - a missing distance is better than a failed run."""
    q = normalise_for_geocoder(address)
    if not q:
        return None
    try:
        r = requests.get(GEOCODE_URL, timeout=15,
                         headers={"User-Agent": HEADERS["User-Agent"]},
                         params={"q": q, "rows": 1, "fq": "type:adres",
                                 "fl": "weergavenaam,centroide_ll"})
        if r.status_code != 200:
            return None
        docs = r.json().get("response", {}).get("docs", [])
        if not docs:
            return None
        # centroide_ll looks like "POINT(4.86 52.37)" - longitude first.
        point = docs[0].get("centroide_ll", "")
        m = re.search(r"POINT\(([-\d.]+)\s+([-\d.]+)\)", point)
        return (float(m.group(2)), float(m.group(1))) if m else None
    except Exception:
        return None


def km_apart(a, b):
    from math import radians, sin, cos, asin, sqrt
    lat1, lon1, lat2, lon2 = map(radians, (a[0], a[1], b[0], b[1]))
    h = sin((lat2 - lat1) / 2) ** 2 + cos(lat1) * cos(lat2) * sin((lon2 - lon1) / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))
FORGET_AFTER_DAYS = 180


def log(msg):
    print(msg, flush=True)


def send_telegram(text):
    if not BOT_TOKEN or not CHAT_ID:
        log("  [!] No Telegram credentials set - would have sent:\n" + text)
        return False
    url = "https://api.telegram.org/bot%s/sendMessage" % BOT_TOKEN
    try:
        r = requests.post(url, timeout=20, data={
            "chat_id": CHAT_ID,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "false",
        })
        if r.status_code != 200:
            log("  [!] Telegram error %s: %s" % (r.status_code, r.text[:200]))
            return False
        return True
    except Exception as e:
        log("  [!] Telegram failed: %s" % e)
        return False


def parse_price(text):
    m = PRICE_RE.search(text or "")
    if not m:
        return None
    try:
        return int(m.group(1).replace(".", ""))
    except ValueError:
        return None


def parse_area(text):
    m = AREA_LABELLED_RE.search(text or "")
    if m:
        return int(m.group(1))
    m = AREA_RE.search(text or "")
    return int(m.group(1)) if m else None


def parse_rooms(text):
    m = ROOMS_RE.search(text or "")
    return int(m.group(1)) if m else None


def listing_status(text):
    """available | under_offer | gone"""
    t = text or ""
    for marker in DEAD_MARKERS:
        if marker.search(t):
            return "gone"
    for marker in UNDER_OFFER_MARKERS:
        if marker.search(t):
            return "under_offer"
    return "available"


def parse_slug(url):
    """Reconstruct a human address from the URL slug.

    Far more reliable than the link text, which on some sites is the whole
    listing card mashed into one line.
      /woning/amsterdam-fregelaan-88          -> Fregelaan 88, Amsterdam
      /object/amsterdam-1018dh-54-d10-plantage-middenlaan-<hash>/
                                              -> Plantage Middenlaan 54 D10, Amsterdam
    """
    segs = [p for p in urlparse(url).path.strip("/").split("/") if p]
    if not segs:
        return None, None
    # Some sites end the URL with a bare record number - Van der Linden uses
    # /huurwoning/Cruquiusweg-85-Amsterdam/2627/ - so step back to the slug.
    # Wooove goes further: /Amsterdam/Hullenbergweg-22B81/35101555/tehuur.html,
    # so step back over generic page names as well as record numbers.
    i = len(segs) - 1
    while i > 0 and (re.fullmatch(r"\d+", segs[i])
                     or re.fullmatch(r"(te-?huur|index|detail)\.html?", segs[i], re.I)):
        i -= 1
    slug = segs[i]
    parts = [p for p in slug.split("-") if p]

    # Some sites put the city in its own path segment rather than the slug -
    # verhuurtbeter uses /appartement-te-huur/Amsterdam/Street-12/012546/.
    city_from_path = None
    for seg in segs:
        if seg.lower() in CITY_SLUGS:
            city_from_path = CITY_SLUGS[seg.lower()]
            break

    # Drop a trailing id hash.
    if parts and HASH_RE.match(parts[-1]):
        parts.pop()

    # Some sites bury a listing id in the slug - Eigen Haard puts it first
    # (382721-amsterdam-oost-...), Vesteda last (...-vianen-37038). Neither is
    # a house number, and both make the address unreadable.
    if parts and re.fullmatch(r"\d{5,}", parts[0]):
        parts.pop(0)
    if len(parts) > 1 and re.fullmatch(r"\d{4,}", parts[-1]):
        parts.pop()

    # The city can be first (vb&t, MVGM) or buried in the middle (Vesteda).
    city = None
    city_was_first = False
    if len(parts) > 1 and "-".join(parts[:2]).lower() in CITY_SLUGS:
        city = CITY_SLUGS["-".join(parts[:2]).lower()]
        parts = parts[2:]
        city_was_first = True
    else:
        for i, p in enumerate(parts):
            if p.lower() in CITY_SLUGS:
                city = CITY_SLUGS[parts.pop(i).lower()]
                city_was_first = (i == 0)
                break

    # Eigen Haard follows the city with the district:
    # amsterdam-zuidoost-albert-camuslaan-67. The district is not part of the
    # street name, and leaving it in gave alerts like "Zuidoost Albert Camuslaan".
    if city_was_first:
        while parts and parts[0].lower() in DISTRICT_SLUGS:
            parts.pop(0)

    # Drop Dutch postcode tokens (1018dh) wherever they sit - MVGM puts the
    # postcode before the street, Lieven de Key after the house number.
    parts = [p for p in parts if not re.fullmatch(r"\d{4}[a-z]{2}", p, re.I)]

    city = city or city_from_path

    if not parts:
        return None, city

    # Find where the house number starts. Most sites write street-then-number
    # (quellijnstraat-25-e); MVGM writes number-then-street (257-d-radarweg).
    # Everything from the number on is the number plus its additions, so
    # "25-e" becomes "25-E" instead of the letter drifting into the street name.
    def has_digit(p):
        return any(c.isdigit() for c in p)

    def is_addition(p):
        return has_digit(p) or (p.isalpha() and len(p) <= 2)

    k = next((i for i, p in enumerate(parts) if has_digit(p)), None)
    if k is None:
        street_bits, number_bits = parts, []
    elif k == 0:
        j = 0
        while j < len(parts) and is_addition(parts[j]):
            j += 1
        number_bits, street_bits = parts[:j], parts[j:]
    else:
        street_bits = list(parts[:k])
        number_bits = []
        for p in parts[k:]:
            (number_bits if is_addition(p) else street_bits).append(p)

    street = " ".join(w.capitalize() for w in street_bits)
    number = "-".join(n.upper() if len(n) <= 4 else n for n in number_bits)

    address = (street + " " + number).strip() if street else number
    return address, city or city_from_path


def address_from_url(url):
    address, city = parse_slug(url)
    return "%s, %s" % (address, city) if city and address else (address or city)


def city_from_url(url):
    """The city the listing is actually in, or None if the URL doesn't say."""
    return parse_slug(url)[1]


# ---------------------------------------------------------------------------
# Reading a listing's own page
#
# The overview cards on most sites leave out the size, and none of them show
# service costs or the move-in date. The listing's own page has all of it, as
# label/value pairs ("Woonoppervlakte" then "68 m²"). Every site words the
# labels a little differently, so each pattern below lists the variants seen
# on the eight sites the scanner watches.
#
# These pages also show "similar homes" further down, with THEIR sizes and
# prices. So only labelled values count, and the first one found wins - the
# listing itself always comes before the suggestions.
# ---------------------------------------------------------------------------

NUM_RE = re.compile(r"(?<![\d.,])(\d{1,3})(?:[.,]\d{1,2})?(?!\d)")
EURO_RE = re.compile(r"€\s*(\d{1,3}(?:\.\d{3})*|\d+)(?:,(\d{1,2}))?")
DATE_NUM_RE = re.compile(r"\b(\d{1,2})-(\d{1,2})-(\d{4})\b")
DATE_TXT_RE = re.compile(
    r"\b(\d{1,2})\s+(januari|februari|maart|april|mei|juni|juli|augustus|september|"
    r"oktober|november|december|jan|feb|mrt|apr|jun|jul|aug|sep|sept|okt|nov|dec)\.?\s+(\d{4})\b",
    re.I)
MONTHS = {"jan": 1, "feb": 2, "maa": 3, "mrt": 3, "apr": 4, "mei": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "okt": 10, "nov": 11, "dec": 12}

AREA_LABEL = re.compile(r"^(?:totale\s*|gebruiks|woon\s?)?oppervlak(?:te)?\b(?:\s*m[²2])?\s*:?\s*(.*)$", re.I)
ROOMS_LABEL = re.compile(r"^aantal\s+kamers\b\s*:?\s*(.*)$", re.I)
SERVICE_LABEL = re.compile(r"^servicekosten\b(.*)$", re.I)
AVAIL_LABEL = re.compile(r"^(?:beschikbaar(?:\s+(?:vanaf|per))?|oplevering|aanvaarding)\b\s*:?\s*(.*)$", re.I)
WWS_LABEL = re.compile(r"^wws[\s-]*punten\b\s*:?\s*(.*)$", re.I)
AREA_ALONE = re.compile(r"^(\d{2,3})(?:[.,]\d{1,2})?\s*m[²2]$", re.I)
ROOMS_ALONE = re.compile(r"^(\d{1,2})\s*kamers?$", re.I)
BULLET = re.compile(r"^[-•*·]\s*")


def page_lines(html):
    """The page's visible text, one piece per line, in page order."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "svg"]):
        tag.decompose()
    root = soup.body or soup
    lines = [" ".join(s.split()) for s in root.strings]
    lines = [l for l in lines if l]
    h1s = [" ".join(h.get_text(" ").split()) for h in soup.find_all("h1")]
    return lines, h1s


def _value_after(lines, i, rest, max_len=40):
    """The value for a label: either on the label's own line, or on the next
    one or two short lines (sites split "71", "m", "2" over separate tags)."""
    if rest.strip():
        return rest
    nxt = []
    for l in lines[i + 1:i + 3]:
        if len(l) > max_len:
            break
        nxt.append(l)
    return " ".join(nxt)


def _euro(text):
    m = EURO_RE.search(text or "")
    if not m:
        return None
    whole = int(m.group(1).replace(".", ""))
    cents = int((m.group(2) or "0").ljust(2, "0"))
    return whole + cents / 100.0


def _date(text, today):
    """'now', a date, or None."""
    t = (text or "").lower()
    if "direct" in t or "per heden" in t or "onmiddellijk" in t:
        return "now"
    d = None
    m = DATE_NUM_RE.search(t)
    if m:
        try:
            d = datetime(int(m.group(3)), int(m.group(2)), int(m.group(1))).date()
        except ValueError:
            d = None
    else:
        m = DATE_TXT_RE.search(t)
        if m:
            month = MONTHS.get(m.group(2)[:3].lower())
            try:
                d = datetime(int(m.group(3)), month, int(m.group(1))).date() if month else None
            except ValueError:
                d = None
    if d is None:
        return None
    return "now" if d <= today else d


def clean_h1_address(h1s):
    """The street address from the page heading, or None.
    'Te huur: Batteryparkstraat 3' -> 'Batteryparkstraat 3'
    'Feike de Boerlaan 58 1019 MN, Amsterdam' -> 'Feike de Boerlaan 58'
    'Quellijnstraat 25 -E, Amsterdam' -> 'Quellijnstraat 25-E'"""
    for h in h1s:
        if not h or "cookie" in h.lower() or len(h) > 70:
            continue
        if not re.search(r"[A-Za-z]{3,}.*\d", h):
            continue
        s = re.sub(r"^\s*te huur\s*:?\s*", "", h, flags=re.I)
        s = re.sub(r"\b\d{4}\s?[A-Z]{2}\b", "", s)            # postcode
        s = re.sub(r"\s*,?\s*(" + "|".join(sorted(set(CITY_SLUGS.values()), key=len, reverse=True))
                   + r")\s*$", "", s, flags=re.I)            # trailing city
        s = re.sub(r"\s+-\s*", "-", s)                        # '25 -E' -> '25-E'
        s = re.sub(r"\s*,\s*$", "", s)
        s = " ".join(s.split())
        if re.search(r"\d", s):
            return s
    return None


def parse_detail(html, today=None):
    """Everything useful on a listing's own page, as a dict. Missing items are
    simply left out - a partial answer still beats the card alone."""
    today = today or datetime.now(timezone.utc).date()
    lines, h1s = page_lines(html)
    out = {}

    for i, raw in enumerate(lines):
        was_bullet = bool(BULLET.match(raw))
        l = BULLET.sub("", raw).strip()
        if not l or len(l) > 160:
            continue

        if "area" not in out:
            m = AREA_LABEL.match(l)
            if m:
                n = NUM_RE.search(_value_after(lines, i, m.group(1)))
                if n and 10 <= int(n.group(1)) <= 400:
                    out["area"] = int(n.group(1))

        if "rooms" not in out:
            m = ROOMS_LABEL.match(l)
            if m:
                n = NUM_RE.search(_value_after(lines, i, m.group(1)))
                if n and 1 <= int(n.group(1)) <= 12:
                    out["rooms"] = int(n.group(1))

        if "service" not in out:
            m = SERVICE_LABEL.match(l)
            if m:
                rest = m.group(1) if "€" in m.group(1) else _value_after(lines, i, "", 30)
                v = _euro(rest)
                if v is not None and 0 <= v <= 600:
                    out["service"] = v

        if "available" not in out:
            m = AVAIL_LABEL.match(l)
            if m:
                d = _date(_value_after(lines, i, m.group(1), 30), today)
                if d:
                    out["available"] = d
            elif was_bullet and re.search(r"direct beschikbaar|(beschikbaar|oplevering) (per|vanaf)", l, re.I):
                d = _date(l, today)
                if d:
                    out["available"] = d

        if "wws" not in out:
            m = WWS_LABEL.match(l)
            if m:
                n = NUM_RE.search(_value_after(lines, i, m.group(1), 20))
                if n and 40 <= int(n.group(1)) <= 400:
                    out["wws"] = int(n.group(1))

    # Unlabelled fallbacks, used only when no label was found: the summary
    # strip near the top ("75 m2", "3 kamers"). First hit only.
    if "area" not in out:
        for l in lines:
            m = AREA_ALONE.match(l)
            if m and 10 <= int(m.group(1)) <= 400:
                out["area"] = int(m.group(1))
                break
    if "rooms" not in out:
        for l in lines:
            m = ROOMS_ALONE.match(l)
            if m and 1 <= int(m.group(1)) <= 12:
                out["rooms"] = int(m.group(1))
                break

    street = clean_h1_address(h1s)
    if street:
        out["street"] = street
    return out


def enrich(info, url, fetcher):
    """Open the listing's own page and fill in the gaps. Never raises."""
    try:
        html, err = fetcher(url)
        if not html:
            return "failed (%s)" % (err or "empty page")
        d = parse_detail(html)
    except Exception as e:
        return "failed (%s)" % str(e)[:80]

    got = []
    # The listing page is the better source for size and rooms: the overview
    # cards sometimes mix in a neighbouring card's numbers.
    for key in ("area", "rooms"):
        if d.get(key):
            info[key] = d[key]
            got.append(key)
    for key in ("service", "available", "wws"):
        if key in d:
            info[key] = d[key]
            got.append(key)
    if d.get("street"):
        city = info.get("city") or "Amsterdam"
        info["address"] = "%s, %s" % (d["street"], city)
        got.append("address")
    return ", ".join(got) if got else "nothing new"


def fetch(url):
    """Plain download. Fast, but returns an empty shell for sites that build
    their listings in the browser with JavaScript."""
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 200:
                # If the server doesn't declare a charset, requests falls back to
                # latin-1 and mangles every euro sign. Sniff it instead.
                if "charset" not in r.headers.get("content-type", "").lower():
                    r.encoding = r.apparent_encoding or "utf-8"
                return r.text, None
            last = "HTTP %s" % r.status_code
        except Exception as e:
            last = str(e)[:120]
        time.sleep(2 + attempt * 3)
    return None, last


class Browser:
    """A real headless browser, opened once per run and shared by every site
    that needs one. Housing corporations increasingly ship an empty page plus
    JavaScript that fetches the listings afterwards - mijndak, de Alliantie and
    Vesteda all do. Only a browser sees those listings at all."""

    def __init__(self):
        self._pw = None
        self._browser = None
        self.error = None

    def start(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.error = "playwright not installed (pip install playwright)"
            return False
        try:
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(args=["--no-sandbox"])
            return True
        except Exception as e:
            self.error = "could not start browser: %s" % str(e)[:120]
            return False

    def fetch(self, url):
        if self._browser is None:
            return None, self.error or "browser not started"
        page = None
        try:
            page = self._browser.new_page(
                user_agent=HEADERS["User-Agent"],
                locale="nl-NL",
                viewport={"width": 1400, "height": 1000},
            )
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            try:
                page.wait_for_load_state("networkidle", timeout=20000)
            except Exception:
                pass          # some pages poll forever and never go idle
            page.wait_for_timeout(2500)   # grace for the last render
            return page.content(), None
        except Exception as e:
            return None, str(e)[:120]
        finally:
            if page is not None:
                try:
                    page.close()
                except Exception:
                    pass

    def stop(self):
        for obj, meth in ((self._browser, "close"), (self._pw, "stop")):
            if obj is not None:
                try:
                    getattr(obj, meth)()
                except Exception:
                    pass


def diagnose_links(soup, base_url, limit=12):
    """When a pattern matches nothing, show what the page DOES link to, so the
    pattern can be corrected from the run log instead of by guesswork."""
    counts = {}
    for a in soup.find_all("a", href=True):
        path = urlparse(urljoin(base_url, a["href"])).path
        segs = [s for s in path.split("/") if s][:2]
        if not segs:
            continue
        key = "/" + "/".join(segs) + "/"
        counts[key] = counts.get(key, 0) + 1
    top = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
    return ["%s  (%d links)" % (k, v) for k, v in top]


def page_url(row, n):
    """Page 1 is the plain url. Later pages use page_template if the site gives
    one (some sites paginate as /woningen/2, others as ?page=2)."""
    base = row["url"].strip()
    if n <= 1:
        return base
    template = (row.get("page_template") or "").strip()
    if template:
        return template.replace("{n}", str(n))
    sep = "&" if "?" in base else "?"
    return "%s%spage=%d" % (base, sep, n)


def scan_site(row, fetcher):
    """Return (dict of url -> info, error_or_None, hints)."""
    patterns = [x.strip() for x in (row.get("link_pattern") or "/").split("|") if x.strip()]
    try:
        pages = max(1, int(row.get("pages") or 1))
    except ValueError:
        pages = 1

    found = {}
    error = None
    hints = []

    for n in range(1, pages + 1):
        url = page_url(row, n)
        html, err = fetcher(url)
        if html is None:
            if n == 1:
                error = err
            break

        soup = BeautifulSoup(html, "html.parser")
        if n == 1:
            hints = diagnose_links(soup, url)
        hits = 0

        for a in soup.find_all("a", href=True):
            absolute = urljoin(url, a["href"])
            path = urlparse(absolute).path
            if not any(path.startswith(pat[1:]) if pat.startswith("^") else pat in path
                       for pat in patterns):
                continue

            # Climb out from the link only as far as needed to find the price
            # for THIS listing. Climbing too far grabs the whole page and every
            # listing ends up sharing the first price on it.
            text = " ".join(a.get_text(" ", strip=True).split())
            context = text
            node = a
            for _ in range(5):
                node = node.parent
                if node is None:
                    break
                t = " ".join(node.get_text(" ", strip=True).split())
                if len(t) > 500:
                    break
                context = t
                if PRICE_RE.search(t):
                    break

            found[absolute] = {
                "address": address_from_url(absolute) or text[:70] or "?",
                "city": city_from_url(absolute),
                "price": parse_price(context),
                "area": parse_area(context),
                "rooms": parse_rooms(context),
                "status": listing_status(context),
            }
            hits += 1

        log("    page %d: %d matching links (%d total so far)" % (n, hits, len(found)))
        if hits == 0 and n > 1:
            break
        if n < pages:
            time.sleep(1.5)

    return found, error, hints


def in_budget(price, lo, hi):
    if price is None:
        return True  # no price found - alert anyway, better than missing it
    if lo and price < lo:
        return False
    if hi and price > hi:
        return False
    return True


# Regulated middenhuur (Wet betaalbare huur). The legal test is the WWS points
# score: up to and including 186 points the rent is capped. From 1 January
# 2027 a starting rent inside the middenhuur price band also counts, whatever
# the points. The euro limits rise every 1 January - add a line here each year
# (figures from volkshuisvestingnederland.nl / aedes.nl).
WWS_MIDDENHUUR_MAX = 186
MIDDENHUUR_CAPS = [            # (from date, top of the middenhuur band)
    ("2026-01-01", 1228),      # €1.228,07
    ("2027-01-01", 1263),      # €1.263,32
]


def middenhuur_cap(today=None):
    today = (today or datetime.now(timezone.utc).date()).isoformat()
    cap = MIDDENHUUR_CAPS[0][1]
    for start, value in MIDDENHUUR_CAPS:
        if today >= start:
            cap = value
    return cap


def regulation_line(price, wws):
    """One line on whether the rent is legally capped, or None if unknown."""
    if wws is not None and wws <= WWS_MIDDENHUUR_MAX:
        return "🔒 rent-capped (%d WWS points)" % wws
    if price and price <= middenhuur_cap():
        return "🔒 rent-capped (middenhuur price)" + (" · %d WWS points" % wws if wws else "")
    if wws is not None:
        return "🔓 free sector (%d WWS points)" % wws
    return None

# Reference point: the current rent per m² of the home being left. Anything
# worse than this is not an upgrade, whatever the headline rent says.
YOUR_PPM = 29.28

# Percentiles from 69 real Amsterdam listings the scanner itself has found,
# all inside the €933-1460 band. Not invented - measured.
GRADES = [
    (18.00, "🔥", "exceptional - top 10% of anything seen"),
    (22.50, "🟢", "very good - top 25%"),
    (26.00, "🟡", "decent - better than half"),
    (YOUR_PPM, "🟠", "mediocre, but still beats your flat"),
    (float("inf"), "🔴", "worse value per m² than where you live now"),
]


def grade(price, area):
    """(€/m², emoji, words) or None when we don't know the size."""
    if not price or not area:
        return None
    ppm = price / area
    for ceiling, icon, words in GRADES:
        if ppm < ceiling:
            return ppm, icon, words
    return ppm, "🔴", "worse value per m² than where you live now"


# Niko's dream complex: B'mine on Bercylaan (Overhoeks). A new flat there jumps
# the queue and gets a loud header, because its mid-rent flats go by lottery
# within a few days.
def is_dream(url):
    u = url.lower()
    return "1031kp" in u and "bercylaan" in u and "parkeerplaats" not in u


def format_alert(site, url, info):
    address = info["address"] or "?"
    street, _, city = address.partition(",")
    head = "<b>%s</b>%s" % (street.strip(), (" · " + city.strip()) if city.strip() else "")

    bits = []
    if info["price"]:
        price = "€%s" % format(info["price"], ",d").replace(",", ".")
        if info.get("service"):
            price += " + €%.0f service" % info["service"]
        bits.append(price)
    if info["area"]:
        bits.append("%d m²" % info["area"])
    if info["rooms"]:
        bits.append("%d room%s" % (info["rooms"], "" if info["rooms"] == 1 else "s"))
    lines = [head, " · ".join(bits) if bits else "details on the page"]

    g = grade(info["price"], info["area"])
    if g:
        lines.append("%s €%.0f/m² — %s" % (g[1], g[0], g[2]))
    if info.get("km") is not None:
        lines.append("📍 %.1f km from Centraal" % info["km"])
    avail = info.get("available")
    if avail == "now":
        lines.append("📅 available now")
    elif avail:
        lines.append("📅 available from %d %s %d"
                     % (avail.day, avail.strftime("%b"), avail.year))
    reg = regulation_line(info["price"], info.get("wws"))
    if reg:
        lines.append(reg)
    if info["status"] == "under_offer":
        lines.append("<i>already under offer - waiting list only</i>")

    if is_dream(url):
        lines.insert(0, "🚨🚨 <b>B'MINE - YOUR DREAM COMPLEX</b> 🚨🚨\n"
                        "<b>Lottery: send the viewing request today.</b>")
    lines.append("<i>%s</i>" % site)
    return "\n".join(lines) + "\n\n" + url


# Aggregators (Huurwoningen.nl) re-show flats the scanner already reads from
# the agencies themselves. The same flat then comes in twice under different
# links. Aggregators hide house numbers, so match on street + rent + m².
REPEAT_WINDOW_DAYS = 30


def repeat_key(info):
    if not (info.get("price") and info.get("area")):
        return None
    street = (info.get("address") or "").partition(",")[0].lower()
    words = [w for w in street.split() if not any(c.isdigit() for c in w)]
    if not words:
        return None
    return "%s|%d|%d" % (" ".join(words), info["price"], info["area"])


def drop_repeats(alerts, seen):
    """Skip a flat already announced in the last 30 days by another source,
    or the exact same link announced before by any row."""
    today = datetime.now(timezone.utc).date().isoformat()
    cutoff = (datetime.now(timezone.utc) - timedelta(days=REPEAT_WINDOW_DAYS)).date().isoformat()
    urls = {u: d for u, d in seen.get("_alerted", {}).items() if d >= cutoff}
    keys = {k: v for k, v in seen.get("_alert_keys", {}).items() if v[:10] >= cutoff}
    kept = []
    for name, url, info in alerts:
        k = repeat_key(info)
        if url in urls:
            log("  repeat (same link): %s" % (info.get("address") or url))
            continue
        if k and k in keys and keys[k].split("|", 1)[1] != name:
            log("  repeat of a %s alert: %s" % (keys[k].split("|", 1)[1], info.get("address") or url))
            continue
        kept.append((name, url, info))
        urls[url] = today
        if k:
            keys.setdefault(k, "%s|%s" % (today, name))
    seen["_alerted"] = urls
    seen["_alert_keys"] = keys
    return kept


def load_seen():
    """Returns {site: {url: iso_date_first_seen}}.

    Older versions stored a plain list per site; read those too.
    """
    if not os.path.exists(SEEN_FILE):
        return {}
    try:
        with open(SEEN_FILE) as f:
            raw = json.load(f)
    except Exception:
        return {}

    today = datetime.now(timezone.utc).date().isoformat()
    out = {}
    for site, entry in (raw or {}).items():
        if isinstance(entry, dict):
            out[site] = entry
        elif isinstance(entry, list):
            out[site] = {u: today for u in entry}
    return out


def prune(entries):
    """Drop anything we haven't seen in ages, so the file can't grow forever."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=FORGET_AFTER_DAYS)).date().isoformat()
    return {u: d for u, d in entries.items() if d >= cutoff}


def main():
    if "--test" in sys.argv:
        ok = send_telegram("Housing scanner test - if you can read this, alerts work.")
        log("Test message sent." if ok else "Test message FAILED.")
        return 0 if ok else 1

    if not os.path.exists(WATCHLIST):
        log("No watchlist.csv found next to scanner.py")
        return 1

    seen = load_seen()
    today = datetime.now(timezone.utc).date().isoformat()

    with open(WATCHLIST, newline="", encoding="utf-8") as f:
        rows = [r for r in csv.DictReader(f)
                if (r.get("active") or "").strip().lower() in ("yes", "y", "true", "1")]

    def needs_browser(r):
        return (r.get("render") or "").strip().lower() in ("yes", "y", "true", "1", "js")

    browser = None
    if any(needs_browser(r) for r in rows):
        browser = Browser()
        if browser.start():
            log("Headless browser started for JavaScript sites.\n")
        else:
            log("[!] %s - JavaScript sites will be skipped this run.\n" % browser.error)

    log("Scanning %d site(s)\n" % len(rows))

    alerts = []
    problems = []
    fetchers = {}

    try:
      for row in rows:
        name = (row.get("name") or "?").strip()
        js = needs_browser(row)
        log("  %s%s" % (name, "  [browser]" if js else ""))

        if js:
            if browser is None or browser._browser is None:
                problems.append("%s - needs a browser and none is available" % name)
                log("    [!] no browser available, skipped")
                continue
            fetcher = browser.fetch
        else:
            fetcher = fetch
        fetchers[name] = fetcher

        found, error, hints = scan_site(row, fetcher)

        if error:
            problems.append("%s - %s" % (name, error))
            log("    [!] %s" % error)
            continue
        if not found:
            problems.append("%s - page loaded but 0 listings matched the pattern" % name)
            log("    [!] 0 matches - the link_pattern is wrong. This page links to:")
            for h in hints:
                log("        " + h)
            if not hints:
                log("        (no links at all - the page may need a browser: set render=yes)")
            continue

        try:
            lo = int(row.get("min_price") or 0)
        except ValueError:
            lo = 0
        try:
            hi = int(row.get("max_price") or 0)
        except ValueError:
            hi = 0

        first_time = name not in seen
        known = seen.get(name, {})
        new_urls = [u for u in sorted(found) if u not in known]

        want_city = (row.get("city") or "").strip().lower()

        skipped_gone = skipped_city = 0
        if first_time:
            log("    first scan of this site - recording only, no alerts")
        else:
            for url in new_urls:
                info = found[url]
                if info["status"] == "gone":
                    skipped_gone += 1
                    continue
                # A second, independent guard on location. The link_pattern is
                # easy to get slightly wrong - Vesteda's /nl/huurwoningen- also
                # matches Enschede and Breda - so the city is checked again
                # here, from the listing itself. Unknown city still alerts:
                # better a stray than a miss.
                if want_city and info.get("city") and info["city"].lower() != want_city:
                    skipped_city += 1
                    continue
                if in_budget(info["price"], lo, hi):
                    alerts.append((name, url, info))

        # Remember everything we have EVER seen here, not just what is on the
        # page right now. Sites reshuffle their pagination constantly, so a
        # listing can drop out of view and come back - and if we forgot it in
        # between, it gets re-announced as new. That is what caused the
        # duplicate alerts.
        merged = dict(known)
        for url, info in found.items():
            if info["status"] == "gone":
                # Already let: forget it. Project sites (MIX, Dear North,
                # Codomo) keep the same page per flat and flip it back to
                # available when it is re-let - that must count as new.
                merged.pop(url, None)
            else:
                merged.setdefault(url, today)
        seen[name] = prune(merged)

        log("    %d on page, %d never seen before, %d already let, %d wrong city, %d alerting"
            % (len(found), len(new_urls), skipped_gone, skipped_city,
               len([a for a in alerts if a[0] == name])))

      # Two watchlist rows can cover the same listing (the Cruquius row and
      # the general Van der Linden row). One alert per listing is enough.
      unique = {}
      for a in alerts:
          unique.setdefault(a[1], a)
      alerts = list(unique.values())

      # Open each new listing's own page for the details the cards leave out.
      # Done while the browser is still running, because the JavaScript sites
      # need it for their listing pages too.
      if alerts:
          log("\nReading the listing pages...")
      for n, (name, url, info) in enumerate(alerts):
          if n >= MAX_DETAIL_FETCHES:
              log("  (stopping at %d listing pages this run)" % MAX_DETAIL_FETCHES)
              break
          result = enrich(info, url, fetchers.get(name, fetch))
          log("  %s: %s" % (info.get("address") or url, result))
          time.sleep(1)
    finally:
        if browser is not None:
            browser.stop()

    alerts = drop_repeats(alerts, seen)

    with open(SEEN_FILE, "w") as f:
        json.dump(seen, f, indent=1, sort_keys=True)

    log("\n%d new listing(s) worth telling you about." % len(alerts))

    # Best value per m² first - if a run is capped, the good ones still arrive.
    # B'mine first, then best value per m² - if a run is capped, the good ones still arrive.
    alerts.sort(key=lambda a: (0 if is_dream(a[1]) else 1,
                               (a[2]["price"] / a[2]["area"]) if (a[2]["price"] and a[2]["area"]) else 99))
    to_send = alerts[:MAX_ALERTS_PER_RUN]
    if to_send:
        log("\nLooking up distances from Centraal...")
        for _, _, info in to_send:
            pos = geocode(info["address"])
            info["km"] = km_apart(CENTRAAL, pos) if pos else None
        got = len([1 for _, _, i in to_send if i.get("km") is not None])
        log("  %d of %d located" % (got, len(to_send)))

    for name, url, info in to_send:
        send_telegram(format_alert(name, url, info))
        time.sleep(1)
    if len(alerts) > MAX_ALERTS_PER_RUN:
        send_telegram("...and %d more. Check the sites directly."
                      % (len(alerts) - MAX_ALERTS_PER_RUN))

    if problems:
        log("\nProblems:")
        for p in problems:
            log("  - " + p)

    return 0


if __name__ == "__main__":
    sys.exit(main())
