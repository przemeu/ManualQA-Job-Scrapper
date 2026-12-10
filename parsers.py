import re
import json
import html
from urllib.parse import urlparse, urlunparse, parse_qsl, urlencode
from bs4 import BeautifulSoup
from typing import List, Dict, Optional, Any

# --- Regex Patterns ---
AUTOMATION_TOOLS_REGEX = re.compile(r'(?i)\b(selenium|cypress|playwright|appium|restassured|puppeteer|robot\s*framework|pytest)\b')
POMERANIA_REGEX = re.compile(
    r'(?i)(?<!kujawsko-)(?<!kujawsko -)(?<!zachodnio-)(?<!zachodnio -)\b('
    r'pomorsk\w*|pomerania\w*|tr[óo]jmiasto|tricity|gda[ńn]sk|gdynia|sopot|rumia|reda|'
    r'wejherow\w*|tczew\w*|s[łl]upsk\w*|starogard\w*|malbork\w*|kwidzyn\w*|l[ęe]bork\w*|pruszcz\s*gda[ńn]sk\w*'
    r')\b'
)
TRICITY_REGEX = POMERANIA_REGEX
REMOTE_REGEX = re.compile(r'(?i)\b(remote|praca\s*zdalna|100%\s*remote|fully\s*remote|zdalnie)\b')
CONTRACT_REGEX = re.compile(
    r'(?i)\b('
    r'uop|umow[ae]\s*o\s*prac[eę]|b2b|permanent|contract\s*of\s*employment|employment\s*contract|'
    r'full[\s_-]*time|part[\s_-]*time|contractor|contract|kontrakt\w*|pe[łl]ny\s*etat|etat|'
    r'umow\w*\s*zlecen\w*|umow\w*\s*o\s*dzie[łl]o'
    r')\b'
)
SUFFIX_STRIP_REGEX = re.compile(r'(?i)(\s*\(remote\)|\s*\(b2b\)|\s*sp\.\s*z\s*o\.\s*o\.?|\s*inc\.?|\s*llc\.?)')

# Title filters to ensure it's ONLY a manual QA role
TITLE_REQUIRED_REGEX = re.compile(
    r'(?i)\b('
    r'qa|qc|uat|fqa|lqa|'
    r'tester\w*|'
    r'test(?:y|[óo]w|owania|owanie|ach|uj[ąa]c\w*|ing\w*|s)?|'
    r'quality\s*(?:assurance|control|engineer\w*|specialist\w*|analyst\w*|tester\w*)|'
    r'jako[śs]ci\s+(?:oprogramowania|aplikacji|system[óo]w|it)|'
    r'weryfikator\w*\s+(?:oprogramowania|aplikacji|system[óo]w|it|test\w*)'
    r')\b'
)
AUTOMATION_KEYWORDS_REGEX = re.compile(r'(?i)\b(automat\w*|sdet)\b')
AUTOMATION_SKILL_REGEX = re.compile(
    r'(?i)\b('
    r'automat\w*|sdet|'
    r'selenium|cypress|playwright|appium|restassured|puppeteer|robot\s*framework|pytest'
    r')\b'
)

SLUG_AUTOMATION_TOKENS = {
    'automation', 'automated', 'automatyczny', 'automatyczna', 'automatycznych',
    'automatyzujacy', 'automatyzujaca', 'automatyzacji', 'automatyzacja',
    'sdet', 'selenium', 'cypress', 'playwright', 'appium', 'pytest'
}
SLUG_OTHER_REJECT_TOKENS = {
    'programista', 'devops', 'sysadmin',
    'penetration', 'pentester', 'pentest', 'wydajnosci', 'wydajnosciowy',
    'wydajnosc', 'intern', 'internship', 'staz', 'stazysta', 'trener', 'trainer'
}

def should_reject_url_slug(slug: str) -> Optional[str]:
    """
    Fast token-aware URL slug pre-filter.
    Returns 'AUTOMATION' if the slug explicitly denotes an automation/SDET role,
    'OTHER' if it denotes another non-Manual-QA role (intern, devops, pentester, etc.),
    or None if the slug should not be rejected.
    """
    if not slug:
        return None
    slug_low = slug.lower()
    tokens = [t for t in re.split(r'[^a-z0-9]+', slug_low) if t]
    token_set = set(tokens)

    if (
        (token_set & SLUG_AUTOMATION_TOKENS)
        or any(t.startswith('automatyz') for t in tokens)
        or 'engineer-in-test' in slug_low
    ):
        return 'AUTOMATION'

    if (
        (token_set & SLUG_OTHER_REJECT_TOKENS)
        or any(p in slug_low for p in ('release-manager', 'test-manager', 'qa-manager', 'quality-manager', 'project-manager', 'product-manager'))
    ):
        return 'OTHER'

    return None

def is_automation_skill(skill: str) -> bool:
    """Checks if a skill tag or requirement denotes test automation or an automation framework."""
    if not skill:
        return False
    return bool(AUTOMATION_SKILL_REGEX.search(skill))
TITLE_REJECT_REGEX = re.compile(
    r'(?i)\b(automat\w*|'
    r'sdet|engineer\s+in\s+test|developer|programmer|programista|architect\w*|'
    r'python|manager|director|head|pm|project\s*manager|product\s*manager|release\s*manager|product\s*owner|scrum\s*master|'
    r'qa\s*lead|test\s*lead|team\s*lead\w*|tech\s*lead\w*|'
    r'it\s*analyst|business\s*analyst|system\s*analyst|analityk\s*biznesow\w*|analityk\s*systemow\w*|analityk\s*it|'
    r'data\s*engineer|machine\s*learning|'
    r'c#|java|kotlin|golang|rust|c\+\+|embedded|administrator|devops|sysadmin|'
    r'security|penetration|pentest\w*|fullstack|full\s*stack|performance|wydajno[śs]ciow\w*|'
    r'intern|sta[żz]|sta[żz]ysta|praktyk\w*|trener|trainer|szkoleniow\w*|wyk[łl]adowc\w*|'
    r'language\s+tests?|a/b\s*test\w*|pomp\w*|elektryczn\w*|farmac\w*|spawaln\w*|powierzchni|monta[żz]u|laboratoryjn\w*|budowlan\w*|'
    r'dostawc[óo]w|sqe|ndt|konstrukcji|stalow\w*|urz[ąa]dze[ńn]|symulator[óo]w)\b'
)

def is_automation_title(title: str) -> bool:
    """Checks if a title or text explicitly denotes automation or SDET."""
    if not title:
        return False
    return bool(AUTOMATION_TOOLS_REGEX.search(title) or AUTOMATION_KEYWORDS_REGEX.search(title))

def is_title_valid(title: str) -> bool:
    """Ensures the job title is strictly for Manual QA/Testing, rejecting automation and dev roles."""
    if not title: 
        return False
    if not TITLE_REQUIRED_REGEX.search(title): 
        return False
    if TITLE_REJECT_REGEX.search(title): 
        return False
    if AUTOMATION_TOOLS_REGEX.search(title):
        return False
    return True

NON_POMERANIA_CITIES_REGEX = re.compile(
    r'(?i)\b('
    r'warszaw\w*|warsaw|mazowieck\w*|mazovia\w*|'
    r'krak[óo]w\w*|krakow\w*|cracow\w*|ma[łl]opolsk\w*|lesser\s*poland|'
    r'wroc[łl]aw\w*|wroclaw\w*|dolno[śs]l[ąa]sk\w*|lower\s*silesia\w*|'
    r'pozna[ńn]\w*|poznan\w*|wielkopolsk\w*|greater\s*poland|'
    r'katowic\w*|silesia\w*|[śs]l[ąa]sk\w*|gliwic\w*|zabrz\w*|bielsko\w*|cz[eę]stochow\w*|sosnowiec|tychy|bytom|d[ąa]browa\s*g[óo]rnicza|'
    r'[łl][óo]d[źz]\w*|lodz\w*|[łl][óo]dzk\w*|'
    r'szczecin\w*|zachodniopomorsk\w*|west\s*pomerania\w*|'
    r'lublin\w*|lubelsk\w*|'
    r'bia[łl]ystok\w*|podlask\w*|'
    r'rzesz[óo]w\w*|podkarpack\w*|'
    r'bydgoszcz\w*|toru[ńn]\w*|kujawsk\w*|kujawsko-pomorsk\w*|'
    r'kielce\w*|[śs]wi[ęe]tokrzysk\w*|'
    r'radom\w*|'
    r'opole\w*|opolsk\w*|'
    r'olsztyn\w*|warmi[ńn]sk\w*|warmia|'
    r'zielon[aey]\s*g[óo]r\w*|gorz[óo]w\w*|lubusk\w*'
    r')\b'
)

def is_location_valid(is_remote: bool, is_hybrid: bool, location_strings: List[str]) -> bool:
    combined = ' '.join(location_strings)
    is_pomerania = bool(POMERANIA_REGEX.search(combined))
    has_other_city = bool(NON_POMERANIA_CITIES_REGEX.search(combined))
    has_hybrid_kw = bool(re.search(r'(?i)\b(hybrid|hybryd\w*|on-site|onsite|stacjonarn\w*|praca\s+z\s+biura|office-based)\b', combined))
    
    # If hybrid or on-site keywords: only acceptable if located in Pomerania
    if is_hybrid or (has_hybrid_kw and not is_pomerania):
        return is_pomerania
        
    # If remote: make sure it is not secretly an on-site or hybrid in another city
    if is_remote:
        if has_other_city and not is_pomerania:
            if not re.search(r'(?i)\b(100%\s*remote|fully\s*remote|ca[łl]kowicie\s*zdalnie)\b', combined) or has_hybrid_kw:
                return False
        return True
        
    return is_pomerania

# City names we care about, in priority order
CITY_NAMES = ['Gdańsk', 'Gdynia', 'Sopot', 'Rumia', 'Reda', 'Wejherowo', 'Tczew', 'Słupsk', 'Malbork', 'Starogard Gdański', 'Kwidzyn', 'Lębork', 'Pruszcz Gdański']
CITY_REGEX = re.compile(r'(?i)\b(gda[ńn]sk|gdynia|sopot|rumia|reda|wejherow\w*|tczew\w*|s[łl]upsk\w*|starogard\w*|malbork\w*|kwidzyn\w*|l[ęe]bork\w*|pruszcz\s*gda[ńn]sk\w*)\b')

# Pay regex: matches patterns like "10 000 - 15 000 PLN", "do 120 PLN/H", "od 80 zł/h", "8000-12000 zł", etc.
PAY_REGEX = re.compile(
    r'((?:od|do|up\s*to|from)?\s*\d[\d\s]*[\d]\s*[-–—]\s*\d[\d\s]*[\d]\s*(?:PLN|pln|zł|z[lł]|EUR|eur|USD|usd|gross|netto|brutto|net)(?:/\s*[a-zA-Z]+)?)'
    r'|((?:od|do|up\s*to|from)\s+\d[\d\s]*[\d]\s*(?:PLN|pln|zł|z[lł]|EUR|eur|USD|usd)(?:/\s*[a-zA-Z]+)?)'
    r'|(\d[\d\s,.]*\s*(?:PLN|pln|zł|z[lł]|EUR|eur|USD|usd)\s*[-–—]\s*\d[\d\s,.]*\s*(?:PLN|pln|zł|z[lł]|EUR|eur|USD|usd))',
    re.IGNORECASE
)

