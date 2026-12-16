from playwright.sync_api import sync_playwright
from bs4 import BeautifulSoup
from typing import Optional, Dict, Any, List
import parsers
import logging
import random
import time
import json
import re
import requests
import urllib.request
import threading
import os
from contextlib import contextmanager, ExitStack
from datetime import datetime
import company_scrapers
_SCRAPER_LOCK = threading.Lock()
_POSTS_SCRAPER_LOCK = threading.Lock()

# --- Scan watchdog -----------------------------------------------------------
# Playwright calls (notably browser.close() after a redirect loop) can block
# forever. A stalled scan would hold the scraper lock and block all future
# scans. The watchdog watches scan progress and, when a scan makes no progress
# for SCAN_STALL_TIMEOUT_SECONDS (or runs past SCAN_MAX_DURATION_SECONDS),
# force-terminates the Playwright driver. Killing the driver makes the blocked
# call raise "Connection closed while reading from the driver", which unwinds
# the scan worker and releases the locks so the app recovers on its own.
SCAN_STALL_TIMEOUT_SECONDS = 300        # no progress for 5 min => consider hung
SCAN_MAX_DURATION_SECONDS = 60 * 60     # hard cap: 60 minutes
WATCHDOG_POLL_SECONDS = 10
_WATCHDOG_STARTED = False
_WATCHDOG_START_LOCK = threading.Lock()
_LAST_PROGRESS_TS = 0.0


