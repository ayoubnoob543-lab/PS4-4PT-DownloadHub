#!/usr/bin/env python3
"""Build a complete mirror index from publicly exposed SuperPSX links.

Follows ordinary HTTP redirects and publicly exposed HTML links/buttons for a
small number of hops. It never submits forms, executes page JavaScript, solves
CAPTCHAs, logs in, defeats anti-bot controls, or downloads package payloads.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import threading
import time
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "catalog/ps4-games/superpsx-full-catalog-links.json"
MIRROR_INDEX = ROOT / "catalog/ps4-games/superpsx-mirror-index.json"
APP_REPO = ROOT / "catalog/ps4-games/superpsx-repo/repo.yml"
MOCHA_TEXT = ROOT / "catalog/ps4-games/mocha-share-links.txt"
MOCHA_CATALOG = ROOT / "catalog/ps4-games/mocha-catalog.tsv"
VISIBLE_CATALOG = ROOT / "catalog/ps4-games/superpsx-visible-links.tsv"
MOCHA_SUPPLEMENTAL = ROOT / "catalog/ps4-games/mocha-supplemental-links.tsv"
LIST_URL = "https://raw.githubusercontent.com/tutw/SuperPSX-PS4-GameList/main/ps4_games_list.json"
USER_AGENT = "Mozilla/5.0 (compatible; PS4CatalogResearch/2.0)"
TIMEOUT = (8, 18)
MAX_PAGE_BYTES = 1024 * 1024
MAX_HOPS = 4
MAX_BRANCHES = 128

HOST_PRIORITY = (
    ("mocha.my", 0, "mocha"),
    ("filecrypt.cc", 1, "filecrypt"),
    ("vikingfile.com", 2, "vikingfile"),
    ("1fichier.com", 3, "1fichier"),
    ("onefile", 4, "onefile"),
    ("filekeeper", 5, "filekeeper"),
    ("buzzheavier", 6, "buzzheavier"),
    ("akirabox", 7, "akirabox"),
)
IGNORED_HOSTS = {
    "facebook.com", "twitter.com", "x.com", "instagram.com",
    "youtube.com", "t.me", "telegram.me", "pinterest.com", "wa.me",
}
NEXT_WORDS = (
    "download", "descargar", "continue", "continuar", "mirror",
    "get link", "get file", "download file", "go to", "proceed",
    "descarga", "enlace", "link", "click here", "here", "ir",
)
INTERSTITIAL_HOSTS = (
    "filecrypt.cc", "bit.ly", "tinyurl.com", "t.co", "cutt.ly",
    "linkvertise.com", "ouo.io", "adf.ly", "anotepad.com",
)
FILE_EXTENSIONS = (".pkg", ".zip", ".rar", ".7z", ".iso")

# Curated popularity order for the 100-game smoke test. Matching is against the
# published game-list names; unmatched titles are skipped rather than replaced
# with arbitrary alphabetical entries.
POPULAR_TITLES = [
    "Grand Theft Auto V",
    "Marvel's Spider-Man",
    "God of War",
    "Horizon Zero Dawn",
    "Uncharted 4: A Thief's End",
    "The Last of Us Remastered",
    "Minecraft: PlayStation 4 Edition",
    "Call of Duty: Black Ops III",
    "Call of Duty: WWII",
    "Gran Turismo Sport",
    "The Witcher 3: Wild Hunt",
    "The Last of Us Part II",
    "Uncharted: The Nathan Drake Collection",
    "Ghost of Tsushima",
    "Bloodborne",
    "Call of Duty: Infinite Warfare",
    "Star Wars Battlefront",
    "Days Gone",
    "Ratchet & Clank",
    "Tekken 7",
    "Naruto Shippuden: Ultimate Ninja Storm 4",
    "Call of Duty: Advanced Warfare",
    "inFAMOUS Second Son",
    "God of War III Remastered",
    "Detroit: Become Human",
    "LittleBigPlanet 3",
    "Uncharted: The Lost Legacy",
    "Final Fantasy VII Remake",
    "Driveclub",
    "Dragon Ball Xenoverse 2",
    "Death Stranding",
    "Dragon Ball FighterZ",
    "Until Dawn",
    "Monster Hunter: World",
    "Dark Souls III",
    "Jump Force",
    "Cyberpunk 2077",
    "Metal Gear Solid V: The Phantom Pain",
    "Dragon Ball Z: Kakarot",
    "FIFA 17",
    "Elden Ring",
    "Nioh",
    "NieR: Automata",
    "Final Fantasy XV",
    "Dragon Ball: Xenoverse",
    "Crash Bandicoot N. Sane Trilogy",
    "FIFA 18",
    "Persona 5 Royal",
    "Naruto to Boruto: Shinobi Striker",
    "Killzone: Shadow Fall",
    "Red Dead Redemption 2",
    "Assassin's Creed Odyssey",
    "Assassin's Creed Origins",
    "Far Cry 5",
    "Far Cry 6",
    "Resident Evil 2",
    "Resident Evil 3",
    "Resident Evil 7: Biohazard",
    "Resident Evil Village",
    "Mortal Kombat 11",
    "Mortal Kombat X",
    "FIFA 19",
    "FIFA 20",
    "FIFA 21",
    "FIFA 22",
    "EA Sports FC 24",
    "NBA 2K20",
    "NBA 2K21",
    "PES 2021",
    "eFootball PES 2020",
    "Battlefield 1",
    "Battlefield V",
    "Battlefield 4",
    "Apex Legends",
    "Fortnite",
    "Rocket League",
    "Overwatch",
    "Rainbow Six Siege",
    "The Crew 2",
    "Need for Speed Heat",
    "Need for Speed Payback",
    "F1 2020",
    "F1 2021",
    "Sekiro: Shadows Die Twice",
    "Dark Souls Remastered",
    "Dark Souls II: Scholar of the First Sin",
    "Demon's Souls",
    "Hogwarts Legacy",
    "Stray",
    "It Takes Two",
    "A Way Out",
    "Red Dead Redemption",
    "Watch Dogs 2",
    "Watch Dogs Legion",
    "Marvel's Guardians of the Galaxy",
    "Shadow of the Tomb Raider",
    "Rise of the Tomb Raider",
    "Tomb Raider: Definitive Edition",
    "The Elder Scrolls V: Skyrim Special Edition",
    "Fallout 4"
]


def session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT})
    s.max_redirects = 10
    return s


# One persistent headless Chromium instance per worker thread. This reads the
# rendered DOM after page JavaScript has populated it, like browser Inspect.
_browser_local = threading.local()


def fetch_rendered_page(url):
    if os.getenv("SUPERPSX_BROWSER") != "1":
        response = session().get(url, timeout=TIMEOUT, allow_redirects=True)
        response.raise_for_status()
        return response.text, response.url

    from playwright.sync_api import sync_playwright
    state = getattr(_browser_local, "state", None)
    if state is None:
        playwright = sync_playwright().start()
        browser = playwright.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1365, "height": 900},
        )
        page = context.new_page()
        page.set_default_navigation_timeout(30000)
        _browser_local.state = (playwright, browser, context, page)
    _, _, _, page = _browser_local.state
    response = page.goto(url, wait_until="domcontentloaded")
    if response is not None and response.status >= 400:
        raise requests.HTTPError("HTTP {}".format(response.status), request=None, response=None)
    # Allow client-side widgets and lazy-rendered mirror blocks to populate.
    try:
        page.wait_for_load_state("networkidle", timeout=2500)
    except Exception:
        pass
    page.wait_for_timeout(500)
    return page.content(), page.url


def host_info(host):
    host = (host or "").lower().removeprefix("www.")
    for marker, priority, family in HOST_PRIORITY:
        if marker in host:
            return priority, family
    return 50, host or "unknown"


def kind(label):
    """Classify a visible package link using explicit update/DLC vocabulary."""
    x = re.sub(r"[_./-]+", " ", (label or "").casefold())
    update_patterns = (
        r"\b(updates?|patch(?:es)?|actualizaci[oó]n|actualizacion|parches?|parche)\b",
        r"\b(game\s+update|title\s+update|actualizaci[oó]n\s+del\s+juego)\b",
    )
    dlc_patterns = (
        r"\b(dlc|add[\s-]?on|addon|expansion|expansión)\b",
        r"\b(season\s+pass|character\s+pass|expansion\s+pass|story\s+pack|map\s+pack|content\s+pack)\b",
        r"\b(bonus\s+content|additional\s+content|contenido\s+adicional|contenido\s+descargable|paquete\s+de\s+contenido)\b",
    )
    if any(re.search(pattern, x) for pattern in update_patterns):
        return "update"
    if any(re.search(pattern, x) for pattern in dlc_patterns):
        return "dlc"
    return "game"


def link_context(node, root, page_url):
    """Collect the link's local section and its CUSA/version header."""
    label = node.get_text(" ", strip=True)
    block = label
    for parent in node.find_parents(["li", "tr", "p", "section", "div"]):
        candidate = parent.get_text(" ", strip=True)
        if candidate and len(candidate) <= 700:
            block = candidate
            break

    previous = node.find_previous(["h1", "h2", "h3", "h4", "h5", "h6", "strong", "b"])
    heading = previous.get_text(" ", strip=True) if previous else ""

    # SuperPSX version cards expose CUSA and region in this dedicated header.
    version_head = ""
    for parent in node.parents:
        if getattr(parent, "name", None) in ("section", "article", "div", "li"):
            candidate = parent.select_one(".spsx-ver-head .spsx-ver-t")
            if candidate:
                version_head = candidate.get_text(" ", strip=True)
                break
    if not version_head:
        candidate = node.find_previous(class_="spsx-ver-t")
        if candidate:
            version_head = candidate.get_text(" ", strip=True)

    attrs = " ".join(str(node.get(key, "")) for key in ("aria-label", "title", "data-title", "data-label"))
    href = urljoin(page_url, (node.get("href") or node.get("data-href") or node.get("data-url") or "").strip())
    context = " ".join(part for part in (label, block, heading, version_head, attrs, urlparse(href).path) if part)
    return context[:1200], block or label, heading, version_head


