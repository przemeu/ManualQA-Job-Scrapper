import sqlite3
import os
from typing import Optional, Dict, Any, List

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, 'jobs.db')

def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            url TEXT UNIQUE NOT NULL,
            source TEXT,
            city TEXT DEFAULT '',
            pay TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            status TEXT DEFAULT 'NEW',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Migrate: add city, pay, and published_at columns if they don't exist yet
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN city TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN pay TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN published_at TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN stage TEXT DEFAULT 'To Apply'")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN notes TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN salary_asked TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN interview_date TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN company TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN is_manual INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN contract_type TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass  # column already exists
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN tech_stack TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN description_snapshot TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN stage_updated_at TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN repost_count INTEGER DEFAULT 1")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE jobs ADD COLUMN first_seen_at TEXT DEFAULT ''")
    except sqlite3.OperationalError:
        pass

    # Create job_activity_log table for Recruitment Timeline
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS job_activity_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            old_value TEXT DEFAULT '',
            new_value TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_activity_job_id ON job_activity_log(job_id)")

    # Create recruiter_posts table for LinkedIn Recruiter Feed Posts (urn:li:activity:...)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS recruiter_posts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            activity_urn TEXT UNIQUE NOT NULL,
            url TEXT NOT NULL,
            author_name TEXT DEFAULT '',
            author_headline TEXT DEFAULT '',
            company_inferred TEXT DEFAULT '',
            post_text TEXT DEFAULT '',
            extracted_role TEXT DEFAULT '',
            city TEXT DEFAULT 'Remote',
            pay TEXT DEFAULT 'Not given',
            contract_type TEXT DEFAULT 'B2B / UoP',
            tech_stack TEXT DEFAULT '',
            external_job_url TEXT DEFAULT '',
            published_at TEXT DEFAULT '',
            status TEXT DEFAULT 'NEW',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_recruiter_posts_status ON recruiter_posts(status)")

    # Create settings table
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    # Default settings
    defaults = {
        'auto_scan_enabled': 'false',
        'scan_interval_minutes': '60',
        'desktop_notifications': 'true',
        'telegram_notifications': 'false',
        'telegram_token': '',
        'telegram_chat_id': '',
        'last_scan_time': '',
        'linkedin_cookie_li_at': '',
        'match_positive_keywords': 'Manual, API, Postman, SQL, REST API, Jira, ISTQB, Web',
        'match_negative_keywords': 'German, Niemiecki, Francuski, French, 6+ years, Security Clearance',
        'tax_mode': 'ryczalt_12',
        'zus_mode': 'maly_zus',
        'followup_days_threshold': '7'
    }
    for k, v in defaults.items():
        cursor.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (k, v))
        
    conn.commit()
    conn.close()
    
    # Automatically backfill company, clean pay, and contract types for legacy records
    backfill_empty_companies()
    backfill_clean_pay()
    backfill_contract_types()
    backfill_normalize_dates()
    backfill_tech_stack_and_timeline()
    auto_ghost_stale_jobs()

def infer_contract_type(title="", url="", source="", pay="", full_text=""):
    import re
    combined = f"{title} {url} {pay} {full_text}".lower()
    
    has_b2b = bool(re.search(r'(?i)\b(b2b|kontrakt|faktura|faktur[eę]|vat)\b', combined))
    has_uop = bool(re.search(r'(?i)\b(uop|umow[ae]\s*o\s*prac[eę]|o\s*prac[eę]|permanent|etat|employment)\b', combined))
    
    pay_lower = pay.lower()
    if '/ h' in pay_lower or '/h' in pay_lower or '/ d' in pay_lower or '/d' in pay_lower:
        has_b2b = True
        
    if has_b2b and has_uop:
        return 'B2B / UoP'
    elif has_b2b:
        return 'B2B'
    elif has_uop:
        return 'UoP'
        
    if source == 'Pracuj':
        return 'UoP'
    elif source in ['JJIT', 'NFJ', 'Solid', 'Bulldog', 'QABoard']:
        if pay and any(k in pay_lower for k in ['/ h', '/ d', 'eur']):
            return 'B2B'
        return 'B2B / UoP'
    elif source == 'LinkedIn':
        return 'B2B / UoP'
        
    return 'B2B / UoP'