def extract_city(text: str) -> str:
    """Extract the most specific city name from text, or 'Remote' if remote."""
    if REMOTE_REGEX.search(text):
        # Check if also has a city (hybrid)
        match = CITY_REGEX.search(text)
        if match:
            city_raw = match.group(1).lower()
            for name in CITY_NAMES:
                if name.lower().replace('ń', 'n') == city_raw.replace('ń', 'n'):
                    return f"{name} / Remote"
            return f"{match.group(1).title()} / Remote"
        return "Remote"
    
    match = CITY_REGEX.search(text)
    if match:
        city_raw = match.group(1).lower()
        for name in CITY_NAMES:
            if name.lower().replace('ń', 'n') == city_raw.replace('ń', 'n'):
                return name
        return match.group(1).title()
    return ""

def clean_pay(val: str) -> str:
    if not val or val.strip().lower() in ['not given', 'not disclosed', 'not dislosed', 'brak widełek', 'brak widelek', 'none', '-', '—']:
        return "Not given"

    raw = val.replace('\xa0', ' ').replace('\u202f', ' ').strip()

    # Normalize slash-separated brackets: e.g. "6 900 - 9 100 PLN (UoP) / 9 050 - 11 990 PLN (B2B)" -> pipe
    normalized_raw = re.sub(r'(\b(?:uop|b2b)\b|\))\s*/\s*(?=\d|\b(?:od|do|up\s*to)\b|.*?(?:uop|b2b))', r'\1 | ', raw, flags=re.I)
    
    # Check multi-bracket: e.g. contains ' | ' or multiple brackets
    if ' | ' in normalized_raw and any(k in normalized_raw.lower() for k in ['uop', 'b2b', 'zlecenie', 'dzieło', 'kontrakt']):
        sub_parts = [p.strip() for p in normalized_raw.split(' | ') if p.strip()]
        parts_with_digits = [p for p in sub_parts if re.search(r'\d', p)]
        if len(parts_with_digits) >= 2:
            cleaned_parts = [clean_single_pay(p) for p in parts_with_digits]
            cleaned_parts = [cp for cp in cleaned_parts if cp and cp != "Not given"]
            if cleaned_parts:
                return " | ".join(cleaned_parts)

    return clean_single_pay(normalized_raw)

def clean_single_pay(val: str) -> str:
    if not val or val.strip().lower() in ['not given', 'not disclosed', 'not dislosed', 'brak widełek', 'brak widelek', 'none', '-', '—']:
        return "Not given"

    s = val.replace('\xa0', ' ').replace('\u202f', ' ').strip()

    # Extract contract tag if present e.g. (UoP) or (B2B)
    contract_tag = ""
    tag_m = re.search(r'\((uop|b2b|zlecenie|dzieło)\)', s, re.I)
    if tag_m:
        raw_tag = tag_m.group(1).upper()
        contract_tag = "UoP" if raw_tag == "UOP" else raw_tag
    elif re.search(r'\b(uop)\b', s, re.I):
        contract_tag = "UoP"
    elif re.search(r'\b(b2b)\b', s, re.I):
        contract_tag = "B2B"

    # 1. Strip metadata noise and relative time strings BEFORE extracting numbers/period
    s = re.sub(r'(?i)\b\d+\s+(?:sekund\w*|minut\w*|godzin\w*|godz\w*|dni|dzień|dzien|tygodn\w*|miesiąc\w*|miesiac\w*|mies\w*|lat\w*|rok\w*)\s+temu\b', ' ', s)
    s = re.sub(r'(?i)\b\d+\s+(?:seconds?|mins?|minutes?|hours?|hrs?|days?|weeks?|months?|yrs?|years?)\s+ago\b', ' ', s)
    s = re.sub(r'(?i)\b(?:posted|reposted|published|dodane|dodano|opublikowano|aktywne|przed)\s+\d+.*$', ' ', s)
    s = re.sub(r'(?i)\b(?:be\s+among|first\s+\d+|applicants?|kandydat\w*|aplikuj|easy\s+apply)\b.*$', ' ', s)

    # Clean leaked trailing digits attached to round thousands e.g. "200 000 1", "25 000 20", "130 000 5"
    s = re.sub(r'(\b\d{1,3}(?:\s*\d{3})+)\s+(\d{1,2})\b(?!\s*000)', r'\1', s)

    lower = s.lower()

    # 2. Detect period from text keywords
    period = ''
    if any(k in lower for k in ['godzinow', '/ hour', '/ h', '/h', ' per hour', '/hour', 'hourly']) or re.search(r'\bgodz\b', lower):
        period = '/ h'
    elif any(k in lower for k in ['dziennie', ' per day', '/day', 'daily', ' md', '/md', 'manday', 'man-day', 'm-d']) or re.search(r'\b(dzień|dzien|/ d|/d)\b', lower):
        period = '/ d'
    elif any(k in lower for k in ['rocznie', ' per year', '/year', 'annual', 'annually']) or re.search(r'\b(rok|/ y|/y)\b', lower):
        period = '/ y'
    elif any(k in lower for k in ['miesięcz', 'miesiecz', ' per month', '/month', 'monthly']) or re.search(r'\b(m-c|mc|/ m|/m|mies)\b', lower):
        period = '/ m'

    # 3. Detect currency
    curr = 'PLN'
    if 'EUR' in s or '€' in s:
        curr = 'EUR'
    elif 'USD' in s or '$' in s:
        curr = 'USD'
    elif 'GBP' in s or '£' in s:
        curr = 'GBP'
    elif 'zł' in lower or 'zl' in lower:
        curr = 'PLN'

    # 4. Clean clutter words
    s = re.sub(r'(?i)\+\s*vat', '', s)
    s = re.sub(r'(?i)\(b2b\)|\(uop\)|b2b|uop', '', s)
    s = re.sub(r'(?i)brutto|netto|gross|net', '', s)
    s = re.sub(r'(?i)oblicz\s*[\"\']?na\s*r[eę]k[eę][\"\']?', '', s)
    s = re.sub(r'(?i)oblicz\s*netto', '', s)
    s = re.sub(r'(?i)miesięcznie|miesiecznie|godzinowo|dziennie|rocznie|month|hour|year|day|annual|annually|\bmd\b|manday|man-day', '', s)
    s = re.sub(r'(?i)pln|eur|usd|gbp|zł|zl', '', s)
    s = re.sub(r'[/\\()]', '', s)
    s = s.replace('"', '').replace("'", '')

    is_upto = bool(re.search(r'(?i)\b(?:do|up\s*to|max)\b', val))
    is_from = bool(re.search(r'(?i)\b(?:od|from|min)\b', val))

    # Normalize decimals e.g. 50,00 -> 50
    s = re.sub(r'(\d+)[,.]00\b', r'\1', s)
    s = re.sub(r'\s*(?:[-–—~]|\bto\b)\s*', ' – ', s)
    s = re.sub(r'\s+', ' ', s).strip()

    # Extract number range
    nums_match = re.search(r'(\d[\d\s]*(?:\s*–\s*[\d\s]*\d)?)', s)
    if not nums_match:
        return "Not given"

    raw_num = nums_match.group(1).strip()
    if '–' in raw_num or '-' in raw_num or '—' in raw_num:
        parts = [p.strip() for p in re.split(r'[-–—]', raw_num)]
        if len(parts) >= 2 and parts[0] and parts[1]:
            p1_digits = re.sub(r'\D', '', parts[0])
            p2_digits = re.sub(r'\D', '', parts[1])
            if p1_digits and p2_digits:
                num_part = f"{int(p1_digits):,} - {int(p2_digits):,}".replace(',', ' ')
            else:
                num_part = f"{parts[0]} - {parts[1]}"
        elif len(parts) >= 1 and parts[0]:
            p1_digits = re.sub(r'\D', '', parts[0])
            num_part = f"{int(p1_digits):,}".replace(',', ' ') if p1_digits else parts[0]
        else:
            num_part = raw_num
    else:
        p_digits = re.sub(r'\D', '', raw_num)
        base_num = f"{int(p_digits):,}".replace(',', ' ') if p_digits else raw_num
        if is_upto and not is_from:
            num_part = f"do {base_num}"
        elif is_from and not is_upto:
            num_part = f"od {base_num}"
        else:
            num_part = base_num

    # 5. Market-Sanity Heuristic for QA roles (PLN & foreign currencies)
    nums_only = [float(x) for x in re.findall(r'\b\d+\b', num_part.replace(' ', '')) if float(x) > 5]
    if nums_only:
        avg_val = sum(nums_only) / len(nums_only)
        if curr == 'PLN':
            if avg_val < 250:
                period = '/ h'
            elif 250 <= avg_val <= 2500:
                if period != '/ h' or avg_val > 350:
                    period = '/ d'
            elif 2500 < avg_val < 50000:
                period = '/ m'
            elif avg_val >= 50000:
                period = '/ y'
        elif curr in ['EUR', 'USD', 'GBP']:
            if avg_val < 80:
                period = '/ h'
            elif 80 <= avg_val <= 800:
                if period != '/ h' or avg_val > 100:
                    period = '/ d'
            elif 800 < avg_val < 15000:
                period = '/ m'
            elif avg_val >= 15000:
                period = '/ y'

    p_map = {'/ y': ' / rok', '/ m': ' / mies.', '/ h': ' / godz.', '/ d': ' / dzień'}
    period_str = p_map.get(period, f" {period}" if period else "")
    res = f"{num_part} {curr}{period_str}"
    if contract_tag:
        res += f" ({contract_tag})"
    return res

def normalize_date(val: str) -> str:
    """Normalize date string to YYYY-MM-DD format."""
    if not val or val.strip() in ['Not given', 'Brak daty', 'None', '-']:
        return ""
    s = val.strip()
    m = re.match(r'^(\d{4}-\d{2}-\d{2})', s)
    if m:
        return m.group(1)
    pl_months = {
        'sty': '01', 'lut': '02', 'mar': '03', 'kwi': '04', 'maj': '05', 'cze': '06',
        'lip': '07', 'sie': '08', 'wrz': '09', 'paź': '10', 'paz': '10', 'lis': '11', 'gru': '12'
    }
    m_pl = re.match(r'^(\d{1,2})\s+([a-zA-ZąćęłńóśźżĄĆĘŁŃÓŚŹŻ]+)\s+(\d{4})', s)
    if m_pl:
        day = m_pl.group(1).zfill(2)
        mon_str = m_pl.group(2).lower()
        year = m_pl.group(3)
        for k, v in pl_months.items():
            if mon_str.startswith(k):
                return f"{year}-{v}-{day}"
    return s

