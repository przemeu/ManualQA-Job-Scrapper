from typing import Optional
import csv
import io
import re
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
import sqlite3
import asyncio
import logging
from datetime import datetime, timezone
import database
import notifier

logger = logging.getLogger(__name__)

app = FastAPI()

# Initialize DB on startup
database.init_db()

import json
import urllib.request
import requests
from bs4 import BeautifulSoup
import parsers

class StatusUpdate(BaseModel):
    status: str

class PipelineUpdate(BaseModel):
    stage: Optional[str] = None
    notes: Optional[str] = None
    salary_asked: Optional[str] = None
    interview_date: Optional[str] = None
    description_snapshot: Optional[str] = None
    tech_stack: Optional[str] = None

class SettingsUpdate(BaseModel):
    auto_scan_enabled: str = "false"
    scan_interval_minutes: str = "60"
    desktop_notifications: str = "true"
    telegram_notifications: str = "false"
    telegram_token: str = ""
    telegram_chat_id: str = ""
    linkedin_cookie_li_at: str = ""
    match_positive_keywords: Optional[str] = None
    match_negative_keywords: Optional[str] = None
    tax_mode: Optional[str] = None
    zus_mode: Optional[str] = None
    followup_days_threshold: Optional[str] = None

class TestNotificationRequest(BaseModel):
    channel: str # 'desktop' or 'telegram'
    token: str = ""
    chat_id: str = ""

class ManualJobRequest(BaseModel):
    url: str
    title: Optional[str] = ""
    company: Optional[str] = ""
    source: Optional[str] = ""
    city: Optional[str] = ""
    pay: Optional[str] = ""
    contract_type: Optional[str] = ""
    override: Optional[bool] = False

class PreviewUrlRequest(BaseModel):
    url: str

def detect_source_from_url(url: str) -> str:
    u = url.lower()
    if 'linkedin.com' in u: return 'LinkedIn'
    if 'pracuj.pl' in u: return 'Pracuj'
    if 'nofluffjobs.com' in u: return 'NFJ'
    if 'justjoin.it' in u: return 'JJIT'
    if 'theprotocol.it' in u: return 'Protocol'
    if 'bulldogjob.pl' in u: return 'Bulldog'
    if 'solid.jobs' in u: return 'Solid'
    if '4programmers.net' in u: return '4programmers'
    if 'rocketjobs.pl' in u: return 'RocketJobs'
    if 'qaboard.pl' in u: return 'QABoard'
    if 'sii.pl' in u: return 'Direct: Sii'
    if 'astek.pl' in u: return 'Direct: ASTEK'
    if 'capgemini.com' in u: return 'Direct: Capgemini'
    if 'jit.team' in u: return 'Direct: Jit Team'
    if 'britenet.eu' in u or 'britenet.com.pl' in u: return 'Direct: Britenet'
    if 'bluesoft.com' in u: return 'Direct: BlueSoft'
    if 'scalo.traffit.com' in u or 'scalosoft.com' in u: return 'Direct: Scalo'
    if 'consdata.com' in u: return 'Direct: Consdata'
    if 'connectis.pl' in u: return 'Direct: Connectis'
    if 'ailleron.com' in u: return 'Direct: Ailleron'
    if 'altkomsoftware.com' in u or 'altkomsoftware.pl' in u: return 'Direct: Altkom'
    if 'billennium.com' in u: return 'Direct: Billennium'
    if 'senti.one' in u or 'senti1.traffit.com' in u or 'sentione.com' in u: return 'Direct: SentiOne'
    
    m = re.search(r'https?://(?:www\.)?([^/]+)', url)
    if m:
        domain = m.group(1).split('.')[0].title()
        return domain
    return 'Manual'

