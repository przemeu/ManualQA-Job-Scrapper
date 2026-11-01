import re
import json
import logging
import requests
from bs4 import BeautifulSoup
from datetime import datetime
from typing import List, Dict, Any, Optional

import parsers
import database

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
    'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8'
}

def get_scraper_helpers():
    """Lazily import progress recording helpers from scraper module to avoid circular imports."""
    import scraper
    return (
        scraper.record_scanned,
        scraper.record_rejected_automation,
        scraper.record_rejected_other,
        scraper.record_accepted,
        scraper.update_progress
    )

def is_job_location_accepted(location_text: str, is_remote: bool = False) -> (bool, str):
    """
    Validates location text against Tricity / Pomerania or Remote rules.
    Returns (is_valid, display_city).
    """
    loc_clean = location_text or ''
    remote_flag = is_remote or bool(parsers.REMOTE_REGEX.search(loc_clean))
    is_pomerania = bool(parsers.POMERANIA_REGEX.search(loc_clean))
    has_other_city = bool(parsers.NON_POMERANIA_CITIES_REGEX.search(loc_clean))
    has_hybrid = bool(re.search(r'(?i)\b(hybrid|hybryd\w*|on-site|onsite|stacjonarn\w*|biur\w*)\b', loc_clean))

    if not remote_flag and not is_pomerania:
        return False, ""

    if is_pomerania:
        extracted = parsers.extract_city(loc_clean) or "Gdańsk"
        if remote_flag and "Remote" not in extracted:
            return True, f"{extracted} / Remote"
        return True, extracted

    if remote_flag:
        has_pure_remote_option = bool(re.search(r'(?i)\b(lub\s*zdaln\w*|albo\s*zdaln\w*|100%\s*remote|fully\s*remote|ca[łl]kowicie\s*zdalnie|mo[żz]liwo[śs][ćc]\s*pracy\s*zdalnej|opcja\s*zdalna)\b', loc_clean))
        if has_other_city and has_hybrid and not is_pomerania and not has_pure_remote_option:
            return False, ""
        return True, "Remote"

    return False, ""