def _iter_descendant_processes(root_pid):
    """Return [(pid, exe_name)] for all descendants of root_pid (Windows only)."""
    import ctypes as C
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    INVALID = C.c_void_p(-1).value

    class PROCESSENTRY32(C.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", C.POINTER(C.c_ulong)),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", C.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", C.c_char * 260),
        ]

    kernel32 = C.windll.kernel32
    snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if snap == INVALID:
        return []
    entries = []
    try:
        entry = PROCESSENTRY32()
        entry.dwSize = C.sizeof(PROCESSENTRY32)
        if kernel32.Process32First(snap, C.byref(entry)):
            while True:
                entries.append((
                    entry.th32ProcessID,
                    entry.th32ParentProcessID,
                    entry.szExeFile.decode(errors="ignore"),
                ))
                if not kernel32.Process32Next(snap, C.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(snap)

    children = {}
    for pid, ppid, name in entries:
        children.setdefault(ppid, []).append((pid, name))

    result = []
    stack = [root_pid]
    while stack:
        current = stack.pop()
        for pid, name in children.get(current, []):
            result.append((pid, name))
            stack.append(pid)
    return result


_BROWSER_PROCESS_NAMES = {
    "node.exe",
    "chrome.exe",
    "chrome-headless-shell.exe",
    "headless_shell.exe",
    "chromium.exe",
}


def _terminate_process(pid):
    import ctypes as C
    PROCESS_TERMINATE = 0x0001
    handle = C.windll.kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        C.windll.kernel32.TerminateProcess(handle, 1)
    finally:
        C.windll.kernel32.CloseHandle(handle)
    return True


def _force_kill_scan_browser():
    """Kill the Playwright driver + headless browser processes owned by this app."""
    killed = []
    for pid, name in _iter_descendant_processes(os.getpid()):
        if name.lower() in _BROWSER_PROCESS_NAMES:
            if _terminate_process(pid):
                killed.append(f"{name}({pid})")
    return killed


def _watchdog_loop():
    global _LAST_PROGRESS_TS
    while True:
        time.sleep(WATCHDOG_POLL_SECONDS)
        try:
            state = SCRAPER_STATE
            if not state.get("is_running"):
                continue
            if state.get("watchdog_aborted"):
                continue
            now = time.time()
            started = float(state.get("start_time") or 0) or now
            last = _LAST_PROGRESS_TS or started
            if now - started > SCAN_MAX_DURATION_SECONDS:
                reason = f"scan exceeded max duration ({int(now - started)}s)"
            elif now - last > SCAN_STALL_TIMEOUT_SECONDS:
                reason = f"no scan progress for {int(now - last)}s"
            else:
                continue
            state["cancel_requested"] = True
            state["watchdog_aborted"] = True
            state["current_status"] = "Scan hung — force-stopping..."
            logger.warning(f"Watchdog: {reason}; terminating Playwright driver to unblock scan.")
            killed = _force_kill_scan_browser()
            if killed:
                logger.warning(f"Watchdog: terminated {', '.join(killed)}")
            else:
                logger.warning("Watchdog: no browser processes found to terminate.")
        except Exception as e:
            logger.error(f"Watchdog error: {e}")


def start_watchdog():
    """Start the scan watchdog thread once (safe to call multiple times)."""
    global _WATCHDOG_STARTED
    with _WATCHDOG_START_LOCK:
        if _WATCHDOG_STARTED:
            return
        _WATCHDOG_STARTED = True
    threading.Thread(target=_watchdog_loop, name="scan-watchdog", daemon=True).start()
    logger.info(
        f"Scan watchdog started (stall timeout {SCAN_STALL_TIMEOUT_SECONDS}s, "
        f"max duration {SCAN_MAX_DURATION_SECONDS}s)."
    )


def _mark_scan_start():
    """Reset the watchdog progress clock when a new scan begins."""
    global _LAST_PROGRESS_TS
    _LAST_PROGRESS_TS = time.time()
    SCRAPER_STATE["watchdog_aborted"] = False


@contextmanager
def _safe_scan_browser():
    """Playwright context that turns a watchdog/stop driver-kill into a clean exit.

    When the watchdog (or a stop) force-kills the Playwright driver, any pending
    Playwright call raises "Connection closed while reading from the driver".
    This wrapper swallows that error so the scan can still finalize the partial
    results it already collected instead of surfacing a 500 to the caller.
    """
    try:
        with sync_playwright() as p:
            yield p
    except Exception as e:
        if SCRAPER_STATE.get("watchdog_aborted") or is_stop_requested():
            logger.warning(f"Playwright phase aborted (watchdog/stop): {e}")
        else:
            raise

METRICS = {
    "scanned": 0,
    "duplicates": 0,
    "automation_rejected": 0,
    "other_rejected": 0
}

SCRAPER_STATE = {
    "is_running": False,
    "cancel_requested": False,
    "cancelled": False,
    "watchdog_aborted": False,
    "portal": "ALL",
    "deep": False,
    "scanned": 0,
    "passed": 0,
    "automation_rejected": 0,
    "other_rejected": 0,
    "duplicates": 0,
    "current_portal": "",
    "current_job": "",
    "current_status": "Idle",
    "portal_index": 0,
    "total_portals": 0,
    "start_time": 0
}

def request_stop() -> bool:
    """Requests a graceful stop of the currently running scan."""
    if not SCRAPER_STATE.get("is_running"):
        return False
    SCRAPER_STATE["cancel_requested"] = True
    SCRAPER_STATE["current_status"] = "Stopping scan..."
    return True

def is_stop_requested() -> bool:
    return bool(SCRAPER_STATE.get("cancel_requested"))

def reset_metrics():
    global METRICS, SCRAPER_STATE
    METRICS = {
        "scanned": 0,
        "duplicates": 0,
        "automation_rejected": 0,
        "other_rejected": 0
    }
    SCRAPER_STATE = {
        "is_running": False,
        "cancel_requested": False,
        "cancelled": False,
        "watchdog_aborted": False,
        "portal": "ALL",
        "deep": False,
        "scanned": 0,
        "passed": 0,
        "automation_rejected": 0,
        "other_rejected": 0,
        "duplicates": 0,
        "current_portal": "",
        "current_job": "",
        "current_status": "Idle",
        "portal_index": 0,
        "total_portals": 0,
        "start_time": 0
    }

def update_progress(portal: str = "", title: str = "", status: str = ""):
    global SCRAPER_STATE, _LAST_PROGRESS_TS
    _LAST_PROGRESS_TS = time.time()
    if portal:
        SCRAPER_STATE["current_portal"] = portal
    if title:
        SCRAPER_STATE["current_job"] = title
    if status:
        SCRAPER_STATE["current_status"] = status

AUDIT_LOG = []

def record_scanned(portal: str, title: str = ""):
    global SCRAPER_STATE, METRICS
    METRICS["scanned"] += 1
    SCRAPER_STATE["scanned"] += 1
    update_progress(portal, title, f"Checking: {title}" if title else f"Scanning {portal}...")

def record_rejected_automation(portal: str, title: str = "", reason: str = "Automation Filter"):
    global SCRAPER_STATE, METRICS, AUDIT_LOG
    METRICS["automation_rejected"] += 1
    SCRAPER_STATE["automation_rejected"] += 1
    AUDIT_LOG.append({
        "portal": portal,
        "title": title or "Unknown",
        "status": "REJECTED",
        "reason": reason or "Automation Keywords"
    })
    update_progress(portal, title, f"Rejected (Automation): {title}" if title else "Rejected automation")

def record_rejected_other(portal: str, title: str = "", reason: str = "Filter"):
    global SCRAPER_STATE, METRICS, AUDIT_LOG
    METRICS["other_rejected"] += 1
    SCRAPER_STATE["other_rejected"] += 1
    AUDIT_LOG.append({
        "portal": portal,
        "title": title or "Unknown",
        "status": "REJECTED",
        "reason": reason
    })
    update_progress(portal, title, f"Rejected ({reason}): {title}" if title else f"Rejected {reason}")

def record_accepted(portal: str, title: str = ""):
    global SCRAPER_STATE, AUDIT_LOG
    SCRAPER_STATE["passed"] += 1
    AUDIT_LOG.append({
        "portal": portal,
        "title": title or "Unknown",
        "status": "ACCEPTED",
        "reason": "Passed filters"
    })
    update_progress(portal, title, f"Accepted: {title}" if title else "Accepted")

KNOWN_DB_URLS = set()
KNOWN_COMP_TITLES = set()

def load_known_db_fingerprints():
    """Loads canonical URLs and (company, title) pairs from jobs.db for fast delta skipping."""
    global KNOWN_DB_URLS, KNOWN_COMP_TITLES
    try:
        import database
        conn = database.get_db()
        cur = conn.cursor()
        cur.execute("SELECT url, company, title FROM jobs")
        rows = cur.fetchall()
        conn.close()
        KNOWN_DB_URLS = {parsers.clean_url(r['url']) for r in rows if r['url']}
        KNOWN_COMP_TITLES = {
            (parsers.normalize_company(r['company'] or ''), parsers.normalize_title(r['title'] or ''))
            for r in rows
            if r['company'] and r['title'] and not parsers.is_generic_company(parsers.normalize_company(r['company'] or ''))
        }
    except Exception as e:
        logger.debug(f"Could not preload known DB fingerprints: {e}")

def is_known_url_in_db(url: str) -> bool:
    if not url or not KNOWN_DB_URLS:
        return False
    cu = parsers.clean_url(url)
    return bool(cu and cu in KNOWN_DB_URLS)

def record_known_duplicate(portal: str, title_or_url: str = ""):
    global SCRAPER_STATE, METRICS
    METRICS["duplicates"] += 1
    SCRAPER_STATE["duplicates"] += 1
    update_progress(portal, title_or_url, f"Skipped known offer: {title_or_url[:50]}")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler("scraper.log", mode='w', encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)


def create_stealth_context(browser):
    """Creates a browser context configured to evade bot detection / WAF (Cloudflare/Datadome/Akamai)."""
    context = browser.new_context(
        user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
        locale='pl-PL',
        viewport={'width': 1366, 'height': 768},
        extra_http_headers={
            'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
            'Sec-Ch-Ua': '"Chromium";v="128", "Not;A=Brand";v="24", "Google Chrome";v="128"',
            'Sec-Ch-Ua-Mobile': '?0',
            'Sec-Ch-Ua-Platform': '"Windows"'
        }
    )
    context.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', {
            get: () => undefined
        });
        window.navigator.chrome = {
            runtime: {}
        };
        Object.defineProperty(navigator, 'languages', {
            get: () => ['pl-PL', 'pl', 'en-US', 'en']
        });
        Object.defineProperty(navigator, 'plugins', {
            get: () => [1, 2, 3, 4, 5]
        });
    """)
    return context


def dismiss_cookie_consent(page):
    """Try to click cookie/consent popups that block SPA rendering."""
    for selector in [
        "button:has-text('Akceptuj wszystkie')",
        "button:has-text('Akceptuję')",
        "button:has-text('OK, rozumiem')",
        "button:has-text('Accept')",
        "button:has-text('Zgadzam się')",
        "#onetrust-accept-btn-handler",
    ]:
        try:
            btn = page.query_selector(selector)
            if btn and btn.is_visible():
                btn.click(timeout=1500)
                page.wait_for_timeout(500)
                logger.info(f"  Dismissed cookie consent: {selector}")
                return True
        except:
            pass
    return False


def get_job_urls(page, list_url, link_selector, prefix="", max_urls=15):
    """Helper to load a list page and extract job URLs."""
    try:
        page.goto(list_url, wait_until="domcontentloaded", timeout=20000)
        page.wait_for_timeout(2500)
        dismiss_cookie_consent(page)
        
        # Scroll to load more — deep search scrolls much more
        scroll_count = max(4, min(18, max_urls // 7))
        for _ in range(scroll_count):
            if is_stop_requested():
                break
            page.mouse.wheel(0, 2500)
            page.wait_for_timeout(1000)
        
        elements = page.query_selector_all('a')
        urls = []
        for el in elements:
            href = el.get_attribute('href')
            if href and link_selector in href:
                if href.startswith('/'):
                    href = prefix.rstrip('/') + href
                if href not in urls:
                    urls.append(href)
            if len(urls) >= max_urls:
                break
        logger.info(f"Found {len(urls)} URLs on {list_url}")
        return urls
    except Exception as e:
        logger.error(f"Error getting URLs from {list_url}: {e}")
        return []


def extract_jjit_company(soup, url):
    """Extract company name from JustJoinIT using ld+json, h2 heading, or URL slug."""
    import html
    # 1. Check ld+json JobPosting
    for s in soup.find_all('script', type='application/ld+json'):
        if s.string:
            try:
                d = json.loads(s.string)
                if isinstance(d, dict) and d.get('@type') == 'JobPosting':
                    h_org = d.get('hiringOrganization')
                    if h_org and isinstance(h_org, dict):
                        name = h_org.get('name')
                        if name and str(name).strip().lower() not in ['just join it', 'justjoinit', 'unknown', '']:
                            clean = html.unescape(str(name)).strip()
                            clean = re.sub(r'\s*sp\.\s*z\s*o\.\s*o\.?|\s*s\.a\.?|\s*sp\.k\.?', '', clean, flags=re.I).strip()
                            if clean:
                                return clean
            except Exception:
                pass

    # 2. Check h2 tag (JJIT renders company name in h2)
    for h2 in soup.find_all('h2'):
        txt = h2.get_text(strip=True)
        if txt and len(txt) < 80 and txt.lower() not in ['just join it', 'job description', 'tech stack', 'office location', 'o firmie', 'about us']:
            clean = re.sub(r'\s*sp\.\s*z\s*o\.\s*o\.?|\s*s\.a\.?|\s*sp\.k\.?', '', txt, flags=re.I).strip()
            if clean:
                return clean

    # 3. Fallback to URL slug
    slug = url.split('/job-offer/')[-1].split('?')[0].rstrip('/')
    slug = re.sub(r'-[0-9a-f]{8,}$', '', slug)
    m = re.split(r'-(?:senior|junior|mid|regular|lead|qa|tester|manual|quality|test|software|application)', slug, maxsplit=1, flags=re.I)
    if m and m[0]:
        c = m[0]
        c = re.sub(r'\bp-p\b', 'P&P', c, flags=re.I)
        c = c.replace('-', ' ')
        c = re.sub(r'\b(sp\s*z\s*o\s*o|sp\s*k|sa|inc|llc|gmbh)\b', '', c, flags=re.I).strip()
        if c:
            return c.title()

    return "Unknown Company"


def scrape_jjit(browser, deep=False):
    logger.info("Scraping Just Join IT...")
    update_progress("JJIT", "", "Scanning Just Join IT listings...")
    jobs = []
    context = create_stealth_context(browser)
    page = context.new_page()
    max_urls = 120 if deep else 50
    
    urls = []
    urls += get_job_urls(page, "https://justjoin.it/job-offers/all-locations/testing?workplace-type=remote", "/job-offer/", "https://justjoin.it", max_urls)
    urls += get_job_urls(page, "https://justjoin.it/job-offers/trojmiasto/testing", "/job-offer/", "https://justjoin.it", max_urls)
    urls += get_job_urls(page, "https://justjoin.it/job-offers/all-locations/testing", "/job-offer/", "https://justjoin.it", max_urls)
    if deep:
        urls += get_job_urls(page, "https://justjoin.it/job-offers/all-locations?keyword=tester&workplace-type=remote", "/job-offer/", "https://justjoin.it", 40)
        urls += get_job_urls(page, "https://justjoin.it/job-offers/trojmiasto?keyword=tester", "/job-offer/", "https://justjoin.it", 40)
    urls = list(set(urls))
    
    for url in urls:
        if is_stop_requested():
            break
        if is_known_url_in_db(url):
            record_scanned("JJIT", url)
            record_known_duplicate("JJIT", url.split('/job-offer/')[-1])
            continue
        # Fast pre-filter by URL slug before navigating (skips 80%+ of unwanted page loads)
        slug = url.split('/job-offer/')[-1].split('?')[0].lower()
        slug_reject_reason = parsers.should_reject_url_slug(slug)
        if slug_reject_reason:
            record_scanned("JJIT", url)
            if slug_reject_reason == 'AUTOMATION':
                record_rejected_automation("JJIT", slug)
            else:
                record_rejected_other("JJIT", slug, "Title")
            logger.info(f"  REJECTED (JJIT) slug: {slug}")
            continue

        try:
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)
            dismiss_cookie_consent(page)
            
            html = page.content()
            soup = BeautifulSoup(html, 'html.parser')
            
            
            title_node = soup.find('h1')
            title = title_node.get_text(strip=True) if title_node else ""
            record_scanned("JJIT", title or url)
            
            if not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (JJIT) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("JJIT", title)
                else:
                    record_rejected_other("JJIT", title, "Title")
                continue
            
            # Remove "Similar offers" / "Podobne oferty" carousel and ads to avoid data contamination
            for similar_container in soup.find_all(lambda t: t.name in ['div', 'section'] and any(kw in t.get_text(separator=' ', strip=True)[:40].lower() for kw in ['similar offers', 'podobne oferty', 'recommended by just join it', 'advertisement:'])):
                try:
                    similar_container.decompose()
                except Exception:
                    pass
            
            # Locate offer header container (parent tree around h1)
            header_container = title_node
            for _ in range(3):
                if header_container.parent and header_container.parent.name not in ['main', 'body']:
                    header_container = header_container.parent
                    
            header_text = header_container.get_text(separator=' ', strip=True) if header_container else ""
            
            # Check workplace chips strictly within the offer header
            header_chips = []
            if header_container:
                for tag in header_container.find_all(['div', 'span', 'p']):
                    txt = tag.get_text(strip=True).lower()
                    if txt in ['hybrid', 'hybrydowo', 'partly remote', 'remote', 'zdalnie', 'office', 'stacjonarnie', 'praca stacjonarna']:
                        if txt not in header_chips:
                            header_chips.append(txt)
                            
            is_hybrid = any(k in header_chips for k in ['hybrid', 'hybrydowo', 'partly remote'])
            is_office = any(k in header_chips for k in ['office', 'stacjonarnie', 'praca stacjonarna'])
            is_remote_chip = any(k in header_chips for k in ['remote', 'zdalnie'])
            
            # Check location from header text and JSON-LD
            city = ""
            m_pom = parsers.POMERANIA_REGEX.search(header_text)
            if m_pom:
                city = m_pom.group(0).title()
            else:
                for s in soup.find_all('script', type='application/ld+json'):
                    if s.string:
                        try:
                            d = json.loads(s.string)
                            loc = d.get('jobLocation')
                            if loc and isinstance(loc, dict):
                                addr = loc.get('address', {})
                                c_name = addr.get('addressLocality', '')
                                if parsers.POMERANIA_REGEX.search(c_name):
                                    city = c_name
                                    break
                        except Exception: pass
                        
            other_city = ""
            if not city:
                m_other = parsers.NON_POMERANIA_CITIES_REGEX.search(header_text)
                if m_other:
                    other_city = m_other.group(0).title()
                    
            # Check JSON-LD telecommute status
            ld_telecommute = False
            for s in soup.find_all('script', type='application/ld+json'):
                if s.string:
                    try:
                        d = json.loads(s.string)
                        if d.get('jobLocationType') == 'TELECOMMUTE':
                            ld_telecommute = True
                            break
                    except Exception: pass
                    
            # Strict workplace evaluation:
            # 1. Hybrid or Office: only allowed if located in Pomerania/Trójmiasto!
            if is_hybrid or is_office:
                is_remote = False
                if not city:
                    logger.info(f"  REJECTED (JJIT) non-Pomerania hybrid/office: {title} @ {other_city or 'Non-Pomerania'}")
                    record_rejected_other("JJIT", title, "Location")
                    continue
            elif is_remote_chip:
                is_remote = True
            elif ld_telecommute and not other_city:
                is_remote = True
            else:
                is_remote = False
            
            if not is_remote and not city:
                logger.info(f"  REJECTED (JJIT) location: {title}")
                record_rejected_other("JJIT", title, "Location")
                continue
                
            main_node = soup.find('main') or soup
            main_text = main_node.get_text(separator=' ')
            
            # Check automation tools in requirements & technology chips
            portal_skills = parsers.extract_portal_required_skills(soup, 'JJIT')
            if portal_skills and any(parsers.is_automation_skill(s) for s in portal_skills):
                logger.info(f"  REJECTED (JJIT) automation skill in required stack: {title} ({portal_skills})")
                record_rejected_automation("JJIT", title)
                continue

            has_auto_tools = False
            for s in soup.find_all('script', type='application/ld+json'):
                if s.string:
                    try:
                        d = json.loads(s.string)
                        desc = d.get('description', '')
                        if desc and parsers.is_automation_in_must_have_description(desc):
                            has_auto_tools = True
                            break
                    except: pass
                    
            if not has_auto_tools:
                # Check HTML requirements only if not already detected from clean JSON-LD description
                for sec_kw in ['wymagania', 'oczekujemy', 'requirements', 'must have', 'required skills']:
                    for sec_el in soup.find_all(string=lambda s, kw=sec_kw: s and kw in s.lower()):
                        # Avoid similar offers / recommended cards leaking into requirements
                        if any('similar' in str(anc.get('class', '')).lower() or 'carousel' in str(anc.get('class', '')).lower() for anc in sec_el.parents if hasattr(anc, 'get')):
                            continue
                        parent = sec_el.find_next(['ul', 'ol', 'div'])
                        if parent:
                            p_text = parent.get_text(separator=' ')[:1500]
                            if parsers.is_automation_in_must_have_description(p_text):
                                has_auto_tools = True
                                break
                    if has_auto_tools:
                        break
                                
            if has_auto_tools:
                logger.info(f"  REJECTED (JJIT) automation tools: {title}")
                record_rejected_automation("JJIT", title)
                continue
            
            if is_hybrid:
                city_display = f"{city} (Hybrid)"
            elif is_office:
                city_display = f"{city} (Office)"
            elif is_remote and city:
                city_display = f"{city} / Remote"
            elif is_remote:
                city_display = "Remote"
            else:
                city_display = city
            company = extract_jjit_company(soup, url)
            portal_skills = parsers.extract_portal_required_skills(soup, 'JJIT')
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{title} {main_text}", max_tags=9, portal_skills=portal_skills))
            
            jobs.append({
                'title': title,
                'url': url,
                'company': company,
                'source': 'JJIT',
                'city': city_display,
                'pay': parsers.extract_jjit_salary(soup),
                'published_at': parsers.extract_published_date(soup, main_text),
                'tech_stack': stack_tags
            })
            record_accepted("JJIT", title)
            logger.info(f"  ACCEPTED (JJIT): {title} @ {company}")
            
        except Exception as e:
            logger.error(f"Error parsing JJIT job {url}: {e}")
            
    page.close()
    context.close()
    return jobs


def scrape_nfj(browser, deep=False):
    logger.info("Scraping No Fluff Jobs...")
    update_progress("NFJ", "", "Scanning No Fluff Jobs listings...")
    jobs = []
    
    listing_urls = [
        "https://nofluffjobs.com/pl/trojmiasto/testing",
        "https://nofluffjobs.com/pl/praca-zdalna/testing",
        "https://nofluffjobs.com/pl/testing"
    ]
    if deep:
        listing_urls.extend([
            "https://nofluffjobs.com/pl/trojmiasto/testing?page=2",
            "https://nofluffjobs.com/pl/praca-zdalna/testing?page=2",
            "https://nofluffjobs.com/pl/praca-zdalna/testing?page=3",
            "https://nofluffjobs.com/pl/testing?page=2",
            "https://nofluffjobs.com/pl/testing?page=3",
        ])
        
    context = None
    page = None
    seen_urls = set()
    
    def get_html(u):
        # 1. Fast direct HTTP request (bypasses heavy browser navigation and prevents hangs)
        try:
            req = urllib.request.Request(
                u,
                headers={
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                    'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7'
                }
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                if resp.status == 200:
                    return resp.read().decode('utf-8', errors='replace')
        except Exception as err:
            logger.debug(f"Direct HTTP fetch failed for {u}: {err}, falling back to browser")
            
        # 2. Browser fallback if direct HTTP is ever blocked
        nonlocal context, page
        try:
            if context is None:
                context = create_stealth_context(browser)
                page = context.new_page()
            page.goto(u, wait_until="domcontentloaded", timeout=20000)
            page.wait_for_timeout(2000)
            dismiss_cookie_consent(page)
            return page.content()
        except Exception as err:
            logger.error(f"Browser navigation failed for {u}: {err}")
            return ""

    try:
        for list_url in listing_urls:
            update_progress("NFJ", list_url, f"Scanning {list_url}...")
            html = get_html(list_url)
            if not html:
                continue
                
            soup = BeautifulSoup(html, 'html.parser')
            script = soup.find('script', id='serverApp-state')
            if not script or not script.string:
                continue
                
            try:
                state_data = json.loads(script.string)
            except Exception as e:
                logger.error(f"Error parsing NFJ serverApp-state: {e}")
                continue
                
            postings = []
            for k, v in state_data.items():
                if isinstance(v, dict) and 'postings' in v and isinstance(v['postings'], list):
                    postings = v['postings']
                    break
                    
            logger.info(f"Found {len(postings)} raw postings on {list_url}")
            
            for p in postings:
                slug = (p.get('url') or '').strip()
                job_url = f"https://nofluffjobs.com/pl/job/{slug}" if slug else ""
                if not job_url or job_url in seen_urls:
                    continue
                seen_urls.add(job_url)
                
                title = (p.get('title') or '').strip()
                company = (p.get('name') or 'No Fluff Jobs').strip()
                record_scanned("NFJ", title or job_url)
                
                # 1. Title validation (Manual QA only)
                if not parsers.is_title_valid(title):
                    logger.info(f"  REJECTED (NFJ) title: {title}")
                    if parsers.is_automation_title(title):
                        record_rejected_automation("NFJ", title)
                    else:
                        record_rejected_other("NFJ", title, "Title")
                    continue
                    
                # 2. Automation tools in must-have requirements only
                tiles = p.get('tiles', {}).get('values', [])
                req_skills = [
                    t.get('value', '') for t in tiles
                    if isinstance(t, dict)
                    and str(t.get('type') or '').lower() in ('requirement', 'must', 'musthave', 'must-have')
                ]
                
                has_auto_tools = False
                for r in req_skills:
                    if parsers.is_automation_skill(r):
                        has_auto_tools = True
                        break
                if has_auto_tools:
                    logger.info(f"  REJECTED (NFJ) automation tools: {title}")
                    record_rejected_automation("NFJ", title)
                    continue
                    
                # 3. Location validation
                loc = p.get('location', {})
                places = loc.get('places', []) if isinstance(loc, dict) else []
                is_remote = p.get('fullyRemote', False) or (loc.get('fullyRemote', False) if isinstance(loc, dict) else False)
                
                city_names = [pl.get('city', '') for pl in places if isinstance(pl, dict) and pl.get('city')]
                is_hybrid = not is_remote and len(places) > 0
                
                if not parsers.is_location_valid(is_remote, is_hybrid, city_names):
                    logger.info(f"  REJECTED (NFJ) location: {title}")
                    record_rejected_other("NFJ", title, "Location")
                    continue
                    
                # Format city display
                pomerania_city = ""
                for c in city_names:
                    if parsers.POMERANIA_REGEX.search(c):
                        pomerania_city = c
                        break
                        
                if is_remote and pomerania_city:
                    city_display = f"{pomerania_city} / Remote"
                elif is_remote:
                    city_display = "Remote"
                elif pomerania_city:
                    city_display = pomerania_city
                else:
                    city_display = city_names[0] if city_names else "Remote"
                    
                # 4. Salary formatting
                sal = p.get('salary', {})
                pay_str = "Not given"
                if isinstance(sal, dict) and sal.get('from') and sal.get('to'):
                    period = sal.get('period', 'Month')
                    period_str = "godz." if period.lower() == 'hour' else ("dzień" if period.lower() == 'day' else "m-c")
                    curr = sal.get('currency', 'PLN')
                    pay_str = f"{sal.get('from')} - {sal.get('to')} {curr} / {period_str}"
                    
                # 5. Published / renewed date
                ts = p.get('renewed') or p.get('posted')
                pub_date = ""
                if ts:
                    try:
                        pub_date = datetime.fromtimestamp(ts / 1000).strftime('%Y-%m-%d')
                    except Exception:
                        pass
                        
                stack_tags = ", ".join(parsers.extract_tech_stack(title, max_tags=9, portal_skills=req_skills))
                job_entry = {
                    'title': title,
                    'url': job_url,
                    'company': company,
                    'source': 'NFJ',
                    'city': city_display,
                    'pay': pay_str,
                    'published_at': pub_date,
                    'tech_stack': stack_tags
                }
                jobs.append(job_entry)
                record_accepted("NFJ", title)
                logger.info(f"  ACCEPTED (NFJ): {title} @ {company} ({city_display})")
                
    finally:
        if page:
            try:
                page.close()
            except Exception:
                pass
        if context:
            try:
                context.close()
            except Exception:
                pass
                
    return jobs


def scrape_pracuj(browser, deep=False):
    logger.info(f"Scraping Pracuj.pl (deep={deep})...")
    update_progress("Pracuj", "", "Scanning Pracuj.pl listings...")
    jobs = []
    
    # Base queries: Pomerania local + Remote
    base_queries = [
        # Pomerania / Tricity local
        ("https://it.pracuj.pl/praca/tester;kw/trojmiasto;wp?rd=30", 1),
        ("https://it.pracuj.pl/praca/qa;kw/trojmiasto;wp?rd=30", 1),
        ("https://www.pracuj.pl/praca/tester;kw/trojmiasto;wp?rd=30", 1),
        ("https://www.pracuj.pl/praca/tester%20oprogramowania;kw/trojmiasto;wp?rd=30", 1),
        # Nationwide Remote
        ("https://it.pracuj.pl/praca/tester;kw/praca%20zdalna;wm,home-office", 2 if not deep else 3),
        ("https://it.pracuj.pl/praca/qa;kw/praca%20zdalna;wm,home-office", 2 if not deep else 3),
        ("https://www.pracuj.pl/praca/tester;kw/praca%20zdalna;wm,home-office", 2 if not deep else 3),
    ]
    if deep:
        base_queries.extend([
            # Deep Pomerania
            ("https://it.pracuj.pl/praca/tester%20manualny;kw/trojmiasto;wp?rd=30", 2),
            ("https://it.pracuj.pl/praca/quality%20assurance;kw/trojmiasto;wp?rd=30", 2),
            ("https://it.pracuj.pl/praca/test;kw/trojmiasto;wp?rd=30", 2),
            ("https://www.pracuj.pl/praca/tester%20manualny;kw/trojmiasto;wp?rd=30", 2),
            # Deep Remote
            ("https://it.pracuj.pl/praca/tester%20manualny;kw/praca%20zdalna;wm,home-office", 3),
            ("https://it.pracuj.pl/praca/quality%20assurance;kw/praca%20zdalna;wm,home-office", 3),
            ("https://it.pracuj.pl/praca/testy%20manualne;kw/praca%20zdalna;wm,home-office", 3),
            ("https://it.pracuj.pl/praca/test;kw/praca%20zdalna;wm,home-office", 2),
            ("https://www.pracuj.pl/praca/tester%20oprogramowania;kw/praca%20zdalna;wm,home-office", 3),
            ("https://www.pracuj.pl/praca/tester%20manualny;kw/praca%20zdalna;wm,home-office", 3),
            ("https://www.pracuj.pl/praca/specjalista%20ds.%20test%C3%B3w;kw/praca%20zdalna;wm,home-office", 2),
        ])
    
    seen_urls = set()
    
    for base_url, max_pages in base_queries:
        if is_stop_requested():
            break
        for page_num in range(1, max_pages + 1):
            if is_stop_requested():
                break
            if page_num == 1:
                q_url = base_url
            else:
                sep = "&" if "?" in base_url else "?"
                q_url = f"{base_url}{sep}pn={page_num}"
                
            context = create_stealth_context(browser)
            page = context.new_page()
            try:
                page.goto(q_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(1500)
                dismiss_cookie_consent(page)
                
                soup = BeautifulSoup(page.content(), "html.parser")
                script = soup.find("script", id="__NEXT_DATA__")
                if not script or not script.string:
                    logger.info(f"  No __NEXT_DATA__ found for {q_url}")
                    break
                    
                data = json.loads(script.string)
                queries = data.get("props", {}).get("pageProps", {}).get("dehydratedState", {}).get("queries", [])
                offers_on_page = 0
                for q in queries:
                    if q.get("queryKey", [])[:1] == ["jobOffers"]:
                        grouped = q.get("state", {}).get("data", {}).get("groupedOffers", [])
                        offers_on_page = len(grouped)
                        logger.info(f"Pracuj found {offers_on_page} offers on {q_url}")
                        for g in grouped:
                            title = g.get("jobTitle", "").strip()
                            company = g.get("companyName", "Unknown Company").strip()
                            for suffix in ['About the company', 'O firmie']:
                                company = company.replace(suffix, '').strip()
                                
                            sub_offers = g.get("offers", [{}])
                            first_sub = sub_offers[0] if sub_offers else {}
                            job_url = first_sub.get("offerAbsoluteUri", "").strip()
                            workplace = first_sub.get("displayWorkplace", "").strip()
                            
                            if not job_url or job_url in seen_urls:
                                continue
                            seen_urls.add(job_url)
                            
                            record_scanned("Pracuj", title or job_url)
                            if is_known_url_in_db(job_url):
                                record_known_duplicate("Pracuj", title or job_url)
                                continue
                            
                            if not title:
                                continue
                                
                            # 1. Title filter
                            if not parsers.is_title_valid(title):
                                logger.info(f"  REJECTED (Pracuj) title: {title}")
                                if parsers.is_automation_title(title):
                                    record_rejected_automation("Pracuj", title)
                                else:
                                    record_rejected_other("Pracuj", title, "Title")
                                continue
                                
                            # 2. Automation tech filter (strictly expected/must-have technologies, ignoring optional/nice-to-have)
                            optional_techs = {str(opt).lower().strip() for opt in (g.get("technologiesOptional") or [])}
                            tech_list = g.get("technologiesExpected") or [t for t in g.get("technologies", []) if str(t).lower().strip() not in optional_techs]
                            tech_text = " ".join([str(t) for t in tech_list])
                            if parsers.is_automation_skill(tech_text) or any(parsers.is_automation_skill(str(t)) for t in tech_list):
                                logger.info(f"  REJECTED (Pracuj) automation tech: {title}")
                                record_rejected_automation("Pracuj", title)
                                continue
                                
                            # 3. Location filter
                            work_modes = g.get("workModes", [])
                            is_remote = g.get("isRemoteWorkAllowed", False) or any(
                                (isinstance(m, dict) and m.get("code") == "home-office") or "home-office" in str(m) or "zdalna" in str(m).lower()
                                for m in work_modes
                            )
                            has_tricity = bool(parsers.POMERANIA_REGEX.search(workplace))
                            
                            if not is_remote and not has_tricity:
                                logger.info(f"  REJECTED (Pracuj) location: {title} ({workplace})")
                                record_rejected_other("Pracuj", title, "Location")
                                continue
                                
                            # 4. Contract filter
                            contracts = [c.get("name", "") if isinstance(c, dict) else str(c) for c in g.get("typesOfContract", [])]
                            contract_str = " / ".join([c for c in contracts if c]) if contracts else "B2B / UoP"
                            if contracts and not parsers.CONTRACT_REGEX.search(contract_str):
                                logger.info(f"  REJECTED (Pracuj) contract: {title} ({contract_str})")
                                record_rejected_other("Pracuj", title, "Contract")
                                continue

                            # 5. Requirements section automation check (detail page / JSON sections, ignoring optional/nice-to-have)
                            req_text_parts = []
                            for sec in (g.get("sections") or []):
                                if isinstance(sec, dict):
                                    sec_type = str(sec.get("sectionType") or sec.get("title") or "").lower()
                                    if any(k in sec_type for k in ["requirements", "wymagania", "expected", "obowiązkowe"]):
                                        req_text_parts.append(json.dumps(sec, ensure_ascii=False))
                            detail_desc = "\n".join(req_text_parts)
                            portal_skills = [str(t) for t in (tech_list or []) if t]
                            if not detail_desc and job_url:
                                det_page = context.new_page()
                                try:
                                    det_page.goto(job_url, wait_until="domcontentloaded", timeout=15000)
                                    det_soup = BeautifulSoup(det_page.content(), "html.parser")
                                    if not portal_skills:
                                        portal_skills = parsers.extract_portal_required_skills(det_soup, "PRACUJ")
                                    req_sec = det_soup.find(attrs={"data-test": "section-requirements"})
                                    if req_sec:
                                        for opt_sub in req_sec.find_all(attrs={"data-test": lambda v: v and "optional" in str(v).lower()}):
                                            opt_sub.decompose()
                                        detail_desc = req_sec.get_text(separator="\n", strip=True)
                                    else:
                                        for nav_el in det_soup.find_all(["header", "footer", "nav", "aside"]):
                                            nav_el.decompose()
                                        detail_desc = (det_soup.find("main") or det_soup).get_text(separator="\n", strip=True)
                                except Exception as e_det:
                                    logger.debug(f"Could not inspect Pracuj detail page {job_url}: {e_det}")
                                finally:
                                    det_page.close()

                            if (portal_skills and any(parsers.is_automation_skill(s) for s in portal_skills)) or (detail_desc and parsers.is_automation_in_must_have_description(detail_desc)):
                                logger.info(f"  REJECTED (Pracuj) automation in requirements: {title}")
                                record_rejected_automation("Pracuj", title)
                                continue

                            # Format city
                            if is_remote and not has_tricity:
                                city_display = "Remote"
                            elif is_remote and has_tricity:
                                city_display = f"{workplace} / Remote" if workplace else "Remote"
                            else:
                                city_display = workplace or "Gdańsk"
                                
                            # Salary & publication date
                            salary = g.get("salaryDisplayText") or "Not given"
                            pub_iso = g.get("lastPublicated") or g.get("initialPublicated") or ""
                            pub_date = pub_iso[:10] if pub_iso else ""
                            stack_tags = ", ".join(parsers.extract_tech_stack(f"{title}\n{detail_desc}", max_tags=9, portal_skills=portal_skills))
                            
                            jobs.append({
                                'title': title,
                                'url': job_url,
                                'company': company,
                                'source': 'Pracuj',
                                'city': city_display,
                                'pay': salary,
                                'published_at': pub_date,
                                'tech_stack': stack_tags
                            })
                            record_accepted("Pracuj", title)
                            logger.info(f"  ACCEPTED (Pracuj): {title} @ {company}")
                            
                if offers_on_page == 0:
                    break
            except Exception as e:
                logger.error(f"Error scraping Pracuj query {q_url}: {e}")
            finally:
                context.close()
                time.sleep(1.0)
                
    return jobs


def scrape_protocol(browser, deep=False):
    logger.info("Scraping theprotocol.it...")
    update_progress("Protocol", "", "Scanning theprotocol.it listings...")
    jobs = []
    
    search_queries = [
        "https://theprotocol.it/filtry/qa-testing;sp?sort=date",
        "https://theprotocol.it/filtry/qa-testing;sp/gdansk;wp?sort=date",
        "https://theprotocol.it/filtry/qa-testing;sp/praca-zdalna;wm?sort=date"
    ]
    if deep:
        search_queries.extend([
            "https://theprotocol.it/filtry/qa-testing;sp?pageNumber=2&sort=date",
            "https://theprotocol.it/filtry/qa-testing;sp/praca-zdalna;wm?pageNumber=2&sort=date",
            "https://theprotocol.it/filtry/qa-testing;sp/gdansk;wp?pageNumber=2&sort=date",
            "https://theprotocol.it/filtry/tester;kw?sort=date",
            "https://theprotocol.it/filtry/qa;kw?sort=date"
        ])
    
    seen_urls = set()
    
    for s_url in search_queries:
        context = create_stealth_context(browser)
        page = context.new_page()
        try:
            page.goto(s_url, wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            dismiss_cookie_consent(page)
            
            soup = BeautifulSoup(page.content(), "html.parser")
            script = soup.find("script", id="__NEXT_DATA__")
            if not script or not script.string:
                logger.info(f"  No __NEXT_DATA__ found for {s_url}")
                continue
                
            data = json.loads(script.string)
            offers_resp = data.get("props", {}).get("pageProps", {}).get("offersResponse", {})
            offers = offers_resp.get("offers", [])
            logger.info(f"Protocol found {len(offers)} offers on {s_url}")
            
            for o in offers:
                if is_stop_requested():
                    break
                title = o.get("title", "").strip()
                company = o.get("employer", "Unknown Company").strip()
                url_name = o.get("offerUrlName", "")
                job_url = f"https://theprotocol.it/szczegoly/praca/{url_name}" if url_name else ""
                
                if not job_url or job_url in seen_urls:
                    continue
                seen_urls.add(job_url)
                
                record_scanned("Protocol", title or job_url)
                if is_known_url_in_db(job_url):
                    record_known_duplicate("Protocol", title or job_url)
                    continue
                
                if not title:
                    continue
                    
                # 1. Title validation
                if not parsers.is_title_valid(title):
                    logger.info(f"  REJECTED (Protocol) title: {title}")
                    if parsers.is_automation_title(title):
                        record_rejected_automation("Protocol", title)
                    else:
                        record_rejected_other("Protocol", title, "Title")
                    continue
                    
                # 2. Technologies / automation check (strictly expected/must-have technologies, ignoring optional/nice-to-have)
                optional_techs = {str(opt).lower().strip() for opt in (o.get("technologiesOptional") or [])}
                techs = o.get("technologiesExpected") or [t for t in o.get("technologies", []) if str(t).lower().strip() not in optional_techs]
                tech_str = " ".join([str(t) for t in techs])
                if parsers.is_automation_skill(tech_str) or any(parsers.is_automation_skill(str(t)) for t in techs):
                    logger.info(f"  REJECTED (Protocol) automation tech: {title}")
                    record_rejected_automation("Protocol", title)
                    continue
                    
                # 3. Location filter
                work_modes = [str(m).lower() for m in o.get("workModes", [])]
                is_remote = any(m in ["remote", "zdalna", "home-office"] for m in work_modes)
                workplaces = o.get("workplace", [])
                has_tricity = any(parsers.POMERANIA_REGEX.search(wp.get("city", "") or wp.get("location", "") or "") for wp in workplaces)
                
                if not is_remote and not has_tricity:
                    logger.info(f"  REJECTED (Protocol) location: {title}")
                    record_rejected_other("Protocol", title, "Location")
                    continue

                # 3b. Requirements section automation check (strictly required, ignoring optional/nice-to-have)
                req_items = o.get("requirementsExpected") or o.get("requirements") or []
                detail_desc = "\n".join(str(x) for x in req_items if x) if isinstance(req_items, list) else str(req_items or "")
                portal_skills = [str(t) for t in (techs or []) if t]
                if not detail_desc and job_url:
                    det_page = context.new_page()
                    try:
                        det_page.goto(job_url, wait_until="domcontentloaded", timeout=15000)
                        det_soup = BeautifulSoup(det_page.content(), "html.parser")
                        if not portal_skills:
                            portal_skills = parsers.extract_portal_required_skills(det_soup, "PROTOCOL")
                        req_sec = det_soup.find(attrs={"data-test": "section-requirements"})
                        if req_sec:
                            for opt_sub in req_sec.find_all(attrs={"data-test": lambda v: v and "optional" in str(v).lower()}):
                                opt_sub.decompose()
                            detail_desc = req_sec.get_text(separator="\n", strip=True)
                        else:
                            for nav_el in det_soup.find_all(["header", "footer", "nav", "aside"]):
                                nav_el.decompose()
                            detail_desc = (det_soup.find("main") or det_soup).get_text(separator="\n", strip=True)
                    except Exception as e_det:
                        logger.debug(f"Could not inspect Protocol detail page {job_url}: {e_det}")
                    finally:
                        det_page.close()

                if (portal_skills and any(parsers.is_automation_skill(s) for s in portal_skills)) or (detail_desc and parsers.is_automation_in_must_have_description(detail_desc)):
                    logger.info(f"  REJECTED (Protocol) automation in requirements: {title}")
                    record_rejected_automation("Protocol", title)
                    continue
                    
                # 4. Salary extraction
                sal_str = "Not given"
                for toc in (o.get("typesOfContracts") or []):
                    sal = toc.get("salary")
                    if sal:
                        f = sal.get("from")
                        t = sal.get("to")
                        curr = sal.get("currencySymbol") or "zł"
                        unit = sal.get("timeUnit", {}).get("shortForm") or "mies."
                        kind = sal.get("kindName") or ""
                        if f and t:
                            sal_str = f"{f} - {t} {curr} {kind} / {unit}".strip()
                        elif t:
                            sal_str = f"do {t} {curr} {kind} / {unit}".strip()
                        elif f:
                            sal_str = f"od {f} {curr} {kind} / {unit}".strip()
                        break
                        
                if sal_str == "Not given" and o.get("salary"):
                    sal = o.get("salary")
                    f = sal.get("from")
                    t = sal.get("to")
                    curr = sal.get("currency") or "zł"
                    unit = sal.get("timeUnit", {}).get("shortForm") or "mies."
                    if f and t:
                        sal_str = f"{f} - {t} {curr} / {unit}".strip()
                    elif t:
                        sal_str = f"do {t} {curr} / {unit}".strip()
                    elif f:
                        sal_str = f"od {f} {curr} / {unit}".strip()
                        
                # 5. City display
                cities = [wp.get("city") or wp.get("location") for wp in workplaces if wp.get("city") or wp.get("location")]
                primary_city = cities[0] if cities else ""
                if is_remote and not has_tricity:
                    city_display = "Remote"
                elif is_remote and has_tricity:
                    city_display = f"{primary_city} / Remote" if primary_city else "Remote"
                else:
                    city_display = primary_city or "Gdańsk"
                    
                # 6. Date
                pub_iso = o.get("publicationDateUtc", "")
                pub_date = pub_iso[:10] if pub_iso else ""
                stack_tags = ", ".join(parsers.extract_tech_stack(f"{title}\n{detail_desc}", max_tags=9, portal_skills=portal_skills))
                
                jobs.append({
                    'title': title,
                    'url': job_url,
                    'company': company,
                    'source': 'Protocol',
                    'city': city_display,
                    'pay': sal_str,
                    'published_at': pub_date,
                    'tech_stack': stack_tags
                })
                record_accepted("Protocol", title)
                logger.info(f"  ACCEPTED (Protocol): {title} @ {company}")
        except Exception as e:
            logger.error(f"Error scraping Protocol query {s_url}: {e}")
        finally:
            context.close()
            time.sleep(1.5)
            
    return jobs


def scrape_bulldogjob(browser, deep=False):
    logger.info("Scraping Bulldogjob...")
    update_progress("Bulldog", "", "Scanning Bulldogjob listings...")
    jobs = []
    context = create_stealth_context(browser)
    page = context.new_page()
    max_pages = 3 if deep else 1
    
    all_urls = []
    base_search_urls = [
        "https://bulldogjob.pl/companies/jobs/s/role,qa",
        "https://bulldogjob.pl/companies/jobs/s/role,qa/city,Trojmiasto",
        "https://bulldogjob.pl/companies/jobs/s/role,qa/remote,true"
    ]
    
    for base in base_search_urls:
        if is_stop_requested():
            break
        for pg in range(1, max_pages + 1):
            if is_stop_requested():
                break
            url = f"{base}?page={pg}" if pg > 1 else base
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1000)
                dismiss_cookie_consent(page)
                soup = BeautifulSoup(page.content(), 'html.parser')
                for a in soup.find_all('a', href=True):
                    href = a['href']
                    if '/companies/jobs/' in href and '/companies/jobs/s/' not in href and any(c.isdigit() for c in href):
                        full = href if href.startswith('http') else f"https://bulldogjob.pl{href}"
                        if full not in all_urls:
                            all_urls.append(full)
            except Exception as e:
                logger.error(f"Error collecting Bulldogjob URLs from {url}: {e}")
                
    page.close()
    logger.info(f"Bulldogjob total unique URLs to visit: {len(all_urls)}")
    
    for url in all_urls:
        if is_known_url_in_db(url):
            record_scanned("Bulldog", url)
            record_known_duplicate("Bulldog", url.split('/companies/jobs/')[-1])
            continue
        # Fast pre-filter by URL slug before navigating
        slug = url.split('/companies/jobs/')[-1].lower()
        slug_reject_reason = parsers.should_reject_url_slug(slug)
        if slug_reject_reason:
            record_scanned("Bulldog", url)
            if slug_reject_reason == 'AUTOMATION':
                record_rejected_automation("Bulldog", slug)
            else:
                record_rejected_other("Bulldog", slug, "Title")
            logger.info(f"  REJECTED (Bulldog) slug: {slug}")
            continue

        job_page = context.new_page()
        try:
            job_page.goto(url, wait_until="domcontentloaded", timeout=15000)
            job_page.wait_for_timeout(1000)
            dismiss_cookie_consent(job_page)
            
            soup = BeautifulSoup(job_page.content(), 'html.parser')
            
            # Check ld+json
            ld_scripts = soup.find_all('script', type='application/ld+json')
            ld_data = {}
            for s in ld_scripts:
                raw_text = s.get_text().strip()
                if raw_text:
                    try:
                        d = json.loads(raw_text, strict=False)
                        if isinstance(d, dict) and d.get('@type') == 'JobPosting':
                            ld_data = d
                            break
                    except: pass
                    
            title = ld_data.get('title')
            if not title:
                h1 = soup.find('h1')
                title = h1.get_text(strip=True) if h1 else ''
            record_scanned("Bulldog", title or url)
                
            if not title or not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (Bulldog) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("Bulldog", title)
                else:
                    record_rejected_other("Bulldog", title, "Title")
                continue
                
            company = "Unknown"
            if ld_data.get('hiringOrganization'):
                org = ld_data['hiringOrganization']
                company = org.get('name', company) if isinstance(org, dict) else str(org)
                
            # Location check
            is_remote = (ld_data.get('jobLocationType') == 'TELECOMMUTE')
            city = ""
            
            loc = ld_data.get('jobLocation')
            if loc:
                locs = loc if isinstance(loc, list) else [loc]
                for item in locs:
                    if isinstance(item, dict):
                        addr = item.get('address') or {}
                        c_name = (addr.get('addressLocality') or '') if isinstance(addr, dict) else ''
                        if c_name and parsers.POMERANIA_REGEX.search(c_name):
                            city = c_name
                            break
                            
            header_node = soup.find('h1')
            h_parent = header_node.find_parent('div') if header_node else None
            h_text = h_parent.get_text(separator=' ') if h_parent else ''
            
            if not is_remote and (parsers.REMOTE_REGEX.search(h_text) or 'remote' in url.lower()):
                is_remote = True
            if not city and parsers.POMERANIA_REGEX.search(h_text):
                m = parsers.POMERANIA_REGEX.search(h_text)
                city = m.group(0).title()
                
            if not is_remote and not city:
                logger.info(f"  REJECTED (Bulldog) location: {title} @ {company}")
                record_rejected_other("Bulldog", title, "Location")
                continue
                
            # Automation tools check in must-have requirements only (strictly ignoring nice-to-have / mile widziane)
            desc = str(ld_data.get('description') or '')
            portal_skills = parsers.extract_portal_required_skills(soup, 'Bulldog')
            has_auto = False
            if portal_skills and any(parsers.is_automation_skill(s) for s in portal_skills):
                has_auto = True
            elif desc and parsers.is_automation_in_must_have_description(desc):
                has_auto = True
                            
            if has_auto:
                logger.info(f"  REJECTED (Bulldog) automation tools: {title} @ {company}")
                record_rejected_automation("Bulldog", title)
                continue
                
            # Salary extraction
            pay = "Not given"
            base_sal = ld_data.get('baseSalary')
            if base_sal and isinstance(base_sal, dict):
                val = base_sal.get('value', {})
                curr = base_sal.get('currency', 'PLN')
                min_v = val.get('minValue')
                max_v = val.get('maxValue')
                unit = (val.get('unitText') or base_sal.get('unitText') or '').upper()
                u_suffix = ""
                if unit in ['YEAR', 'ANNUAL', 'YEARLY']:
                    u_suffix = " / rok"
                elif unit in ['MONTH', 'MONTHLY']:
                    u_suffix = " / mies."
                elif unit in ['HOUR', 'HOURLY']:
                    u_suffix = " / godz."
                elif unit in ['DAY', 'DAILY']:
                    u_suffix = " / dzień"
                elif unit:
                    u_suffix = f" / {unit.lower()}"
                if min_v and max_v:
                    pay = f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                elif min_v:
                    pay = f"od {int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
                    
            # Published date
            pub_date = ld_data.get('datePosted', '')
            if pub_date:
                pub_date = parsers.format_date_str(str(pub_date))
                
            is_hybrid = bool(re.search(r'(?i)\b(hybryd\w*|hybrid)\b', h_text)) and not is_remote
            is_office = bool(re.search(r'(?i)\b(stacjonarn\w*|on-?site|office|biur\w*)\b', h_text)) and not is_remote and not is_hybrid
            if is_hybrid and city:
                city_display = f"{city} (Hybrid)"
            elif is_office and city:
                city_display = f"{city} (Office)"
            elif is_remote and city:
                city_display = f"{city} / Remote"
            elif is_remote:
                city_display = "Remote"
            else:
                city_display = city
            
            portal_skills = parsers.extract_portal_required_skills(soup, 'Bulldog')
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{title} {desc}", max_tags=9, portal_skills=portal_skills))
            jobs.append({
                'title': title,
                'url': url,
                'company': company,
                'source': 'Bulldog',
                'city': city_display,
                'pay': pay,
                'published_at': pub_date,
                'tech_stack': stack_tags
            })
            record_accepted("Bulldog", title)
            logger.info(f"  ACCEPTED (Bulldog): {title} @ {company} | {city_display} | {pay}")
            
        except Exception as e:
            logger.error(f"Error scraping Bulldog {url[:60]}...: {e}")
        finally:
            job_page.close()
            
    context.close()
    return jobs


def scrape_solidjobs(browser, deep=False):
    logger.info("Scraping Solid.jobs...")
    update_progress("Solid", "", "Scanning Solid.jobs listings...")
    context = create_stealth_context(browser)
    page = context.new_page()
    jobs = []
    
    search_queries = [
        "https://solid.jobs/offers/it;parsedSearchTerm=qa",
        "https://solid.jobs/offers/it;parsedSearchTerm=tester",
        "https://solid.jobs/offers/it;parsedSearchTerm=testy",
        "https://solid.jobs/offers/it;parsedSearchTerm=testing"
    ]
    if deep:
        search_queries.extend([
            "https://solid.jobs/offers/it;location=Gda%C5%84sk",
            "https://solid.jobs/offers/it;location=Gdynia",
            "https://solid.jobs/offers/it;location=Sopot",
            "https://solid.jobs/offers/it;location=100%25%20zdalnie"
        ])
        
    all_urls = []
    for query_url in search_queries:
        try:
            page.goto(query_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1200)
            dismiss_cookie_consent(page)
            for _ in range(2):
                page.mouse.wheel(0, 1800)
                page.wait_for_timeout(600)
            
            soup = BeautifulSoup(page.content(), 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                if '/offer/' in href:
                    full_url = href if href.startswith('http') else f"https://solid.jobs{href}"
                    if full_url not in all_urls:
                        all_urls.append(full_url)
        except Exception as e:
            logger.error(f"Error collecting Solid.jobs URLs from {query_url}: {e}")
            
    page.close()
    logger.info(f"Solid.jobs total unique URLs to visit: {len(all_urls)}")
    
    for url in all_urls:
        if is_known_url_in_db(url):
            record_scanned("Solid", url)
            record_known_duplicate("Solid", url.split('/offer/')[-1])
            continue
        # Fast pre-filter by URL slug before navigating
        slug = url.split('/offer/')[-1].lower()
        slug_reject_reason = parsers.should_reject_url_slug(slug)
        if slug_reject_reason:
            record_scanned("Solid", url)
            if slug_reject_reason == 'AUTOMATION':
                record_rejected_automation("Solid", slug)
            else:
                record_rejected_other("Solid", slug, "Title")
            logger.info(f"  REJECTED (Solid) slug: {slug}")
            continue

        job_page = context.new_page()
        try:
            job_page.goto(url, wait_until="domcontentloaded", timeout=15000)
            job_page.wait_for_timeout(1000)
            if '/offer-not-found' in job_page.url:
                logger.info(f"  SKIPPED (Solid) expired/redirected offer: {url}")
                continue
            dismiss_cookie_consent(job_page)
            
            soup = BeautifulSoup(job_page.content(), 'html.parser')
            ld_scripts = soup.find_all('script', type='application/ld+json')
            ld_data = {}
            for s in ld_scripts:
                raw_text = s.get_text().strip()
                if raw_text:
                    try:
                        d = json.loads(raw_text, strict=False)
                        if isinstance(d, dict) and d.get('@type') == 'JobPosting':
                            ld_data = d
                            break
                    except: pass
                    
            title = ld_data.get('title') or (soup.find('h1').get_text(strip=True) if soup.find('h1') else '')
            record_scanned("Solid", title or url)
            
            if not title or not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (Solid) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("Solid", title)
                else:
                    record_rejected_other("Solid", title, "Title")
                continue
                
            hero = soup.find(class_='sj-offer-v2-hero-company')
            hero_text = hero.get_text(separator=' | ', strip=True) if hero else ''
            
            company = "Unknown"
            if hero:
                comp_lbl = hero.find('sj-icon-with-label', attrs={'iconname': 'fa-buildings'})
                if comp_lbl:
                    company = comp_lbl.get_text(strip=True)
            if company == "Unknown" and ld_data.get('hiringOrganization'):
                org = ld_data['hiringOrganization']
                company = org.get('name', company) if isinstance(org, dict) else str(org)
                
            # Location check: Parse hero badge cleanly
            is_remote = (ld_data.get('jobLocationType') == 'TELECOMMUTE') or ('100% zdalnie' in hero_text.lower())
            city = ""
            if hero:
                loc_lbl = hero.find('sj-icon-with-label', attrs={'iconname': 'fa-location-dot'})
                if loc_lbl:
                    c_cand = loc_lbl.get_text(strip=True)
                    if parsers.POMERANIA_REGEX.search(c_cand):
                        city = c_cand
                        
            if not city:
                loc = ld_data.get('jobLocation')
                if loc:
                    locs = loc if isinstance(loc, list) else [loc]
                    for item in locs:
                        if isinstance(item, dict):
                            addr = item.get('address') or {}
                            c_name = (addr.get('addressLocality') or '') if isinstance(addr, dict) else ''
                            if c_name and parsers.POMERANIA_REGEX.search(c_name):
                                city = c_name
                                break
                                
            # If hybrid or on-site in non-Pomerania city, explicitly reject
            is_non_pom_hybrid = ('hybrydowo' in hero_text.lower() or 'stacjonarnie' in hero_text.lower()) and not city and not is_remote
            if is_non_pom_hybrid or (not is_remote and not city):
                logger.info(f"  REJECTED (Solid) location: {title} @ {company} (hero: {hero_text})")
                record_rejected_other("Solid", title, "Location")
                continue
                
            # Automation tools check in strictly must-have requirements (ignoring nice-to-have / mile widziane)
            desc = str(ld_data.get('description') or '')
            has_auto = False
            portal_skills = parsers.extract_portal_required_skills(soup, 'SOLID')
            if portal_skills and any(parsers.is_automation_skill(s) for s in portal_skills):
                has_auto = True
            elif desc and parsers.is_automation_in_must_have_description(desc):
                has_auto = True
                            
            if has_auto:
                logger.info(f"  REJECTED (Solid) automation tools: {title} @ {company}")
                record_rejected_automation("Solid", title)
                continue
                
            # Salary extraction
            pay = "Not given"
            base_sal = ld_data.get('baseSalary')
            if base_sal and isinstance(base_sal, dict):
                val = base_sal.get('value', {})
                curr = base_sal.get('currency', 'PLN')
                min_v = val.get('minValue')
                max_v = val.get('maxValue')
                unit = (val.get('unitText') or base_sal.get('unitText') or '').upper()
                u_suffix = ""
                if unit in ['YEAR', 'ANNUAL', 'YEARLY']:
                    u_suffix = " / rok"
                elif unit in ['MONTH', 'MONTHLY']:
                    u_suffix = " / mies."
                elif unit in ['HOUR', 'HOURLY']:
                    u_suffix = " / godz."
                elif unit in ['DAY', 'DAILY']:
                    u_suffix = " / dzień"
                elif unit:
                    u_suffix = f" / {unit.lower()}"
                if min_v and max_v:
                    pay = f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                elif min_v:
                    pay = f"od {int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
                    
            pub_date = ld_data.get('datePosted', '')
            if pub_date:
                pub_date = parsers.format_date_str(str(pub_date))
                
            is_hybrid = ('hybrydowo' in hero_text.lower() or 'hybrid' in hero_text.lower()) and not is_remote
            is_office = ('stacjonarnie' in hero_text.lower() or 'biur' in hero_text.lower()) and not is_remote and not is_hybrid
            if is_hybrid and city:
                city_display = f"{city} (Hybrid)"
            elif is_office and city:
                city_display = f"{city} (Office)"
            elif is_remote and city:
                city_display = f"{city} / Remote"
            elif is_remote:
                city_display = "Remote"
            else:
                city_display = city
            
            portal_skills = parsers.extract_portal_required_skills(soup, 'Solid')
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{title} {desc}", max_tags=9, portal_skills=portal_skills))
            jobs.append({
                'title': title,
                'url': url,
                'company': company,
                'source': 'Solid',
                'city': city_display,
                'pay': pay,
                'published_at': pub_date,
                'tech_stack': stack_tags
            })
            record_accepted("Solid", title)
            logger.info(f"  ACCEPTED (Solid): {title} @ {company} | {city_display} | {pay}")
            
        except Exception as e:
            logger.error(f"Error scraping Solid {url[:60]}...: {e}")
        finally:
            job_page.close()
            
    context.close()
    return jobs


def scrape_4programmers(browser, deep=False):
    logger.info("Scraping 4programmers...")
    update_progress("4prog", "", "Scanning 4programmers listings...")
    context = create_stealth_context(browser)
    page = context.new_page()
    jobs = []
    
    search_queries = [
        "https://4programmers.net/Praca?q=tester",
        "https://4programmers.net/Praca?q=qa",
        "https://4programmers.net/Praca?q=test"
    ]
    if deep:
        search_queries.extend([
            "https://4programmers.net/Praca?remote=1",
            "https://4programmers.net/Praca?city=Gda%C5%84sk",
            "https://4programmers.net/Praca?city=Gdynia"
        ])
        
    all_urls = []
    for q_url in search_queries:
        try:
            page.goto(q_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)
            dismiss_cookie_consent(page)
            
            soup = BeautifulSoup(page.content(), 'html.parser')
            for a in soup.find_all('a', href=True):
                href = a['href']
                path = href.replace('https://4programmers.net', '').replace('http://4programmers.net', '')
                if re.search(r'/Praca/\d+-[\w-]+', path, re.IGNORECASE) and not any(x in path for x in ['/Oferta', '/Cennik']):
                    full_url = href if href.startswith('http') else f"https://4programmers.net{href}"
                    if full_url not in all_urls:
                        all_urls.append(full_url)
        except Exception as e:
            logger.error(f"Error collecting 4programmers URLs from {q_url}: {e}")
            
    page.close()
    logger.info(f"4programmers total unique URLs to visit: {len(all_urls)}")
    
    for url in all_urls:
        if is_known_url_in_db(url):
            record_scanned("4prog", url)
            record_known_duplicate("4prog", url.split('/Praca/')[-1])
            continue
        # Fast pre-filter by URL slug before navigating
        slug = url.split('/Praca/')[-1].lower()
        slug_reject_reason = parsers.should_reject_url_slug(slug)
        if slug_reject_reason:
            record_scanned("4prog", url)
            if slug_reject_reason == 'AUTOMATION':
                record_rejected_automation("4prog", slug)
            else:
                record_rejected_other("4prog", slug, "Title")
            logger.info(f"  REJECTED (4programmers) slug: {slug}")
            continue

        job_page = context.new_page()
        try:
            job_page.goto(url, wait_until="domcontentloaded", timeout=15000)
            job_page.wait_for_timeout(1000)
            dismiss_cookie_consent(job_page)
            
            soup = BeautifulSoup(job_page.content(), 'html.parser')
            h1 = soup.find('h1')
            title = h1.get_text(strip=True) if h1 else ''
            if any(b in title.lower() for b in ['blocked', 'sorry', 'just a moment', 'attention required']):
                logger.info(f"  SKIPPED (4programmers) WAF block: {title}")
                continue
            record_scanned("4prog", title or url)
            
            if not title or not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (4programmers) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("4prog", title)
                else:
                    record_rejected_other("4prog", title, "Title")
                continue
                
            comp_a = soup.find('a', href=lambda h: h and '/Praca/Firma/' in h)
            company = comp_a.get_text(strip=True) if comp_a else "Unknown"
            
            for nav_el in soup.find_all(['header', 'footer', 'nav', 'aside']):
                nav_el.decompose()
            main_node = soup.find('main') or soup.find('article') or soup.find(id='job-offer') or soup
            text_content = main_node.get_text(separator='\n', strip=True)
            
            # Location check
            is_remote = bool(parsers.REMOTE_REGEX.search(text_content) or 'zdalna' in text_content.lower())
            city = ""
            if parsers.POMERANIA_REGEX.search(text_content):
                m = parsers.POMERANIA_REGEX.search(text_content)
                city = m.group(0).title()
                
            if not is_remote and not city:
                logger.info(f"  REJECTED (4programmers) location: {title} @ {company}")
                record_rejected_other("4prog", title, "Location")
                continue
                
            # Automation tools in must-have requirements only (ignoring nice-to-have / mile widziane)
            has_auto = False
            if text_content and parsers.is_automation_in_must_have_description(text_content):
                has_auto = True
                        
            if has_auto:
                logger.info(f"  REJECTED (4programmers) automation tools: {title} @ {company}")
                record_rejected_automation("4prog", title)
                continue
                
            # Pay
            pay = "Not given"
            m_pay = parsers.PAY_REGEX.search(text_content)
            if m_pay:
                pay = m_pay.group(0).strip()
                
            is_hybrid = bool(re.search(r'(?i)\b(hybryd\w*|hybrid)\b', text_content)) and not is_remote
            is_office = bool(re.search(r'(?i)\b(stacjonarn\w*|on-?site)\b', text_content)) and not is_remote and not is_hybrid
            if is_hybrid and city:
                city_display = f"{city} (Hybrid)"
            elif is_office and city:
                city_display = f"{city} (Office)"
            elif is_remote and city:
                city_display = f"{city} / Remote"
            elif is_remote:
                city_display = "Remote"
            else:
                city_display = city
            
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{title} {text_content}", max_tags=9))
            jobs.append({
                'title': title,
                'url': url,
                'company': company,
                'source': '4programmers',
                'city': city_display,
                'pay': pay,
                'published_at': '',
                'tech_stack': stack_tags
            })
            record_accepted("4prog", title)
            logger.info(f"  ACCEPTED (4programmers): {title} @ {company} | {city_display} | {pay}")
        except Exception as e:
            logger.error(f"Error scraping 4programmers {url}: {e}")
        finally:
            job_page.close()
            
    context.close()
    return jobs


# ---------------------------------------------------------------------------
# Dedicated LinkedIn app profile
# ---------------------------------------------------------------------------
# Automation must NOT reuse the user's live Brave/Chrome session: sharing one
# `li_at` between a real browser and headless Chromium makes LinkedIn treat the
# second client as session hijacking and logs the user out everywhere. Instead
# the app keeps its own persistent Chromium profile, logged in once by the user.
LI_PROFILE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "linkedin_profile")
_LI_PROFILE_LOCK = threading.RLock()
LI_LOGIN_STATE = {"in_progress": False, "success": False, "message": ""}

_LI_PROFILE_LAUNCH_ARGS = [
    '--disable-blink-features=AutomationControlled',
    '--no-sandbox',
    '--disable-infobars',
    '--disable-dev-shm-usage',
    '--no-first-run',
    '--no-default-browser-check',
    '--window-size=1280,900',
    # Authenticated sessions run headed (off-screen): headless Chromium exposes
    # "HeadlessChrome" in the UA and zero plugins, which looks like automation
    # and can get the account challenged. Headed matches the login fingerprint.
    '--window-position=-32000,-32000',
]


def linkedin_profile_exists() -> bool:
    try:
        return os.path.isdir(LI_PROFILE_DIR) and bool(os.listdir(LI_PROFILE_DIR))
    except Exception:
        return False


def is_linkedin_profile_logged_in() -> bool:
    """True only when the dedicated profile exists and was marked logged in."""
    import database
    flagged = database.get_setting('linkedin_profile_logged_in', 'false') == 'true'
    return bool(flagged and linkedin_profile_exists())


def get_linkedin_profile_status() -> Dict[str, Any]:
    """Status shaped like the old cookie status so the existing UI can render it."""
    import database
    exists = linkedin_profile_exists()
    flagged = database.get_setting('linkedin_profile_logged_in', 'false') == 'true'
    logged_in = bool(exists and flagged)
    return {
        "configured": bool(exists),
        "valid": logged_in,
        "expired": bool(exists and not logged_in),
        "using_profile": True,
        "login_in_progress": bool(LI_LOGIN_STATE.get("in_progress")),
        "message": LI_LOGIN_STATE.get("message", ""),
        "checked_at": time.time(),
    }


def _launch_linkedin_profile(p, headless: bool = False):
    os.makedirs(LI_PROFILE_DIR, exist_ok=True)
    return p.chromium.launch_persistent_context(
        user_data_dir=LI_PROFILE_DIR,
        headless=headless,
        args=list(_LI_PROFILE_LAUNCH_ARGS),
        viewport={"width": 1280, "height": 900},
        locale="pl-PL",
    )


@contextmanager
def _linkedin_profile_session(p, headless: bool = False):
    """Open the persistent app profile; only one caller may use it at a time."""
    if not _LI_PROFILE_LOCK.acquire(blocking=False):
        raise RuntimeError("LinkedIn app profile is busy (login or another scan is using it)")
    ctx = None
    try:
        ctx = _launch_linkedin_profile(p, headless=headless)
        yield ctx
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        _LI_PROFILE_LOCK.release()


def _safe_close(obj):
    try:
        if obj is not None:
            obj.close()
    except Exception as e:
        logger.debug(f"close failed (ignored): {e}")


_LI_PROFILE_CHECK_SCRIPT = r'''
import json, sys
result = {"ok": False}
try:
    from playwright.sync_api import sync_playwright
    profile = sys.argv[1]
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=profile,
            headless=False,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-infobars",
                "--disable-dev-shm-usage",
                "--no-first-run",
                "--no-default-browser-check",
                "--window-size=1280,900",
                "--window-position=-32000,-32000",
            ],
            viewport={"width": 1280, "height": 900},
            locale="pl-PL",
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1200)
            url = (page.url or "").lower()
            result["ok"] = ("/feed" in url) and not any(
                x in url for x in ["/login", "/authwall", "/signup", "/checkpoint"]
            )
        finally:
            ctx.close()
except Exception as exc:
    result["error"] = str(exc)[:300]
print(json.dumps(result))
'''


def _run_profile_login_check(timeout: int = 90):
    """Run the login check in a killable child process so a hung driver can't lock the app."""
    import subprocess
    import sys as _sys
    proc = subprocess.Popen(
        [_sys.executable, "-c", _LI_PROFILE_CHECK_SCRIPT, LI_PROFILE_DIR],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.warning("LinkedIn profile check timed out; force-killing the browser processes.")
        for child_pid, _name in _iter_descendant_processes(proc.pid):
            _terminate_process(child_pid)
        _terminate_process(proc.pid)
        try:
            proc.communicate(timeout=10)
        except Exception:
            pass
        return None
    for line in reversed((out or "").strip().splitlines()):
        try:
            payload = json.loads(line)
        except Exception:
            continue
        if "ok" in payload:
            if payload.get("error"):
                logger.debug(f"LinkedIn profile check error: {payload['error']}")
            return bool(payload.get("ok"))
    return None


def check_linkedin_profile_login() -> bool:
    """Verify the persistent profile is logged in by opening /feed headlessly."""
    import database
    if not linkedin_profile_exists():
        database.set_setting('linkedin_profile_logged_in', 'false')
        return False
    if not _LI_PROFILE_LOCK.acquire(blocking=False):
        # Busy (scan/login running) — trust the stored flag rather than queueing.
        return database.get_setting('linkedin_profile_logged_in', 'false') == 'true'
    try:
        result = _run_profile_login_check(timeout=90)
        if result is None:
            return database.get_setting('linkedin_profile_logged_in', 'false') == 'true'
        database.set_setting('linkedin_profile_logged_in', 'true' if result else 'false')
        return result
    finally:
        _LI_PROFILE_LOCK.release()


def start_linkedin_login() -> Dict[str, Any]:
    """Open a visible Chromium window using the app profile so the user can log in.

    The login runs in a background thread and closes automatically once /feed is
    reached (or after 10 minutes). Cookies stay in the app's own profile dir, so
    the user's regular browser session is never touched.
    """
    if LI_LOGIN_STATE.get("in_progress"):
        return {"started": False, "reason": "in_progress", "message": "Login is already in progress."}
    if not _LI_PROFILE_LOCK.acquire(blocking=False):
        return {"started": False, "reason": "busy", "message": "A scan or another login is using the LinkedIn profile."}
    LI_LOGIN_STATE.update(in_progress=True, success=False, message="Opening LinkedIn login window...")

    def worker():
        import database
        p = None
        ctx = None
        success = False
        try:
            p = sync_playwright().start()
            ctx = _launch_linkedin_profile(p, headless=False)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            LI_LOGIN_STATE["message"] = "Log in to LinkedIn in the opened window..."
            try:
                page.goto("https://www.linkedin.com/login", wait_until="domcontentloaded", timeout=25000)
            except Exception:
                pass
            deadline = time.time() + 600
            while time.time() < deadline:
                try:
                    if page.is_closed():
                        LI_LOGIN_STATE["message"] = "Login window closed. Checking the profile..."
                        break
                    page.wait_for_timeout(1500)
                    cookies = ctx.cookies("https://www.linkedin.com")
                except Exception:
                    break
                has_li = any(c.get("name") == "li_at" and c.get("value") for c in cookies)
                url = (page.url or "").lower()
                if has_li and not any(x in url for x in ['/login', '/authwall', '/signup', '/checkpoint']):
                    try:
                        page.goto("https://www.linkedin.com/feed/", wait_until="domcontentloaded", timeout=15000)
                        page.wait_for_timeout(1500)
                        if '/feed' in (page.url or "").lower():
                            success = True
                            LI_LOGIN_STATE["message"] = "Logged in. Saving profile..."
                            page.wait_for_timeout(2500)
                            break
                    except Exception:
                        pass
                LI_LOGIN_STATE["message"] = "Waiting for you to finish logging in..."
            if not success:
                LI_LOGIN_STATE["message"] = "Login window closed or timed out."
        except Exception as e:
            LI_LOGIN_STATE["message"] = f"Login error: {e}"
        finally:
            _safe_close(ctx)
            try:
                if p is not None:
                    p.stop()
            except Exception:
                pass
            final_ok = success
            if not success:
                # The window may have been closed right after a successful login;
                # verify the saved profile before reporting failure.
                try:
                    verified = _run_profile_login_check(timeout=60)
                except Exception:
                    verified = None
                if verified:
                    final_ok = True
                    LI_LOGIN_STATE["message"] = "Logged in. Profile saved."
            try:
                database.set_setting('linkedin_profile_logged_in', 'true' if final_ok else 'false')
            except Exception:
                pass
            LI_LOGIN_STATE["success"] = final_ok
            LI_LOGIN_STATE["in_progress"] = False
            _LI_PROFILE_LOCK.release()

    threading.Thread(target=worker, name="linkedin-login", daemon=True).start()
    return {"started": True, "message": "Login window opened."}


def reset_linkedin_profile() -> Dict[str, Any]:
    """Sign the app out by deleting its dedicated profile (never the user's browser)."""
    if LI_LOGIN_STATE.get("in_progress"):
        return {"ok": False, "message": "Cannot reset while login is in progress."}
    if not _LI_PROFILE_LOCK.acquire(blocking=False):
        return {"ok": False, "message": "Cannot reset while a scan is using the profile."}
    try:
        import shutil
        import database
        if os.path.isdir(LI_PROFILE_DIR):
            shutil.rmtree(LI_PROFILE_DIR, ignore_errors=True)
        database.set_setting('linkedin_profile_logged_in', 'false')
        return {"ok": True, "message": "LinkedIn app profile removed."}
    finally:
        _LI_PROFILE_LOCK.release()


def _get_linkedin_playwright_session(li_at: str) -> tuple[str, list]:
    """Removed: authentication now uses the dedicated app profile.

    Keeping this dead helper would make it far too easy to reintroduce the
    cookie-sharing pattern that logs the user out of their real browser.
    """
    raise RuntimeError("LinkedIn automation must use the dedicated app profile, not a copied session cookie")


def is_linkedin_cookie_valid(cookie_val: str = "") -> bool:
    """Deprecated: LinkedIn auth now uses the dedicated app profile.

    Kept for callers that still pass a cookie value; the argument is ignored so
    the user's real browser session is never touched.
    """
    try:
        import database
        flagged = database.get_setting('linkedin_profile_logged_in', 'false') == 'true'
        return bool(flagged and linkedin_profile_exists())
    except Exception:
        return False


def scrape_linkedin(browser, deep=False):
    # Always use Guest Mode for bulk job-board searches so frequent 30-min scans never trigger
    # LinkedIn session-hijacking detection or log the user out of Brave.
    context = browser.new_context(
        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
        viewport={"width": 1280, "height": 900}
    )
    logger.info("Scraping LinkedIn (guest mode)...")
        
    update_progress("LinkedIn", "", "Scanning LinkedIn QA listings...")
    jobs = []
    
    search_queries = [
        # 0. SNIPER QUERIES: Past 1 Hour (f_TPR=r3600) & Past 24 Hours (f_TPR=r86400) for earliest-applier advantage
        ("https://www.linkedin.com/jobs/search?keywords=Tester%20Manualny&location=Poland&f_WT=2&f_TPR=r86400&sortBy=DD", True),
        ("https://www.linkedin.com/jobs/search?keywords=Manual%20QA&location=Poland&f_WT=2&f_TPR=r86400&sortBy=DD", True),
        ("https://www.linkedin.com/jobs/search?keywords=QA&location=Gda%C5%84sk&f_TPR=r86400&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Gda%C5%84sk&f_TPR=r86400&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Poland&f_WT=2&f_TPR=r3600&sortBy=DD", True),
        # 1. Pomerania Local queries (Gdańsk, Gdynia, Sopot/Tricity) prioritized first
        ("https://www.linkedin.com/jobs/search?keywords=QA&location=Gda%C5%84sk&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Gda%C5%84sk&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=QA&location=Gdynia&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Gdynia&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=QA&location=Tr%C3%B3jmiasto&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Tr%C3%B3jmiasto&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=QA&location=Sopot&sortBy=DD", False),
        ("https://www.linkedin.com/jobs/search?keywords=Tester&location=Sopot&sortBy=DD", False),
        # 2. Nationwide Remote queries
        ("https://www.linkedin.com/jobs/search?keywords=Manual%20QA&location=Poland&f_WT=2&sortBy=DD", True),
        ("https://www.linkedin.com/jobs/search?keywords=Tester%20Manualny&location=Poland&f_WT=2&sortBy=DD", True),
        ("https://www.linkedin.com/jobs/search?keywords=QA%20Tester&location=Poland&f_WT=2&sortBy=DD", True),
    ]
    if deep:
        search_queries.extend([
            ("https://www.linkedin.com/jobs/search?keywords=Software%20Tester&location=Poland&f_WT=2&sortBy=DD", True),
            ("https://www.linkedin.com/jobs/search?keywords=Tester%20Oprogramowania&location=Poland&f_WT=2&sortBy=DD", True),
            ("https://www.linkedin.com/jobs/search?keywords=Quality%20Assurance&location=Poland&f_WT=2&sortBy=DD", True),
            ("https://www.linkedin.com/jobs/search?keywords=QA%20Engineer&location=Poland&f_WT=2&sortBy=DD", True),
            ("https://www.linkedin.com/jobs/search?keywords=Manual%20Tester&location=Poland&f_WT=2&sortBy=DD", True),
        ])
        
    card_data = {}
    for query_url, default_remote in search_queries:
        if is_stop_requested():
            break
        page = context.new_page()
        try:
            page.goto(query_url, wait_until="domcontentloaded", timeout=12000)
            page.wait_for_timeout(1000)
            dismiss_cookie_consent(page)
            
            # Scroll slightly to load cards
            if deep:
                for _ in range(4):
                    page.mouse.wheel(0, 2000)
                    page.wait_for_timeout(500)
                    
            soup = BeautifulSoup(page.content(), 'html.parser')
            cards = soup.find_all('div', class_=lambda c: c and 'base-card' in str(c))
            for c in cards:
                t_el = c.find(['h3', 'h4'], class_=lambda cl: cl and 'title' in str(cl))
                cmp_el = c.find(['h4', 'a'], class_=lambda cl: cl and 'subtitle' in str(cl))
                loc_el = c.find('span', class_=lambda cl: cl and 'location' in str(cl))
                time_el = c.find('time')
                link_el = c.find('a', href=True)
                
                title = t_el.get_text(strip=True) if t_el else ''
                company = cmp_el.get_text(strip=True) if cmp_el else 'Unknown'
                loc = loc_el.get_text(strip=True) if loc_el else ''
                pub_date = time_el.get('datetime', '') if time_el else ''
                raw_url = link_el['href'] if link_el else ''
                clean_url = raw_url.split('?')[0] if raw_url else ''
                
                if clean_url:
                    if clean_url not in card_data:
                        card_data[clean_url] = {
                            'title': title,
                            'company': company,
                            'location': loc,
                            'pub_date': pub_date,
                            'is_remote': default_remote
                        }
                    elif default_remote:
                        card_data[clean_url]['is_remote'] = True
        except Exception as e:
            logger.warning(f"Could not load LinkedIn query {query_url}: {e}")
            if "ERR_TOO_MANY_REDIRECTS" in str(e):
                try:
                    context.clear_cookies()
                except Exception:
                    pass
        finally:
            try:
                page.close()
            except Exception:
                pass
            
    logger.info(f"LinkedIn unique job cards collected: {len(card_data)}")
    
    # Filter candidates by title & location first
    candidates = []
    for url, item in card_data.items():
        title = item['title']
        record_scanned("LinkedIn", title or url)
        if not title or not parsers.is_title_valid(title):
            if parsers.is_automation_title(title):
                record_rejected_automation("LinkedIn", title)
            else:
                record_rejected_other("LinkedIn", title, "Title")
            continue
            
        loc = item['location']
        is_pomerania = bool(parsers.POMERANIA_REGEX.search(loc + ' ' + title))
        is_hybrid = bool(re.search(r'(?i)\b(hybrid|hybryd\w*)\b', loc + ' ' + title))
        is_onsite = bool(re.search(r'(?i)\b(on-site|na miejscu|stacjonarn\w*)\b', loc + ' ' + title))
        has_other_city = bool(parsers.NON_POMERANIA_CITIES_REGEX.search(loc + ' ' + title))
        is_explicit_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', loc + ' ' + title)) or bool(item.get('is_remote'))
        
        # 1. Reject if hybrid or on-site in non-Pomerania city
        if is_hybrid and not is_pomerania:
            logger.info(f"  REJECTED (LinkedIn) non-Pomerania hybrid card: {title} @ {loc}")
            record_rejected_other("LinkedIn", title, "Location")
            continue
            
        if is_onsite and not is_pomerania:
            logger.info(f"  REJECTED (LinkedIn) non-Pomerania on-site card: {title} @ {loc}")
            record_rejected_other("LinkedIn", title, "Location")
            continue
            
        if has_other_city and not is_pomerania and not is_explicit_remote:
            logger.info(f"  REJECTED (LinkedIn) non-Pomerania city without remote card: {title} @ {loc}")
            record_rejected_other("LinkedIn", title, "Location")
            continue
            
        candidates.append((url, item))
        
    logger.info(f"LinkedIn candidate manual QA jobs to visit: {len(candidates)}")
    
    # Prioritize candidates not yet in DB so inspection visits fresh/unseen offers first
    import database
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT url, company, title FROM jobs")
    db_rows = cursor.fetchall()
    conn.close()
    
    existing_urls = set(parsers.clean_url(r['url']) for r in db_rows if r['url'])
    existing_comp_titles = set(
        (parsers.normalize_company(r['company'] or ''), parsers.normalize_title(r['title'] or ''))
        for r in db_rows if r['company'] and r['title']
    )

    def is_candidate_in_db(c_tuple):
        c_url, c_item = c_tuple
        cu = parsers.clean_url(c_url)
        nc = parsers.normalize_company(c_item.get('company', ''))
        nt = parsers.normalize_title(c_item.get('title', ''))
        if cu in existing_urls:
            return True
        if nc and nt and not parsers.is_generic_company(nc) and (nc, nt) in existing_comp_titles:
            return True
        return False

    def candidate_sort_key(c_tuple):
        c_url, c_item = c_tuple
        loc_text = (c_item.get('location', '') + ' ' + c_item.get('title', '')).lower()
        is_pom = bool(parsers.POMERANIA_REGEX.search(loc_text))
        in_db = is_candidate_in_db(c_tuple)
        
        # Priority order:
        # 0: Pomerania and not in DB (brand new local Gdańsk/Gdynia/Sopot offers)
        # 1: Remote and not in DB (brand new remote offers)
        # 2: Pomerania and already in DB
        # 3: Remote and already in DB
        if is_pom and not in_db:
            return 0
        elif not in_db:
            return 1
        elif is_pom and in_db:
            return 2
        else:
            return 3

    candidates.sort(key=candidate_sort_key)
    
    # Inspect up to 60 in normal, 100 in deep
    limit = 100 if deep else 60
    for url, item in candidates[:limit]:
        if is_stop_requested():
            break
        if is_candidate_in_db((url, item)) or is_known_url_in_db(url):
            record_known_duplicate("LinkedIn", item.get('title') or url)
            continue
        job_page = context.new_page()
        try:
            job_page.goto(url, wait_until="domcontentloaded", timeout=12000)
            job_page.wait_for_timeout(800)
            dismiss_cookie_consent(job_page)
            
            soup = BeautifulSoup(job_page.content(), 'html.parser')
            ld_scripts = soup.find_all('script', type='application/ld+json')
            ld_data = {}
            for s in ld_scripts:
                raw_text = s.get_text().strip()
                if raw_text:
                    try:
                        d = json.loads(raw_text, strict=False)
                        if isinstance(d, dict) and d.get('@type') == 'JobPosting':
                            ld_data = d
                            break
                    except: pass
                    
            desc = str(ld_data.get('description') or soup.get_text(separator='\n', strip=True))
            
            # --- Location & Hybrid Verification ---
            ld_locality = ""
            jl = ld_data.get('jobLocation') or {}
            if isinstance(jl, dict):
                addr = jl.get('address') or {}
                if isinstance(addr, dict):
                    ld_locality = addr.get('addressLocality') or ''
            ld_loc_type = ld_data.get('jobLocationType') or ''
            
            topcard_loc = ""
            for tag in soup.find_all(['span', 'div', 'p', 'li', 'button', 'a'], class_=lambda cl: cl and any(x in str(cl) for x in ['topcard__flavor', 'location', 'workplace', 'job-details-jobs-unified-top-card__workplace-type', 'topcard__workplace-type', 'job-details-preferences-and-skills', 'ui-label', 'pill', 'badge', 'fit-pill', 'insight'])):
                topcard_loc += " " + tag.get_text(strip=True)
                
            combined_loc_text = f"{item['location']} {ld_locality} {topcard_loc} {item['title']}"
            is_pomerania = bool(parsers.POMERANIA_REGEX.search(combined_loc_text))
            
            # Robust standalone pill extraction (handles obfuscated classes in authenticated view)
            page_pills = set()
            for tag in soup.find_all(['span', 'button', 'a']):
                t_pill = tag.get_text(strip=True)
                if t_pill in ['Remote', '✓ Remote', '✔ Remote', 'Zdalna', 'Praca zdalna', 'Hybrid', '✓ Hybrid', '✔ Hybrid', 'Hybrydowa', 'Praca hybrydowa', 'On-site', '✓ On-site', 'Stacjonarna']:
                    page_pills.add(t_pill.lower().replace('✓', '').replace('✔', '').strip())
                    
            has_remote_pill = 'remote' in page_pills or 'zdalna' in page_pills or 'praca zdalna' in page_pills or bool(re.search(r'(?i)[✓✔]?\s*remote\b', topcard_loc))
            has_hybrid_pill = 'hybrid' in page_pills or 'hybrydowa' in page_pills or 'praca hybrydowa' in page_pills or bool(re.search(r'(?i)[✓✔]?\s*hybrid\b', topcard_loc))
            has_onsite_pill = 'on-site' in page_pills or 'stacjonarna' in page_pills or bool(re.search(r'(?i)[✓✔]?\s*on-site\b', topcard_loc))

            # Combine location context + description for thorough hybrid/on-site detection
            full_context_text = f"{combined_loc_text}\n{desc}"

            is_hybrid_desc = has_hybrid_pill or bool(re.search(
                r'(?i)\b(hybryd\w*|hybrid\w*|model\s+hybrydowy|praca\s+hybrydowa|system\s+hybrydowy|dni\s+(?:w|z)\s+biura|z\s+biura\s+(?:w|we)\b|office\s+presence|work\s+from\s+(?:the\s+)?office|days?\s+from\s+(?:the\s+)?office|days?\s+(?:a|per)\s+(?:week|month)\s+in\s+(?:the\s+)?office|in-office|in\s+office|willing\s+to\s+work\s+in\s+hybrid|hybrid\s+model)\b',
                full_context_text
            )) or bool(re.search(r'(?i)\bhybrid\b', topcard_loc))
            
            is_onsite_desc = has_onsite_pill or bool(re.search(
                r'(?i)\b(stacjonarn\w*|on-site|onsite|100%\s*stacjonarnie|praca\s+z\s+biura|office-based|work\s+on-site|based\s+in\s+our\s+office|work\s+arrangement:\s*onsite)\b',
                full_context_text
            )) or bool(re.search(r'(?i)\bon-site\b', topcard_loc))

            has_other_city = bool(parsers.NON_POMERANIA_CITIES_REGEX.search(combined_loc_text))

            # 1. REJECT if hybrid outside Pomerania (e.g. Warsaw hybrid)
            if is_hybrid_desc and not is_pomerania:
                logger.info(f"  REJECTED (LinkedIn) non-Pomerania hybrid: {item['title']} @ {combined_loc_text[:60]}")
                record_rejected_other("LinkedIn", item['title'], "Location")
                continue
                
            # 2. REJECT if on-site outside Pomerania (e.g. Warsaw onsite)
            if is_onsite_desc and not is_pomerania:
                logger.info(f"  REJECTED (LinkedIn) non-Pomerania on-site: {item['title']} @ {combined_loc_text[:60]}")
                record_rejected_other("LinkedIn", item['title'], "Location")
                continue

            # 3. Explicit 100% remote evaluation
            has_explicit_remote_mention = bool(re.search(r'(?i)\b(100%\s*remote|fully\s*remote|ca[łl]kowicie\s*zdalnie|w\s*pe[łl]ni\s*zdalnie|praca\s*zdalna|100%\s*zdaln\w*)\b', topcard_loc + ' ' + desc))
            is_100_remote = (
                (ld_loc_type == 'TELECOMMUTE')
                or has_remote_pill
                or (not has_other_city and bool(item.get('is_remote')))
                or has_explicit_remote_mention
            ) and not is_hybrid_desc and not is_onsite_desc
                
            # 4. If it mentions another city and is not in Pomerania, it MUST be explicitly 100% remote
            if has_other_city and not is_pomerania:
                if not is_100_remote:
                    logger.info(f"  REJECTED (LinkedIn) other city not 100% remote: {item['title']} @ {combined_loc_text[:60]}")
                    record_rejected_other("LinkedIn", item['title'], "Location")
                    continue
            
            # 5. If not Pomerania and not explicitly remote / telecommute at all
            if not is_pomerania and not is_100_remote and ld_loc_type != 'TELECOMMUTE' and not re.search(r'(?i)\b(remote|zdalnie)\b', topcard_loc + ' ' + item['location']):
                logger.info(f"  REJECTED (LinkedIn) not remote and not Pomerania: {item['title']} @ {combined_loc_text[:60]}")
                record_rejected_other("LinkedIn", item['title'], "Location")
                continue

            # Check automation tools in must-have requirements only (ignoring nice-to-have / mile widziane)
            has_auto = False
            if desc and parsers.is_automation_in_must_have_description(desc):
                has_auto = True
                        
            if has_auto:
                logger.info(f"  REJECTED (LinkedIn) automation tools: {item['title']} @ {item['company']}")
                record_rejected_automation("LinkedIn", item['title'])
                continue
                
            # Salary if in LD+JSON or text
            pay = "Not given"
            base_sal = ld_data.get('baseSalary')
            if base_sal and isinstance(base_sal, dict):
                val = base_sal.get('value', {})
                curr = base_sal.get('currency', 'PLN')
                min_v = val.get('minValue')
                max_v = val.get('maxValue')
                unit = (val.get('unitText') or base_sal.get('unitText') or '').upper()
                u_suffix = ""
                if unit in ['YEAR', 'ANNUAL', 'YEARLY']:
                    u_suffix = " / rok"
                elif unit in ['MONTH', 'MONTHLY']:
                    u_suffix = " / mies."
                elif unit in ['HOUR', 'HOURLY']:
                    u_suffix = " / godz."
                elif unit in ['DAY', 'DAILY']:
                    u_suffix = " / dzień"
                elif unit:
                    u_suffix = f" / {unit.lower()}"
                if min_v and max_v:
                    pay = f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                elif min_v:
                    pay = f"od {int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
            else:
                m_pay = parsers.PAY_REGEX.search(desc)
                if m_pay:
                    end_idx = min(len(desc), m_pay.end() + 35)
                    raw_context = desc[m_pay.start():end_idx]
                    cleaned_pay = parsers.clean_pay(raw_context)
                    if cleaned_pay and cleaned_pay != "Not given":
                        pay = cleaned_pay
                    else:
                        pay = m_pay.group(0).strip()
                    
            pub_date = parsers.format_date_str(item['pub_date'] or str(ld_data.get('datePosted') or ''))
            
            if is_pomerania:
                m_pom = parsers.POMERANIA_REGEX.search(combined_loc_text)
                p_city = m_pom.group(0).title() if m_pom else "Gdańsk"
                if is_hybrid_desc:
                    city_display = f"{p_city} (Hybrid)"
                elif is_100_remote:
                    city_display = f"{p_city} / Remote"
                else:
                    city_display = p_city
            elif is_100_remote and not is_hybrid_desc and not is_onsite_desc:
                city_display = "Remote"
            elif not has_other_city and not is_hybrid_desc and not is_onsite_desc:
                city_display = "Remote"
            else:
                logger.info(f"  REJECTED (LinkedIn) fallback non-Pomerania non-remote: {item['title']} @ {combined_loc_text[:60]}")
                record_rejected_other("LinkedIn", item['title'], "Location")
                continue
            
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{item['title']} {desc}", max_tags=9))
            jobs.append({
                'title': item['title'],
                'url': url,
                'company': item['company'],
                'source': 'LinkedIn',
                'city': city_display,
                'pay': pay,
                'published_at': pub_date,
                'tech_stack': stack_tags
            })
            record_accepted("LinkedIn", item['title'])
            logger.info(f"  ACCEPTED (LinkedIn): {item['title']} @ {item['company']} | {city_display} | {pay}")
            
        except Exception as e:
            logger.error(f"Error scraping LinkedIn {url}: {e}")
        finally:
            job_page.close()
            
    try:
        context.close()
    except:
        pass
        
    return jobs


def scrape_rocketjobs(browser, deep=False):
    logger.info("Scraping RocketJobs...")
    update_progress("Rocket", "", "Scanning RocketJobs listings...")
    context = create_stealth_context(browser)
    page = context.new_page()
    jobs = []
    
    search_queries = [
        "https://rocketjobs.pl/oferty-pracy/trojmiasto?keyword=tester",
        "https://rocketjobs.pl/oferty-pracy/praca-zdalna?keyword=tester",
        "https://rocketjobs.pl/oferty-pracy/trojmiasto?keyword=qa",
        "https://rocketjobs.pl/oferty-pracy/praca-zdalna?keyword=qa",
    ]
    if deep:
        search_queries.extend([
            "https://rocketjobs.pl/oferty-pracy/wszystkie-lokalizacje?keyword=tester%20manualny",
            "https://rocketjobs.pl/oferty-pracy/wszystkie-lokalizacje?keyword=qa%20tester",
        ])
        
    seen_urls = set()
    raw_offers = []
    
    for q_url in search_queries:
        try:
            page.goto(q_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1500)
            dismiss_cookie_consent(page)
            
            # Scroll
            scroll_count = 6 if deep else 3
            for _ in range(scroll_count):
                page.mouse.wheel(0, 1500)
                page.wait_for_timeout(1000)
                
            cards = page.evaluate("""() => {
                const links = Array.from(document.querySelectorAll('a[href*="/oferta-pracy/"]'));
                if (links.length > 0) {
                    return links.map(a => {
                        let card = a;
                        while (card.parentElement && !card.tagName.match(/LI|ARTICLE/i) && card.parentElement.innerText.length < 600) {
                            card = card.parentElement;
                        }
                        const hTag = card.querySelector('h1, h2, h3, h4');
                        const title = (hTag ? hTag.innerText : a.innerText).trim().split('\\n')[0];
                        return { title, url: a.href.replace('rocketjobs.pl//', 'rocketjobs.pl/'), cardText: card.innerText };
                    });
                }
                const h3s = Array.from(document.querySelectorAll('h3'));
                return h3s.map(h3 => {
                    const title = h3.innerText.trim();
                    let a = h3.closest('a');
                    if (!a) {
                        const parent = h3.closest('li') || h3.closest('div');
                        a = parent ? parent.querySelector('a[href*="/oferta-pracy/"]') : null;
                    }
                    const url = a ? a.href.replace('rocketjobs.pl//', 'rocketjobs.pl/') : '';
                    
                    let card = h3;
                    while (card.parentElement && !card.tagName.match(/LI|ARTICLE/i) && card.parentElement.innerText.length < 500) {
                        card = card.parentElement;
                    }
                    return { title, url, cardText: card.innerText };
                });
            }""")
            
            for c in cards:
                if is_stop_requested():
                    break
                url = c['url']
                if not url:
                    continue
                if url in seen_urls:
                    METRICS["duplicates"] += 1
                    continue
                seen_urls.add(url)
                raw_offers.append(c)
        except Exception as e:
            logger.error(f"Error scraping RocketJobs query {q_url}: {e}")
            
    page.close()
    logger.info(f"RocketJobs unique cards collected: {len(raw_offers)}")
    
    for c in raw_offers:
        title = c['title']
        card_text = c['cardText']
        record_scanned("Rocket", title)
        lines = [l.strip() for l in card_text.split('\n') if l.strip()]
        company = lines[0] if lines else "Unknown"
        
        # 1. Title validation
        if not parsers.is_title_valid(title):
            if parsers.is_automation_title(title):
                record_rejected_automation("Rocket", title)
            else:
                record_rejected_other("Rocket", title, "Title")
            continue
            
        # 2. Location filter
        is_remote = bool(re.search(r'(?i)zdalnie|remote', card_text))
        is_tricity = bool(parsers.POMERANIA_REGEX.search(card_text))
        if not is_remote and not is_tricity:
            record_rejected_other("Rocket", title, "Location")
            continue
            
        # 4. Salary
        pay = "Not given"
        m_sal = re.search(r'(\d[\d\s]*\d\s*[-–]\s*\d[\d\s]*\d\s*(?:PLN|zł|EUR)?\s*/?\s*(?:godz|mies|h|month)?)', card_text, re.IGNORECASE)
        if m_sal:
            pay = m_sal.group(0).strip().replace('\xa0', ' ')
        elif parsers.PAY_REGEX.search(card_text):
            pay = parsers.PAY_REGEX.search(card_text).group(0).strip().replace('\xa0', ' ')
            
        city = "Remote" if is_remote and not is_tricity else ("Gdańsk / Remote" if is_remote and is_tricity else "Gdańsk")
        
        pub_date = ""
        m_date = re.search(r'(Wygasa\s+[^\n]+)', card_text)
        if m_date:
            pub_date = m_date.group(1).strip()
            
        stack_tags = ", ".join(parsers.extract_tech_stack(f"{title} {card_text}", max_tags=9))
        job_item = {
            'title': title,
            'company': company,
            'url': c['url'],
            'city': city,
            'pay': pay,
            'published_at': pub_date,
            'source': 'RocketJobs',
            'tech_stack': stack_tags
        }
        jobs.append(job_item)
        record_accepted("Rocket", title)
        logger.info(f"  ACCEPTED (RocketJobs): {title} @ {company} | {city} | {pay}")
        
    context.close()
    return jobs


def scrape_qaboard(browser, deep=False):
    logger.info("Scraping QA Board (https://qaboard.pl/jobs)...")
    update_progress("QABoard", "", "Scanning QA Board listings...")
    jobs = []
    seen_urls = set()
    
    # 1. Try direct Supabase REST API (instantaneous, complete dataset including all 50+ Manual QA partner offers)
    apikey = "sb_publishable_OY9Co6kT10HZ2Y2NhyQCjQ_e128WSDE"
    headers = {
        'apikey': apikey,
        'authorization': f'Bearer {apikey}'
    }
    use_api = True
    aggregated_jobs = []
    direct_jobs = []
    
    try:
        r_agg = requests.get(
            'https://mwcgwvlychlilimzawya.supabase.co/rest/v1/aggregated_job_offer?select=*&country=eq.PL&limit=1000',
            headers=headers,
            timeout=12
        )
        if r_agg.status_code == 200:
            aggregated_jobs = r_agg.json()
        else:
            use_api = False
            
        r_dir = requests.get(
            'https://mwcgwvlychlilimzawya.supabase.co/rest/v1/job_offer?select=*&status=eq.active',
            headers=headers,
            timeout=12
        )
        if r_dir.status_code == 200:
            direct_jobs = r_dir.json()
    except Exception as e:
        logger.warning(f"Failed to fetch QA Board REST API: {e}")
        use_api = False
        
    if use_api and (aggregated_jobs or direct_jobs):
        logger.info(f"QA Board API returned {len(direct_jobs)} direct, {len(aggregated_jobs)} aggregated offers.")
        
        # Process aggregated jobs (partner postings from solid.jobs featured on QA Board)
        for j in aggregated_jobs:
            title = (j.get('title') or '').strip()
            if not title:
                continue
                
            job_url = (j.get('apply_url') or '').strip()
            if not job_url or job_url in seen_urls:
                continue
            seen_urls.add(job_url)
            
            record_scanned("QABoard", title)
            
            company = (j.get('company_name') or 'Quality Island Partner').strip()
            city = (j.get('city') or '').strip()
            address = (j.get('address') or '').strip()
            work_mode = (j.get('work_mode') or '').strip()
            subcategory = (j.get('subcategory') or '').strip()
            category = (j.get('category') or '').strip()
            emp_type = (j.get('employment_type') or '').strip()
            
            # 1. Subcategory / Category check (Strict Manual QA only)
            subcat_lower = subcategory.lower()
            cat_lower = category.lower()
            if any(k in subcat_lower for k in ['automatyczn', 'automation', 'sdet', 'cybersecurity', 'penetration', 'performance']) or any(k in cat_lower for k in ['cybersecurity', 'penetration']):
                logger.info(f"  REJECTED (QABoard) automation subcategory: {title} ({subcategory})")
                record_rejected_automation("QABoard", title)
                continue
            
            # 2. Title filter (Strict Manual QA only)
            if not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (QABoard) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("QABoard", title)
                else:
                    record_rejected_other("QABoard", title, "Title")
                continue
                
            # 3. Skills & Technologies check (strictly required skills only, excluding NiceToHave)
            skills = [
                s.get('name', '')
                for s in (j.get('skills') or [])
                if isinstance(s, dict)
                and str(s.get('skillType') or '').lower() not in ('nice-to-have', 'nicetohave', 'optional')
                and str(s.get('skillLevel') or '').lower() not in ('nicetohave', 'nice-to-have', 'optional')
            ]
            skills_text = ' '.join(skills)
            if parsers.is_automation_title(title):
                logger.info(f"  REJECTED (QABoard) automation: {title}")
                record_rejected_automation("QABoard", title)
                continue
            if skills_text and parsers.is_automation_skill(skills_text):
                logger.info(f"  REJECTED (QABoard) automation skills: {title} ({skills_text})")
                record_rejected_automation("QABoard", title)
                continue
                
            # 4. Location check: Remote OR Pomerania
            is_remote = work_mode.lower() == 'remote' or 'zdal' in work_mode.lower()
            is_pom = bool(parsers.POMERANIA_REGEX.search(city)) or bool(parsers.POMERANIA_REGEX.search(address))
            is_other = bool(re.search(r'(?i)\b(warszaw\w*|warsaw|krak[óo]w|krakow|wroc[łl]aw|wroclaw|pozna[ńn]|poznan|katowic\w*|silesia|[łl][óo]d[źz]|lodz|szczecin|lublin|bia[łl]ystok|rzesz[óo]w|bydgoszcz|toru[ńn])\b', city))
            
            if (is_other or 'hybrid' in work_mode.lower() or 'on-site' in work_mode.lower()) and not is_pom and not is_remote:
                logger.info(f"  REJECTED (QABoard) non-Pomerania location: {title} ({city}, {work_mode})")
                record_rejected_other("QABoard", title, "Location")
                continue
                
            if not is_remote and not is_pom:
                logger.info(f"  REJECTED (QABoard) location: {title} ({city}, {work_mode})")
                record_rejected_other("QABoard", title, "Location")
                continue
                
            # City display
            if is_pom and is_remote:
                city_display = "Gdańsk / Remote"
            elif is_pom:
                city_display = f"{city} (Hybrid)" if work_mode.lower() == 'hybrid' else (city or "Gdańsk")
            else:
                city_display = "Remote"
                
            # Salary
            pay = "Not given"
            sal = j.get('salary') or {}
            sal_min = sal.get('min')
            sal_max = sal.get('max')
            curr = sal.get('currency', 'PLN')
            sal_type = sal.get('type', 'monthly')
            if sal_min and sal_max:
                pay = f"{int(sal_min)} - {int(sal_max)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
            elif sal_min:
                pay = f"od {int(sal_min)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
            elif sal_max:
                pay = f"do {int(sal_max)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
                    
            valid_from = (j.get('valid_from') or j.get('imported_at') or '')[:10]
            contract_type = "B2B" if emp_type.upper() == "B2B" else ("UoP" if emp_type.upper() == "UOP" else "")
            stack_tags = ", ".join(parsers.extract_tech_stack(title, max_tags=9, portal_skills=skills))
            
            job_item = {
                'title': title,
                'company': company,
                'url': job_url,
                'city': city_display,
                'pay': pay,
                'published_at': valid_from,
                'contract_type': contract_type,
                'source': 'QABoard',
                'tech_stack': stack_tags
            }
            jobs.append(job_item)
            record_accepted("QABoard", title)
            logger.info(f"  ACCEPTED (QABoard): {title} @ {company} | {city_display} | {pay}")
            
        # Process direct jobs
        for j in direct_jobs:
            title = (j.get('title') or '').strip()
            slug = (j.get('slug') or '').strip()
            if not title or not slug:
                continue
                
            job_url = f"https://qaboard.pl/jobs/{slug}"
            if job_url in seen_urls:
                continue
            seen_urls.add(job_url)
            
            record_scanned("QABoard", title)
            
            company = (j.get('company_name') or 'Quality Island').strip()
            cities = j.get('cities') or []
            work_modes = j.get('work_modes') or []
            modes_str = " ".join(work_modes).lower()
            cities_str = " ".join(cities)
            main_role = (j.get('main_role') or '').strip()
            techs = j.get('technologies') or []
            tech_text = " ".join(str(t) for t in techs)
            
            # 1. Main role filter
            if any(k in main_role.lower() for k in ['automation', 'automatyz', 'sdet', 'manager']):
                logger.info(f"  REJECTED (QABoard) direct role: {title} ({main_role})")
                record_rejected_automation("QABoard", title)
                continue
            
            # 2. Title filter
            if not parsers.is_title_valid(title):
                logger.info(f"  REJECTED (QABoard) title: {title}")
                if parsers.is_automation_title(title):
                    record_rejected_automation("QABoard", title)
                else:
                    record_rejected_other("QABoard", title, "Title")
                continue
                
            # 3. Technologies check
            if parsers.is_automation_title(title):
                logger.info(f"  REJECTED (QABoard) automation: {title}")
                record_rejected_automation("QABoard", title)
                continue
            if tech_text and parsers.is_automation_skill(tech_text):
                logger.info(f"  REJECTED (QABoard) direct automation techs: {title} ({tech_text})")
                record_rejected_automation("QABoard", title)
                continue
                
            # 4. Location check
            is_remote = 'remote' in modes_str or 'zdal' in modes_str
            is_pom = bool(parsers.POMERANIA_REGEX.search(cities_str))
            
            if not is_remote and not is_pom:
                logger.info(f"  REJECTED (QABoard) location: {title}")
                record_rejected_other("QABoard", title, "Location")
                continue
                
            if is_pom and is_remote:
                city_display = "Gdańsk / Remote"
            elif is_pom:
                city_display = "Gdańsk (Hybrid)" if 'hybrid' in modes_str else "Gdańsk"
            else:
                city_display = "Remote"
                
            sal = j.get('salary') or {}
            sal_min = sal.get('min')
            sal_max = sal.get('max')
            curr = sal.get('currency', 'PLN')
            sal_type = sal.get('type', 'monthly')
            pay = "Not given"
            if sal_min and sal_max:
                pay = f"{int(sal_min)} - {int(sal_max)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
            elif sal_min:
                pay = f"od {int(sal_min)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
            elif sal_max:
                pay = f"do {int(sal_max)} {curr}"
                if sal_type == 'hourly':
                    pay += " / h"
                    
            created_at = (j.get('created_at') or '')[:10]
            contract_types = j.get('contract_types') or []
            contract_type = " / ".join(contract_types) if contract_types else ""
            stack_tags = ", ".join(parsers.extract_tech_stack(title, max_tags=9, portal_skills=[str(t) for t in (techs or []) if t]))
            
            job_item = {
                'title': title,
                'company': company,
                'url': job_url,
                'city': city_display,
                'pay': pay,
                'published_at': created_at,
                'contract_type': contract_type,
                'source': 'QABoard',
                'tech_stack': stack_tags
            }
            jobs.append(job_item)
            record_accepted("QABoard", title)
            logger.info(f"  ACCEPTED (QABoard): {title} @ {company} | {city_display} | {pay}")
            
        return jobs
        
    # 2. Browser-based fallback (with Manual Tester filter clicked!)
    if browser:
        page = browser.new_page()
        try:
            page.goto("https://qaboard.pl/jobs", wait_until="domcontentloaded", timeout=25000)
            page.wait_for_timeout(2000)
            dismiss_cookie_consent(page)
            
            # Explicitly click the Manual Tester filter on the website!
            try:
                manual_label = page.locator('label:has-text("Manual Tester")')
                if manual_label.count() > 0:
                    manual_label.first.click()
                    page.wait_for_timeout(2000)
            except Exception as e_filter:
                logger.warning(f"Could not click Manual Tester label: {e_filter}")
                
            # Scroll down to load all listings
            scroll_count = 8 if deep else 4
            for _ in range(scroll_count):
                if is_stop_requested():
                    break
                page.mouse.wheel(0, 1500)
                page.wait_for_timeout(1000)
                
            html = page.content()
            soup = BeautifulSoup(html, 'html.parser')
            
            articles = soup.find_all('article')
            
            for art in articles:
                if is_stop_requested():
                    break
                card_text = art.get_text(separator=' | ', strip=True).replace('\u2013', '-').replace('\u2014', '-').replace('–', '-')
                job_url = ""
                for a in art.find_all('a', href=True):
                    href = a['href']
                    if '/jobs/' in href or 'solid.jobs' in href:
                        job_url = "https://qaboard.pl" + href if href.startswith('/') else href
                        break
                if not job_url:
                    a_tags = art.find_all('a', href=True)
                    if a_tags:
                        href = a_tags[-1]['href']
                        job_url = "https://qaboard.pl" + href if href.startswith('/') else href
                        
                if not job_url or job_url in seen_urls:
                    continue
                seen_urls.add(job_url)
                
                h_tag = art.find(['h1', 'h2', 'h3', 'h4'])
                raw_title = h_tag.get_text(strip=True) if h_tag else ""
                title = re.sub(r'(?i)(Senior|Mid|Junior|Lead)$', '', raw_title).strip()
                if not title:
                    title = raw_title
                    
                record_scanned("QABoard", title or job_url)
                
                if not parsers.is_title_valid(title):
                    logger.info(f"  REJECTED (QABoard) title: {title}")
                    if parsers.is_automation_title(title):
                        record_rejected_automation("QABoard", title)
                    else:
                        record_rejected_other("QABoard", title, "Title")
                    continue
                    
                is_remote = bool(re.search(r'(?i)\bzdalnie\b|\bremote\b', card_text))
                is_pomerania = bool(parsers.POMERANIA_REGEX.search(card_text))
                is_other_city = bool(re.search(r'(?i)\b(warszaw\w*|warsaw|krak[óo]w|krakow|wroc[łl]aw|wroclaw|pozna[ńn]|poznan|katowic\w*|silesia|[łl][óo]d[źz]|lodz|szczecin|lublin|bia[łl]ystok|rzesz[óo]w|bydgoszcz|toru[ńn])\b', card_text))
                is_hybrid = bool(re.search(r'(?i)\bhybryd\w*|hybrid\b', card_text))
                
                if is_other_city and (is_hybrid or not is_remote) and not is_pomerania:
                    logger.info(f"  REJECTED (QABoard) non-Pomerania location: {title} @ {card_text[:80]}")
                    record_rejected_other("QABoard", title, "Location")
                    continue
                    
                if not is_remote and not is_pomerania:
                    logger.info(f"  REJECTED (QABoard) location: {title}")
                    record_rejected_other("QABoard", title, "Location")
                    continue
                    
                if is_pomerania and is_remote:
                    city_display = "Gdańsk / Remote"
                elif is_pomerania:
                    city_display = "Gdańsk (Hybrid)" if is_hybrid else "Gdańsk"
                else:
                    city_display = "Remote"
                    
                company = "Quality Island Partner"
                for span in art.find_all(['span', 'p', 'div']):
                    txt = span.get_text(strip=True)
                    if txt and len(txt) < 35 and not any(k in txt.lower() for k in ['b2b', 'uop', 'pln', 'zdalnie', 'hybrydowo', 'manual', 'senior', 'mid', 'junior', 'rekomendowane']):
                        company = txt
                        break
                        
                pay = "Not given"
                m_sal = re.search(r'Wynagrodzenie\s*\|\s*([\d\s,.-]+)\s*\|\s*(PLN/[hm]|zł/[hm]|PLN|EUR|USD)', card_text, re.I)
                if m_sal:
                    pay = parsers.clean_pay(f"{m_sal.group(1).strip()} {m_sal.group(2).strip()}")
                elif parsers.PAY_REGEX.search(card_text):
                    pay = parsers.clean_pay(parsers.PAY_REGEX.search(card_text).group(0))
                    
                pub_date = ""
                m_pub = re.search(r'Opublikowano\s+([^\n|]+)', card_text)
                if m_pub:
                    pub_date = m_pub.group(1).strip()
                    
                job_item = {
                    'title': title,
                    'company': company,
                    'url': job_url,
                    'city': city_display,
                    'pay': pay,
                    'published_at': pub_date,
                    'source': 'QABoard'
                }
                jobs.append(job_item)
                record_accepted("QABoard", title)
                logger.info(f"  ACCEPTED (QABoard): {title} @ {company} | {city_display} | {pay}")
        except Exception as e:
            logger.error(f"Error scraping QABoard via browser: {e}")
        finally:
            page.close()
            
    return jobs


# ==============================================================================
# LinkedIn Recruiter Feed Posts Scraper (urn:li:activity:... from last 24h)
# ==============================================================================

def fetch_single_linkedin_post(post_url: str, force_accept: bool = False,
                               profile_ctx=None) -> Optional[Dict[str, Any]]:
    """
    Fetches a single LinkedIn feed post (e.g. https://www.linkedin.com/feed/update/urn:li:activity:...,
    https://www.linkedin.com/posts/..., or https://lnkd.in/...)
    Guest HTML first; if behind an authwall, reuses the dedicated app profile
    (`profile_ctx` when already open, otherwise a short-lived headless session).
    """
    import database
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
        'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
    }

    resolved_url = (post_url or "").strip()
    urn = parsers.extract_linkedin_activity_urn(resolved_url)
    if not urn and resolved_url.startswith("http"):
        # Expand short links such as https://lnkd.in/p/...
        try:
            r_exp = requests.get(resolved_url, headers=headers, allow_redirects=True, timeout=10)
            if r_exp.url:
                resolved_url = r_exp.url
                urn = parsers.extract_linkedin_activity_urn(resolved_url)
        except Exception as e_exp:
            logger.warning(f"Failed to expand short URL {post_url}: {e_exp}")

    if not urn:
        return None

    act_id = urn.split(":")[-1]
    canonical_url = (
        resolved_url.split("?")[0]
        if "linkedin.com/posts/" in resolved_url
        else f"https://www.linkedin.com/feed/update/{urn}/"
    )
    pub_dt_str, hours_ago = parsers.decode_linkedin_activity_timestamp(urn)

    post_text = ""
    author_name = ""
    author_headline = ""
    ext_links = []

    candidate_urls = []
    if "linkedin.com/posts/" in resolved_url:
        candidate_urls.append(resolved_url.split("?")[0])
    candidate_urls.extend([
        f"https://www.linkedin.com/feed/update/{urn}/",
        f"https://www.linkedin.com/feed/update/urn:li:share:{act_id}/",
        f"https://www.linkedin.com/feed/update/urn:li:ugcPost:{act_id}/",
    ])
    # Deduplicate preserving order
    candidate_urls = list(dict.fromkeys(candidate_urls))

    for target_url in candidate_urls:
        try:
            # Try guest HTML (which exposes og:description, og:title, and article text without redirect loops)
            r = requests.get(target_url, headers=headers, timeout=10)
            r.encoding = 'utf-8'
            if r.status_code == 200 and r.text and '/signup/' not in (r.url or ''):
                soup = BeautifulSoup(r.text, 'html.parser')

                # Extract post text from article commentary or og:description
                commentary = soup.find('p', attrs={'data-test-id': 'main-feed-activity-card__commentary'}) or soup.find(class_=lambda c: c and 'attributed-text-segment-list__content' in str(c))
                if commentary:
                    post_text = commentary.get_text(separator='\n', strip=True)
                    for a in commentary.find_all('a', href=True):
                        ext_links.append(a['href'])

                if not post_text:
                    og_desc = soup.find('meta', property='og:description') or soup.find('meta', attrs={'name': 'description'})
                    if og_desc and og_desc.get('content'):
                        post_text = og_desc['content'].strip()

                # Extract author name & headline
                actor_name_el = soup.find('a', class_=lambda c: c and ('actor-name' in str(c) or 'main-feed-activity-card__entity-lockup' in str(c)))
                if actor_name_el:
                    author_name = actor_name_el.get_text(strip=True)

                if not author_name:
                    og_title = soup.find('meta', property='og:title')
                    if og_title and og_title.get('content'):
                        raw_og_t = og_title['content'].strip()
                        # Format is often: "Author Name on LinkedIn: ..." or "Title | Author Name | komentarze"
                        m_auth = re.match(r'^([^|:•]{2,50}?)\s+(?:on\s+LinkedIn|na\s+LinkedIn|w\s+publikacji)', raw_og_t, flags=re.I)
                        if m_auth:
                            author_name = m_auth.group(1).strip()
                        elif '|' in raw_og_t:
                            parts = [p.strip() for p in raw_og_t.split('|') if p.strip()]
                            if len(parts) >= 2 and 'linkedin' not in parts[1].lower() and 'komentarz' not in parts[1].lower():
                                author_name = parts[1][:60]

                headline_el = soup.find(class_=lambda c: c and ('actor-description' in str(c) or 'entity-lockup__subtitle' in str(c)))
                if headline_el:
                    author_headline = headline_el.get_text(strip=True)

                # Check JSON-LD DiscussionForumPosting / SocialMediaPosting if present
                for s in soup.find_all('script', type='application/ld+json'):
                    if s.string:
                        try:
                            ld = json.loads(s.string)
                            if isinstance(ld, dict):
                                if not post_text and (ld.get('articleBody') or ld.get('text')):
                                    post_text = str(ld.get('articleBody') or ld.get('text')).strip()
                                author_obj = ld.get('author')
                                if isinstance(author_obj, dict) and not author_name:
                                    author_name = (author_obj.get('name') or '').strip()
                        except Exception:
                            pass
                if post_text:
                    canonical_url = target_url
                    break
        except Exception as e:
            logger.warning(f"Guest fetch for LinkedIn post {target_url} failed: {e}")

    # Fallback: reuse the dedicated app profile when the guest page was behind an authwall.
    if not post_text and is_linkedin_profile_logged_in():
        def _parse_with_page(pg):
            nonlocal post_text, author_name, author_headline
            pg.goto(canonical_url, wait_until="domcontentloaded", timeout=15000)
            pg.wait_for_timeout(2000)
            soup_pw = BeautifulSoup(pg.content(), 'html.parser')
            body_node = (
                soup_pw.find('div', class_=lambda c: c and ('update-components-text' in str(c) or 'feed-shared-update-v2__description' in str(c)))
                or soup_pw.find('article')
            )
            if body_node:
                post_text = body_node.get_text(separator='\n', strip=True)
            actor_el = soup_pw.find('span', class_=lambda c: c and 'update-components-actor__title' in str(c))
            if actor_el:
                author_name = actor_el.get_text(strip=True)[:60]
            sub_el = soup_pw.find('span', class_=lambda c: c and 'update-components-actor__description' in str(c))
            if sub_el:
                author_headline = sub_el.get_text(strip=True)[:120]

        try:
            if profile_ctx is not None:
                pg = profile_ctx.new_page()
                try:
                    _parse_with_page(pg)
                finally:
                    _safe_close(pg)
            else:
                with _safe_scan_browser() as p:
                    with _linkedin_profile_session(p) as ctx:
                        pg = ctx.new_page()
                        try:
                            _parse_with_page(pg)
                        finally:
                            _safe_close(pg)
        except Exception as e_pw:
            logger.warning(f"Profile fetch for LinkedIn post {canonical_url} failed: {e_pw}")

    if not post_text and not force_accept:
        return None

    eval_res = parsers.evaluate_linkedin_recruiter_post(
        post_text=post_text or "Manual LinkedIn Recruiter Post",
        author_name=author_name,
        author_headline=author_headline,
        url=canonical_url,
        external_links=ext_links
    )

    if not eval_res.get('accepted') and not force_accept:
        return {
            "accepted": False,
            "reject_reason": eval_res.get("reject_reason", "Filtered"),
            "activity_urn": urn,
            "url": canonical_url,
            "published_at": pub_dt_str or ""
        }

    return {
        "accepted": True,
        "activity_urn": urn,
        "url": canonical_url,
        "author_name": author_name or "LinkedIn Recruiter",
        "author_headline": author_headline or "",
        "company_inferred": eval_res.get("company_inferred") or "",
        "post_text": post_text or "(Post content requires LinkedIn sign-in — click Open Post to view on LinkedIn)",
        "extracted_role": eval_res.get("extracted_role") or "Manual QA / Tester",
        "city": eval_res.get("city") or "Remote",
        "pay": eval_res.get("pay") or "Not given",
        "contract_type": eval_res.get("contract_type") or "B2B / UoP",
        "tech_stack": eval_res.get("tech_stack") or "",
        "external_job_url": eval_res.get("external_job_url") or "",
        "published_at": pub_dt_str or datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        "hours_ago": hours_ago
    }