def cusa_from_text(value):
    match = re.search(r"\\b(CUSA\\d{5})\\b", value or "", re.I)
    return match.group(1).upper() if match else None


def page_image(soup, page_url):
    """Return the page's own declared cover/featured image, without guessing."""
    for selector, attr in (
        ('meta[property="og:image"]', "content"),
        ('meta[name="twitter:image"]', "content"),
        ('link[rel="image_src"]', "href"),
    ):
        node = soup.select_one(selector)
        value = (node.get(attr) or "").strip() if node else ""
        if value:
            return urljoin(page_url, value)
    for selector in (".post-thumbnail img", ".featured-image img", "article img", "main img"):
        node = soup.select_one(selector)
        value = ((node.get("data-src") or node.get("src") or "").strip() if node else "")
        if value and not value.startswith("data:"):
            return urljoin(page_url, value)
    return None


def normalize_title(value):
    return re.sub(r"[^a-z0-9]+", "", (value or "").casefold())


def page_metadata(soup):
    data = {"region": None, "size": None, "version": None, "firmware": None, "cusa": None}
    for header in soup.select(".spsx-ver-head .spsx-ver-t"):
        value = header.get_text(" ", strip=True)
        match = re.search(r"\\b(CUSA\\d{5})\\b", value, re.I)
        if match:
            data["cusa"] = match.group(1).upper()
        if "region" not in data or not data["region"]:
            region = re.search(r"[-–]\\s*([A-Z]{2,3})\\b", value)
            if region:
                data["region"] = region.group(1)
    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = tr.find_all(["td", "th"])
            if len(cells) < 2:
                continue
            key = cells[0].get_text(" ", strip=True).casefold()
            value = cells[1].get_text(" ", strip=True)
            if "region" in key: data["region"] = value
            elif "size" in key or "tamaño" in key: data["size"] = value
            elif "version" in key or "versión" in key: data["version"] = value
            elif "firmware" in key: data["firmware"] = value
            match = re.search(r"CUSA\d{5}", value, re.I)
            if match: data["cusa"] = match.group(0).upper()
    return data