def backfill_contract_types():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, title, url, source, pay, contract_type FROM jobs WHERE contract_type IS NULL OR contract_type = ''")
    rows = cursor.fetchall()
    updated = 0
    for r in rows:
        ctype = infer_contract_type(title=r['title'] or '', url=r['url'] or '', source=r['source'] or '', pay=r['pay'] or '')
        if ctype:
            cursor.execute("UPDATE jobs SET contract_type = ? WHERE id = ?", (ctype, r['id']))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def backfill_clean_pay():
    import parsers
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, pay FROM jobs WHERE pay IS NOT NULL AND pay != ''")
    rows = cursor.fetchall()
    updated = 0
    for r in rows:
        old_pay = r['pay']
        cleaned = parsers.clean_pay(old_pay)
        if cleaned != old_pay:
            cursor.execute("UPDATE jobs SET pay = ? WHERE id = ?", (cleaned, r['id']))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def backfill_normalize_dates():
    import parsers
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, published_at FROM jobs WHERE published_at IS NOT NULL AND published_at != ''")
    rows = cursor.fetchall()
    updated = 0
    for r in rows:
        old_d = r['published_at']
        cleaned = parsers.normalize_date(old_d)
        if cleaned != old_d:
            cursor.execute("UPDATE jobs SET published_at = ? WHERE id = ?", (cleaned, r['id']))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def infer_company_from_job(row):
    jid = row['id']
    title = row['title'] or ''
    url = row['url'] or ''
    source = row['source'] or ''
    import re
    
    # 1. LinkedIn: ...-at-(company)-(digits)
    if 'linkedin.com' in url or source == 'LinkedIn':
        m = re.search(r'-at-([a-zA-Z0-9-]+?)-\d+$', url)
        if m:
            c = m.group(1).replace('-', ' ')
            return re.sub(r'\b(sp\s*z\s*o\s*o|sp\s*k|sa|inc|llc|gmbh)\b', '', c, flags=re.I).strip().title()
            
    # 2. JJIT: /job-offer/(company)-(title-tokens)...
    if 'justjoin.it' in url or source == 'JJIT':
        slug = url.split('/job-offer/')[-1].split('?')[0].rstrip('/')
        slug = re.sub(r'-[0-9a-f]{8,}$', '', slug)
        m = re.split(r'-(?:senior|junior|mid|regular|lead|qa|tester|manual|quality|test|software|application)', slug, maxsplit=1, flags=re.I)
        if m and m[0]:
            c = m[0]
            c = re.sub(r'\bp-p\b', 'P&P', c, flags=re.I)
            c = c.replace('-', ' ')
            return re.sub(r'\b(sp\s*z\s*o\s*o|sp\s*k|sa|inc|llc|gmbh)\b', '', c, flags=re.I).strip().title()
            
    # 3. NFJ: /job/(title)-(company)-(city)
    if 'nofluffjobs.com' in url or source == 'NFJ':
        slug = url.split('/job/')[-1].split('?')[0].rstrip('/')
        slug = re.sub(r'-\d+$', '', slug)
        slug = re.sub(r'-(?:remote|gdansk|warszawa|krakow|katowice|wroclaw|poznan|lodz|trojmiasto|gliwice|szczecin|bydgoszcz|lublin)$', '', slug, flags=re.I)
        tokens = slug.split('-')
        title_words = set(re.findall(r'\w+', title.lower()))
        comp_tokens = [t for t in tokens if t.lower() not in title_words and t.lower() not in ['k', 'm', 'f', 'x', 'senior', 'junior', 'lead', 'specjalista', 'inzynier']]
        if comp_tokens:
            c = ' '.join(comp_tokens)
            c = re.sub(r'\bpl$', '.pl', c, flags=re.I)
            c = re.sub(r'\bcom$', '.com', c, flags=re.I)
            c = re.sub(r'\bio$', '.io', c, flags=re.I)
            return re.sub(r'\b(sp\s*z\s*o\s*o|sp\s*k|sa|inc|llc|gmbh)\b', '', c, flags=re.I).strip().title()

    # 4. Solid: /offer/(id)/(company)-(title)
    if 'solid.jobs' in url or source == 'Solid':
        m = re.search(r'/offer/\d+/([^/]+)', url)
        if m:
            slug = m.group(1)
            parts = re.split(r'-(?:tester|qa|quality|manual)', slug, maxsplit=1, flags=re.I)
            if parts and parts[0]:
                return parts[0].replace('-', ' ').title()

    # 5. Bulldog: /jobs/(id)-(title)-(company)
    if 'bulldogjob.pl' in url or source == 'Bulldog':
        m = re.search(r'/jobs/\d+-(.*)', url)
        if m:
            slug = m.group(1)
            parts = slug.split('-')
            return (parts[-1] if len(parts) > 1 else parts[0]).replace('-', ' ').title()

    # 6. RocketJobs: /oferta-pracy/(company)-(title)...
    if 'rocketjobs.pl' in url or source == 'RocketJobs':
        slug = url.split('/oferta-pracy/')[-1].split('?')[0].rstrip('/')
        parts = slug.split('-')
        if parts:
            return parts[0].replace('-', ' ').title()

    if 'qaboard.pl' in url or source == 'QABoard':
        return "Quality Island"

    if source == 'Pracuj':
        return "Pracuj.pl Partner"
        
    return "Unknown Company"