def clean_company_name(text: str) -> str:
    if not text:
        return ""
    t = text
    # Fix common mojibake/corrupted polish characters in company names
    t = re.sub(r'(?i)\bsp[^\s]*ka\s+z\s+ograniczon[^\s]*\s+odpowiedzialno[^\s]*\b', 'Sp. z o.o.', t)
    t = t.replace('SPӣKA', 'SPÓŁKA').replace('Spӣka', 'Spółka')
    t = re.sub(r'[\uFFFD\u00A0]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t

def scrape_metadata_from_url(url: str) -> dict:
    url = url.strip()
    if not url.startswith('http://') and not url.startswith('https://'):
        url = 'https://' + url

    source = detect_source_from_url(url)
    title = ""
    company = ""
    city = ""
    pay = ""
    contract_type = ""
    description_text = ""
    published_at = datetime.now().strftime('%Y-%m-%d')
    
    # 1. Specialized scraper for LinkedIn to bypass 429 and authwall blocks
    if source == 'LinkedIn' or 'linkedin.com' in url.lower():
        m_id = re.search(r'(\d{8,})', url)
        if m_id:
            job_id = m_id.group(1)
            api_url = f"https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
            try:
                li_headers = {
                    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36',
                    'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
                    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'
                }
                resp = requests.get(api_url, headers=li_headers, timeout=8)
                if resp.status_code == 200:
                    li_soup = BeautifulSoup(resp.text, 'html.parser')
                    t_node = li_soup.find(class_=lambda c: c and 'topcard__title' in str(c)) or li_soup.find(['h1', 'h2'])
                    if t_node:
                        title = t_node.get_text(strip=True)
                    c_node = li_soup.find(class_=lambda c: c and 'topcard__org-name-link' in str(c)) or li_soup.find('a', href=lambda h: h and '/company/' in str(h))
                    if c_node:
                        company = clean_company_name(c_node.get_text(strip=True))
                    desc_node = li_soup.find(class_=lambda c: c and 'show-more-less-html__markup' in str(c))
                    if desc_node:
                        description_text = desc_node.get_text(separator=' ', strip=True)
                    loc_nodes = [el.get_text(strip=True) for el in li_soup.find_all(class_=lambda c: c and 'topcard__flavor' in str(c))]
                    loc_text = ' '.join(loc_nodes)
                    full_text = f"{title} {loc_text} {description_text}"
                    is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*)\b', full_text)) or any(x in loc_text.lower() for x in ['poland', 'polska', 'remote', 'zdalna'])
                    city = parsers.extract_city(full_text)
                    if not city or city in ['Poland', 'Polska']:
                        city = 'Remote'
                    
                    pay_m = parsers.PAY_REGEX.search(full_text)
                    if pay_m:
                        pay = parsers.clean_pay(pay_m.group(0))
                    else:
                        single_pay_m = re.search(r'(?i)(?:stawka|wynagrodzenie|widełki|budget)?[:\s]*(?:od|do|up\s*to)?\s*(\d[\d\s]*\s*(?:pln|zł|eur|usd)(?:\s*/\s*(?:h|godz\w*|mies\w*|dzień|d))?)', full_text)
                        if single_pay_m:
                            pay = parsers.clean_pay(single_pay_m.group(1))

                    contract_type = database.infer_contract_type(title, url, 'LinkedIn', pay, full_text)
                    li_stack = ", ".join(parsers.extract_tech_stack(full_text))
                    li_snapshot = (description_text or full_text).strip()[:6000]
                    
                    if title:
                        return {
                            'url': url,
                            'title': title,
                            'company': company,
                            'source': 'LinkedIn',
                            'city': city or 'Remote',
                            'pay': pay or 'Not given',
                            'contract_type': contract_type or 'B2B / UoP',
                            'published_at': published_at,
                            'tech_stack': li_stack,
                            'description_snapshot': li_snapshot
                        }
            except Exception as e_li:
                logger.warning(f"Error fetching LinkedIn guest API for {url}: {e_li}")

    try:
        req = urllib.request.Request(
            url,
            headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36',
                'Accept-Language': 'pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7',
                'Accept-Encoding': 'identity'
            }
        )
        with urllib.request.urlopen(req, timeout=8) as response:
            raw = response.read()
            try:
                html = raw.decode('utf-8')
            except:
                html = raw.decode('iso-8859-2', errors='ignore')
                
            soup = BeautifulSoup(html, 'html.parser')
            body_text = soup.get_text(separator=' ', strip=True)
            
            # 1. JSON-LD structured data extraction
            for s in soup.find_all('script', type='application/ld+json'):
                if not s.string: continue
                try:
                    d = json.loads(s.string)
                    items = d.get('@graph', [d]) if isinstance(d, dict) else [d]
                    for item in items:
                        if not isinstance(item, dict): continue
                        if item.get('@type') in ['JobPosting', 'Posting'] or 'hiringOrganization' in item or 'jobLocation' in item:
                            if not title and item.get('title'):
                                title = item['title'].strip()
                            if not company and item.get('hiringOrganization', {}).get('name'):
                                company = item['hiringOrganization']['name'].strip()
                            if not city:
                                loc = item.get('jobLocation', {})
                                if isinstance(loc, dict):
                                    addr = loc.get('address', {})
                                    if isinstance(addr, dict) and addr.get('addressLocality'):
                                        city = addr['addressLocality'].strip()
                            if item.get('datePosted'):
                                published_at = item['datePosted'][:10]
                            if item.get('description'):
                                description_text += " " + item['description']
                except:
                    pass
            
            # 2. Title extraction fallback
            if not title:
                og_title = soup.find('meta', property='og:title') or soup.find('meta', attrs={'name': 'twitter:title'})
                if og_title and og_title.get('content'):
                    title = og_title['content'].strip()
                elif soup.find('h1'):
                    title = soup.find('h1').get_text(strip=True)
                elif soup.title:
                    title = soup.title.get_text(strip=True)
                
            if title:
                # Clean title suffixes from portals
                title = re.sub(r'(?i)\s*(\||-|•)\s*(pracuj\.pl|no\s*fluff\s*jobs|just\s*join\s*it|the\s*protocol|bulldogjob|solid\s*jobs|rocketjobs|linkedin|goldenline).*$', '', title).strip()
            
            # 3. Company extraction fallback
            if not company:
                og_site = soup.find('meta', property='og:site_name')
                if og_site and og_site.get('content'):
                    candidate = og_site['content'].strip()
                    if candidate.lower() not in ['pracuj.pl', 'justjoin.it', 'nofluffjobs', 'theprotocol', 'linkedin', 'bulldogjob', 'solid.jobs', 'rocketjobs']:
                        company = candidate
                        
            company = clean_company_name(company)
                        
            # 4. Location / City extraction fallback
            if not city:
                city = parsers.extract_city(body_text)
            
            # 5. Pay extraction
            if source == 'Pracuj':
                pay = parsers.extract_pracuj_salary(soup)
            elif source == 'Protocol':
                pay = parsers.extract_protocol_salary(soup)
            elif source == 'JJIT':
                pay = parsers.extract_jjit_salary(soup)
            elif source == 'NFJ':
                pay = parsers.extract_nfj_salary(soup)
            else:
                pay_m = parsers.PAY_REGEX.search(body_text[:1500])
                if pay_m:
                    pay = parsers.clean_pay(pay_m.group(0))
                    
            if not pay or pay in ['Not given', 'brak widełek']:
                pay_m = parsers.PAY_REGEX.search(description_text[:2000])
                if pay_m:
                    pay = parsers.clean_pay(pay_m.group(0))
                else:
                    pay = 'Not given'
                    
            if not published_at:
                pub = parsers.extract_published_date(soup, body_text)
                if pub:
                    published_at = pub

            # 6. Contract type inference
            contract_type = database.infer_contract_type(
                title=title,
                url=url,
                source=source,
                pay=pay,
                full_text=description_text + " " + body_text[:2000]
            )

    except Exception as e:
        logger.warning(f"Could not auto-scrape metadata for {url}: {e}")
        
    if not title:
        slug = url.rstrip('/').split('/')[-1].split('?')[0]
        title = re.sub(r'[-_]+', ' ', slug).strip().title()
        if not title:
            title = f"Manual Offer ({source})"
            
    if not company:
        temp_row = {'id': 0, 'title': title, 'url': url, 'source': source}
        company = database.infer_company_from_job(temp_row)
        if company == 'Unknown Company':
            company = ''
            
    if not pay or pay == 'Not given':
        pay = 'Not given'

    clean_desc = ""
    if description_text:
        clean_desc = BeautifulSoup(description_text, 'html.parser').get_text(separator='\n', strip=True)
    elif 'body_text' in locals() and body_text:
        clean_desc = body_text[:5000]

    portal_skills = parsers.extract_portal_required_skills(soup, source) if 'soup' in locals() and soup else []
    combined_for_stack = f"{title} {url.replace('-', ' ')} {clean_desc}"
    extracted_stack = ", ".join(parsers.extract_tech_stack(combined_for_stack, max_tags=9, portal_skills=portal_skills))
        
    return {
        'url': url,
        'title': title,
        'company': company,
        'source': source,
        'city': city or 'Remote',
        'pay': pay,
        'contract_type': contract_type or 'B2B / UoP',
        'published_at': published_at,
        'tech_stack': extracted_stack,
        'portal_skills': portal_skills,
        'description_snapshot': clean_desc[:6000] if clean_desc else ''
    }