def dll_url(game_url, soup):
    for anchor in soup.find_all("a", href=True):
        href = urljoin(game_url, anchor["href"].strip())
        label = anchor.get_text(" ", strip=True).casefold()
        img = anchor.find("img")
        imgsrc = (img.get("src") or "").casefold() if img else ""
        if "dll-" in urlparse(href).path.casefold() or "download-button" in imgsrc or "download" in label:
            if (urlparse(href).hostname or "").casefold().endswith("superpsx.com"):
                return href
    return None


def visible_targets(root, base_url):
    attrs = ("href", "data-href", "data-url", "data-link", "data-download", "data-redirect")
    for node in root.find_all(["a", "button", "div", "span"], recursive=True):
        for attr in attrs:
            raw = (node.get(attr) or "").strip()
            if not raw or raw.lower().startswith(("javascript:", "mailto:", "tel:", "#")):
                continue
            yield node, urljoin(base_url, raw), attr


def is_mocha_share_url(url):
    """Recognize a Mocha share page without treating it as a raw file URL."""
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return (host == "mocha.my" or host.endswith(".mocha.my")) and parsed.path.rstrip("/").startswith("/share/")


def is_ignored(url):
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    return (
        parsed.scheme not in ("http", "https")
        or not host
        or host in IGNORED_HOSTS
        or host == "superpsx.com"
        or host.endswith(".superpsx.com")
        or any(token in host for token in ("doubleclick.", "googlesyndication.", "google-analytics."))
    )