def backfill_empty_companies():
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, title, url, source, company FROM jobs WHERE company IS NULL OR company = '' OR company = 'Just Join IT'")
    rows = cursor.fetchall()
    updated = 0
    for r in rows:
        comp = infer_company_from_job(r)
        if comp and comp != "Just Join IT":
            cursor.execute("UPDATE jobs SET company = ? WHERE id = ?", (comp, r['id']))
            updated += 1
    conn.commit()
    conn.close()
    return updated

def get_setting(key: str, default: str = "") -> str:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT value FROM settings WHERE key = ?", (key,))
    row = cursor.fetchone()
    conn.close()
    return row['value'] if row else default

def set_setting(key: str, value: str):
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))
    conn.commit()
    conn.close()

def get_all_settings() -> dict:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT key, value FROM settings")
    rows = cursor.fetchall()
    conn.close()
    return {row['key']: row['value'] for row in rows}

def log_job_activity(job_id: int, event_type: str, old_value: str = "", new_value: str = "", conn=None):
    close_at_end = False
    if conn is None:
        conn = get_db()
        close_at_end = True
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO job_activity_log (job_id, event_type, old_value, new_value) VALUES (?, ?, ?, ?)",
        (job_id, event_type, str(old_value or ''), str(new_value or ''))
    )
    if close_at_end:
        conn.commit()
        conn.close()

def get_job_activity_log(job_id: int) -> List[Dict[str, Any]]:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, job_id, event_type, old_value, new_value, created_at FROM job_activity_log WHERE job_id = ? ORDER BY created_at ASC, id ASC",
        (job_id,)
    )
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows

def backfill_tech_stack_and_timeline():
    import parsers
    from datetime import datetime
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT id, title, url, notes, description_snapshot, tech_stack, status, stage, published_at, created_at, stage_updated_at, first_seen_at, repost_count FROM jobs")
    rows = cursor.fetchall()
    now_str = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    for r in rows:
        updates = []
        params = []
        if not (r['tech_stack'] or '').strip():
            combined = f"{r['title'] or ''} {(r['url'] or '').replace('-', ' ')} {r['notes'] or ''} {r['description_snapshot'] or ''}"
            tags = parsers.extract_tech_stack(combined, max_tags=9)
            if tags:
                updates.append("tech_stack = ?")
                params.append(", ".join(tags))
        if not (r['first_seen_at'] or '').strip():
            first_seen = (r['published_at'] or '').strip() or (r['created_at'] or '')[:10] or now_str[:10]
            updates.append("first_seen_at = ?")
            params.append(first_seen)
        if not (r['stage_updated_at'] or '').strip():
            if (r['stage'] or 'Applied') in ('Recruiter Screen', 'Tech Interview', 'Offer'):
                base_ts = now_str
            else:
                base_ts = (r['created_at'] or '').strip() or (f"{r['published_at']} 12:00:00" if (r['published_at'] or '').strip() else now_str)
            updates.append("stage_updated_at = ?")
            params.append(base_ts)
        elif (r['stage'] or '') in ('Recruiter Screen', 'Tech Interview', 'Offer') and (r['stage_updated_at'] or '').strip() == (r['created_at'] or '').strip():
            # Fix legacy interview-stage records whose stage_updated_at was backfilled to initial scrape created_at
            updates.append("stage_updated_at = ?")
            params.append(now_str)
            cursor.execute(
                "UPDATE job_activity_log SET created_at = ? WHERE job_id = ? AND event_type = 'STAGE_CHANGE' AND new_value = ?",
                (now_str, r['id'], r['stage'])
            )
        if r['repost_count'] is None or r['repost_count'] < 1:
            updates.append("repost_count = 1")

        if updates:
            params.append(r['id'])
            cursor.execute(f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?", tuple(params))

        # Seed initial activity log for ACCEPTED/APPLIED jobs if empty
        if r['status'] in ('APPLIED', 'ACCEPTED'):
            cursor.execute("SELECT COUNT(*) as cnt FROM job_activity_log WHERE job_id = ?", (r['id'],))
            cnt = cursor.fetchone()['cnt']
            if cnt == 0:
                seed_ts = (r['created_at'] or '').strip() or now_str
                st = r['stage'] or 'Applied'
                cursor.execute(
                    "INSERT INTO job_activity_log (job_id, event_type, old_value, new_value, created_at) VALUES (?, 'STATUS_CHANGE', 'NEW', 'ACCEPTED', ?)",
                    (r['id'], seed_ts)
                )
                if st and st != 'To Apply':
                    st_ts = now_str if st in ('Recruiter Screen', 'Tech Interview', 'Offer') else seed_ts
                    cursor.execute(
                        "INSERT INTO job_activity_log (job_id, event_type, old_value, new_value, created_at) VALUES (?, 'STAGE_CHANGE', 'To Apply', ?, ?)",
                        (r['id'], st, st_ts)
                    )
    conn.commit()
    conn.close()

def auto_ghost_stale_jobs(ghost_after_days: int = 50) -> int:
    """
    Automatically moves ACCEPTED/APPLIED jobs that are still in 'Applied'
    with follow-up / stagnation > ghost_after_days (default 50 days) to stage 'Ghosted'.
    Excludes 'To Apply' (offers saved to pipeline but not applied to yet).
    """
    from datetime import datetime
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute(
        "SELECT id, stage, stage_updated_at, created_at, published_at FROM jobs WHERE status IN ('APPLIED', 'ACCEPTED') AND COALESCE(stage, 'Applied') IN ('Applied', '')"
    )
    rows = cursor.fetchall()
    now_dt = datetime.utcnow()
    now_str = now_dt.strftime('%Y-%m-%d %H:%M:%S')
    ghosted_count = 0

    for r in rows:
        stage_ts = (r['stage_updated_at'] or r['created_at'] or r['published_at'] or '').strip()
        if not stage_ts:
            continue
        days_in_stage = 0
        try:
            clean_ts = stage_ts[:19].replace('T', ' ')
            fmt = '%Y-%m-%d %H:%M:%S' if len(clean_ts) > 10 else '%Y-%m-%d'
            st_dt = datetime.strptime(clean_ts, fmt)
            days_in_stage = max(0, (now_dt - st_dt).days)
        except Exception:
            days_in_stage = 0

        if days_in_stage > ghost_after_days:
            old_st = (r['stage'] or 'Applied').strip() or 'Applied'
            cursor.execute("UPDATE jobs SET stage = 'Ghosted' WHERE id = ?", (r['id'],))
            cursor.execute(
                "INSERT INTO job_activity_log (job_id, event_type, old_value, new_value, created_at) VALUES (?, 'STAGE_CHANGE', ?, 'Ghosted', ?)",
                (r['id'], old_st, now_str)
            )
            ghosted_count += 1

    if ghosted_count > 0:
        conn.commit()
    conn.close()
    return ghosted_count

def update_job_pipeline(job_id: int, stage: str = None, notes: str = None, salary_asked: str = None, interview_date: str = None, description_snapshot: str = None, tech_stack: str = None) -> bool:
    from datetime import datetime
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT stage, notes, salary_asked, interview_date FROM jobs WHERE id = ?", (job_id,))
    current = cursor.fetchone()
    if not current:
        conn.close()
        return False
    old_stage = (current['stage'] if current else '') or 'To Apply'
    old_notes = (current['notes'] if current else '') or ''
    old_date = (current['interview_date'] if current else '') or ''

    updates = []
    params = []
    now_str = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')
    stage_ts_updated = False
    if stage is not None:
        updates.append("stage = ?")
        params.append(stage)
        if stage != old_stage:
            updates.append("stage_updated_at = ?")
            params.append(now_str)
            stage_ts_updated = True
            log_job_activity(job_id, 'STAGE_CHANGE', old_stage, stage, conn=conn)
    if notes is not None:
        updates.append("notes = ?")
        params.append(notes)
        if notes.strip() and notes.strip() != old_notes.strip():
            if not stage_ts_updated:
                updates.append("stage_updated_at = ?")
                params.append(now_str)
                stage_ts_updated = True
            log_job_activity(job_id, 'NOTE_UPDATED', '', notes.strip()[:120], conn=conn)
    if salary_asked is not None:
        updates.append("salary_asked = ?")
        params.append(salary_asked)
    if interview_date is not None:
        updates.append("interview_date = ?")
        params.append(interview_date)
        if interview_date.strip() != old_date.strip() and not stage_ts_updated:
            updates.append("stage_updated_at = ?")
            params.append(now_str)
            stage_ts_updated = True
    if description_snapshot is not None:
        updates.append("description_snapshot = ?")
        params.append(description_snapshot)
    if tech_stack is not None:
        updates.append("tech_stack = ?")
        params.append(tech_stack)
        
    if updates:
        params.append(job_id)
        sql = f"UPDATE jobs SET {', '.join(updates)} WHERE id = ?"
        cursor.execute(sql, tuple(params))
        conn.commit()
    conn.close()
    return True

def delete_job(job_id: int) -> bool:
    """Permanently delete a job offer and its activity log from the database."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM job_activity_log WHERE job_id = ?", (job_id,))
    cursor.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    deleted = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return deleted

def find_duplicate_job(title: str, company: str, url: str, conn_or_cursor=None) -> Optional[dict]:
    """
    Check if a job offer already exists in the database.
    Matches by canonical clean_url OR by normalized (company, title) across portals.
    """
    import parsers
    cu = parsers.clean_url(url)
    nc = parsers.normalize_company(company)
    nt = parsers.normalize_title(title)
    
    close_at_end = False
    if conn_or_cursor is None:
        conn = get_db()
        cursor = conn.cursor()
        close_at_end = True
    elif isinstance(conn_or_cursor, sqlite3.Connection):
        conn = conn_or_cursor
        cursor = conn.cursor()
    else:
        cursor = conn_or_cursor
        conn = None

    try:
        # 1. Exact or clean URL match
        if cu:
            cursor.execute("SELECT * FROM jobs WHERE url = ? OR url LIKE ?", (cu, cu + '%'))
            row = cursor.fetchone()
            if row:
                return dict(row)
                
        # 2. Cross-portal (company, title) match
        if nc and nt and not parsers.is_generic_company(nc):
            cursor.execute("SELECT * FROM jobs")
            for r in cursor.fetchall():
                r_nc = parsers.normalize_company(r['company'] or '')
                r_nt = parsers.normalize_title(r['title'] or '')
                if r_nc == nc and r_nt == nt:
                    return dict(r)
    finally:
        if close_at_end and conn:
            conn.close()
            
    return None

def clean_database_duplicates(conn=None) -> dict:
    """
    Finds duplicate clusters across all portals in jobs.db and removes duplicates.
    Resolution priority:
    1. If any job in the cluster is APPLIED / ACCEPTED, keep that job (the only accepted one).
       If multiple are APPLIED, keep the one with most pipeline progress/earliest applied.
    2. If none are APPLIED, keep the earliest user-evaluated decision (IGNORED or WRONG).
    3. If none are evaluated (all NEW), keep the earliest created record.
    4. Merges rich metadata (specific company, salary, city, notes) into the winner before deleting losers.
    5. Normalizes all remaining URLs to clean canonical URLs.
    """
    import parsers
    from collections import defaultdict
    
    close_at_end = False
    if conn is None:
        conn = get_db()
        close_at_end = True
        
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM jobs ORDER BY id ASC")
    rows = [dict(r) for r in cursor.fetchall()]
    
    if not rows:
        if close_at_end:
            conn.close()
        return {"clusters_found": 0, "deleted_count": 0, "remaining": 0}
        
    parent = {r['id']: r['id'] for r in rows}
    def find(i):
        if parent[i] != i:
            parent[i] = find(parent[i])
        return parent[i]

    def union(i, j):
        ri = find(i)
        rj = find(j)
        if ri != rj:
            parent[ri] = rj

    # 1. Group by clean_url
    url_map = defaultdict(list)
    for r in rows:
        cu = parsers.clean_url(r['url'])
        if cu:
            url_map[cu].append(r['id'])

    for ids in url_map.values():
        for a, b in zip(ids[:-1], ids[1:]):
            union(a, b)

    # 2. Group by normalized (company, title)
    comp_title_map = defaultdict(list)
    for r in rows:
        nc = parsers.normalize_company(r['company'] or '')
        nt = parsers.normalize_title(r['title'] or '')
        if nc and nt and not parsers.is_generic_company(nc):
            comp_title_map[(nc, nt)].append(r['id'])

    for ids in comp_title_map.values():
        for a, b in zip(ids[:-1], ids[1:]):
            union(a, b)

    clusters = defaultdict(list)
    for r in rows:
        clusters[find(r['id'])].append(r)

    dup_clusters = [c for c in clusters.values() if len(c) > 1]
    deleted_ids = []
    cluster_summaries = []
    
    for c in dup_clusters:
        c.sort(key=lambda x: x['id'])
        applied = [x for x in c if x.get('status') in ('APPLIED', 'ACCEPTED')]
        
        if applied:
            winner = sorted(applied, key=lambda x: (
                bool((x.get('notes') or '').strip() or (x.get('interview_date') or '').strip() or (x.get('stage') and x.get('stage') not in ('To Apply', 'Applied'))),
                -x['id']
            ), reverse=True)[0]
        else:
            evaluated = [x for x in c if x.get('status') in ('IGNORED', 'WRONG')]
            if evaluated:
                winner = evaluated[0]
            else:
                winner = c[0]

        losers = [x for x in c if x['id'] != winner['id']]
        loser_ids = [x['id'] for x in losers]
        deleted_ids.extend(loser_ids)
        
        # Merge useful metadata from losers to winner
        updated_fields = {}
        winner_nc = parsers.normalize_company(winner.get('company') or '')
        if parsers.is_generic_company(winner_nc):
            better_comp = next((x['company'] for x in c if not parsers.is_generic_company(parsers.normalize_company(x.get('company') or ''))), None)
            if better_comp:
                updated_fields['company'] = better_comp
                winner['company'] = better_comp
        elif '.' in ''.join(x.get('company', '') for x in c) and '.' not in winner.get('company', ''):
            cleaner_comp = next((x['company'] for x in c if '.' in x.get('company', '')), None)
            if cleaner_comp:
                updated_fields['company'] = cleaner_comp
                winner['company'] = cleaner_comp

        if (not winner.get('pay') or winner.get('pay') == 'Not given') and any(x.get('pay') and x.get('pay') != 'Not given' for x in c):
            better_pay = next(x['pay'] for x in c if x.get('pay') and x.get('pay') != 'Not given')
            updated_fields['pay'] = better_pay
            winner['pay'] = better_pay

        if (not winner.get('city') or winner.get('city') == 'Remote') and any(x.get('city') and 'remote' not in x.get('city').lower() for x in c):
            better_city = next(x['city'] for x in c if x.get('city') and 'remote' not in x.get('city').lower())
            updated_fields['city'] = better_city
            winner['city'] = better_city
        elif winner.get('city') == 'Remote' and any('/' in x.get('city', '') for x in c):
            better_city = next(x['city'] for x in c if '/' in x.get('city', ''))
            updated_fields['city'] = better_city
            winner['city'] = better_city

        # Merge notes if any
        loser_notes = [x['notes'].strip() for x in c if x['id'] != winner['id'] and (x.get('notes') or '').strip()]
        if loser_notes:
            winner_note = (winner.get('notes') or '').strip()
            all_notes = ([winner_note] if winner_note else []) + [n for n in loser_notes if n != winner_note]
            combined_notes = "\n".join(all_notes)
            if combined_notes != winner_note:
                updated_fields['notes'] = combined_notes
                winner['notes'] = combined_notes

        # Merge snapshot, salary_asked, interview_date, tech_stack if missing on winner
        for field in ('description_snapshot', 'salary_asked', 'interview_date', 'tech_stack'):
            if not (winner.get(field) or '').strip():
                better_val = next((x[field].strip() for x in c if x['id'] != winner['id'] and (x.get(field) or '').strip()), None)
                if better_val:
                    updated_fields[field] = better_val
                    winner[field] = better_val

        # Canonical clean URL
        winner_clean_url = parsers.clean_url(winner.get('url') or '')
        if winner_clean_url and winner_clean_url != winner.get('url'):
            updated_fields['url'] = winner_clean_url
            winner['url'] = winner_clean_url

        # Reassign timeline activity logs from losers to winner and delete losers first
        # (deleting losers before updating winner avoids UNIQUE(url) collision if a loser had winner_clean_url)
        placeholders = ','.join(['?'] * len(loser_ids))
        cursor.execute(
            f"UPDATE job_activity_log SET job_id = ? WHERE job_id IN ({placeholders})",
            [winner['id']] + loser_ids
        )
        cursor.execute(f"DELETE FROM jobs WHERE id IN ({placeholders})", loser_ids)

        if updated_fields:
            set_clause = ", ".join([f"{k} = ?" for k in updated_fields.keys()])
            try:
                cursor.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", list(updated_fields.values()) + [winner['id']])
            except sqlite3.IntegrityError:
                updated_fields.pop('url', None)
                if updated_fields:
                    set_clause = ", ".join([f"{k} = ?" for k in updated_fields.keys()])
                    cursor.execute(f"UPDATE jobs SET {set_clause} WHERE id = ?", list(updated_fields.values()) + [winner['id']])
        
        cluster_summaries.append({
            "winner_id": winner['id'],
            "winner_title": winner['title'],
            "winner_company": winner['company'],
            "winner_status": winner['status'],
            "deleted_ids": loser_ids
        })

    # Ensure all remaining URLs are canonical clean URLs without ever deleting APPLIED/ACCEPTED jobs
    cursor.execute("SELECT id, url, status FROM jobs")
    for r in cursor.fetchall():
        cu = parsers.clean_url(r['url'])
        if cu and cu != r['url']:
            try:
                cursor.execute("UPDATE jobs SET url = ? WHERE id = ?", (cu, r['id']))
            except sqlite3.IntegrityError:
                if r['status'] not in ('APPLIED', 'ACCEPTED'):
                    cursor.execute("SELECT id FROM jobs WHERE url = ?", (cu,))
                    target = cursor.fetchone()
                    if target:
                        cursor.execute("UPDATE job_activity_log SET job_id = ? WHERE job_id = ?", (target['id'], r['id']))
                    cursor.execute("DELETE FROM job_activity_log WHERE job_id = ?", (r['id'],))
                    cursor.execute("DELETE FROM jobs WHERE id = ?", (r['id'],))
                    deleted_ids.append(r['id'])

    # Clean up any orphaned activity log entries
    cursor.execute("DELETE FROM job_activity_log WHERE job_id NOT IN (SELECT id FROM jobs)")

    conn.commit()
    if close_at_end:
        conn.close()

    return {
        "total_before": len(rows),
        "clusters_found": len(dup_clusters),
        "deleted_count": len(deleted_ids),
        "remaining": len(rows) - len(deleted_ids),
        "clusters": cluster_summaries
    }


def insert_recruiter_posts(posts: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], int]:
    """Inserts newly discovered LinkedIn recruiter posts into recruiter_posts table."""
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT activity_urn FROM recruiter_posts")
    existing_urns = {r['activity_urn'] for r in cursor.fetchall() if r['activity_urn']}

    added = []
    duplicates = 0
    for p in posts:
        urn = (p.get('activity_urn') or '').strip()
        if not urn:
            continue
        if urn in existing_urns:
            duplicates += 1
            continue
        existing_urns.add(urn)
        try:
            cursor.execute(
                """
                INSERT INTO recruiter_posts (
                    activity_urn, url, author_name, author_headline, company_inferred,
                    post_text, extracted_role, city, pay, contract_type,
                    tech_stack, external_job_url, published_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'NEW')
                """,
                (
                    urn,
                    p.get('url', ''),
                    p.get('author_name', ''),
                    p.get('author_headline', ''),
                    p.get('company_inferred', ''),
                    p.get('post_text', ''),
                    p.get('extracted_role', 'Manual QA / Tester'),
                    p.get('city', 'Remote'),
                    p.get('pay', 'Not given'),
                    p.get('contract_type', 'B2B / UoP'),
                    p.get('tech_stack', ''),
                    p.get('external_job_url', ''),
                    p.get('published_at', '')
                )
            )
            p_copy = dict(p)
            p_copy['id'] = cursor.lastrowid
            added.append(p_copy)
        except sqlite3.IntegrityError:
            duplicates += 1

    conn.commit()
    conn.close()
    return added, duplicates


def get_recruiter_posts(status: str = 'ALL_ACTIVE') -> List[Dict[str, Any]]:
    conn = get_db()
    cursor = conn.cursor()
    st_upper = (status or 'ALL_ACTIVE').upper()
    if st_upper == 'ALL':
        cursor.execute("SELECT * FROM recruiter_posts ORDER BY COALESCE(NULLIF(published_at, ''), created_at) DESC, id DESC")
    elif st_upper in ('NEW', 'SAVED', 'DISMISSED', 'PROMOTED'):
        cursor.execute("SELECT * FROM recruiter_posts WHERE status = ? ORDER BY COALESCE(NULLIF(published_at, ''), created_at) DESC, id DESC", (st_upper,))
    else:
        cursor.execute("SELECT * FROM recruiter_posts WHERE status NOT IN ('DISMISSED', 'PROMOTED') ORDER BY COALESCE(NULLIF(published_at, ''), created_at) DESC, id DESC")
    rows = [dict(r) for r in cursor.fetchall()]
    conn.close()
    return rows


def get_recruiter_post_by_id(post_id: int) -> Optional[Dict[str, Any]]:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM recruiter_posts WHERE id = ?", (post_id,))
    row = cursor.fetchone()
    conn.close()
    return dict(row) if row else None


def update_recruiter_post_status(post_id: int, new_status: str) -> bool:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("UPDATE recruiter_posts SET status = ? WHERE id = ?", (new_status.upper(), post_id))
    ok = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return ok


def delete_recruiter_post(post_id: int) -> bool:
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute("DELETE FROM recruiter_posts WHERE id = ?", (post_id,))
    ok = cursor.rowcount > 0
    conn.commit()
    conn.close()
    return ok


if __name__ == '__main__':
    init_db()
    print("Database initialized.")