def auto_scrape_and_notify():
    try:
        now_iso = datetime.now(timezone.utc).isoformat()
        database.set_setting('last_scan_time', now_iso)
        import scraper
        scrape_res = scraper.run_scraper(portal='ALL', deep=False)
        new_jobs = scrape_res.get('jobs', []) if isinstance(scrape_res, dict) else (scrape_res or [])
        conn = database.get_db()
        cursor = conn.cursor()
        
        # Build lookup of existing jobs in database for fast cross-portal deduplication
        cursor.execute("SELECT title, company, url FROM jobs")
        existing_urls = set()
        existing_comp_titles = set()
        for r in cursor.fetchall():
            cu = parsers.clean_url(r['url'])
            if cu:
                existing_urls.add(cu)
            nc = parsers.normalize_company(r['company'] or '')
            nt = parsers.normalize_title(r['title'] or '')
            if nc and nt and not parsers.is_generic_company(nc):
                existing_comp_titles.add((nc, nt))

        added_jobs = []
        for job in new_jobs:
            raw_url = job.get('url', '')
            cu = parsers.clean_url(raw_url)
            nc = parsers.normalize_company(job.get('company', ''))
            nt = parsers.normalize_title(job.get('title', ''))

            # Check duplicate against existing DB and already processed jobs
            if cu in existing_urls or (nc and nt and not parsers.is_generic_company(nc) and (nc, nt) in existing_comp_titles):
                continue

            if cu:
                existing_urls.add(cu)
            if nc and nt and not parsers.is_generic_company(nc):
                existing_comp_titles.add((nc, nt))

            job_url = cu or raw_url
            try:
                contract_type = job.get('contract_type') or database.infer_contract_type(job['title'], job_url, job['source'], job.get('pay', ''))
                pub_date = job.get('published_at') or datetime.now().strftime('%Y-%m-%d')
                raw_portal_skills = [s.strip() for s in (job.get('tech_stack') or '').split(',') if s.strip()]
                stack_tags = ", ".join(parsers.extract_tech_stack(f"{job['title']} {job_url.replace('-', ' ')}", max_tags=9, portal_skills=raw_portal_skills))
                cursor.execute(
                    "INSERT INTO jobs (title, company, url, source, city, pay, published_at, status, contract_type, tech_stack, first_seen_at, repost_count) VALUES (?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?, 1)",
                    (job['title'], job.get('company', ''), job_url, job['source'], job.get('city', ''), job.get('pay', ''), pub_date, contract_type, stack_tags, pub_date[:10])
                )
                added_jobs.append(job)
            except sqlite3.IntegrityError:
                pass
        conn.commit()
        conn.close()
        
        if added_jobs:
            logger.info(f"Auto-scan found {len(added_jobs)} new jobs! Sending alerts...")
            notifier.notify_new_jobs(added_jobs)
        else:
            logger.info("Auto-scan completed: 0 new jobs.")
    except Exception as e:
        logger.error(f"Error in auto_scrape_and_notify: {e}")

async def background_scheduler_loop():
    while True:
        try:
            await asyncio.sleep(20)
            auto_enabled = database.get_setting('auto_scan_enabled', 'false').lower() == 'true'
            if not auto_enabled:
                continue
                
            interval_minutes = int(database.get_setting('scan_interval_minutes', '60'))
            last_scan = database.get_setting('last_scan_time', '')
            
            now = datetime.now(timezone.utc)
            should_run = False
            if not last_scan:
                should_run = True
            else:
                try:
                    last_dt = datetime.fromisoformat(last_scan)
                    if (now - last_dt).total_seconds() >= interval_minutes * 60:
                        should_run = True
                except:
                    should_run = True
                    
            if should_run:
                database.set_setting('last_scan_time', now.isoformat())
                loop = asyncio.get_event_loop()
                await loop.run_in_executor(None, auto_scrape_and_notify)
        except Exception as e:
            logger.error(f"Error in background scheduler: {e}")

@app.on_event("startup")
async def startup_event():
    asyncio.create_task(background_scheduler_loop())

def fetch_and_save_job_snapshot(job_id: int) -> dict:
    """Fetches full page description & tech stack for a job and saves an offline snapshot."""
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, title, url, tech_stack, description_snapshot, notes FROM jobs WHERE id = ?", (job_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        return {}

    meta = scrape_metadata_from_url(row['url'])
    snapshot_text = (meta.get('description_snapshot') or '').strip()
    if not snapshot_text:
        snapshot_text = (row['description_snapshot'] or '').strip()

    portal_skills = meta.get('portal_skills') or []
    combined = f"{row['title'] or ''} {(row['url'] or '').replace('-', ' ')} {row['notes'] or ''} {snapshot_text}"
    tags = parsers.extract_tech_stack(combined, max_tags=9, portal_skills=portal_skills)
    new_stack = ", ".join(tags) if tags else (row['tech_stack'] or '')

    database.update_job_pipeline(
        job_id=job_id,
        description_snapshot=snapshot_text if snapshot_text else None,
        tech_stack=new_stack if new_stack else None
    )
    if snapshot_text:
        database.log_job_activity(job_id, 'SNAPSHOT_SAVED', '', f"Saved offline snapshot ({len(snapshot_text)} chars)")

    return {
        "job_id": job_id,
        "tech_stack": new_stack,
        "description_snapshot": snapshot_text,
        "activity_log": database.get_job_activity_log(job_id)
    }