def page_next_links(html, page_url):
    soup = BeautifulSoup(html, "html.parser")
    candidates, seen = [], set()
    page_host = (urlparse(page_url).hostname or "").lower()
    is_container = any(marker in page_host for marker in INTERSTITIAL_HOSTS)
    for node, href, attr in visible_targets(soup, page_url):
        if is_ignored(href) or href in seen:
            continue
        label = node.get_text(" ", strip=True).casefold()
        aria = (node.get("aria-label") or "").casefold()
        title = (node.get("title") or "").casefold()
        hint = " ".join((label, aria, title))
        # Link-container pages such as Filecrypt commonly expose the mirror
        # as an unlabeled anchor. Follow those public anchors, but never forms.
        href_path = urlparse(href).path.casefold()
        same_host = (
            urlparse(href).hostname == urlparse(page_url).hostname
            and (
                any(word in hint for word in NEXT_WORDS)
                or any(token in href_path for token in ("/download", "/get/", "/file/", "/d/"))
            )
        )
        if not same_host and not is_container and not any(word in hint for word in NEXT_WORDS):
            continue
        seen.add(href)
        candidates.append({"url": href, "label": label[:180], "attribute": attr})
    # Prioritize the known mirror hosts while preserving every candidate.
    candidates.sort(key=lambda x: host_info(urlparse(x["url"]).hostname)[0])
    return candidates[:MAX_BRANCHES]


def read_limited(response):
    chunks, total = [], 0
    for chunk in response.iter_content(chunk_size=65536):
        if not chunk:
            continue
        chunks.append(chunk)
        total += len(chunk)
        if total >= MAX_PAGE_BYTES:
            break
    return b"".join(chunks)[:MAX_PAGE_BYTES]


def looks_like_file(url, headers):
    path = unquote(urlparse(url).path).lower()
    disposition = (headers.get("Content-Disposition") or "").lower()
    content_type = (headers.get("Content-Type") or "").lower()
    return (
        path.endswith(FILE_EXTENSIONS)
        or any(ext in disposition for ext in FILE_EXTENSIONS)
        or ("application/octet-stream" in content_type and "text/html" not in content_type)
    )


def resolve_public_link(start_url):
    """Resolve ordinary public links; preserve Mocha shares as share-page URLs.

    Mocha's published terms prohibit using share/API links as a bulk public
    hosting/CDN layer, so this scraper records the share URL but does not
    mint, scrape, or bulk-resolve underlying download tokens.
    """
    if is_mocha_share_url(start_url):
        parsed = urlparse(start_url)
        return [{
            "source_url": start_url,
            "resolved_url": start_url,
            "resolved_host": parsed.hostname or "",
            "resolved_host_family": "mocha",
            "resolved_mirror_priority": 0,
            "redirect_chain": [start_url],
            "is_direct_file": False,
            "resolution_hops": 0,
            "resolution_status": "share_link",
            "resolution_note": "Mocha share page preserved; not a raw direct-file URL.",
        }]
    queue = [(start_url, 0, [])]
    seen = set()
    results = []
    while queue and len(results) < MAX_BRANCHES:
        current, depth, chain = queue.pop(0)
        if current in seen or depth > MAX_HOPS or is_ignored(current):
            continue
        seen.add(current)
        try:
            with session().get(current, timeout=TIMEOUT, allow_redirects=True, stream=True) as response:
                response.raise_for_status()
                redirect_chain = [h.url for h in response.history] + [response.url]
                full_chain = chain + redirect_chain
                final_url = response.url
                headers = response.headers
                direct_file = looks_like_file(final_url, headers)
                content_type = (headers.get("Content-Type") or "").lower()
                result = {
                    "source_url": start_url,
                    "resolved_url": final_url,
                    "resolved_host": urlparse(final_url).hostname or "",
                    "resolved_host_family": host_info(urlparse(final_url).hostname)[1],
                    "resolved_mirror_priority": host_info(urlparse(final_url).hostname)[0],
                    "redirect_chain": full_chain,
                    "http_status": response.status_code,
                    "content_type": content_type,
                    "content_disposition": headers.get("Content-Disposition", ""),
                    "is_direct_file": direct_file,
                    "resolution_hops": depth + len(response.history),
                    "resolution_status": "direct_file" if direct_file else "landing_page",
                }
                if direct_file:
                    results.append(result)
                    continue
                if "text/html" not in content_type and content_type:
                    result["resolution_status"] = "non_html_response"
                    results.append(result)
                    continue
                body = read_limited(response)
                html = body.decode(response.encoding or "utf-8", errors="replace")
                next_links = page_next_links(html, final_url)
                if next_links and depth < MAX_HOPS:
                    for item in next_links:
                        queue.append((item["url"], depth + 1, full_chain + [item["url"]]))
                    result["resolution_status"] = "intermediate_page"
                    result["next_candidates"] = next_links
                else:
                    # CAPTCHA/login/JS-only pages are reported as unresolved,
                    # never bypassed or represented as a successful direct link.
                    result["resolution_status"] = "landing_page"
                results.append(result)
        except requests.RequestException as exc:
            results.append({
                "source_url": start_url, "resolved_url": current,
                "redirect_chain": chain + [current],
                "resolution_status": "request_failed",
                "resolution_error": str(exc)[:240],
                "is_direct_file": False,
            })
    # Deduplicate final URLs while keeping the most informative record.
    unique, output = set(), []
    for item in results:
        key = (item.get("resolved_url"), item.get("resolution_status"))
        if key not in unique:
            unique.add(key)
            output.append(item)
    return output