def scrape_linkedin_recruiter_posts(hours: int = 24) -> Dict[str, Any]:
    """
    Scans LinkedIn Feed / Content Search for Recruiter posts about Manual QA / Tester roles
    published within the last `hours` (default 24h, with exact Snowflake URN timestamp verification).
    Combines authenticated LinkedIn Content Search (if li_at cookie is valid) + public search discovery.
    """
    import database
    from urllib.parse import quote_plus

    if not _POSTS_SCRAPER_LOCK.acquire(blocking=False):
        return {"posts": [], "metrics": dict(METRICS), "already_running": True}

    try:
        reset_metrics()
        AUDIT_LOG.clear()
        load_known_db_fingerprints()

        SCRAPER_STATE["is_running"] = True
        SCRAPER_STATE["portal"] = "LI_POSTS"
        SCRAPER_STATE["deep"] = False
        SCRAPER_STATE["current_portal"] = "LI Recruiter Posts"
        SCRAPER_STATE["current_job"] = f"Scanning LinkedIn Recruiter Posts (last {hours}h)..."
        SCRAPER_STATE["current_status"] = "Starting LinkedIn Posts scan..."
        SCRAPER_STATE["portal_index"] = 1
        SCRAPER_STATE["total_portals"] = 2
        SCRAPER_STATE["start_time"] = time.time()
        _mark_scan_start()

        profile_logged_in = is_linkedin_profile_logged_in()
        cookie_used = profile_logged_in
        cookie_expired = bool(linkedin_profile_exists() and not profile_logged_in)

        matched_posts = []
        seen_urns = set()

        date_filter = '"past-24h"' if hours <= 24 else '"past-week"'
        content_queries = [
            f'https://www.linkedin.com/search/results/content/?keywords={quote_plus("\"tester manualny\" OR \"testera manualnego\" OR \"manual tester\"")}&datePosted={quote_plus(date_filter)}&sortBy=%22date_posted%22',
            f'https://www.linkedin.com/search/results/content/?keywords={quote_plus("\"manual qa\" OR \"qa manual\" OR \"testy manualne\"")}&datePosted={quote_plus(date_filter)}&sortBy=%22date_posted%22',
            f'https://www.linkedin.com/search/results/content/?keywords={quote_plus("(\"tester oprogramowania\" OR \"testera oprogramowania\" OR \"qa engineer\") AND (\"szukam\" OR \"szukamy\" OR \"rekrutacja\" OR \"hiring\" OR \"b2b\")")}&datePosted={quote_plus(date_filter)}&sortBy=%22date_posted%22',
            f'https://www.linkedin.com/search/results/content/?keywords={quote_plus("(\"tester\" OR \"qa\") AND (\"gdańsk\" OR \"gdynia\" OR \"trójmiasto\" OR \"zdalnie\") AND (\"szukam\" OR \"szukamy\" OR \"rekrutacja\" OR \"widełki\")")}&datePosted={quote_plus(date_filter)}&sortBy=%22date_posted%22',
        ]

        with _safe_scan_browser() as p, ExitStack() as stack:
            browser = None
            ctx = None
            if profile_logged_in:
                try:
                    ctx = stack.enter_context(_linkedin_profile_session(p))
                    logger.info(f"Scanning LinkedIn Content Search with dedicated app profile (last {hours}h)...")
                except Exception as e_profile:
                    logger.warning(f"Could not open LinkedIn app profile: {e_profile}")
                    profile_logged_in = False
                    ctx = None
            if ctx is None:
                browser = p.chromium.launch(
                    headless=True,
                    args=list(_LI_PROFILE_LAUNCH_ARGS),
                )
                stack.callback(_safe_close, browser)
            cookie_used = bool(profile_logged_in)
            try:
                # 1. Authenticated LinkedIn Content Search (dedicated app profile only)
                if profile_logged_in and ctx is not None:
                    page = ctx.new_page()
                    try:
                        for q_idx, q_url in enumerate(content_queries):
                            if is_stop_requested():
                                break
                            if q_idx:
                                # Space out authenticated searches instead of firing
                                # four in a row from a brand-new session.
                                page.wait_for_timeout(2500 + random.randrange(0, 2500))
                            update_progress("LI Posts", f"Content query {q_idx + 1}/{len(content_queries)}", "Scanning LinkedIn Feed...")
                            try:
                                page.goto(q_url, wait_until="domcontentloaded", timeout=15000)
                                page.wait_for_timeout(2000)
                                cur_u = (page.url or "").lower()
                                if any(x in cur_u for x in ['/login', '/authwall', '/signup', '/checkpoint']):
                                    logger.warning(f"LinkedIn Content Search redirected to {cur_u} — app profile session is no longer valid.")
                                    profile_logged_in = False
                                    cookie_expired = True
                                    cookie_used = False
                                    database.set_setting('linkedin_profile_logged_in', 'false')
                                    break
                                database.set_setting('linkedin_profile_logged_in', 'true')
                                dismiss_cookie_consent(page)

                                # Scroll to load recent posts
                                for _ in range(3):
                                    page.mouse.wheel(0, 1800)
                                    page.wait_for_timeout(700)

                                # Click "…więcej" / "…more" buttons to expand post text
                                try:
                                    more_btns = page.locator('button.feed-shared-inline-show-more-text__see-more-less-toggle, button:has-text("…więcej"), button:has-text("…more")')
                                    cnt = min(more_btns.count(), 15)
                                    for i in range(cnt):
                                        try:
                                            more_btns.nth(i).click(timeout=500)
                                        except Exception:
                                            pass
                                except Exception:
                                    pass

                                soup = BeautifulSoup(page.content(), 'html.parser')
                                # Find post containers carrying data-urn="urn:li:activity:..."
                                post_nodes = soup.find_all(attrs={"data-urn": lambda u: u and ('urn:li:activity:' in str(u) or 'urn:li:ugcPost:' in str(u))})
                                if not post_nodes:
                                    post_nodes = soup.find_all('div', class_=lambda c: c and ('feed-shared-update-v2' in str(c) or 'reusable-search__result-container' in str(c)))

                                for node in post_nodes:
                                    raw_urn = node.get('data-urn', '') or str(node)
                                    urn = parsers.extract_linkedin_activity_urn(raw_urn)
                                    if not urn or urn in seen_urns:
                                        continue
                                    seen_urns.add(urn)

                                    pub_dt_str, hours_ago = parsers.decode_linkedin_activity_timestamp(urn)
                                    if hours_ago is not None and hours_ago > (hours + 6):
                                        # Skip posts older than requested window (+6h grace buffer)
                                        continue

                                    text_el = (
                                        node.find('div', class_=lambda c: c and ('update-components-text' in str(c) or 'feed-shared-update-v2__description' in str(c) or 'feed-shared-text' in str(c)))
                                        or node
                                    )
                                    post_text = text_el.get_text(separator='\n', strip=True) if text_el else ""

                                    actor_el = node.find('span', class_=lambda c: c and ('update-components-actor__title' in str(c) or 'entity-result__title-text' in str(c)))
                                    author_name = actor_el.get_text(strip=True)[:60] if actor_el else "LinkedIn Recruiter"

                                    sub_el = node.find('span', class_=lambda c: c and ('update-components-actor__description' in str(c) or 'entity-result__primary-subtitle' in str(c)))
                                    author_headline = sub_el.get_text(strip=True)[:120] if sub_el else ""

                                    ext_links = [a['href'] for a in node.find_all('a', href=True) if a.get('href')]

                                    record_scanned("LI Posts", f"{author_name}: {post_text[:45]}...")
                                    canonical_url = f"https://www.linkedin.com/feed/update/{urn}/"

                                    eval_res = parsers.evaluate_linkedin_recruiter_post(
                                        post_text=post_text,
                                        author_name=author_name,
                                        author_headline=author_headline,
                                        url=canonical_url,
                                        external_links=ext_links
                                    )
                                    if not eval_res.get('accepted'):
                                        reason = eval_res.get('reject_reason', 'Other')
                                        if 'Automation' in reason:
                                            record_rejected_automation("LI Posts", f"{author_name} ({urn[-6:]})")
                                        else:
                                            record_rejected_other("LI Posts", f"{author_name} ({urn[-6:]})", reason)
                                        continue

                                    matched_posts.append({
                                        "activity_urn": urn,
                                        "url": canonical_url,
                                        "author_name": author_name,
                                        "author_headline": author_headline,
                                        "company_inferred": eval_res.get("company_inferred") or "",
                                        "post_text": post_text[:4000],
                                        "extracted_role": eval_res.get("extracted_role") or "Manual QA / Tester",
                                        "city": eval_res.get("city") or "Remote",
                                        "pay": eval_res.get("pay") or "Not given",
                                        "contract_type": eval_res.get("contract_type") or "B2B / UoP",
                                        "tech_stack": eval_res.get("tech_stack") or "",
                                        "external_job_url": eval_res.get("external_job_url") or "",
                                        "published_at": pub_dt_str or datetime.now().strftime('%Y-%m-%d %H:%M:%S')
                                    })
                                    record_accepted("LI Posts", f"{eval_res.get('extracted_role')} @ {author_name}")
                            except Exception as e_q:
                                logger.warning(f"Error on LinkedIn content query {q_idx + 1}: {e_q}")
                    finally:
                        _safe_close(page)

                # 2. Public Search Discovery Fallback / Supplement (works even without a profile session)
                from urllib.parse import unquote
                SCRAPER_STATE["portal_index"] = 2
                update_progress("LI Posts", "Public Post Discovery...", "Checking indexed LinkedIn activity posts...")
                pub_queries = [] if is_stop_requested() else [
                    'site:linkedin.com/posts "testera manualnego"',
                    'site:linkedin.com/posts "tester manualny" szukamy OR szukam',
                    'site:linkedin.com/posts "tester manualny" b2b OR zdalnie',
                    'site:linkedin.com/posts "manual tester" poland OR zdalnie OR b2b',
                    'site:linkedin.com/posts "manual qa" szukam OR szukamy OR b2b',
                    'site:linkedin.com/posts "tester oprogramowania" szukamy OR rekrutacja',
                    'site:linkedin.com/feed/update/urn:li:activity "testera manualnego" OR "tester manualny"',
                ]
                discovered_urls = []
                if ctx is not None:
                    pub_ctx = ctx
                    close_pub_ctx = False
                else:
                    pub_ctx = browser.new_context(
                        user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
                        viewport={"width": 1280, "height": 900}
                    )
                    close_pub_ctx = True
                pub_page = pub_ctx.new_page()
                try:
                    for pq_idx, pq in enumerate(pub_queries):
                        if is_stop_requested():
                            break
                        update_progress("LI Posts", f"Public query {pq_idx + 1}/{len(pub_queries)}", "Scanning indexed LinkedIn posts...")
                        try:
                            search_url = f"https://pl.search.yahoo.com/search?p={quote_plus(pq)}"
                            pub_page.goto(search_url, wait_until="domcontentloaded", timeout=10000)
                            soup_pub = BeautifulSoup(pub_page.content(), 'html.parser')
                            for a in soup_pub.find_all('a', href=True):
                                href = unquote(a['href'])
                                urn = parsers.extract_linkedin_activity_urn(href)
                                if urn and urn not in seen_urns:
                                    seen_urns.add(urn)
                                    pub_dt_str, hours_ago = parsers.decode_linkedin_activity_timestamp(urn)
                                    if hours_ago is None or hours_ago <= (hours + 12):
                                        direct_url = href.split('?')[0] if 'linkedin.com/posts/' in href else f"https://www.linkedin.com/feed/update/{urn}/"
                                        discovered_urls.append((urn, direct_url))
                        except Exception as e_pub:
                            logger.debug(f"Public post search fallback warning: {e_pub}")
                finally:
                    _safe_close(pub_page)
                    if close_pub_ctx:
                        _safe_close(pub_ctx)

                for idx_post, (urn, p_url) in enumerate(discovered_urls[:25]):
                    if is_stop_requested():
                        break
                    if idx_post:
                        # Small human-like pause: 25 back-to-back post loads look
                        # like a scraper to LinkedIn's abuse detection.
                        time.sleep(1.5 + random.random() * 2.0)
                    record_scanned("LI Posts", p_url)
                    res = fetch_single_linkedin_post(p_url, force_accept=False, profile_ctx=ctx)
                    if res and res.get('accepted'):
                        matched_posts.append(res)
                        record_accepted("LI Posts", f"{res.get('extracted_role')} @ {res.get('author_name')}")
                    elif res:
                        reason = res.get('reject_reason', 'Other')
                        if 'Automation' in reason:
                            record_rejected_automation("LI Posts", urn)
                        else:
                            record_rejected_other("LI Posts", urn, reason)
            finally:
                # browser / profile context are closed by the ExitStack above
                pass

        cancelled = is_stop_requested()
        SCRAPER_STATE["cancelled"] = cancelled
        watchdog_aborted = bool(SCRAPER_STATE.get("watchdog_aborted"))
        if watchdog_aborted:
            SCRAPER_STATE["current_status"] = "Scan hung — stopped by watchdog"
        else:
            SCRAPER_STATE["current_status"] = "Scan stopped by user" if cancelled else "Scan complete"
        return {
            "posts": matched_posts,
            "metrics": dict(METRICS),
            "cookie_used": bool(cookie_used),
            "cookie_expired": bool(cookie_expired),
            "profile_logged_in": bool(profile_logged_in),
            "cancelled": cancelled,
            "watchdog_aborted": watchdog_aborted
        }
    finally:
        SCRAPER_STATE["is_running"] = False
        _POSTS_SCRAPER_LOCK.release()