def enrich_jobs_list(rows, settings: dict) -> list:
    pos_kw = settings.get('match_positive_keywords', 'Manual, API, Postman, SQL, REST API, Jira, ISTQB, Web')
    neg_kw = settings.get('match_negative_keywords', 'German, Niemiecki, Francuski, French, 6+ years, Security Clearance')
    try:
        followup_days = int(settings.get('followup_days_threshold', '7') or 7)
    except ValueError:
        followup_days = 7

    now_dt = datetime.now(timezone.utc).replace(tzinfo=None)

    # Pre-count (normalized_company, normalized_title) occurrences across returned rows
    comp_title_counts = {}
    comp_title_earliest = {}
    for r in rows:
        nc = parsers.normalize_company(r['company'] or '')
        nt = parsers.normalize_title(r['title'] or '')
        if nc and nt and not parsers.is_generic_company(nc):
            key = (nc, nt)
            comp_title_counts[key] = comp_title_counts.get(key, 0) + 1
            f_seen = (r['first_seen_at'] or r['published_at'] or (r['created_at'] or '')[:10])[:10]
            if f_seen:
                if key not in comp_title_earliest or f_seen < comp_title_earliest[key]:
                    comp_title_earliest[key] = f_seen

    enriched = []
    for r in rows:
        d = dict(r)
        # 1. Tech Stack extraction
        stack_str = (d.get('tech_stack') or '').strip()
        if not stack_str:
            inferred = parsers.extract_tech_stack(f"{d.get('title') or ''} {(d.get('url') or '').replace('-', ' ')} {d.get('notes') or ''}")
            stack_str = ", ".join(inferred)
            d['tech_stack'] = stack_str
        d['tech_stack_list'] = [t.strip() for t in stack_str.split(',') if t.strip()]

        # 2. Match Score %
        match_info = parsers.compute_match_score(d, pos_kw, neg_kw)
        d['match_score'] = match_info['score']
        d['matched_positive'] = match_info['matched_positive']
        d['matched_negative'] = match_info['matched_negative']

        # 3. Ghost Job detection (Reposted or lingering >30 days)
        nc = parsers.normalize_company(d.get('company') or '')
        nt = parsers.normalize_title(d.get('title') or '')
        key = (nc, nt) if (nc and nt and not parsers.is_generic_company(nc)) else None
        repost_cnt = max(int(d.get('repost_count') or 1), comp_title_counts.get(key, 1) if key else 1)
        first_seen_str = (comp_title_earliest.get(key) if key else None) or d.get('first_seen_at') or d.get('published_at') or (d.get('created_at') or '')[:10]
        days_since_first = 0
        if first_seen_str:
            try:
                fs_dt = datetime.strptime(first_seen_str[:10], '%Y-%m-%d')
                days_since_first = max(0, (now_dt - fs_dt).days)
            except Exception:
                days_since_first = 0

        is_ghost = False
        ghost_reason = ""
        if repost_cnt > 1:
            is_ghost = True
            ghost_reason = f"Reposted {repost_cnt}x" + (f" · first seen {days_since_first}d ago" if days_since_first > 0 else "")
        elif days_since_first >= 30 and d.get('status') == 'NEW':
            is_ghost = True
            ghost_reason = f"Active {days_since_first}d (possible ghost job)"

        d['repost_count'] = repost_cnt
        d['days_since_first_seen'] = days_since_first
        d['is_ghost'] = is_ghost
        d['ghost_reason'] = ghost_reason

        # 4. Follow-up / Stagnation counter for Accepted pipeline
        days_in_stage = 0
        stage_ts = (d.get('stage_updated_at') or d.get('created_at') or '').strip()
        if stage_ts:
            try:
                clean_ts = stage_ts[:19].replace('T', ' ')
                fmt = '%Y-%m-%d %H:%M:%S' if len(clean_ts) > 10 else '%Y-%m-%d'
                st_dt = datetime.strptime(clean_ts, fmt)
                days_in_stage = max(0, (now_dt - st_dt).days)
            except Exception:
                days_in_stage = 0
        stage_name = d.get('stage') or 'Applied'
        is_accepted = d.get('status') in ('APPLIED', 'ACCEPTED')
        iv_date = (d.get('interview_date') or '').strip()
        has_future_interview = bool(iv_date and iv_date[:10] >= now_dt.strftime('%Y-%m-%d'))
        needs_followup = bool(
            is_accepted
            and stage_name in ('Applied', 'Recruiter Screen', 'Tech Interview')
            and days_in_stage >= followup_days
            and not has_future_interview
        )
        d['days_in_stage'] = days_in_stage
        d['needs_followup'] = needs_followup
        d['has_snapshot'] = bool((d.get('description_snapshot') or '').strip())

        enriched.append(d)
    return enriched

@app.get("/api/jobs")
def get_jobs(status: str = 'NEW'):
    database.auto_ghost_stale_jobs()
    conn = database.get_db()
    cursor = conn.cursor()
    status_upper = status.upper()
    order_clause = "ORDER BY COALESCE(NULLIF(published_at, ''), SUBSTR(created_at, 1, 10)) DESC, created_at DESC"
    if status_upper == 'ALL':
        cursor.execute(
            f"SELECT * FROM jobs WHERE status != 'WRONG' {order_clause}"
        )
    elif status_upper in ['ACCEPTED', 'APPLIED']:
        cursor.execute(
            f"SELECT * FROM jobs WHERE status IN ('APPLIED', 'ACCEPTED') {order_clause}"
        )
    elif status_upper == 'GHOSTED':
        cursor.execute(
            f"SELECT * FROM jobs WHERE status IN ('APPLIED', 'ACCEPTED') AND stage = 'Ghosted' {order_clause}"
        )
    else:
        cursor.execute(
            f"SELECT * FROM jobs WHERE status = ? {order_clause}", 
            (status_upper,)
        )
    rows = cursor.fetchall()
    conn.close()
    settings = database.get_all_settings()
    return enrich_jobs_list(rows, settings)