def extract_visible_links(soup, page_url, game, cover_url, meta, seen):
    roots = soup.select("article, main, .entry-content, .post-content, .td-post-content")
    root = max(roots, key=lambda node: len(node.find_all(["a", "button"], href=True))) if roots else soup.body or soup
    found = []
    # SuperPSX marks Mocha mirrors explicitly. Capture every matching anchor
    # from the whole document (not just the selected article container) and
    # preserve its href verbatim after resolving only relative URL syntax.
    # Do not request, redirect, or inspect the Mocha share page.
    for node in soup.select('a.spsx-host[href], a[data-host][href]'):
        raw_href = (node.get("href") or "").strip()
        href = urljoin(page_url, raw_href)
        if not raw_href or href in seen or is_ignored(href):
            continue
        seen.add(href)
        context, description, heading, version_head = link_context(node, soup, page_url)
        label = node.get_text(" ", strip=True)
        priority, family = host_info(urlparse(href).hostname)
        found.append({
            "title": game["name"], "game_page": game["url"],
            "cover_url": cover_url, "download_page": page_url,
            "type": kind(context), "type_context": context[:700],
            "section_heading": heading[:180], "version_header": version_head[:180],
            "cusa": cusa_from_text(version_head or context) or meta.get("cusa"),
            "description": description[:500] or label or "Visible host mirror",
            "link_label": label, "host": urlparse(href).hostname or "",
            "host_family": family, "mirror_priority": priority,
            "source_attribute": "href", "url": href, **meta,
            "status": "visible_page_link",
        })

    for node, href, source_attr in visible_targets(soup, page_url):
        if is_ignored(href) or href in seen:
            continue
        seen.add(href)
        context, description, heading, version_head = link_context(node, soup, page_url)
        label = node.get_text(" ", strip=True)
        priority, family = host_info(urlparse(href).hostname)
        found.append({
            "title": game["name"], "game_page": game["url"],
            "cover_url": cover_url, "download_page": page_url,
            "type": kind(context), "type_context": context[:700],
            "section_heading": heading[:180], "version_header": version_head[:180],
            "cusa": cusa_from_text(version_head or context) or meta.get("cusa"),
            "description": description[:500] or label or "Visible external link",
            "link_label": label, "host": urlparse(href).hostname or "",
            "host_family": family, "mirror_priority": priority,
            "source_attribute": source_attr, "url": href, **meta,
            "status": "visible_page_link",
        })
    return found


def extract_game_page(game):
    article_html, article_url = fetch_rendered_page(game["url"])
    soup = BeautifulSoup(article_html, "html.parser")
    cover_url = page_image(soup, article_url)
    found, seen = [], set()
    # Inspect the fully rendered article DOM, including anchors inserted by JS.
    found.extend(extract_visible_links(soup, article_url, game, cover_url, {}, seen))
    target = game["url"] if "/dll-" in urlparse(game["url"]).path else dll_url(game["url"], soup)
    if not target:
        if found:
            return found
        raise ValueError("download_page_not_found")
    dll_html, dll_url_final = fetch_rendered_page(target)
    dll_soup = BeautifulSoup(dll_html, "html.parser")
    meta = page_metadata(dll_soup)
    found.extend(extract_visible_links(
        dll_soup, dll_url_final, game,
        cover_url or page_image(dll_soup, dll_url_final), meta, seen
    ))
    return found