def scrape_pracapl(browser, deep=False):
    """Scrapes Praca.pl IT / Software Testing job listings using fast HTTP requests + detail inspection."""
    logger.info("Scraping Praca.pl...")
    update_progress("Praca.pl", "", "Scanning Praca.pl IT / Tester listings...")
    jobs = []
    seen_urls = set()

    search_urls = [
        "https://www.praca.pl/s-tester-oprogramowania.html?p=Tester+oprogramowania",
        "https://www.praca.pl/s-tester.html",
        "https://www.praca.pl/s-qa.html",
    ]
    if deep:
        search_urls.extend([
            "https://www.praca.pl/s-tester,manualny.html",
            "https://www.praca.pl/s-qa,tester.html",
            "https://www.praca.pl/s-analityk,testow.html",
        ])

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
        'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
    }
    session = requests.Session()

    for q_url in search_urls:
        try:
            r = session.get(q_url, headers=headers, timeout=12)
            if r.status_code != 200:
                continue
            soup = BeautifulSoup(r.text, 'html.parser')
            title_links = soup.select('a.listing-v2__title, a.listing__title')
            for a in title_links:
                title = a.get_text(strip=True)
                raw_href = (a.get('href') or '').strip()
                if not title or not raw_href:
                    continue
                full_url = raw_href if raw_href.startswith('http') else f"https://www.praca.pl{raw_href}"
                clean_u = parsers.clean_url(full_url) or full_url
                if clean_u in seen_urls:
                    continue
                seen_urls.add(clean_u)

                record_scanned("Praca.pl", title)
                if is_known_url_in_db(clean_u):
                    record_known_duplicate("Praca.pl", title)
                    continue

                if not parsers.is_title_valid(title):
                    if parsers.is_automation_title(title):
                        record_rejected_automation("Praca.pl", title)
                    else:
                        record_rejected_other("Praca.pl", title, "Title")
                    continue

                card = a.find_parent('li') or a.find_parent('div', class_=re.compile('item|offer|card'))
                card_text = card.get_text(" ", strip=True) if card else title
                emp_el = card.select_one('[class*="employer"]') if card else None
                loc_el = card.select_one('[class*="location"], [class*="region"], [class*="city"]') if card else None
                sal_el = card.select_one('[class*="salary"]') if card else None

                company = emp_el.get_text(strip=True) if emp_el else "Unknown Company"
                loc_str = loc_el.get_text(" ", strip=True) if loc_el else card_text
                is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*|praca\s+zdalna|home\s*office)\b', f"{title} {loc_str} {card_text}"))
                valid_loc, extracted_city = company_scrapers.is_job_location_accepted(f"{loc_str} {card_text}", is_remote)
                if not valid_loc:
                    record_rejected_other("Praca.pl", title, "Location")
                    continue

                # Fetch offer detail page to check Must-Have vs Nice-to-Have automation
                desc_text = ""
                try:
                    dr = session.get(clean_u, headers=headers, timeout=10)
                    if dr.status_code == 200:
                        dsoup = BeautifulSoup(dr.text, 'html.parser')
                        main_offer = dsoup.select_one('.app-offer__main, .offer-section, article, main') or dsoup
                        desc_text = main_offer.get_text(separator='\n', strip=True)
                except Exception:
                    pass

                if desc_text and parsers.is_automation_in_must_have_description(desc_text):
                    record_rejected_automation("Praca.pl", title)
                    continue

                pay = "Not given"
                if sal_el:
                    pay = parsers.clean_pay(sal_el.get_text(strip=True))

                city_final = extracted_city or ("Remote" if is_remote else "Gdańsk")
                pub_date = datetime.now().strftime("%Y-%m-%d")
                stack_tags = ", ".join(parsers.extract_tech_stack(f"{title}\n{desc_text[:4000]}", max_tags=9))
                jobs.append({
                    'title': title,
                    'company': company,
                    'url': clean_u,
                    'source': 'Praca.pl',
                    'city': city_final,
                    'pay': pay,
                    'published_at': pub_date,
                    'tech_stack': stack_tags,
                    'description_snapshot': desc_text[:6000] if desc_text else ''
                })
                record_accepted("Praca.pl", title)
                logger.info(f"  ACCEPTED (Praca.pl): {title} @ {company} | {city_final} | {pay}")
        except Exception as e:
            logger.error(f"Error scraping Praca.pl ({q_url}): {e}")

    return jobs