@app.get("/api/jobs/counts")
def get_jobs_counts():
    database.auto_ghost_stale_jobs()
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT 
            COUNT(CASE WHEN status != 'WRONG' THEN 1 END) as all_count,
            COUNT(CASE WHEN status = 'NEW' THEN 1 END) as new_count,
            COUNT(CASE WHEN status IN ('APPLIED', 'ACCEPTED') THEN 1 END) as accepted_total,
            COUNT(CASE WHEN status IN ('APPLIED', 'ACCEPTED') AND COALESCE(stage, 'Applied') NOT IN ('Rejected', 'Ghosted') THEN 1 END) as accepted_active,
            COUNT(CASE WHEN status IN ('APPLIED', 'ACCEPTED') AND stage = 'Ghosted' THEN 1 END) as ghosted_count,
            COUNT(CASE WHEN status = 'IGNORED' THEN 1 END) as ignored_count,
            COUNT(CASE WHEN status = 'WRONG' THEN 1 END) as wrong_count
        FROM jobs
    """)
    row = cursor.fetchone()
    conn.close()
    acc_active = row["accepted_active"] or 0
    acc_total = row["accepted_total"] or 0
    return {
        "ALL": row["all_count"] or 0,
        "NEW": row["new_count"] or 0,
        "ACCEPTED": f"{acc_active}/{acc_total}",
        "ACCEPTED_ACTIVE": acc_active,
        "ACCEPTED_TOTAL": acc_total,
        "GHOSTED": row["ghosted_count"] or 0,
        "IGNORED": row["ignored_count"] or 0,
        "WRONG": row["wrong_count"] or 0
    }

@app.put("/api/jobs/{job_id}/status")
async def update_job_status(job_id: int, update: StatusUpdate):
    raw_status = update.status.upper()
    if raw_status in ['ACCEPTED', 'APPLIED']:
        status_val = 'APPLIED'
    elif raw_status in ['NEW', 'IGNORED', 'WRONG']:
        status_val = raw_status
    else:
        raise HTTPException(status_code=400, detail="Invalid status")
        
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT status, stage, description_snapshot FROM jobs WHERE id = ?", (job_id,))
    existing = cursor.fetchone()
    old_status = (existing['status'] if existing else '') or 'NEW'
    has_snap = bool((existing['description_snapshot'] if existing else '') or '')
    now_str = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')

    if status_val == 'APPLIED':
        cursor.execute(
            "UPDATE jobs SET status = ?, is_manual = 0, stage = CASE WHEN stage IS NULL OR stage = '' THEN 'To Apply' ELSE stage END, stage_updated_at = ? WHERE id = ?",
            (status_val, now_str, job_id)
        )
    elif status_val in ['IGNORED', 'WRONG']:
        cursor.execute(
            "UPDATE jobs SET status = ?, is_manual = 0 WHERE id = ?",
            (status_val, job_id)
        )
    else:
        cursor.execute(
            "UPDATE jobs SET status = ? WHERE id = ?",
            (status_val, job_id)
        )
    if old_status != status_val:
        display_new = 'ACCEPTED' if status_val == 'APPLIED' else status_val
        display_old = 'ACCEPTED' if old_status == 'APPLIED' else old_status
        database.log_job_activity(job_id, 'STATUS_CHANGE', display_old, display_new, conn=conn)
    conn.commit()
    conn.close()

    # Automatically capture Offline Snapshot & deep Tech Stack in background when Accepted
    if status_val == 'APPLIED' and not has_snap:
        asyncio.create_task(asyncio.to_thread(fetch_and_save_job_snapshot, job_id))

    return {"message": "Status updated"}

@app.get("/api/jobs/{job_id}/activity")
def get_job_activity_endpoint(job_id: int):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, title, company, stage, status, tech_stack, description_snapshot, stage_updated_at, created_at, repost_count, first_seen_at FROM jobs WHERE id = ?", (job_id,))
    row = cursor.fetchone()
    conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Job not found")
    return {
        "job_id": job_id,
        "tech_stack": row["tech_stack"] or "",
        "description_snapshot": row["description_snapshot"] or "",
        "stage_updated_at": row["stage_updated_at"] or "",
        "activity_log": database.get_job_activity_log(job_id)
    }

@app.post("/api/jobs/{job_id}/snapshot")
async def trigger_job_snapshot(job_id: int):
    res = await asyncio.to_thread(fetch_and_save_job_snapshot, job_id)
    if not res:
        raise HTTPException(status_code=404, detail="Job not found")
    return res

@app.post("/api/jobs/preview-url")
def preview_url_endpoint(req: PreviewUrlRequest):
    raw_url = req.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")
    meta = scrape_metadata_from_url(raw_url)
    return meta

@app.post("/api/jobs/manual")
def add_manual_job(req: ManualJobRequest):
    raw_url = req.url.strip()
    if not raw_url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")
        
    if not raw_url.startswith('http://') and not raw_url.startswith('https://'):
        raw_url = 'https://' + raw_url
        
    # Auto-scrape metadata if any key fields are missing
    meta = {}
    if not req.title or not req.company or not req.source or not req.city or not req.pay or not req.contract_type:
        meta = scrape_metadata_from_url(raw_url)
        
    final_title = req.title.strip() if req.title and req.title.strip() else meta.get('title', 'Manual Offer')
    final_company = req.company.strip() if req.company and req.company.strip() else meta.get('company', '')
    final_source = req.source.strip() if req.source and req.source.strip() else meta.get('source', detect_source_from_url(raw_url))
    final_city = req.city.strip() if req.city and req.city.strip() else meta.get('city', 'Remote')
    final_pay = req.pay.strip() if req.pay and req.pay.strip() else meta.get('pay', 'Not given')
    final_contract = req.contract_type.strip() if req.contract_type and req.contract_type.strip() else (meta.get('contract_type') or database.infer_contract_type(final_title, raw_url, final_source, final_pay))
    final_published = meta.get('published_at', datetime.now().strftime('%Y-%m-%d'))
    
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Check if offer or duplicate already exists (URL or Company+Title)
    clean_u = parsers.clean_url(raw_url) or raw_url
    existing = database.find_duplicate_job(final_title, final_company, clean_u, cursor)
    
    if existing:
        existing_id = existing['id']
        existing_status = existing['status']
        existing_stage = existing['stage'] or 'To Apply'
        
        if not req.override:
            conn.close()
            return {
                "already_exists": True,
                "job_id": existing_id,
                "title": existing['title'],
                "company": existing['company'],
                "status": existing_status,
                "stage": existing_stage,
                "is_manual": existing['is_manual'],
                "message": f"This offer is already in your tracker ({existing_status} queue, Stage: {existing_stage})."
            }
        else:
            # Overwrite & Move to NEW
            cursor.execute(
                "UPDATE jobs SET status = 'NEW', stage = 'To Apply', is_manual = 1, title = ?, company = ?, source = ?, city = ?, pay = ?, contract_type = ? WHERE id = ?",
                (final_title, final_company, final_source, final_city, final_pay, final_contract, existing_id)
            )
            conn.commit()
            conn.close()
            return {
                "message": "Offer overridden and moved to NEW queue with highlight!",
                "job_id": existing_id,
                "status": "NEW",
                "overridden": True
            }
            
    # Fresh insert
    final_stack = meta.get('tech_stack') or ", ".join(parsers.extract_tech_stack(f"{final_title} {raw_url.replace('-', ' ')}", max_tags=9))
    final_snap = meta.get('description_snapshot') or ''
    cursor.execute(
        "INSERT INTO jobs (title, company, url, source, city, pay, published_at, status, is_manual, contract_type, stage, tech_stack, description_snapshot) VALUES (?, ?, ?, ?, ?, ?, ?, 'NEW', 1, ?, 'To Apply', ?, ?)",
        (final_title, final_company, raw_url, final_source, final_city, final_pay, final_published, final_contract, final_stack, final_snap)
    )
    new_id = cursor.lastrowid
    conn.commit()
    conn.close()
    
    return {
        "message": "Offer successfully added to NEW queue!",
        "job_id": new_id,
        "status": "NEW"
    }

@app.patch("/api/jobs/{job_id}/pipeline")
def update_pipeline(job_id: int, update: PipelineUpdate):
    database.update_job_pipeline(
        job_id=job_id,
        stage=update.stage,
        notes=update.notes,
        salary_asked=update.salary_asked,
        interview_date=update.interview_date,
        description_snapshot=update.description_snapshot,
        tech_stack=update.tech_stack
    )
    return {"message": "Pipeline updated", "job_id": job_id}

@app.get("/api/export/csv")
def export_jobs_csv(status: Optional[str] = None):
    conn = database.get_db()
    cursor = conn.cursor()
    if status and status.upper() == 'ALL':
        cursor.execute("SELECT * FROM jobs WHERE status != 'WRONG' ORDER BY created_at DESC")
    elif status and status.upper() in ['ACCEPTED', 'APPLIED']:
        cursor.execute("SELECT * FROM jobs WHERE status IN ('APPLIED', 'ACCEPTED') ORDER BY created_at DESC")
    elif status and status.upper() != 'ALL_WITH_WRONG':
        cursor.execute("SELECT * FROM jobs WHERE status = ? ORDER BY created_at DESC", (status.upper(),))
    else:
        cursor.execute("SELECT * FROM jobs WHERE status != 'WRONG' ORDER BY status, created_at DESC")
    rows = cursor.fetchall()
    conn.close()
    
    output = io.StringIO()
    # Write UTF-8 BOM so Excel opens Polish characters seamlessly
    output.write('\ufeff')
    writer = csv.writer(output, delimiter=';', quoting=csv.QUOTE_MINIMAL)
    writer.writerow([
        "ID", "Title", "Company", "Source", "City", "Pay", "Status", 
        "Stage", "Salary Asked", "Interview Date", "Notes", "URL", "Date Added"
    ])
    for r in rows:
        writer.writerow([
            r['id'],
            r['title'],
            r['company'] or '',
            r['source'],
            r['city'],
            r['pay'],
            r['status'],
            r['stage'] or '',
            r['salary_asked'] or '',
            r['interview_date'] or '',
            r['notes'] or '',
            r['url'],
            r['created_at']
        ])
    
    filename = f"jobs_export_{status.lower() if status else 'all'}_{datetime.now().strftime('%Y%m%d')}.csv"
    return Response(
        content=output.getvalue().encode('utf-8'),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )

def parse_single_salary_range(pay: str):
    if not pay or pay in ['Not given', 'brak widełek']:
        return None
    is_eur = 'EUR' in pay or '€' in pay
    is_usd = 'USD' in pay or '$' in pay
    eur_rate = 4.3 if is_eur else (4.0 if is_usd else 1.0)
    lower = pay.lower()
    is_hourly = any(x in lower for x in ['godzinowo', '/ hour', '/ h', '/h', 'godz', 'per hour', '/hour', 'hourly'])
    is_daily = any(x in lower for x in ['dziennie', '/ day', '/ d', '/d', 'dzień', 'dzien', 'per day', '/day', 'daily', ' md', '/md', 'manday', 'man-day'])
    is_yearly = any(x in lower for x in ['rocznie', '/ year', '/ y', '/y', 'rok', 'annual', 'annually', 'per year', '/year'])
    
    s = pay.replace('\xa0', ' ').replace(',', '.')
    cleaned = re.sub(r'(\d+)\s+(\d{3})', r'\1\2', s)
    nums = re.findall(r'\b\d+(?:\.\d+)?\b', cleaned)
    floats = [float(n) for n in nums if float(n) > 5]
    if not floats:
        return None
    min_val = min(floats)
    max_val = max(floats)
    mult = 1.0
    if is_hourly or (min_val < 250 and not is_daily and not is_eur and not is_usd and 'mies' not in lower and 'month' not in lower):
        mult = 168.0
    elif is_daily or (250 <= min_val <= 2500 and not is_eur and not is_usd and not is_yearly and 'mies' not in lower and 'month' not in lower):
        mult = 21.0
    elif is_yearly or (min_val >= 50000 and not is_eur and not is_usd) or ((is_eur or is_usd) and min_val >= 15000):
        mult = 1.0 / 12.0
    return round(min_val * mult * eur_rate), round(max_val * mult * eur_rate)

def extract_contract_salaries(pay: str, contract_type: str):
    """
    Returns (b2b_range, uop_range) for an offer.
    If only one contract is specified, it returns only for that contract.
    If both are specified, it returns appropriate ranges for both.
    """
    if not pay or pay in ['Not given', 'brak widełek']:
        return None, None
    raw = pay.replace('\xa0', ' ').replace('\u202f', ' ').strip()
    normalized_raw = re.sub(r'(\b(?:uop|b2b)\b|\))\s*/\s*(?=\d|\b(?:od|do|up\s*to)\b|.*?(?:uop|b2b))', r'\1 | ', raw, flags=re.I)
    
    b2b_sal = None
    uop_sal = None

    if ' | ' in normalized_raw:
        parts = [p.strip() for p in normalized_raw.split(' | ') if p.strip()]
        b2b_part = next((p for p in parts if 'b2b' in p.lower()), None)
        uop_part = next((p for p in parts if 'uop' in p.lower()), None)
        if b2b_part:
            b2b_sal = parse_single_salary_range(b2b_part)
        if uop_part:
            uop_sal = parse_single_salary_range(uop_part)
        if b2b_sal or uop_sal:
            return b2b_sal, uop_sal

    ctype_lower = (contract_type or '').lower()
    has_b2b = 'b2b' in ctype_lower or 'b2b' in raw.lower()
    has_uop = 'uop' in ctype_lower or 'uop' in raw.lower()
    single_sal = parse_single_salary_range(raw)

    if has_b2b and has_uop:
        return single_sal, single_sal
    elif has_b2b:
        return single_sal, None
    elif has_uop:
        return None, single_sal
    else:
        return single_sal, single_sal

def compute_salary_stats(pairs):
    import math
    if not pairs:
        return {
            "count": 0,
            "avg_min": 0,
            "avg_max": 0,
            "avg_overall": 0,
            "brackets": {
                "< 10k": 0,
                "10k - 14k": 0,
                "14k - 18k": 0,
                "18k - 22k": 0,
                "> 22k": 0
            }
        }
    pairs_sorted = sorted(pairs, key=lambda p: (p[0] + p[1]) / 2)
    n = len(pairs_sorted)
    trim = math.ceil(n * 0.02) if n >= 10 else 0
    trimmed = pairs_sorted[trim : n - trim] if (trim > 0 and n > 2 * trim) else pairs_sorted
    
    brackets = {
        "< 10k": 0,
        "10k - 14k": 0,
        "14k - 18k": 0,
        "18k - 22k": 0,
        "> 22k": 0
    }
    for sal in trimmed:
        mid = (sal[0] + sal[1]) / 2
        if mid < 10000:
            brackets["< 10k"] += 1
        elif mid < 14000:
            brackets["10k - 14k"] += 1
        elif mid < 18000:
            brackets["14k - 18k"] += 1
        elif mid < 22000:
            brackets["18k - 22k"] += 1
        else:
            brackets["> 22k"] += 1

    avg_min = round(sum(p[0] for p in trimmed) / len(trimmed))
    avg_max = round(sum(p[1] for p in trimmed) / len(trimmed))
    avg_overall = round((avg_min + avg_max) / 2)
    return {
        "count": len(pairs),
        "avg_min": avg_min,
        "avg_max": avg_max,
        "avg_overall": avg_overall,
        "brackets": brackets
    }

def compute_insights_for_rows(rows):
    total_jobs = len(rows)
    if total_jobs == 0:
        return {
            "total_jobs": 0,
            "salary": {
                "disclosed_count": 0,
                "disclosed_pct": 0,
                "avg_min": 0,
                "avg_max": 0,
                "avg_overall": 0,
                "brackets": {k: 0 for k in ["< 10k", "10k - 14k", "14k - 18k", "18k - 22k", "> 22k"]},
                "b2b": compute_salary_stats([]),
                "uop": compute_salary_stats([])
            },
            "portals": {},
            "locations": {
                "remote_count": 0,
                "remote_pct": 0,
                "tricity_count": 0,
                "tricity_pct": 0,
                "top_cities": []
            },
            "pipeline": {
                "status_breakdown": {},
                "funnel": {},
                "funnel_conversion": {},
                "portal_effectiveness": [],
                "applied_total": 0
            },
            "skills": []
        }

    salary_pairs = []
    b2b_salaries = []
    uop_salaries = []
    disclosed_count = 0

    portals = {}
    portal_stats = {}
    remote_count = 0
    tricity_count = 0
    other_locations = {}

    pipeline_counts = {
        "To Apply": 0,
        "Applied": 0,
        "Recruiter Screen": 0,
        "Tech Interview": 0,
        "Offer": 0,
        "Rejected": 0,
        "Ghosted": 0
    }
    status_counts = {
        "NEW": 0,
        "APPLIED": 0,
        "IGNORED": 0
    }

    skills_keywords = {
        "Manual / QA": ["manual", "tester", "qa", "quality assurance"],
        "API / Postman": ["api", "postman", "rest", "soap"],
        "SQL / DB": ["sql", "database", "baza"],
        "Mobile": ["mobile", "ios", "android", "mobilny"],
        "Web / Frontend": ["web", "frontend", "front-end"],
        "Automated / SDET": ["automat", "automation", "sdet", "cypress", "playwright", "selenium"]
    }
    skill_matches = {k: 0 for k in skills_keywords}

    for r in rows:
        title = (r['title'] or '').lower()
        city = (r['city'] or '').lower()
        source = r['source'] or 'Unknown'
        pay = r['pay'] or ''
        status = r['status'] or 'NEW'
        stage = r['stage'] or 'Applied'
        contract_type = r['contract_type'] or ''
        tech_stack_str = (r['tech_stack'] or '').lower()

        status_counts[status] = status_counts.get(status, 0) + 1
        if status == 'APPLIED':
            pipeline_counts[stage] = pipeline_counts.get(stage, 0) + 1

        portals[source] = portals.get(source, 0) + 1
        if source not in portal_stats:
            portal_stats[source] = {"source": source, "total": 0, "accepted": 0, "applied_plus": 0, "interview_plus": 0, "offers": 0}
        portal_stats[source]["total"] += 1
        if status == 'APPLIED':
            portal_stats[source]["accepted"] += 1
            if stage in ("Applied", "Recruiter Screen", "Tech Interview", "Offer", "Rejected", "Ghosted"):
                portal_stats[source]["applied_plus"] += 1
            if stage in ("Recruiter Screen", "Tech Interview", "Offer"):
                portal_stats[source]["interview_plus"] += 1
            if stage == "Offer":
                portal_stats[source]["offers"] += 1

        is_remote = 'remote' in city or 'zdaln' in city or 'remote' in title or 'zdaln' in title
        if is_remote:
            remote_count += 1
        is_tri = any(c in city for c in ['gdańsk', 'gdansk', 'gdynia', 'sopot', 'trójmiasto', 'trojmiasto'])
        if is_tri:
            tricity_count += 1
        if not is_remote and city:
            main_city = city.split(',')[0].strip().title()
            other_locations[main_city] = other_locations.get(main_city, 0) + 1

        b2b_s, uop_s = extract_contract_salaries(pay, contract_type)
        if b2b_s:
            b2b_salaries.append(b2b_s)
        if uop_s:
            uop_salaries.append(uop_s)
        if b2b_s or uop_s:
            disclosed_count += 1
            salary_pairs.append(b2b_s or uop_s)

        combined_skill_text = f"{title} {tech_stack_str}"
        for skill_name, kws in skills_keywords.items():
            if any(kw in combined_skill_text for kw in kws):
                skill_matches[skill_name] += 1

    all_stats = compute_salary_stats(salary_pairs)
    b2b_stats = compute_salary_stats(b2b_salaries)
    uop_stats = compute_salary_stats(uop_salaries)

    # Compute cumulative Recruitment Funnel conversion
    total_accepted = status_counts.get("APPLIED", 0)
    sent_applications = (
        pipeline_counts.get("Applied", 0)
        + pipeline_counts.get("Recruiter Screen", 0)
        + pipeline_counts.get("Tech Interview", 0)
        + pipeline_counts.get("Offer", 0)
        + pipeline_counts.get("Rejected", 0)
        + pipeline_counts.get("Ghosted", 0)
    )
    reached_screening = (
        pipeline_counts.get("Recruiter Screen", 0)
        + pipeline_counts.get("Tech Interview", 0)
        + pipeline_counts.get("Offer", 0)
    )
    reached_tech = (
        pipeline_counts.get("Tech Interview", 0)
        + pipeline_counts.get("Offer", 0)
    )
    reached_offer = pipeline_counts.get("Offer", 0)

    funnel_conversion = {
        "accepted_total": total_accepted,
        "sent_applications": sent_applications,
        "reached_screening": reached_screening,
        "reached_tech": reached_tech,
        "reached_offer": reached_offer,
        "rejected": pipeline_counts.get("Rejected", 0),
        "apply_rate_pct": round((sent_applications / total_accepted) * 100, 1) if total_accepted else 0,
        "screening_rate_pct": round((reached_screening / sent_applications) * 100, 1) if sent_applications else 0,
        "tech_rate_pct": round((reached_tech / sent_applications) * 100, 1) if sent_applications else 0,
        "offer_rate_pct": round((reached_offer / sent_applications) * 100, 1) if sent_applications else 0,
    }

    portal_eff_list = []
    for src, st in portal_stats.items():
        tot = st["total"]
        acc = st["accepted"]
        iv = st["interview_plus"]
        portal_eff_list.append({
            **st,
            "accept_rate_pct": round((acc / tot) * 100, 1) if tot else 0,
            "interview_rate_pct": round((iv / acc) * 100, 1) if acc else 0
        })
    portal_eff_list.sort(key=lambda x: (x["accepted"], x["total"]), reverse=True)

    return {
        "total_jobs": total_jobs,
        "salary": {
            "disclosed_count": disclosed_count,
            "disclosed_pct": round((disclosed_count / total_jobs) * 100, 1) if total_jobs else 0,
            "avg_min": all_stats["avg_min"],
            "avg_max": all_stats["avg_max"],
            "avg_overall": all_stats["avg_overall"],
            "brackets": all_stats["brackets"],
            "b2b": b2b_stats,
            "uop": uop_stats
        },
        "portals": portals,
        "locations": {
            "remote_count": remote_count,
            "remote_pct": round((remote_count / total_jobs) * 100, 1) if total_jobs else 0,
            "tricity_count": tricity_count,
            "tricity_pct": round((tricity_count / total_jobs) * 100, 1) if total_jobs else 0,
            "top_cities": sorted(other_locations.items(), key=lambda x: x[1], reverse=True)[:5]
        },
        "pipeline": {
            "status_breakdown": status_counts,
            "funnel": pipeline_counts,
            "funnel_conversion": funnel_conversion,
            "portal_effectiveness": portal_eff_list,
            "applied_total": status_counts.get("APPLIED", 0)
        },
        "skills": sorted(skill_matches.items(), key=lambda x: x[1], reverse=True)
    }

@app.get("/api/insights")
def get_market_insights(scope: Optional[str] = "all"):
    conn = database.get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM jobs")
    all_rows = cursor.fetchall()
    conn.close()

    # Do not use "WRONG" offers in the market comparison
    valid_rows = [r for r in all_rows if (r['status'] or 'NEW') != 'WRONG']
    applied_rows = [r for r in valid_rows if (r['status'] or '') == 'APPLIED']

    all_insights = compute_insights_for_rows(valid_rows)
    applied_insights = compute_insights_for_rows(applied_rows)

    selected_scope = "applied" if (scope or "").lower() == "applied" else "all"
    primary = applied_insights if selected_scope == "applied" else all_insights

    return {
        **primary,
        "scope": selected_scope,
        "scopes": {
            "all": all_insights,
            "applied": applied_insights
        }
    }

@app.get("/api/settings")
def get_settings():
    return database.get_all_settings()

@app.post("/api/settings")
def save_settings(update: SettingsUpdate):
    database.set_setting('auto_scan_enabled', update.auto_scan_enabled)
    database.set_setting('scan_interval_minutes', update.scan_interval_minutes)
    database.set_setting('desktop_notifications', update.desktop_notifications)
    database.set_setting('telegram_notifications', update.telegram_notifications)
    database.set_setting('telegram_token', update.telegram_token)
    database.set_setting('telegram_chat_id', update.telegram_chat_id)
    database.set_setting('linkedin_cookie_li_at', update.linkedin_cookie_li_at)
    if update.match_positive_keywords is not None:
        database.set_setting('match_positive_keywords', update.match_positive_keywords)
    if update.match_negative_keywords is not None:
        database.set_setting('match_negative_keywords', update.match_negative_keywords)
    if update.tax_mode is not None:
        database.set_setting('tax_mode', update.tax_mode)
    if update.zus_mode is not None:
        database.set_setting('zus_mode', update.zus_mode)
    if update.followup_days_threshold is not None:
        database.set_setting('followup_days_threshold', update.followup_days_threshold)
    return {"message": "Settings saved successfully", "settings": database.get_all_settings()}

@app.post("/api/test-notification")
def test_notification(req: TestNotificationRequest):
    if req.channel == 'desktop':
        ok, msg = notifier.send_desktop_notification(
            "🎯 Test Notification",
            "Job Hunter QA: Desktop notifications are working properly!"
        )
        return {"success": ok, "message": msg}
    elif req.channel == 'telegram':
        ok, msg = notifier.send_telegram_test_message(req.token, req.chat_id)
        return {"success": ok, "message": msg}
    else:
        raise HTTPException(status_code=400, detail="Unknown notification channel")

@app.get("/api/scraper/status")
def get_scraper_status():
    import scraper
    return getattr(scraper, "SCRAPER_STATE", {})

@app.post("/api/admin/clean-duplicates")
def clean_database_duplicates_route():
    res = database.clean_database_duplicates()
    return {
        "message": f"Successfully cleaned {res.get('deleted_count', 0)} duplicate offers across {res.get('clusters_found', 0)} clusters.",
        "details": res
    }

@app.post("/api/refresh")
async def refresh_jobs(portal: str = 'ALL', deep: bool = False):
    import scraper
    
    # Run scraping orchestration in a background thread so live status polling works smoothly
    scrape_result = await asyncio.to_thread(scraper.run_scraper, portal, deep)
    if isinstance(scrape_result, dict):
        new_jobs = scrape_result.get("jobs", [])
        metrics = scrape_result.get("metrics", {})
    else:
        new_jobs = scrape_result
        metrics = {}
    
    conn = database.get_db()
    cursor = conn.cursor()
    
    # Build lookup of existing jobs in database for fast cross-portal deduplication
    cursor.execute("SELECT title, company, url FROM jobs")
    existing_urls = set()
    existing_comp_titles = set()
    for r in cursor.fetchall():
        cu = parsers.clean_url(r['url'])
        if cu:
            existing_urls.add(cu)
        nc = parsers.normalize_company(r['company'] or '')
        nt = parsers.normalize_title(r['title'] or '')
        if nc and nt and not parsers.is_generic_company(nc):
            existing_comp_titles.add((nc, nt))

    added = 0
    db_duplicates = 0
    added_jobs = []
    for job in new_jobs:
        raw_url = job.get('url', '')
        cu = parsers.clean_url(raw_url)
        nc = parsers.normalize_company(job.get('company', ''))
        nt = parsers.normalize_title(job.get('title', ''))

        # Check duplicate against existing DB and already processed jobs
        if cu in existing_urls or (nc and nt and not parsers.is_generic_company(nc) and (nc, nt) in existing_comp_titles):
            db_duplicates += 1
            continue

        if cu:
            existing_urls.add(cu)
        if nc and nt and not parsers.is_generic_company(nc):
            existing_comp_titles.add((nc, nt))

        job_url = cu or raw_url
        try:
            contract_type = job.get('contract_type') or database.infer_contract_type(job['title'], job_url, job['source'], job.get('pay', ''))
            pub_date = job.get('published_at') or datetime.now().strftime('%Y-%m-%d')
            raw_portal_skills = [s.strip() for s in (job.get('tech_stack') or '').split(',') if s.strip()]
            stack_tags = ", ".join(parsers.extract_tech_stack(f"{job['title']} {job_url.replace('-', ' ')}", max_tags=9, portal_skills=raw_portal_skills))
            cursor.execute(
                "INSERT INTO jobs (title, company, url, source, city, pay, published_at, status, contract_type, tech_stack, first_seen_at, repost_count) VALUES (?, ?, ?, ?, ?, ?, ?, 'NEW', ?, ?, ?, 1)",
                (job['title'], job.get('company', ''), job_url, job['source'], job.get('city', ''), job.get('pay', ''), pub_date, contract_type, stack_tags, pub_date[:10])
            )
            added += 1
            added_jobs.append(job)
        except sqlite3.IntegrityError:
            db_duplicates += 1
            
    conn.commit()
    conn.close()
    
    if added_jobs:
        notifier.notify_new_jobs(added_jobs)
        
    y_duplicates = metrics.get("duplicates", 0) + db_duplicates
    z_automation = metrics.get("automation_rejected", 0)
    other_rejected = metrics.get("other_rejected", 0)
    total_rejected = z_automation + other_rejected
    total_scanned = metrics.get("scanned", 0)
    if total_scanned == 0:
        total_scanned = added + y_duplicates + total_rejected

    message = f"Found {total_scanned} offers, rejected {total_rejected} of them, {added} were added to NEW."
    
    now_iso = datetime.now(timezone.utc).isoformat()
    database.set_setting('last_scan_time', now_iso)
    
    return {
        "message": message,
        "last_scan_time": now_iso,
        "summary": {
            "total_found": total_scanned,
            "total_rejected": total_rejected,
            "automation_rejected": z_automation,
            "other_rejected": other_rejected,
            "duplicates": y_duplicates,
            "added": added
        }
    }

# Mount static files
app.mount("/static", StaticFiles(directory="static"), name="static")

@app.get("/")
def read_root():
    return FileResponse("static/index.html")

if __name__ == "__main__":
    import uvicorn
    # reload=False is required to prevent the server from restarting when scraper.log or jobs.db are written to.
    uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=False)