def write_visible_catalog(result):
    """Publish every visible host link, including DLC and CUSA metadata."""
    VISIBLE_CATALOG.parent.mkdir(parents=True, exist_ok=True)
    rows, seen = [], set()
    for item in result.get("links", []):
        url = (item.get("url") or "").strip()
        if not url or url in seen or is_ignored(url):
            continue
        seen.add(url)
        category = kind(" ".join((
            item.get("type_context", ""), item.get("section_heading", ""),
            item.get("version_header", ""), item.get("description", ""),
            item.get("link_label", ""), item.get("version", "") or "",
        )))
        rows.append((
            category, item.get("title", "").strip(), item.get("cusa") or "",
            item.get("region") or "", item.get("host_family") or "",
            item.get("link_label") or "", url,
        ))
    rows.sort(key=lambda row: (row[1].casefold(), row[0], row[4], row[6]))
    header = "type\\ttitle\\tcusa\\tregion\\thost\\tlabel\\turl\\n"
    VISIBLE_CATALOG.write_text(header + "".join("\\t".join(row) + "\\n" for row in rows), encoding="utf-8")
    counts = Counter(row[0] for row in rows)
    hosts = Counter(row[4] for row in rows)
    print("Visible catalog: {} links; types={}; hosts={}".format(len(rows), dict(counts), dict(hosts)), flush=True)
    return len(rows)


def write_mocha_text(result):
    """Write compatibility URL list plus a typed Mocha catalog."""
    MOCHA_TEXT.parent.mkdir(parents=True, exist_ok=True)
    rows, seen = [], set()
    for item in result.get("links", []):
        url = item.get("url", "")
        if not is_mocha_share_url(url) or url in seen:
            continue
        seen.add(url)
        title = item.get("title", "").strip()
        # Recompute from the richest captured context. The extraction stage's
        # default "game" label is provisional and must never suppress an
        # Update/DLC label discovered from section text or nearby siblings.
        category = kind(" ".join((
            item.get("type_context", ""),
            item.get("section_heading", ""),
            item.get("description", ""),
            item.get("link_label", ""),
            item.get("version", "") or "",
        )))
        rows.append((category, title, url))
    if MOCHA_SUPPLEMENTAL.exists():
        for raw_line in MOCHA_SUPPLEMENTAL.read_text(encoding="utf-8").splitlines():
            parts = raw_line.split("\t", 1)
            if len(parts) != 2:
                continue
            title, url = parts[0].strip(), parts[1].strip()
            if title and is_mocha_share_url(url) and url not in seen:
                seen.add(url)
                rows.append((kind(title), title, url))
    rows.sort(key=lambda row: (row[0], row[1].casefold(), row[2]))
    MOCHA_TEXT.write_text("".join("{}\t{}\n".format(title, url) for _, title, url in rows), encoding="utf-8")
    MOCHA_CATALOG.write_text("type\ttitle\tmocha_url\n" + "".join("{}\t{}\t{}\n".format(category, title, url) for category, title, url in rows), encoding="utf-8")
    counts = Counter(category for category, _, _ in rows)
    print("Mocha types: {}".format(dict(counts)), flush=True)
    return len(rows)