def run_scraper(portal="ALL", deep=False):
    global SCRAPER_STATE, AUDIT_LOG
    if not _SCRAPER_LOCK.acquire(blocking=False):
        logger.warning(f"Scan requested for {portal} while another scan is already running; skipping.")
        return {
            "jobs": [],
            "metrics": dict(METRICS),
            "audit_log": list(AUDIT_LOG),
            "already_running": True
        }

    try:
        reset_metrics()
        AUDIT_LOG.clear()
        load_known_db_fingerprints()
        
        tasks = []
        p_upper = portal.upper()
        if p_upper in ["ALL", "JJIT"]:
            tasks.append(("JJIT", scrape_jjit))
        if p_upper in ["ALL", "NFJ"]:
            tasks.append(("NFJ", scrape_nfj))
        if p_upper in ["ALL", "PRACUJ"]:
            tasks.append(("Pracuj", scrape_pracuj))
        if p_upper in ["ALL", "PROTOCOL"]:
            tasks.append(("Protocol", scrape_protocol))
        if p_upper in ["ALL", "BULLDOG"]:
            tasks.append(("Bulldog", scrape_bulldogjob))
        if p_upper in ["ALL", "SOLID"]:
            tasks.append(("Solid", scrape_solidjobs))
        if p_upper in ["ALL", "4PROGRAMMERS", "4PROG"]:
            tasks.append(("4programmers", scrape_4programmers))
        if p_upper in ["ALL", "LINKEDIN"]:
            tasks.append(("LinkedIn", scrape_linkedin))
        if p_upper in ["ALL", "ROCKET", "ROCKETJOBS"]:
            tasks.append(("RocketJobs", scrape_rocketjobs))
        if p_upper in ["ALL", "QABOARD", "QA_BOARD"]:
            tasks.append(("QABoard", scrape_qaboard))
        if p_upper in ["ALL", "PRACAPL", "PRACA.PL"]:
            tasks.append(("Praca.pl", scrape_pracapl))
        if p_upper in ["ALL", "DIRECT", "COMPANIES"]:
            tasks.append(("Direct", lambda browser, deep: company_scrapers.scrape_direct_companies(browser, deep)))

        SCRAPER_STATE["is_running"] = True
        SCRAPER_STATE["portal"] = portal
        SCRAPER_STATE["deep"] = deep
        SCRAPER_STATE["current_portal"] = tasks[0][0] if tasks else portal
        SCRAPER_STATE["current_job"] = "Connecting to portals..."
        SCRAPER_STATE["current_status"] = "Starting scan..."
        SCRAPER_STATE["portal_index"] = 0
        SCRAPER_STATE["total_portals"] = len(tasks)
        SCRAPER_STATE["start_time"] = time.time()
        _mark_scan_start()
        
        all_raw_jobs = []
        
        # headless=True with stealth flags prevents unwanted desktop windows and hangs
        with _safe_scan_browser() as p:
            browser = p.chromium.launch(
                headless=True,
                args=[
                    '--disable-blink-features=AutomationControlled',
                    '--no-sandbox',
                    '--disable-infobars',
                    '--disable-dev-shm-usage',
                ]
            )
            try:
                for idx, (p_name, scraper_func) in enumerate(tasks):
                    if is_stop_requested():
                        SCRAPER_STATE["cancelled"] = True
                        break
                    SCRAPER_STATE["portal_index"] = idx + 1
                    SCRAPER_STATE["current_portal"] = p_name
                    SCRAPER_STATE["current_job"] = f"Connecting to {p_name}..."
                    SCRAPER_STATE["current_status"] = f"Scanning {p_name}..."
                    try:
                        all_raw_jobs.extend(scraper_func(browser, deep))
                    except Exception as e:
                        logger.error(f"Error scraping {p_name}: {e}")
                    if is_stop_requested():
                        SCRAPER_STATE["cancelled"] = True
                        break
            finally:
                try:
                    browser.close()
                except Exception as e:
                    logger.warning(f"browser.close() failed (ignored): {e}")
            
        cancelled = is_stop_requested()
        watchdog_aborted = bool(SCRAPER_STATE.get("watchdog_aborted"))
        SCRAPER_STATE["portal_index"] = len(tasks)
        SCRAPER_STATE["current_portal"] = "ALL" if portal.upper() == "ALL" else portal
        SCRAPER_STATE["current_job"] = "Finalizing partial results..." if cancelled else "Deduplicating offers..."
        SCRAPER_STATE["current_status"] = "Scan stopped by user" if cancelled else "Deduplicating & finalizing..."
        
        initial_count = len(all_raw_jobs)
        deduplicated = parsers.deduplicate_jobs(all_raw_jobs)
        dedup_diff = initial_count - len(deduplicated)
        METRICS["duplicates"] += dedup_diff
        SCRAPER_STATE["duplicates"] += dedup_diff
        if watchdog_aborted:
            SCRAPER_STATE["current_status"] = "Scan hung — stopped by watchdog"
        elif not cancelled:
            SCRAPER_STATE["current_status"] = "Scan complete"
        SCRAPER_STATE["cancelled"] = cancelled
        
        final_jobs = []
        for job in deduplicated:
            final_jobs.append({
                'title': job.get('title', ''),
                'url': job.get('url', ''),
                'company': job.get('company', ''),
                'source': job.get('source', 'Unknown'),
                'city': job.get('city', ''),
                'pay': job.get('pay') or 'Not given',
                'published_at': job.get('published_at', ''),
                'contract_type': job.get('contract_type', ''),
                'tech_stack': job.get('tech_stack', ''),
                'description_snapshot': job.get('description_snapshot', '')
            })
        
        logger.info(
            f"{'STOPPED' if cancelled else 'FINAL'}: {len(final_jobs)} unique valid jobs "
            f"from {len(all_raw_jobs)} raw matches"
        )
        return {
            "jobs": final_jobs,
            "metrics": dict(METRICS),
            "audit_log": list(AUDIT_LOG),
            "cancelled": cancelled,
            "watchdog_aborted": watchdog_aborted
        }
    finally:
        SCRAPER_STATE["is_running"] = False
        _SCRAPER_LOCK.release()

if __name__ == "__main__":
    jobs = run_scraper("ALL")
    for j in jobs:
        logger.info(j)