# ==============================================================================
# 1. Sii Polska (sii.pl)
# ==============================================================================
def scrape_sii(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Sii"
    company_name = "Sii Polska"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Sii", "", "Scanning Sii Polska careers...")
    
    try:
        url = "https://sii.pl/oferty-pracy/"
        r = sess.get(url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Sii returned status code {r.status_code}")
            return jobs

        soup = BeautifulSoup(r.text, 'html.parser')
        listing_links = soup.find_all('a', href=True)
        seen_urls = set()

        for a in listing_links:
            href = a['href']
            if '/oferty-pracy/id/' not in href:
                continue

            full_url = href if href.startswith('http') else f"https://sii.pl{href}"
            clean_u = parsers.clean_url(full_url) or full_url
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            title = a.get_text(separator=' ', strip=True)
            if not title or len(title) < 3:
                continue

            rec_scanned(source_name, title)

            # Check QA title filter
            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            # Fetch offer details for location & salary
            city = "Remote"
            pay = "Not given"
            pub_date = datetime.now().strftime('%Y-%m-%d')
            try:
                det_r = sess.get(clean_u, headers=DEFAULT_HEADERS, timeout=8)
                if det_r.status_code == 200:
                    det_soup = BeautifulSoup(det_r.text, 'html.parser')
                    body_text = det_soup.get_text(separator=' ', strip=True)
                    
                    # Extract location label
                    loc_tag = det_soup.select_one('.-locations, .nsw-a-label.-icon.-invert.-single-card')
                    loc_text = loc_tag.get_text(separator=' ', strip=True) if loc_tag else ""
                    is_remote = bool(re.search(r'(?i)\b(zdaln\w*|remote)\b', loc_text + " " + body_text))

                    valid_loc, extracted_city = is_job_location_accepted(loc_text + " " + body_text, is_remote)
                    if not valid_loc:
                        rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                        continue
                    city = extracted_city or "Gdańsk / Remote"

                    # Check salary
                    pay_m = parsers.PAY_REGEX.search(body_text[:2000])
                    if pay_m:
                        pay = parsers.clean_pay(pay_m.group(0))
            except Exception as e:
                logger.debug(f"Error fetching Sii detail page {clean_u}: {e}")

            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)
            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Sii Polska: {e}")

    return jobs


# ==============================================================================
# 2. ASTEK Polska (astek.pl)
# ==============================================================================
def scrape_astek(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: ASTEK"
    company_name = "ASTEK Polska"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: ASTEK", "", "Scanning ASTEK Polska careers...")

    try:
        # Search specifically for testing & QA keywords to get immediate high relevance
        queries = ["tester", "qa", "quality+assurance"]
        seen_ids = set()

        for q in queries:
            api_url = f"https://astek.pl/wp-json/wp/v2/job-listings?search={q}&per_page=50"
            r = sess.get(api_url, headers=DEFAULT_HEADERS, timeout=10)
            if r.status_code != 200:
                continue

            items = r.json()
            for item in items:
                item_id = item.get('id')
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)

                raw_title = item.get('title', {}).get('rendered', '')
                import html
                title = html.unescape(raw_title).strip()
                title = re.sub(r'\s*\(K/M\)|\s*\(M/K\)|K/M|M/K', '', title, flags=re.I).strip()
                title = re.sub(r'\s*[-–—|•]\s*(Warszawa|Kraków|Wrocław|Poznań|Gdańsk|Gdynia|Łódź|Katowice|Lublin|Szczecin|Białystok|Bydgoszcz|Toruń|Rzeszów|Olsztyn|Kielce|Polska).*$', '', title, flags=re.I).strip()
                title = re.sub(r'\s*[-–—|•]\s*$', '', title).strip()

                clean_u = item.get('link', '')
                rec_scanned(source_name, title)

                if not parsers.is_title_valid(title):
                    if parsers.TITLE_REJECT_REGEX.search(title):
                        rec_rej_auto(source_name, title)
                    else:
                        rec_rej_other(source_name, title, "Title Filter")
                    continue

                content_html = item.get('content', {}).get('rendered', '')
                content_soup = BeautifulSoup(content_html, 'html.parser')
                content_text = content_soup.get_text(separator=' ', strip=True)

                is_remote = bool(re.search(r'(?i)\b(zdaln\w*|remote)\b', content_text))
                valid_loc, extracted_city = is_job_location_accepted(content_text, is_remote)
                if not valid_loc:
                    rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                    continue

                city = extracted_city or ("Remote" if is_remote else "Gdańsk")
                
                # Extract salary
                pay = "Not given"
                pay_m = parsers.PAY_REGEX.search(content_text)
                if pay_m:
                    pay = parsers.clean_pay(pay_m.group(0))

                pub_date = item.get('date', '')[:10] or datetime.now().strftime('%Y-%m-%d')
                contract_type = database.infer_contract_type(title, clean_u, source_name, pay, content_text[:1000])

                job_item = {
                    'title': title,
                    'company': company_name,
                    'url': clean_u,
                    'source': source_name,
                    'city': city,
                    'pay': pay,
                    'published_at': pub_date,
                    'contract_type': contract_type
                }
                jobs.append(job_item)
                rec_acc(source_name, title)
                logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping ASTEK: {e}")

    return jobs


# ==============================================================================
# 3. Capgemini Polska (capgemini.com)
# ==============================================================================
def scrape_capgemini(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Capgemini"
    company_name = "Capgemini"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Capgemini", "", "Scanning Capgemini Poland careers...")

    try:
        api_url = "https://cg-jobstream-api.azurewebsites.net/api/job-search?page=1&size=400&country_code=pl-pl"
        r = sess.get(api_url, headers=DEFAULT_HEADERS, timeout=15)
        if r.status_code != 200:
            logger.warning(f"Capgemini API status {r.status_code}")
            return jobs

        data = r.json()
        items = data.get('data', [])

        for it in items:
            title = it.get('title', '').strip()
            if not title:
                continue

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            location_raw = it.get('location', '')
            desc_stripped = it.get('description_stripped', '')
            full_loc_info = f"{location_raw} {desc_stripped[:500]}"
            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', full_loc_info))

            valid_loc, extracted_city = is_job_location_accepted(full_loc_info, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Gdańsk / Remote" if is_remote else "Gdańsk")
            raw_url = it.get('apply_job_url') or f"https://www.capgemini.com/pl-pl/kariera/oferty-pracy/?ref={it.get('ref', '')}"
            clean_u = re.sub(r'\?.*$', '', raw_url)

            # Capgemini usually doesn't put exact salary in the public stream payload
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(desc_stripped[:1000])
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = (it.get('updated_at') or it.get('indexed_at') or '')[:10] or datetime.now().strftime('%Y-%m-%d')
            contract_type = it.get('contract_type') or database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Capgemini: {e}")

    return jobs


# ==============================================================================
# 4. Jit Team (jit.team)
# ==============================================================================
def scrape_jitteam(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Jit Team"
    company_name = "Jit Team"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Jit Team", "", "Scanning Jit Team careers...")

    try:
        url = "https://jit.team/career/"
        r = sess.get(url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Jit Team status {r.status_code}")
            return jobs

        soup = BeautifulSoup(r.text, 'html.parser')
        seen_urls = set()

        for a in soup.find_all('a', href=True):
            href = a['href']
            if 'jit.team/career/' not in href or href.rstrip('/') == 'https://jit.team/career':
                continue

            clean_u = parsers.clean_url(href) or href
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            card_text = a.get_text(separator=' | ', strip=True)
            parts = [p.strip() for p in card_text.split('|') if p.strip()]
            if not parts:
                continue

            title = parts[0]
            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', card_text))
            valid_loc, extracted_city = is_job_location_accepted(card_text, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            
            # Detect salary from card text e.g. "650 – 770 | PLN/day"
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))
            elif "PLN/day" in card_text:
                m_daily = re.search(r'(\d[\d\s]*\d)\s*[-–]\s*(\d[\d\s]*\d)\s*(?:PLN/day)?', card_text)
                if m_daily:
                    pay = f"{m_daily.group(1)} - {m_daily.group(2)} PLN / d"

            contract_type = "B2B" if "b2b" in card_text.lower() else "B2B / UoP"
            pub_date = datetime.now().strftime('%Y-%m-%d')

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Jit Team: {e}")

    return jobs


# ==============================================================================
# 5. Britenet (britenet.eu)
# ==============================================================================
def scrape_britenet(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Britenet"
    company_name = "Britenet"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Britenet", "", "Scanning Britenet careers...")

    try:
        api_url = "https://britenet.eu/wp-json/api/v1/filtered-job-offers?limit=100"
        r = sess.get(api_url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Britenet status {r.status_code}")
            return jobs

        html = r.json().get('html', '')
        soup = BeautifulSoup(html, 'html.parser')
        cards = soup.select('.job__offer')
        seen_urls = set()

        for c in cards:
            title_el = c.select_one('.job__offer__job__role, h2, h3')
            title = title_el.get_text(strip=True) if title_el else ""
            if not title:
                continue

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            link_el = c.select_one('a[href]')
            raw_url = link_el['href'] if link_el else ""
            if not raw_url:
                continue
            clean_u = parsers.clean_url(raw_url) or raw_url
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            card_text = c.get_text(separator=' ', strip=True)
            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', card_text))
            valid_loc, extracted_city = is_job_location_accepted(card_text, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Britenet: {e}")

    return jobs


# ==============================================================================
# 6. BlueSoft (bluesoft.com)
# ==============================================================================
def scrape_bluesoft(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: BlueSoft"
    company_name = "BlueSoft"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: BlueSoft", "", "Scanning BlueSoft careers...")

    try:
        seen_urls = set()
        for page_num in range(1, 5):
            url = f"https://bluesoft.com/careers/job-offers/page/{page_num}" if page_num > 1 else "https://bluesoft.com/careers/job-offers"
            r = sess.get(url, headers=DEFAULT_HEADERS, timeout=10)
            if r.status_code != 200:
                break

            soup = BeautifulSoup(r.text, 'html.parser')
            page_cards = soup.find_all('a', href=True)
            offers_found_on_page = 0

            for a in page_cards:
                href = a['href']
                if '/job/' not in href:
                    continue
                offers_found_on_page += 1

                clean_u = parsers.clean_url(href) or href
                if clean_u in seen_urls:
                    continue
                seen_urls.add(clean_u)

                raw_text = a.get_text(separator=' | ', strip=True)
                parts = [p.strip() for p in raw_text.split('|') if p.strip()]
                if not parts:
                    continue

                title = parts[0]
                rec_scanned(source_name, title)

                if not parsers.is_title_valid(title):
                    if parsers.TITLE_REJECT_REGEX.search(title):
                        rec_rej_auto(source_name, title)
                    else:
                        rec_rej_other(source_name, title, "Title Filter")
                    continue

                is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', raw_text))
                valid_loc, extracted_city = is_job_location_accepted(raw_text, is_remote)
                if not valid_loc:
                    rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                    continue

                city = extracted_city or ("Remote" if is_remote else "Gdańsk")
                pay = "Not given"
                pay_m = parsers.PAY_REGEX.search(raw_text)
                if pay_m:
                    pay = parsers.clean_pay(pay_m.group(0))

                pub_date = datetime.now().strftime('%Y-%m-%d')
                contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

                job_item = {
                    'title': title,
                    'company': company_name,
                    'url': clean_u,
                    'source': source_name,
                    'city': city,
                    'pay': pay,
                    'published_at': pub_date,
                    'contract_type': contract_type
                }
                jobs.append(job_item)
                rec_acc(source_name, title)
                logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

            if offers_found_on_page == 0:
                break

    except Exception as e:
        logger.error(f"Error scraping BlueSoft: {e}")

    return jobs


# ==============================================================================
# 7. Scalo (scalo.traffit.com)
# ==============================================================================
def scrape_scalo(browser=None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Scalo"
    company_name = "Scalo"
    jobs = []
    upd_prog("Direct: Scalo", "", "Scanning Scalo careers...")

    # We need a browser for Traffit rendering
    page = None
    own_browser = False
    try:
        if browser:
            page = browser.new_page()
        else:
            from playwright.sync_api import sync_playwright
            playwright_ctx = sync_playwright().start()
            browser_instance = playwright_ctx.chromium.launch(
                headless=True,
                args=['--disable-blink-features=AutomationControlled', '--no-sandbox']
            )
            page = browser_instance.new_page()
            own_browser = True

        page.goto('https://scalo.traffit.com/career/', timeout=20000, wait_until='networkidle')
        page.wait_for_timeout(2000)

        cards = page.eval_on_selector_all(
            'a[href*="/public/an/"]',
            'links => links.map(l => ({ href: l.href, text: l.innerText.trim() }))'
        )

        seen_urls = set()
        for c in cards:
            raw_url = c.get('href', '')
            clean_u = parsers.clean_url(raw_url) or raw_url
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            card_text = c.get('text', '')
            lines = [l.strip() for l in card_text.split('\n') if l.strip() and l.strip() != 'room']
            title = lines[0] if lines else "IT Specialist"

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            loc_str = " ".join(lines[1:]) if len(lines) > 1 else ""
            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', loc_str + " " + card_text))
            valid_loc, extracted_city = is_job_location_accepted(loc_str, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Scalo: {e}")
    finally:
        if page:
            page.close()
        if own_browser:
            browser_instance.close()
            playwright_ctx.stop()

    return jobs


# ==============================================================================
# 8. Consdata (consdata.com)
# ==============================================================================
def scrape_consdata(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Consdata"
    company_name = "Consdata"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Consdata", "", "Scanning Consdata careers...")

    try:
        api_url = "https://workspace.consdata.com/api/careers/jobs"
        r = sess.get(api_url, headers=DEFAULT_HEADERS, timeout=10)
        if r.status_code != 200:
            logger.warning(f"Consdata status {r.status_code}")
            return jobs

        data = r.json()
        items = data.get('jobs', [])

        for it in items:
            title = it.get('title', '').strip()
            if not title:
                continue

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            city_label = it.get('cityLabel', '') or it.get('city', '')
            desc = it.get('description', '') or ''
            full_loc_info = f"{city_label} {desc[:500]}"
            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', full_loc_info))

            valid_loc, extracted_city = is_job_location_accepted(full_loc_info, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            slug = it.get('id') or it.get('slug', '')
            clean_u = f"https://kariera.consdata.com/oferty/{slug}" if slug else "https://kariera.consdata.com/pl/kariera/trwajace-rekrutacje#oferty"

            # Parse pay from salary / salaryRanges
            pay = "Not given"
            raw_salary = it.get('salary', '')
            salary_ranges = it.get('salaryRanges', [])
            if salary_ranges and isinstance(salary_ranges, list):
                # Format: e.g. "6 900 - 9 100 PLN / mies. (UoP) | 9 050 - 11 990 PLN / mies. (B2B)"
                parts = []
                for sr in salary_ranges:
                    s_from = sr.get('salaryFrom')
                    s_to = sr.get('salaryTo')
                    lbl = sr.get('contractLabel', '')
                    if s_from and s_to:
                        cleaned_sr = parsers.clean_pay(f"{s_from} - {s_to} PLN ({lbl})")
                        if cleaned_sr and cleaned_sr != "Not given":
                            parts.append(cleaned_sr)
                if parts:
                    pay = " | ".join(parts)
            elif raw_salary:
                pay_m = parsers.PAY_REGEX.search(raw_salary)
                if pay_m:
                    pay = parsers.clean_pay(pay_m.group(0))

            pub_date = (it.get('publishedAt') or '')[:10] or datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Consdata: {e}")

    return jobs


# ==============================================================================
# 9. Connectis (jobs.connectis.pl)
# ==============================================================================
def scrape_connectis(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Connectis"
    company_name = "Connectis"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Connectis", "", "Scanning Connectis careers...")

    try:
        graphql_url = "https://api.hub.connectis.pl/graphql"
        query = """
        query publicJobBoardOffers($filters: PublicJobBoardOffersFiltersInputType) {
          publicJobBoardOffers(filters: $filters) {
            id
            jobOrderId
            jobOrder {
              role
              leadingTechnologyName
              rateRangeTo
              rateRangeFrom
              locationPreference
              workMode
              seniority
              minEnglishLevel
            }
          }
        }
        """
        payload = {
            "operationName": "publicJobBoardOffers",
            "variables": {"filters": {}},
            "query": query
        }
        headers = {
            **DEFAULT_HEADERS,
            "Content-Type": "application/json",
            "target-service": "hub-api",
            "referer": "https://jobs.connectis.pl/"
        }

        r = sess.post(graphql_url, json=payload, headers=headers, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Connectis GraphQL status {r.status_code}")
            return jobs

        offers = r.json().get('data', {}).get('publicJobBoardOffers', [])

        for o in offers:
            offer_id = o.get('id', '')
            jo = o.get('jobOrder', {})
            title = jo.get('role', '').strip()
            if not title:
                continue

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            work_mode = jo.get('workMode', '') or ''
            loc_pref = jo.get('locationPreference', '') or ''
            full_loc_info = f"{work_mode} {loc_pref}"
            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', full_loc_info))

            valid_loc, extracted_city = is_job_location_accepted(full_loc_info, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            clean_u = f"https://jobs.connectis.pl/offers/{offer_id}"

            # Calculate hourly pay rate if available
            rate_from = jo.get('rateRangeFrom')
            rate_to = jo.get('rateRangeTo')
            pay = "Not given"
            if rate_from and rate_to:
                pay = f"{rate_from} - {rate_to} PLN / h"
            elif rate_from:
                pay = f"{rate_from} PLN / h"

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = "B2B"

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Connectis: {e}")

    return jobs


# ==============================================================================
# 10. Ailleron (ailleron.com)
# ==============================================================================
def scrape_ailleron(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Ailleron"
    company_name = "Ailleron"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Ailleron", "", "Scanning Ailleron careers...")

    try:
        url = "https://ailleron.com/career/job-openings/"
        r = sess.get(url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Ailleron status {r.status_code}")
            return jobs

        soup = BeautifulSoup(r.text, 'html.parser')
        seen_urls = set()

        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/careers/job/' not in href:
                continue

            clean_u = parsers.clean_url(href) or href
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            card_text = a.get_text(separator=' | ', strip=True)
            parts = [p.strip() for p in card_text.split('|') if p.strip()]
            if not parts:
                continue

            title = parts[1] if len(parts) > 1 and parts[0] in ['Junior', 'Regular', 'Senior', 'Junior/Regular', 'Regular/Senior', 'Lead', 'Architect/Senior'] else parts[0]
            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', card_text))
            valid_loc, extracted_city = is_job_location_accepted(card_text, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Ailleron: {e}")

    return jobs


# ==============================================================================
# 11. Altkom Software (altkomsoftware.com)
# ==============================================================================
def scrape_altkom(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Altkom"
    company_name = "Altkom Software"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Altkom", "", "Scanning Altkom Software careers...")

    try:
        url = "https://www.altkomsoftware.com/pl/kariera/"
        r = sess.get(url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Altkom status {r.status_code}")
            return jobs

        soup = BeautifulSoup(r.text, 'html.parser')
        seen_urls = set()

        for a in soup.find_all('a', href=True):
            href = a['href']
            if 'asc.traffit.com' not in href or 'VTk4PQ==' in href:
                continue

            clean_u = parsers.clean_url(href) or href
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            parent = a.find_parent('div', class_=lambda c: c and any(k in str(c).lower() for k in ['card', 'item', 'offer', 'row', 'col'])) or a.parent
            card_text = parent.get_text(separator=' | ', strip=True) if parent else a.get_text(strip=True)
            parts = [p.strip() for p in card_text.split('|') if p.strip()]
            if not parts:
                continue

            # In Altkom cards, part 0 is category (e.g. Testy / Programowanie), part 1 is title
            title = parts[1] if len(parts) > 1 and parts[0] in ['Testy', 'Programowanie', 'Analiza i konsulting', 'Wsparcie organizacji', 'Zarządzanie projektami', 'Sprzedaż', 'Wdrożenie i utrzymanie'] else parts[0]
            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', card_text))
            valid_loc, extracted_city = is_job_location_accepted(card_text, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Altkom Software: {e}")

    return jobs


# ==============================================================================
# 12. Billennium (billennium.com)
# ==============================================================================
def scrape_billennium(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: Billennium"
    company_name = "Billennium"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: Billennium", "", "Scanning Billennium careers...")

    try:
        url = "https://billennium.com/jobs/"
        r = sess.get(url, headers=DEFAULT_HEADERS, timeout=12)
        if r.status_code != 200:
            logger.warning(f"Billennium status {r.status_code}")
            return jobs

        soup = BeautifulSoup(r.text, 'html.parser')
        seen_urls = set()

        for a in soup.find_all('a', href=True):
            href = a['href']
            if '/jobs/' not in href or href.rstrip('/') == 'https://billennium.com/jobs':
                continue

            clean_u = parsers.clean_url(href) or href
            if clean_u in seen_urls:
                continue
            seen_urls.add(clean_u)

            card_text = a.get_text(separator=' | ', strip=True)
            parts = [p.strip() for p in card_text.split('|') if p.strip()]
            if not parts:
                continue

            title = parts[0]
            title = re.sub(r'(?i)\s*Seniority:.*$', '', title).strip()
            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', card_text))
            valid_loc, extracted_city = is_job_location_accepted(card_text, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(card_text)
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping Billennium: {e}")

    return jobs


# ==============================================================================
# 13. SentiOne (senti.one)
# ==============================================================================
def scrape_sentione(session: Optional[requests.Session] = None) -> List[Dict[str, Any]]:
    rec_scanned, rec_rej_auto, rec_rej_other, rec_acc, upd_prog = get_scraper_helpers()
    source_name = "Direct: SentiOne"
    company_name = "SentiOne"
    jobs = []
    sess = session or requests.Session()
    upd_prog("Direct: SentiOne", "", "Scanning SentiOne careers...")

    try:
        api_url = "https://senti1.traffit.com/public/an/list/?limit=50&offset=0"
        r = sess.get(api_url, headers=DEFAULT_HEADERS, timeout=10)
        if r.status_code != 200:
            logger.warning(f"SentiOne status {r.status_code}")
            return jobs

        data = r.json()
        items = data.get('items', []) if isinstance(data, dict) else data

        for it in items:
            title = (it.get('name') or it.get('title') or '').strip()
            if not title:
                continue

            rec_scanned(source_name, title)

            if not parsers.is_title_valid(title):
                if parsers.TITLE_REJECT_REGEX.search(title):
                    rec_rej_auto(source_name, title)
                else:
                    rec_rej_other(source_name, title, "Title Filter")
                continue

            locations = it.get('locations') or it.get('location') or ''
            if isinstance(locations, list):
                loc_str = " ".join([l.get('name', '') if isinstance(l, dict) else str(l) for l in locations])
            else:
                loc_str = str(locations)

            is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', loc_str))
            valid_loc, extracted_city = is_job_location_accepted(loc_str, is_remote)
            if not valid_loc:
                rec_rej_other(source_name, title, "Location (Not Tricity/Remote)")
                continue

            city = extracted_city or ("Remote" if is_remote else "Gdańsk")
            url_str = it.get('url') or it.get('link') or "https://sentione.com/careers/"
            clean_u = parsers.clean_url(url_str) or url_str

            pay = "Not given"
            pay_m = parsers.PAY_REGEX.search(str(it))
            if pay_m:
                pay = parsers.clean_pay(pay_m.group(0))

            pub_date = (it.get('date_created') or '')[:10] or datetime.now().strftime('%Y-%m-%d')
            contract_type = database.infer_contract_type(title, clean_u, source_name, pay)

            job_item = {
                'title': title,
                'company': company_name,
                'url': clean_u,
                'source': source_name,
                'city': city,
                'pay': pay,
                'published_at': pub_date,
                'contract_type': contract_type
            }
            jobs.append(job_item)
            rec_acc(source_name, title)
            logger.info(f"  ACCEPTED ({source_name}): {title} | {city} | {pay}")

    except Exception as e:
        logger.error(f"Error scraping SentiOne: {e}")

    return jobs


# ==============================================================================
# Master orchestrator for all Direct Companies
# ==============================================================================
def scrape_direct_companies(browser=None, deep: bool = False) -> List[Dict[str, Any]]:
    """Runs direct scrapers across all targeted IT companies."""
    logger.info("--- Starting Direct Career Scraper (Top Companies) ---")
    all_jobs = []
    session = requests.Session()

    company_scrapers = [
        ("Sii Polska", lambda: scrape_sii(session)),
        ("ASTEK Polska", lambda: scrape_astek(session)),
        ("Capgemini", lambda: scrape_capgemini(session)),
        ("Jit Team", lambda: scrape_jitteam(session)),
        ("Britenet", lambda: scrape_britenet(session)),
        ("BlueSoft", lambda: scrape_bluesoft(session)),
        ("Scalo", lambda: scrape_scalo(browser)),
        ("Consdata", lambda: scrape_consdata(session)),
        ("Connectis", lambda: scrape_connectis(session)),
        ("Ailleron", lambda: scrape_ailleron(session)),
        ("Altkom Software", lambda: scrape_altkom(session)),
        ("Billennium", lambda: scrape_billennium(session)),
        ("SentiOne", lambda: scrape_sentione(session)),
    ]

    for comp_name, scraper_func in company_scrapers:
        try:
            results = scraper_func()
            logger.info(f"Direct [{comp_name}]: Found {len(results)} valid Manual QA offers")
            all_jobs.extend(results)
        except Exception as e:
            logger.error(f"Error scraping {comp_name}: {e}")

    return all_jobs