def write_outputs(result, include_derived=True):
    OUT.parent.mkdir(parents=True, exist_ok=True)
    if result.get("selection") == "mocha_only":
        write_mocha_text(result)
        write_visible_catalog(result)
    tmp_out = OUT.with_suffix(OUT.suffix + ".tmp")
    tmp_out.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_out.replace(OUT)
    if not include_derived or result.get("selection") == "mocha_only":
        return
    resolved = []
    for item in result["links"]:
        for hop in item.get("resolution", []):
            resolved.append({**item, **hop})
    resolved.sort(key=lambda x: (x.get("resolved_mirror_priority", x.get("mirror_priority", 50)), not x.get("is_direct_file", False)))
    index = {
        "schema_version": 2,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "processed": result["processed"],
        "total_in_run": result["total_in_run"],
        "source_link_count": len(result["links"]),
        "resolved_candidate_count": len(resolved),
        "direct_file_count": sum(1 for x in resolved if x.get("is_direct_file")),
        "share_link_count": sum(1 for x in resolved if x.get("resolution_status") == "share_link"),
        "links": resolved,
    }
    MIRROR_INDEX.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # App-compatible repository feed: only confirmed direct .pkg links are
    # emitted. Landing pages are never passed to the PKG downloader as files.
    by_game = defaultdict(list)
    for item in resolved:
        url = item.get("resolved_url", "")
        disposition = (item.get("content_disposition") or "").lower()
        is_pkg = urlparse(url).path.lower().endswith(".pkg") or bool(re.search(r'filename\*?=.*?\.pkg(?:[";]|$)', disposition))
        if item.get("is_direct_file") and is_pkg:
            by_game[(item["title"], item.get("type", "game"))].append(url)
    lines = ['name: "SuperPSX verified direct PKG mirrors"', 'repoURL: "https://raw.githubusercontent.com/ayoubnoob543-lab/PS4-4PT-DownloadHub/feat/download-reliability-throughput/catalog/ps4-games/superpsx-repo/"']
    for (title, package_kind), urls in sorted(by_game.items()):
        unique = list(dict.fromkeys(urls))
        priority_sorted = sorted(unique, key=lambda u: host_info(urlparse(u).hostname)[0])
        if not priority_sorted:
            continue
        kind_suffix = "" if package_kind == "game" else " - " + package_kind.upper()
        lines += [json.dumps(title + kind_suffix, ensure_ascii=False) + ':', '  type: ' + package_kind.upper(), '  pkgPath: ' + json.dumps(priority_sorted[0], ensure_ascii=False)]
        if len(priority_sorted) > 1:
            lines.append('  mirrors:')
            lines.extend('    - ' + json.dumps(url, ensure_ascii=False) for url in priority_sorted[1:])
    APP_REPO.parent.mkdir(parents=True, exist_ok=True)
    APP_REPO.write_text("\n".join(lines) + "\n", encoding="utf-8")