def extract_pracuj_salary(soup: BeautifulSoup) -> str:
    """Extract salary from Pracuj offer header only, ignoring recommended offers."""
    if not soup:
        return "Not given"
    node = soup.find(attrs={'data-test': 'text-earningAmount'})
    if not node:
        node = soup.find(attrs={'data-test': 'section-salary'})
    if node:
        return clean_pay(node.get_text(strip=True))
    return "Not given"

def extract_protocol_salary(soup: BeautifulSoup) -> str:
    """Extract salary from Protocol offer header section."""
    if not soup:
        return "Not given"
    node = soup.find(attrs={'data-test': 'text-salary-value'})
    if not node:
        node = soup.find(attrs={'data-test': 'text-contractSalary'})
    if node:
        txt = node.get_text(strip=True)
        unit_node = soup.find(attrs={'data-test': 'text-contractTimeUnits'})
        if unit_node:
            txt += f" {unit_node.get_text(strip=True)}"
        return clean_pay(txt)
    return "Not given"

def extract_nofluff_salary(soup: BeautifulSoup) -> str:
    """Extract salary from NoFluffJobs metadata or DOM."""
    if not soup:
        return "Not given"
    for s in soup.find_all('script', type='application/ld+json'):
        if not s.string: continue
        try:
            d = json.loads(s.string)
            if 'baseSalary' in d and isinstance(d['baseSalary'], dict):
                bs = d['baseSalary']
                curr = bs.get('currency', 'PLN')
                val = bs.get('value', {})
                min_v = val.get('minValue')
                max_v = val.get('maxValue')
                unit = (val.get('unitText') or bs.get('unitText') or '').upper()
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
                    return f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                elif min_v:
                    return f"{int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
        except:
            pass
    h1 = soup.find('h1')
    if h1:
        parent = h1.find_parent('div')
        if parent:
            for span in parent.find_all(['span', 'div']):
                t = span.get_text(strip=True)
                if any(c in t for c in ['PLN', 'EUR', 'USD', 'zł']) and re.search(r'\d', t):
                    return clean_pay(t)
    return "Not given"

def extract_jjit_salary(soup: BeautifulSoup) -> str:
    """Extract salary from JJIT metadata or header."""
    if not soup:
        return "Not given"
    for s in soup.find_all('script', type='application/ld+json'):
        if not s.string: continue
        try:
            d = json.loads(s.string)
            if 'baseSalary' in d and isinstance(d['baseSalary'], dict):
                bs = d['baseSalary']
                curr = bs.get('currency', 'PLN')
                val = bs.get('value', {})
                min_v = val.get('minValue')
                max_v = val.get('maxValue')
                unit = (val.get('unitText') or bs.get('unitText') or '').upper()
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
                    return f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                elif min_v:
                    return f"{int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
        except:
            pass
    h1 = soup.find('h1')
    if h1:
        parent = h1.find_parent('div')
        if parent:
            for span in parent.find_all(['span', 'div']):
                t = span.get_text(strip=True)
                if any(c in t for c in ['PLN', 'EUR', 'USD', 'zł']) and re.search(r'\d', t):
                    return clean_pay(t)
    return "Not given"

def extract_nfj_salary(soup: BeautifulSoup) -> str:
    """Extract salary from NFJ metadata or salary badge."""
    if not soup:
        return "Not given"
    for s in soup.find_all('script', type='application/ld+json'):
        if not s.string: continue
        try:
            d = json.loads(s.string)
            items = d.get('@graph', [d]) if isinstance(d, dict) else []
            for item in items:
                if isinstance(item, dict) and 'baseSalary' in item:
                    bs = item['baseSalary']
                    if isinstance(bs, dict):
                        curr = bs.get('currency', 'PLN')
                        val = bs.get('value', {})
                        min_v = val.get('minValue')
                        max_v = val.get('maxValue')
                        unit = (val.get('unitText') or bs.get('unitText') or '').upper()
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
                            return f"{int(min_v):,} - {int(max_v):,} {curr}{u_suffix}".replace(',', ' ')
                        elif min_v:
                            return f"{int(min_v):,} {curr}{u_suffix}".replace(',', ' ')
        except:
            pass
    for el in soup.find_all(['h4', 'span', 'div'], class_=lambda c: c and 'salary' in str(c).lower()):
        t = el.get_text(strip=True)
        if any(c in t for c in ['PLN', 'EUR', 'USD', 'zł']) and re.search(r'\d', t):
            return clean_pay(t)
    return "Not given"

def extract_pay(text: str) -> str:
    """Legacy helper fallback."""
    return "Not given"

def format_date_str(raw_date: str) -> str:
    if not raw_date:
        return ""
    raw_date = raw_date.strip()
    # Strip prefixes like "od:", "Published:", "Opublikowano:"
    raw_date = re.sub(r'(?i)^(od:|published:\s*|opublikowan[oay]:\s*|dodano:\s*)', '', raw_date).strip()
    # If ISO date e.g. 2026-08-27T13:00:37.283Z -> 2026-08-27
    iso_match = re.match(r'(\d{4}-\d{2}-\d{2})', raw_date)
    if iso_match:
        return iso_match.group(1)
    # If DD.MM.YYYY e.g. 28.08.2026
    dot_match = re.match(r'(\d{1,2}\.\d{1,2}\.\d{4})', raw_date)
    if dot_match:
        return dot_match.group(1)
    return raw_date

def extract_published_date(soup: BeautifulSoup, text: str = "") -> str:
    """Extract publication date using ld+json metadata, data-test attributes, and text regexes."""
    if not soup:
        return ""
    
    # 1. Try ld+json schema metadata (Pracuj, NFJ, JJIT)
    for s in soup.find_all('script', type='application/ld+json'):
        if not s.string:
            continue
        try:
            data = json.loads(s.string)
            if isinstance(data, dict):
                if 'datePosted' in data:
                    return format_date_str(str(data['datePosted']))
                if '@graph' in data and isinstance(data['@graph'], list):
                    for item in data['@graph']:
                        if isinstance(item, dict) and 'datePosted' in item:
                            return format_date_str(str(item['datePosted']))
        except:
            pass

    # 2. Try specific data-test attributes (Protocol, Pracuj)
    for attr in ['text-fromDate', 'text-publicationDate', 'text-publication-date', 'offer-published-date']:
        node = soup.find(attrs={'data-test': attr})
        if node:
            txt = node.get_text(strip=True)
            if txt:
                return format_date_str(txt)

    # 3. Try text regexes (e.g. Published: 28.08.2026 or Opublikowano: 28.08.2026)
    if text:
        match = re.search(r'(?i)(?:published|opublikowan[oay]|dodano)[:\s]+(\d{1,2}\.\d{1,2}\.\d{4}|\d{4}-\d{2}-\d{2}|\d{1,2}\s+[a-ząćęłńóśźż]+\s+\d{4})', text)
        if match:
            return format_date_str(match.group(1))

    return ""

# ==========================================
# 1. Portal-Specific Parsing & Filtering
# ==========================================

def is_location_valid(is_remote: bool, is_hybrid: bool, cities: List[str]) -> bool:
    """Validate if a job location is Remote or in Pomerania/Tricity."""
    if is_remote:
        return True
    return any(POMERANIA_REGEX.search(c or '') for c in (cities or []))

def parse_jjit(job_data: Dict[str, Any]) -> Optional[Dict[str, str]]:
    title = job_data.get('title', '')
    if not is_title_valid(title):
        return None

    workplace_type = job_data.get('workplace_type', '').lower()
    city = job_data.get('city', '')
    is_remote = workplace_type == 'remote'
    is_hybrid = workplace_type == 'partly_remote'
    
    if not is_location_valid(is_remote, is_hybrid, [city]):
        return None

    employment_types = job_data.get('employment_types', [])
    valid_contract = False
    for emp in employment_types:
        emp_type = emp.get('type', '').lower()
        if emp_type in ['b2b', 'permanent']:
            valid_contract = True
            break
    
    if not valid_contract:
        return None

    must_have_skills = job_data.get('must_have', []) 
    for skill in must_have_skills:
        if AUTOMATION_TOOLS_REGEX.search(skill):
            return None 

    return {
        'title': title,
        'url': job_data.get('url', ''),
        'company': job_data.get('company_name', '')
    }

def parse_nfj(job_data: Dict[str, Any]) -> Optional[Dict[str, str]]:
    title = job_data.get('title', '')
    if not is_title_valid(title):
        return None

    location = job_data.get('location', {})
    is_remote = location.get('fullyRemote', False)
    
    is_hybrid = False
    places = location.get('places', [])
    city_names = [place.get('city', '') for place in places]
    
    if not is_remote and places:
        is_hybrid = True
        
    if not is_location_valid(is_remote, is_hybrid, city_names):
        return None

    postings = job_data.get('postings', {})
    valid_contract = False
    if 'b2b' in postings or 'uop' in postings:
        valid_contract = True
        
    if not valid_contract:
        return None

    requirements = job_data.get('requirements', [])
    for req in requirements:
        if AUTOMATION_TOOLS_REGEX.search(req):
            return None 

    return {
        'title': title,
        'url': job_data.get('url', ''),
        'company': job_data.get('company', {}).get('name', '')
    }

def parse_pracuj(html_node: BeautifulSoup, url: str) -> Optional[Dict[str, str]]:
    title_node = html_node.find(['h1', 'h2'])
    title = title_node.get_text(strip=True) if title_node else 'Unknown Title'
    
    if not is_title_valid(title):
        return None

    text_content = html_node.get_text(separator=' ', strip=True)
    
    is_remote = bool(REMOTE_REGEX.search(text_content))
    is_hybrid = "hybrydow" in text_content.lower() or "hybrid" in text_content.lower()
    
    if not is_remote and not (is_hybrid and TRICITY_REGEX.search(text_content)):
        return None
        
    if not CONTRACT_REGEX.search(text_content):
        return None

    wymagania_section = html_node.find(lambda tag: tag.name in ['h2', 'h3', 'div'] and 'wymagania' in tag.get_text(strip=True).lower())
    if wymagania_section:
        requirements_list = wymagania_section.find_next(['ul', 'div'])
        if requirements_list:
            requirements_text = requirements_list.get_text(separator=' ')
            if AUTOMATION_TOOLS_REGEX.search(requirements_text):
                return None 

    company_node = html_node.find(lambda tag: tag.name in ['h2', 'h3', 'div'] and tag.has_attr('data-test') and 'company-name' in tag['data-test'])
    company = company_node.get_text(strip=True) if company_node else 'Unknown Company'

    return {
        'title': title,
        'url': url,
        'company': company
    }

def parse_protocol(html_node: BeautifulSoup, url: str) -> Optional[Dict[str, str]]:
    title_node = html_node.find('h1')
    title = title_node.get_text(strip=True) if title_node else 'Unknown Title'
    
    if not is_title_valid(title):
        return None

    text_content = html_node.get_text(separator=' ', strip=True)
    
    is_remote = bool(REMOTE_REGEX.search(text_content))
    is_hybrid = "hybryd" in text_content.lower()
    
    if not is_remote and not (is_hybrid and TRICITY_REGEX.search(text_content)):
        return None

    if not CONTRACT_REGEX.search(text_content):
        return None

    oczekujemy_section = html_node.find(lambda tag: tag.name in ['h2', 'h3', 'span'] and tag.get_text(strip=True).lower() in ['oczekujemy', 'wymagania'])
    if oczekujemy_section:
        requirements_container = oczekujemy_section.find_parent('div').find_next_sibling('div')
        if requirements_container:
            requirements_text = requirements_container.get_text(separator=' ')
            if AUTOMATION_TOOLS_REGEX.search(requirements_text):
                return None 

    company_node = html_node.find(lambda t: t.has_attr('data-test') and t['data-test'] == 'text-companyName')
    company = company_node.get_text(strip=True) if company_node else 'Unknown Company'

    return {
        'title': title,
        'url': url,
        'company': company
    }


# ==========================================
# 2. Deduplication Logic
# ==========================================

def clean_url(url: str) -> str:
    """Normalize URL by stripping tracking parameters, hashes, and trailing slashes while preserving offer ID query params."""
    if not url:
        return ""
    try:
        p = urlparse(url.strip())
        path = p.path.rstrip('/')
        keep_keys = {'ref', 'id', 'jobid', 'job_id', 'gh_jid', 'offerid', 'offer_id', 'reqid', 'req_id'}
        kept_params = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False) if k.lower() in keep_keys and v]
        query = urlencode(kept_params) if kept_params else ''
        return urlunparse((p.scheme.lower(), p.netloc.lower(), path, '', query, ''))
    except Exception:
        return url.strip().rstrip('/')

def normalize_company(c: str) -> str:
    """Normalize company name by stripping domains, legal suffixes, and noise words."""
    if not c:
        return ""
    c = c.lower()
    # Strip web extensions like .io, .pl, .com, etc.
    c = re.sub(r'\.(?:io|pl|com|co|net|org|eu|ai)\b', '', c, flags=re.I)
    # Replace separators and underscores with spaces
    c = c.replace('_', ' ').replace('-', ' ').replace('.', ' ').replace('/', ' ')
    # Strip legal suffixes, country tokens, web extensions, and generic company words
    c = re.sub(r'\b(sp\s*z\s*o\s*o|sp\s*zoo|sp\s*k|sp[oó]ka\s*akcyjna|s\s*a|inc|llc|gmbh|poland|polska|pl|com|io|net|org|eu|co|group|grupa|technologies|technology|partners?|labs?|software|solutions?)\b', '', c, flags=re.I)
    # Strip non-alphanumeric (keeping unicode letters/numbers like ą, ć, etc.)
    c = re.sub(r'[^\w\s]', '', c)
    c = c.replace('_', ' ')
    return re.sub(r'\s+', ' ', c).strip()

def normalize_title(t: str) -> str:
    """Normalize job title by removing gender tokens, location tags, and synonyms."""
    if not t:
        return ""
    t = t.lower()
    # Replace slashes and dashes with spaces
    t = t.replace('/', ' ').replace('\\', ' ').replace('-', ' ').replace('_', ' ')
    # Remove gender indicators: (k/m), (m/k), (f/m/x), (m/f/d), etc.
    t = re.sub(r'\b(k\s*m|m\s*k|f\s*m\s*x|m\s*f\s*d|k\s*m\s*n|k|m|f|x|d)\b', '', t, flags=re.I)
    # Remove location / contract hints often placed in titles
    t = re.sub(r'\b(remote|zdalnie|zdalna|b2b|uop|warszawa|warsaw|gdansk|gdynia|sopot|trojmiasto|wroclaw|krakow|poznan|katowice|lodz)\b', '', t, flags=re.I)
    # Normalize common polish/english title variations
    t = re.sub(r'\b(testerka|testerki|testerem)\b', 'tester', t)
    t = re.sub(r'\bin[zż]ynier\b', 'engineer', t)
    t = re.sub(r'\bspecjalista|specjalistka\b', 'specialist', t)
    # Strip non-alphanumeric
    t = re.sub(r'[^\w\s]', '', t)
    t = t.replace('_', ' ')
    return re.sub(r'\s+', ' ', t).strip()

def is_generic_company(nc: str) -> bool:
    """Check if normalized company is a generic placeholder."""
    if not nc:
        return True
    return nc in [
        'quality island', 'pracuj partner', 'pracujpl partner', 'pracuj pl partner',
        'pracuj pl', 'pracuj', 'unknown company', 'unknown'
    ]

def normalize(text: str) -> str:
    """Backwards compatibility helper."""
    if not text:
        return ""
    t = text.lower()
    t = SUFFIX_STRIP_REGEX.sub('', t)
    t = re.sub(r'[^\w\s]', '', t)
    return re.sub(r'\s+', ' ', t).strip()