def process_game(game, resolve_delay, mocha_only=False):
    name, url = game.get("name"), game.get("url")
    if not name or not url:
        return game, [], {"title": name or "", "url": url or "", "error": "entry_missing_name_or_url"}
    try:
        links = extract_game_page({"name": name, "url": url})
        if mocha_only:
            # Mocha /share/ URLs are usable share links; preserve them verbatim.
            # Do not make extra requests to resolve them.
            # Keep all visible hosts. The Mocha writer filters its own output;
            # the general catalog preserves alternate hosts as fallbacks.
            return game, links, None
        cache = {}
        for link in links:
            if link["url"] not in cache:
                cache[link["url"]] = resolve_public_link(link["url"])
                time.sleep(max(0, resolve_delay))
            link["resolution"] = cache[link["url"]]
        return game, links, None
    except Exception as exc:
        return game, [], {"title": name, "url": url, "error": str(exc)[:300]}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=100, help="number of popular games to test (default: 100; 0 = all)")
    parser.add_argument("--top-popular", action="store_true", help="select games in curated popularity order instead of source-list order")
    parser.add_argument("--mocha-only", action="store_true", help="collect only public mocha.my/share links from the entire source catalog; do not resolve them")
    parser.add_argument("--delay", type=float, default=0.15, help="per-worker delay between game pages")
    parser.add_argument("--start", type=int, default=0, help="zero-based source offset")
    parser.add_argument("--resolve-delay", type=float, default=0.05)
    parser.add_argument("--workers", type=int, default=16, help="parallel game workers (default: 16)")
    parser.add_argument("--checkpoint-every", type=int, default=20, help="write durable outputs every N completed games")
    parser.add_argument("--only-missing", action="store_true", help="skip games already present in the existing catalog")
    parser.add_argument("--rebuild-only", action="store_true", help="rebuild mirror index and app feed from the current JSON checkpoint")
    args = parser.parse_args()
    args.workers = max(1, min(args.workers, 32))
    args.checkpoint_every = max(1, args.checkpoint_every)
    if args.rebuild_only:
        if not OUT.exists():
            raise SystemExit("No catalog checkpoint to rebuild.")
        write_outputs(json.loads(OUT.read_text(encoding="utf-8")))
        print("Mirror index and app feed rebuilt from the latest checkpoint.", flush=True)
        return

    source = session().get(LIST_URL, timeout=TIMEOUT)
    source.raise_for_status()
    all_games = source.json().get("games", [])
    if args.mocha_only:
        games = all_games
    elif args.top_popular:
        by_title = {normalize_title(g.get("name")): g for g in all_games if g.get("name")}
        ranked = []
        missing_popular = []
        for rank, title in enumerate(POPULAR_TITLES, 1):
            game = by_title.get(normalize_title(title))
            if game:
                ranked.append({**game, "popularity_rank": rank})
            else:
                missing_popular.append(title)
        games = ranked
        if missing_popular:
            print(f"Popularity list: {len(missing_popular)} titles not found in source catalog.", flush=True)
    else:
        games = all_games
    games = games[max(0, args.start):]
    if args.limit:
        games = games[:args.limit]

    result = {
        "source": LIST_URL, "total_in_run": len(games), "processed": 0,
        "processed_games": [], "links": [], "errors": [], "resolution_errors": [],
        "host_priority": {family: priority for _, priority, family in HOST_PRIORITY},
        "workers": args.workers,
        "selection": "mocha_only" if args.mocha_only else ("top_popular" if args.top_popular else "source_order"),
        "cover_image_count": sum(1 for x in []),
        "note": "All publicly visible links are retained, including game, update and DLC links. Redirects and public HTML continuation links are followed; no CAPTCHA, login, anti-bot, form, or JavaScript challenge is bypassed.",
    }

    # Resume from a previous checkpoint when available. Legacy checkpoints
    # without processed_games are recovered using their processed source prefix.
    if args.only_missing and OUT.exists():
        try:
            previous = json.loads(OUT.read_text(encoding="utf-8"))
            if previous.get("source") == LIST_URL:
                result["links"] = previous.get("links", [])
                result["errors"] = previous.get("errors", [])
                result["resolution_errors"] = previous.get("resolution_errors", [])
                done = set(previous.get("processed_games", []))
                if not done and int(previous.get("processed", 0)) > 0 and int(previous.get("total_in_run", -1)) == len(all_games) and args.start == 0:
                    done.update(g.get("url") for g in all_games[:int(previous["processed"])] if g.get("url"))
                failed_urls = {e.get("url") for e in result["errors"] if e.get("url")}
                done.difference_update(failed_urls)
                result["processed_games"] = sorted(x for x in done if x)
                print(f"Resume: {len(done)} successful/already scanned; {len(failed_urls)} errors queued for retry; {len(all_games) - len(done)} remaining.", flush=True)
        except (ValueError, OSError, TypeError):
            print("Previous checkpoint unreadable; starting a fresh catalog.", flush=True)

    done = set(result["processed_games"])
    pending = [g for g in games if g.get("url") not in done]
    result["total_in_run"] = len(games)
    result["processed"] = sum(1 for g in games if g.get("url") in done)
    print(f"Starting {len(pending)} missing games with {args.workers} workers.", flush=True)
    OUT.parent.mkdir(parents=True, exist_ok=True)

    completed_now = 0
    with ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix="superpsx") as pool:
        futures = {pool.submit(process_game, game, args.resolve_delay, args.mocha_only): game for game in pending}
        for future in as_completed(futures):
            game, links, error = future.result()
            result["errors"] = [e for e in result["errors"] if e.get("url") != game.get("url")]
            if error:
                result["errors"].append(error)
            else:
                result["links"].extend(links)
                for link in links:
                    if not link.get("resolution"):
                        result["resolution_errors"].append({"title": link["title"], "url": link["url"], "error": "no_resolution_result"})
            if game.get("url"):
                done.add(game["url"])
            result["processed_games"] = sorted(done)
            result["processed"] = sum(1 for g in games if g.get("url") in done)
            result["links"].sort(key=lambda x: (x["mirror_priority"], x["title"].casefold()))
            completed_now += 1
            if completed_now % args.checkpoint_every == 0 or completed_now == len(pending):
                write_outputs(result, include_derived=False)
            print(
                f"[{result['processed']}/{len(games)}] {game.get('name')}: "
                f"{len(links)} links; total {len(result['links'])}; errors {len(result['errors'])}",
                flush=True,
            )

    write_outputs(result)
    if args.mocha_only:
        count = write_mocha_text(result)
        visible_count = write_visible_catalog(result)
        print("DONE: {}/{} games; {} unique Mocha shares; {} total visible host links; errors={}".format(result["processed"], result["total_in_run"], count, visible_count, len(result["errors"])))
    else:
        counts = Counter(x["host_family"] for x in result["links"])
        print(f"DONE: {result['processed']}/{result['total_in_run']} games; {len(result['links'])} links; hosts={dict(counts)}; errors={len(result['errors'])}")


if __name__ == "__main__":
    main()