def deduplicate_jobs(jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate in-memory scraped jobs by clean_url and normalized (company, title)."""
    seen_urls = set()
    seen_comp_titles = set()
    unique_jobs = []
    
    for job in jobs:
        raw_url = job.get('url', '')
        cu = clean_url(raw_url)
        nc = normalize_company(job.get('company', ''))
        nt = normalize_title(job.get('title', ''))
        
        is_dup = False
        if cu and cu in seen_urls:
            is_dup = True
        elif nc and nt and not is_generic_company(nc) and (nc, nt) in seen_comp_titles:
            is_dup = True
            
        if not is_dup:
            if cu:
                seen_urls.add(cu)
            if nc and nt and not is_generic_company(nc):
                seen_comp_titles.add((nc, nt))
            job['url'] = cu or raw_url
            unique_jobs.append(job)
            
    return unique_jobs


# ==========================================
# 3. Tech Stack Extraction & Match Scoring
# ==========================================

SPOKEN_LANGUAGE_SKIP_RE = re.compile(
    r'(?i)^(?:język\s+|language\s+)?(?:'
    r'pl|en|de|fr|es|it|uk|ru|ua|cz|sk|pt|nl|'
    r'polski\w*|angielski\w*|niemiecki\w*|francuski\w*|hiszpański\w*|włoski\w*|ukraiński\w*|'
    r'polish|english|german|french|spanish|italian|ukrainian|'
    r'\(?[abc][12]\+?\)?|native|ojczysty|biegły|fluent'
    r')(?:\s*\(?[abc][12]\+?\)?)?$'
)

GENERIC_FILLER_SKILLS = {
    'testing', 'qa', 'quality assurance', 'manual testing', 'manual tests',
    'manual qa', 'testy manualne', 'testowanie manualne', 'testowanie',
    'testowanie oprogramowania', 'software testing', 'quality control',
    'komunikacja', 'komunikatywność', 'dokładność', 'skrupulatność',
    'samodzielność', 'praca zespołowa', 'praca w zespole', 'zaangażowanie',
    'odpowiedzialność', 'myślenie analityczne', 'analityczne myślenie',
    'communication', 'communication skills', 'analytical skills',
    'analytical thinking', 'teamwork', 'team player', 'problem solving',
    'proactivity', 'attention to detail', 'detail oriented', 'can do attitude',
    'przeczytaj więcej w słowniku', 'ekspert', 'zaawansowany', 'podstawowy',
    'średniozaawansowany', 'regular', 'junior', 'senior', 'mid', 'master',
    'advanced', 'basic', 'expert', 'nice to have', 'mile widziane',
    'obowiązkowe', 'must have', 'must-have', 'wymagane', 'wymagane języki',
}

CANONICAL_SKILL_MAP = {
    'devtools': 'DevTools',
    'chrome devtools': 'DevTools',
    'narzędzia developerskie przeglądarki': 'DevTools',
    'browserstack': 'BrowserStack',
    'saucelabs': 'SauceLabs',
    'lambdatest': 'LambdaTest',
    'gtmetrix': 'GTmetrix',
    'lighthouse': 'Lighthouse',
    'postman': 'Postman',
    'bruno': 'Bruno',
    'insomnia': 'Insomnia',
    'rest api': 'REST API',
    'rest': 'REST API',
    'restful api': 'REST API',
    'api': 'API',
    'api testing': 'API Testing',
    'testy api': 'API Testing',
    'swagger': 'Swagger',
    'openapi': 'OpenAPI',
    'graphql': 'GraphQL',
    'soap': 'SOAP',
    'soapui': 'SoapUI',
    'soap ui': 'SoapUI',
    'sql': 'SQL',
    'postgresql': 'PostgreSQL',
    'postgres': 'PostgreSQL',
    'mysql': 'MySQL',
    'mssql': 'MSSQL',
    't-sql': 'T-SQL',
    'pl/sql': 'PL/SQL',
    'oracle': 'Oracle DB',
    'oracle db': 'Oracle DB',
    'dbeaver': 'DBeaver',
    'datagrip': 'DataGrip',
    'git': 'Git',
    'github': 'GitHub',
    'gitlab': 'GitLab',
    'bitbucket': 'Bitbucket',
    'jira': 'Jira',
    'confluence': 'Confluence',
    'xray': 'Xray',
    'zephyr': 'Zephyr',
    'testrail': 'TestRail',
    'qtest': 'qTest',
    'hp qc': 'HP ALM / QC',
    'alm': 'ALM',
    'grafana': 'Grafana',
    'kibana': 'Kibana',
    'datadog': 'Datadog',
    'new relic': 'New Relic',
    'sentry': 'Sentry',
    'figma': 'Figma',
    'istqb': 'ISTQB',
    'istqb foundation level': 'ISTQB',
    'certyfikat istqb': 'ISTQB',
    'html': 'HTML',
    'css': 'CSS',
    'javascript': 'JavaScript',
    'typescript': 'TypeScript',
    'python': 'Python',
    'java': 'Java',
    'c#': 'C#',
    '.net': '.NET',
    'linux': 'Linux',
    'unix': 'Unix',
    'bash': 'Bash',
    'docker': 'Docker',
    'kubernetes': 'Kubernetes',
    'k8s': 'Kubernetes',
    'ci/cd': 'CI/CD',
    'jenkins': 'Jenkins',
    'gitlab ci': 'GitLab CI',
    'github actions': 'GitHub Actions',
    'azure devops': 'Azure DevOps',
    'aws': 'AWS',
    'gcp': 'GCP',
    'azure': 'Azure',
    'playwright': 'Playwright',
    'cypress': 'Cypress',
    'selenium': 'Selenium',
    'selenium webdriver': 'Selenium',
    'appium': 'Appium',
    'jmeter': 'JMeter',
    'k6': 'k6',
    'gatling': 'Gatling',
    'locust': 'Locust',
    'cucumber': 'Cucumber',
    'gherkin': 'Gherkin',
    'bdd': 'BDD',
    'robot framework': 'Robot Framework',
    'katalon': 'Katalon',
    'uft': 'UFT',
    'scrum': 'Scrum',
    'agile': 'Agile',
    'sdlc': 'SDLC',
    'e-commerce': 'E-commerce',
    'ecommerce': 'E-commerce',
    'saas': 'SaaS',
    'crm': 'CRM',
    'erp': 'ERP',
    'sap': 'SAP',
    'magento': 'Magento',
    'magento 2': 'Magento',
    'salesforce': 'Salesforce',
    'guidewire': 'Guidewire',
    'test case': 'Test Cases',
    'test cases': 'Test Cases',
    'test case design': 'Test Cases',
    'test scenarios': 'Test Scenarios',
    'functional testing': 'Functional Testing',
    'bug reporting': 'Bug Reporting',
}


def clean_and_normalize_skill_tag(raw: str) -> Optional[str]:
    """Normalize a raw skill name from a portal's required skills menu, or return None if noise/language."""
    if not raw:
        return None
    s = re.sub(r'\s+', ' ', str(raw)).strip().strip('•·|-–—,:;()[]')
    if not s or len(s) < 2 or len(s) > 42:
        return None
    if s.startswith('+'):  # e.g. "+4" hidden chip counter on Protocol
        return None
    s_low = s.lower()
    if SPOKEN_LANGUAGE_SKIP_RE.match(s_low):
        return None
    if re.search(r'(?i)\b(angielski\w*|polski\w*|niemiecki\w*|english|polish|german|hiszpański\w*|francuski\w*)\b', s_low):
        return None
    if s_low in GENERIC_FILLER_SKILLS:
        return None
    if s_low in CANONICAL_SKILL_MAP:
        return CANONICAL_SKILL_MAP[s_low]
    # Clean trailing "- basic" / "- regular" suffixes (e.g. "XML/JSON - basic")
    s_clean = re.sub(r'(?i)\s*[-–]\s*(basic|regular|advanced|junior|senior|mid|podstawowy|zaawansowany)$', '', s).strip()
    if s_clean.lower() in CANONICAL_SKILL_MAP:
        return CANONICAL_SKILL_MAP[s_clean.lower()]
    return s_clean


def extract_portal_required_skills(soup, source: str = "", max_tags: int = 9) -> List[str]:
    """
    Extract strictly REQUIRED / MUST-HAVE skills from a portal's structured skill menu in HTML/JSON.
    Strictly excludes 'Nice to have' / 'Mile widziane' / 'Optional' items and spoken languages.
    """
    if not soup:
        return []

    skills: List[str] = []

    def add_skill(raw_val: str):
        norm = clean_and_normalize_skill_tag(raw_val)
        if norm and norm.lower() not in [x.lower() for x in skills]:
            skills.append(norm)

    src_upper = (source or "").upper()

    # 1. Just Join IT (JJIT) & RocketJobs:<h3>Tech stack</h3> or <h3>Wymagane umiejętności</h3>
    if src_upper in ("JJIT", "ROCKETJOBS", ""):
        for h_tag in soup.find_all(lambda t: t.name in ['h2', 'h3', 'h4', 'p', 'span'] and t.get_text(strip=True).upper() in ('TECH STACK', 'WYMAGANE UMIEJĘTNOŚCI', 'REQUIRED SKILLS')):
            container = h_tag.parent
            if not container:
                continue
            for h4 in container.find_all('h4'):
                raw_name = h4.get_text(strip=True)
                box = h4.parent
                spans = [sp.get_text(strip=True).lower() for sp in box.find_all('span') if sp.get_text(strip=True)] if box else []
                lvl = spans[-1] if spans else ''
                # Exclude nice-to-have and CEFR language levels
                if any(nth in lvl for nth in ('nice to have', 'mile widziane', 'optional', 'opcjonalnie')):
                    continue
                if lvl.upper() in ('A1', 'A2', 'B1', 'B2', 'C1', 'C2', 'NATIVE'):
                    continue
                add_skill(raw_name)
            if skills:
                return skills[:max_tags]

    # 2. No Fluff Jobs (NFJ): <section branch="musts"> or serverApp-state JSON requirements.musts
    if src_upper in ("NFJ", ""):
        must_sec = soup.find('section', attrs={'branch': 'musts'})
        if must_sec:
            for tag_el in must_sec.find_all('li'):
                span_el = tag_el.find('span', id=lambda x: x and x.startswith('item-tag-'))
                txt = span_el.get_text(strip=True) if span_el else tag_el.get_text(" ", strip=True)
                add_skill(txt)
            if skills:
                return skills[:max_tags]

        state_script = soup.find('script', id='serverApp-state')
        if state_script and state_script.string:
            try:
                import json
                st_data = json.loads(state_script.string)
                for k, v in st_data.items():
                    if isinstance(v, dict) and isinstance(v.get('requirements'), dict):
                        musts = v['requirements'].get('musts') or []
                        for m in musts:
                            if isinstance(m, dict) and m.get('value'):
                                add_skill(m['value'])
                            elif isinstance(m, str):
                                add_skill(m)
                        if skills:
                            return skills[:max_tags]
            except Exception:
                pass

    # 3. Pracuj.pl: data-test="item-technologies-expected" (strictly excludes item-technologies-optional)
    if src_upper in ("PRACUJ", ""):
        expected_els = soup.find_all(attrs={'data-test': 'item-technologies-expected'})
        if expected_els:
            for el in expected_els:
                add_skill(el.get_text(strip=True))
            if skills:
                return skills[:max_tags]

    # 4. The Protocol: data-test="section-technologies" (Expected technologies only, stop before Optional technologies)
    if src_upper in ("PROTOCOL", ""):
        tech_sec = soup.find(attrs={'data-test': 'section-technologies'})
        if tech_sec:
            parts = [p.strip() for p in tech_sec.get_text(' | ', strip=True).split(' | ') if p.strip()]
            in_optional = False
            for part in parts:
                p_low = part.lower()
                if p_low in ('expected technologies', 'wymagane technologie', 'wymagane', 'technologie'):
                    continue
                if any(opt in p_low for opt in ('optional technologies', 'mile widziane', 'nice to have', 'opcjonalne')):
                    in_optional = True
                    break
                if not in_optional:
                    add_skill(part)
            if skills:
                return skills[:max_tags]

    # 5. Solid.jobs & Bulldogjob: JSON-LD JobPosting skills & Must-have section
    if src_upper in ("SOLID", "BULLDOG", ""):
        for s in soup.find_all('script', type='application/ld+json'):
            if s.string and 'JobPosting' in s.string:
                try:
                    import json
                    ld = json.loads(s.string, strict=False)
                    if isinstance(ld, dict) and ld.get('skills'):
                        raw_skills = ld['skills']
                        if isinstance(raw_skills, str):
                            raw_list = [x.strip() for x in raw_skills.split(',') if x.strip()]
                        elif isinstance(raw_skills, list):
                            raw_list = [str(x).strip() for x in raw_skills if x]
                        else:
                            raw_list = []
                        for item in raw_list:
                            add_skill(item)
                        if skills:
                            return skills[:max_tags]
                except Exception:
                    pass

        # Solid DOM fallback for Must-have box
        for sec in soup.find_all(lambda t: t.name in ['div', 'section'] and 'must-have' in (t.get_text() or '').lower()[:120]):
            parts = [p.strip() for p in sec.get_text(' | ', strip=True).split(' | ') if p.strip()]
            in_must = False
            for part in parts:
                p_low = part.lower()
                if p_low in ('must-have', 'must have', 'obowiązkowe', 'wymagane'):
                    in_must = True
                    continue
                if any(stop in p_low for stop in ('nice-to-have', 'nice to have', 'mile widziane', 'wymagane języki', 'języki')):
                    break
                if in_must:
                    add_skill(part)
            if skills:
                return skills[:max_tags]

    return skills[:max_tags]


def strip_nice_to_have_and_perks(text: str) -> str:
    """
    Remove all 'Nice to have' / 'Mile widziane' / 'Dodatkowym atutem' / 'Optional'
    and 'Oferujemy' / 'We offer' / 'Benefity' sections from job description text
    so that only required skills and responsibilities remain.
    """
    if not text:
        return ""

    cleaned = text

    # 0. Normalize raw HTML (e.g. from JSON-LD description) so block tags become newlines
    # and inline formatting tags do not break section headers
    if '<' in cleaned and '>' in cleaned:
        cleaned = re.sub(
            r'(?i)<\s*(?:br\s*/?|/?(?:p|div|li|ul|ol|h[1-6]|tr|section|article|header|footer|blockquote))\b[^>]*>',
            '\n',
            cleaned
        )
        cleaned = re.sub(r'<[^>]+>', '', cleaned)
        cleaned = html.unescape(cleaned)

    # 1. Remove Pracuj/Protocol inline optional technologies block before the main description
    # e.g. "Mile widziane Jenkins GitLab Oracle O projekcie"
    cleaned = re.sub(
        r'(?is)\b(?:mile\s+widziane|optional\s+technologies|nice\s+to\s+have)\b.*?(?=\b(?:o\s+projekcie|twój\s+zakres\s+obowiązków|zakres\s+obowiązków|nasze\s+wymagania|wymagania|o\s+roli|about\s+the\s+project|your\s+responsibilities|responsibilities|our\s+requirements|requirements)\b)',
        ' ',
        cleaned
    )

    # 2. Remove trailing/section "Mile widziane" / "Nice to have" / "Dodatkowym atutem" blocks
    # up to either a later required header (rare) or the end of text
    nice_to_have_Section_re = re.compile(
        r'(?im)(?:^|\n|\s{2,}|\.\s+)'
        r'(?:mile\s+widziane|mile\s+widziana|mile\s+widziany|nice\s+to\s+have|nice-to-have|'
        r'dodatkowym\s+atutem(?:\s+będzie|\s+będą)?|dodatkowe\s+atuty|atutem\s+będzie|atutem\s+będą|'
        r'opcjonalnie|optional\s+requirements|optional\s+skills|optional\s+technologies|'
        r'bonus\s+points|extra\s+points|plusy|plus\s+za|doceniamy|docenimy|fajnie\s+gdybyś|fajnie\s+jeśli)\s*[:\-–]?\s*'
        r'.*?(?=(?:^|\n)\s*(?:nasze\s+wymagania|wymagania|oczekujemy|nasze\s+oczekiwania|czego\s+oczekujemy|kogo\s+szukamy|czego\s+szukamy|twój\s+profil|our\s+requirements|requirements|must\s+have|must-have|what\s+we\s+look\s+for|what\s+we\s+expect|expectations|your\s+profile|technologie\s+i\s+narzędzia|twój\s+zakres\s+obowiązków|zakres\s+obowiązków|your\s+responsibilities|responsibilities)\b\s*(?:[:\-–]|\n|$)|\Z)',
        re.DOTALL
    )
    cleaned = nice_to_have_Section_re.sub(' ', cleaned)

    # 3. Also catch inline "Mile widziane:" or "Nice to have:" in single-line collapsed snapshots
    for marker in [
        'mile widziane:', 'mile widziane :', 'mile widziana:', 'mile widziany:', 'nice to have:', 'nice-to-have:',
        'dodatkowym atutem:', 'dodatkowe atuty:', 'atutem będzie:', 'opcjonalnie:', 'optional technologies',
        'oferujemy:', 'to oferujemy', 'co oferujemy', 'what we offer', 'we offer:', 'benefity:'
    ]:
        idx = cleaned.lower().find(marker)
        if idx != -1:
            # Check if a required section header appears AFTER this marker (with or without colon)
            tail = cleaned[idx:]
            req_after = re.search(
                r'(?im)(?:\b(?:nasze\s+wymagania|nasze\s+oczekiwania|czego\s+oczekujemy|kogo\s+szukamy|czego\s+szukamy|twój\s+profil|our\s+requirements|what\s+we\s+look\s+for|what\s+we\s+expect|technologie\s+i\s+narzędzia)\b|'
                r'(?:^|\n)\s*(?:wymagania|oczekujemy|requirements|must\s+have|must-have|obowiązkowe|kwalifikacje|qualifications|expectations|your\s+profile)\b\s*(?:[:\-–]|\s*\n|$)|'
                r'\b(?:wymagania|oczekujemy|requirements|must\s+have|must-have|obowiązkowe|kwalifikacje|qualifications|expectations|your\s+profile)\s*[:\-–])',
                tail[len(marker):]
            )
            if req_after:
                start_req = idx + len(marker) + req_after.start()
                cleaned = cleaned[:idx] + ' ' + cleaned[start_req:]
            else:
                cleaned = cleaned[:idx]

    return cleaned


DESCRIPTION_AUTOMATION_REGEX = re.compile(
    r'(?i)\b('
    r'selenium|cypress|playwright|appium|restassured|puppeteer|robot\s*framework|pytest|sdet|'
    r'automatyzacj\w*|automatyzuj\w*|'
    r'(?:test\w*|qa|skrypt\w*|scenariusz\w*|framework\w*)\s+(?:do\s+)?automat\w*|'
    r'automat\w*\s+(?:test\w*|qa|skrypt\w*|scenariusz\w*)|'
    r'(?<!industrial\s)(?<!marketing\s)(?<!building\s)(?<!home\s)(?<!office\s)(?<!process\s)(?<!business\s)(?<!workflow\s)automation'
    r')\b'
)

NON_REQ_AUTOMATION_CONTEXT_RE = re.compile(
    r'(?i)\b(?:'
    r'(?:rozw[óo]j\w*|ścieżk\w*|możliwoś\w*|chę\w*|okazj\w*|szans\w*)\s+(?:rozwoju\s+)?(?:w\s+kierunku|w\s+stronę|do|w\s+zakresie)\s+(?:test\w*\s+)?automat\w*|'
    r'(?:współprac\w*|prac\w*|kontakt\w*)\s+z\s+(?:zespołem\s+|inżynierami\s+|testerami\s+)?(?:ds\.\s+|testów\s+|qa\s+)?automat\w*|'
    r'zarówno\s+tester\w*\s+manual\w*\s+jak\s+i\s+automat\w*|'
    r'tester\w*\s+manual\w*\s+(?:i|oraz)\s+automat\w*'
    r')'
)

REQ_SECTION_HEADER_RE = re.compile(
    r'(?im)(?:^|\n|\s{2,}|\.\s+)'
    r'(?:nasze\s+wymagania|wymagania|oczekujemy|nasze\s+oczekiwania|czego\s+oczekujemy|czego\s+od\s+ciebie\s+oczekujemy|'
    r'kogo\s+szukamy|czego\s+szukamy|tw[óo]j\s+profil|profil\s+kandydata|'
    r'our\s+requirements|requirements|must\s+have|must-have|required\s+skills|obowi[ąa]zkowe|'
    r'kwalifikacje|qualifications|what\s+we\s+look\s+for|who\s+we\s+are\s+looking\s+for|'
    r'what\s+we\s+expect|expectations|your\s+profile|what\s+you\s+need|what\s+you\s+bring)\b'
    r'\s*(?:[:\-–?]|(?:\s*\n)|$)'
)

NON_REQ_SECTION_STOP_RE = re.compile(
    r'(?im)(?:^|\n|\s{2,}|\.\s+)'
    r'(?:tw[óo]j\s+zakres\s+obowi[ąa]zk[óo]w|zakres\s+obowi[ąa]zk[óo]w|obowi[ąa]zki|zadania|'
    r'your\s+responsibilities|responsibilities|duties|what\s+you\s+will\s+do|'
    r'o\s+projekcie|o\s+roli|o\s+nas|o\s+firmie|about\s+the\s+project|about\s+the\s+role|about\s+us|about\s+the\s+company|'
    r'oferujemy|to\s+oferujemy|co\s+oferujemy|what\s+we\s+offer|we\s+offer|benefity|benefits|'
    r'mile\s+widziane|nice\s+to\s+have|nice-to-have|dodatkowym\s+atutem|optional)\b'
    r'\s*(?:[:\-–]|\s*\n|$)'
)

COMPANY_OR_PERKS_SECTION_RE = re.compile(
    r'(?ims)(?:^|\n|\s{2,}|\.\s+)'
    r'(?:o\s+nas|o\s+firmie|kim\s+jesteśmy|about\s+us|about\s+the\s+company|who\s+we\s+are|'
    r'oferujemy|to\s+oferujemy|co\s+oferujemy|what\s+we\s+offer|we\s+offer|benefity|benefits)\b'
    r'\s*(?:[:\-–]|\s*\n).*?(?=(?:^|\n)\s*(?:nasze\s+wymagania|wymagania|oczekujemy|nasze\s+oczekiwania|czego\s+oczekujemy|kogo\s+szukamy|czego\s+szukamy|tw[óo]j\s+profil|our\s+requirements|requirements|must\s+have|must-have|tw[óo]j\s+zakres\s+obowi[ąa]zk[óo]w|zakres\s+obowi[ąa]zk[óo]w|obowi[ąa]zki|zadania|your\s+responsibilities|responsibilities)\b|\Z)'
)


def is_automation_in_must_have_description(desc: str) -> bool:
    """
    Checks if automation tools or requirements are present in the MUST-HAVE section of a description.
    Explicitly removes all 'Nice to have' / 'Mile widziane' / 'Dodatkowym atutem' / 'Opcjonalnie' sections first,
    ensuring that an offer is NEVER rejected if automation is only mentioned as nice-to-have,
    nor if 'automatycznie' / 'industrial automation' / 'rozwój w kierunku automatyzacji' appears outside requirements.
    """
    if not desc:
        return False
    clean_desc = strip_nice_to_have_and_perks(desc)
    clean_desc = NON_REQ_AUTOMATION_CONTEXT_RE.sub(' ', clean_desc)
    if not DESCRIPTION_AUTOMATION_REGEX.search(clean_desc):
        return False

    req_matches = list(REQ_SECTION_HEADER_RE.finditer(clean_desc))
    if req_matches:
        for m in req_matches:
            chunk = clean_desc[m.end():m.end() + 1500]
            stop_m = NON_REQ_SECTION_STOP_RE.search(chunk)
            if stop_m:
                chunk = chunk[:stop_m.start()]
            if DESCRIPTION_AUTOMATION_REGEX.search(chunk):
                return True
        return False

    fallback_desc = COMPANY_OR_PERKS_SECTION_RE.sub(' ', clean_desc)
    return bool(DESCRIPTION_AUTOMATION_REGEX.search(fallback_desc))


TECH_STACK_PATTERNS = [
    ("DevTools", re.compile(r'(?i)\b(devtools|chrome\s*devtools|narzędzia\s+developerskie\s+przeglądarki)\b')),
    ("Postman", re.compile(r'(?i)\bpostman\b')),
    ("Bruno", re.compile(r'(?i)\bbruno\b')),
    ("Insomnia", re.compile(r'(?i)\binsomnia\b')),
    ("REST API", re.compile(r'(?i)\b(rest\s*api|restful|api\s*testing|testy\s*api|testowanie\s*api|rest\s*assured|restassured)\b')),
    ("Swagger", re.compile(r'(?i)\b(swagger|openapi)\b')),
    ("GraphQL", re.compile(r'(?i)\bgraphql\b')),
    ("SoapUI", re.compile(r'(?i)\b(soap|soapui|soap\s*ui)\b')),
    ("BrowserStack", re.compile(r'(?i)\b(browserstack|saucelabs|lambdatest)\b')),
    ("SQL", re.compile(r'(?i)\b(sql|mssql|oracle\s*db|pl/sql|t-sql|bazy\s*danych|baz\s*danych)\b')),
    ("PostgreSQL", re.compile(r'(?i)\b(postgresql|postgres)\b')),
    ("MySQL", re.compile(r'(?i)\bmysql\b')),
    ("DBeaver", re.compile(r'(?i)\b(dbeaver|datagrip|pgadmin)\b')),
    ("Git", re.compile(r'(?i)\b(git|github|gitlab|bitbucket)\b')),
    ("Jira", re.compile(r'(?i)\b(jira|azure\s*boards)\b')),
    ("Xray", re.compile(r'(?i)\bxray\b')),
    ("TestRail", re.compile(r'(?i)\btestrail\b')),
    ("Zephyr", re.compile(r'(?i)\b(zephyr|qtest)\b')),
    ("Confluence", re.compile(r'(?i)\bconfluence\b')),
    ("Grafana", re.compile(r'(?i)\b(grafana|kibana|datadog|new\s*relic|sentry)\b')),
    ("GTmetrix", re.compile(r'(?i)\b(gtmetrix|lighthouse|pagespeed)\b')),
    ("Figma", re.compile(r'(?i)\bfigma\b')),
    ("Charles Proxy", re.compile(r'(?i)\b(charles\s*proxy|fiddler|wireshark|proxyman)\b')),
    ("ISTQB", re.compile(r'(?i)\bistqb\b')),
    ("Linux", re.compile(r'(?i)\b(linux|bash|unix)\b')),
    ("Docker", re.compile(r'(?i)\b(docker|kubernetes|k8s)\b')),
    ("CI/CD", re.compile(r'(?i)\b(ci/cd|jenkins|gitlab\s*ci|github\s*actions|azure\s*devops|bamboo|teamcity)\b')),
    ("Mobile", re.compile(r'(?i)\b(mobile|android|ios|testy\s*mobilne|mobiln\w*)\b')),
    ("Web / E2E", re.compile(r'(?i)\b(e2e|end-to-end|web\s*testing|testy\s*webowe)\b')),
    ("E-commerce", re.compile(r'(?i)\b(e-commerce|ecommerce|magento|shopware|shopify)\b')),
    ("ERP / Banking", re.compile(r'(?i)\b(erp|sap|banking|bankow\w*|fintech|płatno\w*|payment\w*|ubezpiecz\w*|insurance|guidewire)\b')),
    ("JavaScript", re.compile(r'(?i)\bjavascript\b')),
    ("TypeScript", re.compile(r'(?i)\btypescript\b')),
    ("Python", re.compile(r'(?i)\b(python|pytest)\b')),
    ("Java", re.compile(r'(?i)\bjava\b(?!\s*script)')),
    ("C#", re.compile(r'(?i)(\bc#|csharp|\.net\b)')),
    ("Playwright", re.compile(r'(?i)\bplaywright\b')),
    ("Cypress", re.compile(r'(?i)\bcypress\b')),
    ("Selenium", re.compile(r'(?i)\bselenium\b')),
    ("Appium", re.compile(r'(?i)\bappium\b')),
    ("JMeter", re.compile(r'(?i)\bjmeter\b')),
    ("k6", re.compile(r'(?i)\b(k6|grafana\s*k6|gatling|locust)\b')),
    ("BDD", re.compile(r'(?i)\b(bdd|cucumber|gherkin|specflow|behave)\b')),
    ("Robot Framework", re.compile(r'(?i)\brobot\s*framework\b')),
]


def extract_tech_stack(text: str, max_tags: int = 8, portal_skills: Optional[List[str]] = None) -> List[str]:
    """
    Extract canonical required QA tech stack tags.
    1. If structured `portal_skills` (from portal's Tech Stack / Must-have menu) are provided,
       they are placed first (normalized and deduplicated).
    2. Text is stripped of all 'Nice to have' / 'Mile widziane' / 'Oferujemy' sections before matching.
    3. Matched tags from required text are ordered by their first appearance in the required text.
    """
    result: List[str] = []

    if portal_skills:
        for raw_s in portal_skills:
            norm = clean_and_normalize_skill_tag(raw_s)
            if norm and norm.lower() not in [x.lower() for x in result]:
                result.append(norm)
                if len(result) >= max_tags:
                    return result
        # If the portal's structured required-skills menu already gave >= 2 specific skills,
        # return those exact menu skills without diluting them with free-text guesses.
        if len(result) >= 2:
            return result[:max_tags]

    if not text:
        return result

    required_text = strip_nice_to_have_and_perks(text)

    # Prioritize explicit "Technologie i narzędzia" / "Wymagane" / "Wymagania" section if present
    priority_slice = ""
    m_prio = re.search(
        r'(?is)\b(technologie\s+i\s+narzędzia|technologie,\s*których\s+używamy|wymagane|nasze\s+wymagania|wymagania|expected\s+technologies|must\s+have|our\s+requirements|requirements)\b.*',
        required_text
    )
    if m_prio:
        priority_slice = m_prio.group(0)

    matches_with_pos = []
    for label, pattern in TECH_STACK_PATTERNS:
        if label.lower() in [x.lower() for x in result]:
            continue
        # Avoid redundant "SQL" if "PostgreSQL" or "MySQL" is already in portal_skills, or keep both if distinct
        m_p = pattern.search(priority_slice) if priority_slice else None
        if m_p:
            # Priority group 0: matched inside explicit Tech Stack / Requirements section
            matches_with_pos.append((0, m_p.start(), label))
        else:
            m_full = pattern.search(required_text)
            if m_full:
                matches_with_pos.append((1, m_full.start(), label))

    matches_with_pos.sort(key=lambda item: (item[0], item[1]))

    for _, _, label in matches_with_pos:
        if label.lower() not in [x.lower() for x in result]:
            result.append(label)
            if len(result) >= max_tags:
                break

    return result

def compute_match_score(job: Dict[str, Any], pos_keywords_str: str = "", neg_keywords_str: str = "") -> Dict[str, Any]:
    """
    Calculate a 0-100% Match Score based on user's positive/negative keywords,
    work mode (remote/hybrid only; 0 points if on-site), and extracted tech stack.
    Salary disclosure is not part of the match score, and Mobile incurs a -5 penalty.
    """
    title = (job.get('title') or '')
    company = (job.get('company') or '')
    city = (job.get('city') or '')
    tech_stack = (job.get('tech_stack') or '')
    snapshot = (job.get('description_snapshot') or '')
    contract = (job.get('contract_type') or '')

    clean_snap = strip_nice_to_have_and_perks(snapshot)[:4000] if snapshot else ''
    combined_text = f"{title} {company} {city} {tech_stack} {contract} {clean_snap}".lower()

    pos_list = [k.strip() for k in (pos_keywords_str or '').split(',') if k.strip() and k.strip().lower() not in ('mobile', 'android', 'ios')]
    neg_list = [k.strip() for k in (neg_keywords_str or '').split(',') if k.strip()]

    score = 65  # Baseline for valid QA offers that already passed the scraper filter
    matched_pos = []
    matched_neg = []

    # 1. Work mode bonus (0 points if on-site / not even hybrid possible)
    city_l = city.lower()
    if 'remote' in city_l or 'zdaln' in city_l:
        if '/' in city_l or 'hybrid' in city_l or 'hybryd' in city_l:
            score += 6
        else:
            score += 11
    elif 'hybrid' in city_l or 'hybryd' in city_l:
        score += 5

    # 2. Positive keywords match
    pos_bonus = 0
    for kw in pos_list:
        kw_l = kw.lower()
        if kw_l in combined_text:
            matched_pos.append(kw)
            # Title or tech_stack match weighs slightly more than body text
            if kw_l in title.lower() or kw_l in tech_stack.lower():
                pos_bonus += 7
            else:
                pos_bonus += 4
    score += min(pos_bonus, 24)

    # 3. Mobile penalty (-5 points)
    if re.search(r'(?i)\b(mobile|android|ios|testy\s*mobilne|mobiln\w*)\b', f"{title} {tech_stack} {clean_snap}"):
        score -= 5
        matched_neg.append("Mobile (-5)")

    # 4. Negative keywords penalty
    neg_penalty = 0
    for kw in neg_list:
        kw_l = kw.lower()
        if kw_l in ('mobile', 'android', 'ios'):
            continue  # Already handled by the dedicated -5 mobile rule
        if kw_l in combined_text:
            matched_neg.append(kw)
            if kw_l in title.lower():
                neg_penalty += 22
            else:
                neg_penalty += 12
    score -= neg_penalty

    score = max(8, min(99, score))
    return {
        "score": int(score),
        "matched_positive": matched_pos[:5],
        "matched_negative": matched_neg[:4]
    }


# ==============================================================================
# LinkedIn Recruiter Feed Posts (urn:li:activity:...) Parsing & Evaluation
# ==============================================================================

LI_ACTIVITY_ID_RE = re.compile(r'(?:urn:li:(?:activity|ugcPost|share):|(?:activity|ugcPost|share)-)(\d{18,20})')

CANDIDATE_OPENTOWORK_RE = re.compile(
    r'(?i)(?:'
    r'#opentowork|#openforwork|'
    r'\b(?:szukam|poszukuj[ęe]|rozgl[ąa]dam\s+si[ęe]\s+za)\s+(?:nowej\s+|nowego\s+)?(?:pracy|zlecenia|projektu|wyzwania)\b|'
    r'\b(?:i\s+am|i\'m|im)\s+(?:currently\s+)?looking\s+for\s+a\s+(?:new\s+)?(?:job|role|position|opportunity)\b|'
    r'\bjestem\s+(?:otwart[ya]\s+na\s+nowe\s+propozycje|dost[ęe]pn[ya]\s+od\s+zaraz)\b'
    r')'
)

RECRUITER_HIRING_INTENT_RE = re.compile(
    r'(?i)\b('
    r'szukam\w*|poszukuj\w*|rekrutuj\w*|rekrutacj\w*|zatrudni\w*|do[łl][ąa]cz\s+do|'
    r'wakat\w*|ofert[ayę]\s+pracy|nowy\s+projekt|otwart[ae]\s+rol[ae]|'
    r'we\s+are\s+hiring|we\'re\s+hiring|hiring|looking\s+for|open\s+role|open\s+position|join\s+our|'
    r'aplikuj|napisz\s+do\s+mnie|odezwij\s+si[ęe]|wy[śs]lij\s+cv|dm\s+me|send\s+(?:your\s+)?cv|'
    r'wide[łl]k\w*|stawk\w*|wynagrodzeni\w*|b2b|uop|'
    r'recruiter|rekruter\w*|talent\s+acquisition|sourcer|headhunter|hr\s+partner|people\s+partner'
    r')\b'
)

POST_QA_ROLE_EXTRACT_RE = re.compile(
    r'(?i)\b('
    r'(?:senior\s+|mid\s+|regular\s+|junior\s+|lead\s+)?'
    r'(?:tester\w*\s+manualn\w*|manual\s+qa(?:\s+engineer|\s+tester|\s+specialist)?|'
    r'manual\s+tester\w*|qa\s+manual(?:\s+tester|\s+engineer)?|'
    r'tester\w*\s+oprogramowania|software\s+tester\w*|'
    r'qa\s+engineer\w*|qa\s+tester\w*|qa\s+specialist\w*|qa\s+lead|'
    r'in[żz]ynier\w*\s+jako[śs]ci|specjalist\w*\s+ds\.?\s*test\w*|'
    r'quality\s+assurance(?:\s+engineer|\s+specialist|\s+tester)?|'
    r'uat\s+tester\w*|qc\s+tester\w*)'
    r')\b'
)

POST_EXPLICIT_AUTO_ROLE_RE = re.compile(
    r'(?i)\b('
    r'tester\w*\s+automat\w*|qa\s+automat\w*|automation\s+qa|automation\s+tester|automation\s+engineer|'
    r'test\s+automation\s+engineer|sdet|in[żz]ynier\w*\s+test[óo]w\s+automat\w*|'
    r'automatyk\w*\s+test\w*'
    r')\b'
)


def extract_linkedin_activity_urn(url_or_text: str) -> Optional[str]:
    """Extracts canonical 'urn:li:activity:<id>' from a LinkedIn post URL or HTML snippet."""
    if not url_or_text:
        return None
    m = LI_ACTIVITY_ID_RE.search(url_or_text)
    if m:
        return f"urn:li:activity:{m.group(1)}"
    return None


def decode_linkedin_activity_timestamp(urn_or_url: str) -> tuple[Optional[str], Optional[float]]:
    """
    Decodes the 64-bit Snowflake timestamp embedded in LinkedIn's activity URN (`int(id) >> 22`).
    Returns (iso_datetime_str, hours_ago) in UTC, or (None, None) if invalid.
    """
    from datetime import datetime, timezone
    if not urn_or_url:
        return None, None
    m = re.search(r'(\d{18,20})', str(urn_or_url))
    if not m:
        return None, None
    try:
        act_id = int(m.group(1))
        ts_ms = act_id >> 22
        ts_sec = ts_ms / 1000.0
        # Sanity bounds: between 2020-01-01 and 2035-01-01
        if not (1577836800 <= ts_sec <= 2051222400):
            return None, None
        dt = datetime.fromtimestamp(ts_sec, tz=timezone.utc)
        now = datetime.now(timezone.utc)
        hours_ago = (now - dt).total_seconds() / 3600.0
        return dt.strftime('%Y-%m-%d %H:%M:%S'), round(hours_ago, 1)
    except Exception:
        return None, None


def infer_company_from_headline(author_headline: str, post_text: str = "") -> str:
    """Infers the recruiter's company or agency from their LinkedIn headline or post text."""
    stop_words = {
        'it', 'qa', 'hr', 'poland', 'polska', 'polsce', 'remote', 'praca', 'klienta',
        'warszawa', 'warszawie', 'wrocław', 'wrocławiu', 'kraków', 'krakowie',
        'gdańsk', 'gdańsku', 'gdynia', 'gdyni', 'poznań', 'poznaniu', 'katowice', 'katowicach',
        'energetyce', 'projekcie', 'zespole', 'firmie', 'branży', 'biurze', 'tygodniu', 'miesiącu', 'cv'
    }
    for src in [author_headline or "", post_text or ""]:
        if not src:
            continue
        for m in re.finditer(r'(?:@|\bat\b|\bw\b|\bdla\b)\s+([A-Z0-9][\w\s.&\-]{1,35})', src):
            cand = re.split(r'[|•,\n.!?]', m.group(1))[0].strip()
            if len(cand) >= 2 and cand.lower() not in stop_words and not any(sw == cand.lower().split()[0] for sw in stop_words):
                return cand
    return ""


def evaluate_linkedin_recruiter_post(
    post_text: str,
    author_name: str = "",
    author_headline: str = "",
    url: str = "",
    external_links: List[str] = None
) -> Dict[str, Any]:
    """
    Evaluates whether a LinkedIn feed post is a valid Recruiter post for a Manual QA / Tester role
    (Remote or Pomerania/Tricity) without required test automation.
    Returns dict with {'accepted': bool, 'reject_reason': str, ...extracted fields}.
    """
    text = (post_text or "").strip()
    if len(text) < 25:
        return {"accepted": False, "reject_reason": "Empty or too short"}

    combined_context = f"{author_headline or ''}\n{text}"

    # 1. Reject candidate / #OpenToWork posts
    if CANDIDATE_OPENTOWORK_RE.search(combined_context):
        return {"accepted": False, "reject_reason": "Candidate #OpenToWork post"}

    # 2. Require Recruiter / Hiring Intent
    if not RECRUITER_HIRING_INTENT_RE.search(combined_context):
        return {"accepted": False, "reject_reason": "No hiring intent"}

    # 3. Require QA / Testing Role & Reject Explicit Automation Role Titles
    role_match = POST_QA_ROLE_EXTRACT_RE.search(text)
    has_qa_keywords = bool(role_match or TITLE_REQUIRED_REGEX.search(text))
    if not has_qa_keywords:
        return {"accepted": False, "reject_reason": "Not a QA/Tester post"}

    extracted_role = role_match.group(1).strip() if role_match else "Manual QA / Tester"
    # Normalize Polish genitive/accusative inflections ("Testera Manualnego" -> "Tester Manualny")
    extracted_role = re.sub(r'(?i)\btestera\s+manualnego\b', 'Tester Manualny', extracted_role)
    extracted_role = re.sub(r'(?i)\btester[óo]w\s+manualnych\b', 'Tester Manualny', extracted_role)
    extracted_role = re.sub(r'(?i)\btestera\s+oprogramowania\b', 'Tester Oprogramowania', extracted_role)
    extracted_role = re.sub(r'(?i)\bin[żz]yniera\s+jako[śs]ci\b', 'Inżynier Jakości', extracted_role)
    extracted_role = re.sub(r'(?i)\bspecjalisty\s+ds\.?\s*test[óo]w\b', 'Specjalista ds. Testów', extracted_role)
    # Normalize capitalization cleanly
    if extracted_role.islower():
        extracted_role = extracted_role.title().replace('Qa', 'QA').replace('Uat', 'UAT').replace('Qc', 'QC')

    # If the post explicitly states they are looking for a Test Automation Engineer / SDET (and not a separate manual role)
    has_explicit_manual = bool(re.search(r'(?i)\b(manualn\w*|manual\s+qa|manual\s+tester|testy\s+manualne)\b', text))
    if POST_EXPLICIT_AUTO_ROLE_RE.search(text) and not has_explicit_manual:
        return {"accepted": False, "reject_reason": "Automation role"}

    # 4. Must-Have vs. Nice-to-Have Automation Check
    if is_automation_in_must_have_description(text) and not has_explicit_manual:
        return {"accepted": False, "reject_reason": "Automation in requirements"}
    # Even if 'manual' is mentioned, if must-have section explicitly requires Selenium/Playwright/Cypress
    if is_automation_in_must_have_description(text):
        # Check if automation tool is outside nice-to-have
        clean_must = strip_nice_to_have_and_perks(text)
        if AUTOMATION_TOOLS_REGEX.search(clean_must):
            return {"accepted": False, "reject_reason": "Automation tool required"}

    # 5. Location Check: Remote OR Tricity/Pomerania (or nationwide recruiter post without non-Pomerania office lock)
    is_remote = bool(re.search(r'(?i)\b(remote|zdaln\w*|100%\s*zdalnie|praca\s*zdalna|fully\s*remote|ca[łl]a\s*polska|home\s*office)\b', text))
    m_pom = POMERANIA_REGEX.search(text)
    is_pomerania = bool(m_pom)
    has_other_city = bool(NON_POMERANIA_CITIES_REGEX.search(text))
    is_strict_onsite_or_hybrid = bool(re.search(r'(?i)\b(hybryd\w*|hybrid|stacjonarn\w*|on-?site|z\s+biura\s+w)\b', text))

    if has_other_city and not is_pomerania and not is_remote:
        return {"accepted": False, "reject_reason": "Non-Pomerania location"}
    if has_other_city and is_strict_onsite_or_hybrid and not is_pomerania and not is_remote:
        return {"accepted": False, "reject_reason": "Non-Pomerania hybrid/on-site"}

    if is_pomerania and is_remote:
        city_display = f"{m_pom.group(0).title()} / Remote"
    elif is_pomerania:
        city_display = m_pom.group(0).title()
    elif is_remote:
        city_display = "Remote"
    else:
        # Recruiter post in Poland that didn't restrict to another city
        city_display = "Remote / Poland"

    # 6. Salary & Contract Type Extraction
    pay = "Not given"
    pay_m = PAY_REGEX.search(text)
    if pay_m:
        pay = clean_pay(pay_m.group(0))
    else:
        m_rate = re.search(
            r'(?i)(?:stawka|wide[łl]ki|bud[żz]et|rate|salary)?[:\s]*(?:od|do|up\s*to|max)?\s*'
            r'(\d{2,5}(?:\s*[-–]\s*\d{2,5})?\s*(?:pln|z[łl]|eur|usd)(?:\s*/\s*(?:h|godz\w*|d|dzie[ńn]|md|mies\w*|mc|m-c))?)',
            text
        )
        if m_rate:
            pay = clean_pay(m_rate.group(1))

    has_b2b = bool(re.search(r'(?i)\b(b2b|kontrakt|faktur\w*|netto\s*\+\s*vat)\b', text)) or ('/ h' in pay.lower()) or ('/ d' in pay.lower())
    has_uop = bool(re.search(r'(?i)\b(uop|umow[ae]\s*o\s*prac[eę]|etat)\b', text))
    if has_b2b and has_uop:
        contract_type = "B2B / UoP"
    elif has_b2b:
        contract_type = "B2B"
    elif has_uop:
        contract_type = "UoP"
    else:
        contract_type = "B2B / UoP"

    tech_tags = extract_tech_stack(text, max_tags=8)
    company_inferred = infer_company_from_headline(author_headline, text)

    ext_url = ""
    if external_links:
        for l in external_links:
            if l and not any(x in l.lower() for x in ['linkedin.com/in/', 'linkedin.com/company/', 'linkedin.com/feed/hashtag']):
                ext_url = l
                break
    if not ext_url:
        m_url = re.search(r'(https?://[^\s)\]>"]+)', text)
        if m_url:
            cand_u = m_url.group(1).rstrip('.,;!')
            if 'linkedin.com/feed/update' not in cand_u:
                ext_url = cand_u

    return {
        "accepted": True,
        "reject_reason": "",
        "extracted_role": extracted_role,
        "city": city_display,
        "pay": pay,
        "contract_type": contract_type,
        "tech_stack": ", ".join(tech_tags),
        "company_inferred": company_inferred,
        "external_job_url": ext_url
    }


def extract_quick_summary(title: str, text: str = "", city: str = "") -> List[str]:
    """
    Extracts up to 3 concise summary pills ('w pigułce') from job/post text:
    1. Experience level / years (e.g. '3+ yrs', 'Senior', 'Mid')
    2. English requirement (e.g. 'EN B2', 'EN C1')
    3. Office / remote cadence (e.g. '1x/mc biuro', '100% Remote')
    """
    pills = []
    combined = f"{title or ''}\n{text or ''}"

    # 1. Years of experience or seniority level
    m_yrs = re.search(
        r'(?i)(?:min\.?\s*|at\s+least\s*|minimum\s+)?(\d{1,2})\s*(\+|-\s*\d{1,2})?\s*(?:lat[a]?|years?|yrs?)\s+(?:of\s+)?(?:do[śs]wiadczenia|experience|w\s+testach|in\s+(?:qa|testing))?',
        combined
    )
    if m_yrs:
        yrs = m_yrs.group(1)
        plus = '+' if (m_yrs.group(2) and '+' in m_yrs.group(2)) or 'min' in m_yrs.group(0).lower() or 'least' in m_yrs.group(0).lower() else ''
        pills.append(f"{yrs}{plus} yrs exp")
    else:
        m_lvl = re.search(r'(?i)\b(Senior|Lead|Mid|Regular|Junior)\b', title or '')
        if m_lvl:
            pills.append(m_lvl.group(1).title())

    # 2. English level
    m_en = re.search(
        r'(?i)(?:angielsk\w*|english|j\.?\s*ang\.?)[^\n.]{0,30}?\b(A2|B1|B2|C1|C2)\b|\b(A2|B1|B2|C1|C2)\b[^\n.]{0,20}?(?:angielsk\w*|english)',
        combined
    )
    if m_en:
        lvl = (m_en.group(1) or m_en.group(2)).upper()
        pills.append(f"EN {lvl}")

    # 3. Office cadence / remote nuance
    m_cadence = re.search(
        r'(?i)(?:(\d+\s*[-–]?\s*\d*)\s*(?:dni|raz[y]?|x)\s*(?:w\s+tygodniu|/\s*tyg\.?|a\s+week|/\s*week|w\s+miesi[ąa]cu|/\s*m-?c|a\s+month)[^\n,.]{0,25}?(?:biur\w*|office)|(?:w\s+biurze|office)[^\n,.]{0,25}?(\d+\s*[-–]?\s*\d*)\s*(?:raz[y]?|dni)[^\n,.]{0,20}?(?:miesi[ąa]c\w*|tygodni\w*|month|week))',
        combined
    )
    if m_cadence:
        snippet = re.sub(r'\s+', ' ', m_cadence.group(0)).strip()
        if len(snippet) <= 32:
            pills.append(snippet)
        else:
            pills.append("Hybryda / Biuro okazyjnie")
    elif re.search(r'(?i)\b(100%\s*remote|100%\s*zdalnie|fully\s*remote|w\s+pe[łl]ni\s+zdalna)\b', combined):
        pills.append("100% Remote")
    elif city and 'hybrid' in city.lower():
        pills.append("Hybrid")

    return pills[:3]
