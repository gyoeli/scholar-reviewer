#!/usr/bin/env python3
"""Scholar Research Reviewer — local version.

Imports papers from Google Scholar alert emails (Gmail over IMAP with an app password, read-only)
and from researchers you follow on OpenAlex, stores them in a local SQLite database, and serves a
small reviewer page on http://127.0.0.1:8766 (settings at /settings).

Commands:
  python3 scholar.py review      start the reviewer and open it in your browser
  python3 scholar.py scan        import new Scholar alert emails (never changes Gmail)
  python3 scholar.py follows     import papers by / citing the researchers chosen in Settings
  python3 scholar.py abstracts   fetch missing abstracts (arXiv / OpenAlex)
  python3 scholar.py train       retrain the interest model on your decisions
  python3 scholar.py status      show database counts

Standard library only (Python 3.9+). Linux, macOS and Windows (there: `py scholar.py ...`).
"""
import argparse
import collections
import configparser
import email
import email.policy
import email.utils
try:
    import fcntl  # Linux / macOS
except ImportError:  # Windows
    fcntl = None
    import msvcrt
import getpass
import html
import imaplib
import json
import math
import os
import random
import re
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get('SCHOLAR_DB') or os.path.join(HERE, 'scholar.db')
CONFIG_PATH = os.environ.get('SCHOLAR_CONFIG') or os.path.join(HERE, 'config.ini')
REVIEWER_PATH = os.path.join(HERE, 'reviewer.html')
SETTINGS_PATH = os.path.join(HERE, 'settings.html')
LOCK_PATH = DB_PATH + '.lock'

STATUSES = ('Interested', 'Maybe', 'Not interested')


# ───────────────────────── config & macOS Keychain ─────────────────────────

KEYCHAIN_SERVICE = 'scholar-reviewer'


def keychain_get(account, service=KEYCHAIN_SERVICE):
    if sys.platform != 'darwin':
        return ''
    try:
        r = subprocess.run(
            ['/usr/bin/security', 'find-generic-password', '-s', service, '-a', account, '-w'],
            capture_output=True, text=True, timeout=5,
        )
        return r.stdout.strip() if r.returncode == 0 else ''
    except Exception:
        return ''


def keychain_set(account, secret, service=KEYCHAIN_SERVICE):
    if sys.platform != 'darwin':
        raise RuntimeError('macOS Keychain is only available on macOS')
    r = subprocess.run(
        ['/usr/bin/security', 'add-generic-password', '-U', '-s', service, '-a', account, '-w', secret],
        capture_output=True, text=True, timeout=10,
    )
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout or 'Failed to save to macOS Keychain').strip())


def keychain_delete(account, service=KEYCHAIN_SERVICE):
    if sys.platform != 'darwin':
        raise RuntimeError('macOS Keychain is only available on macOS')
    subprocess.run(
        ['/usr/bin/security', 'delete-generic-password', '-s', service, '-a', account],
        capture_output=True, text=True, timeout=10,
    )


def _resolve_secret(env_name, ini_value, keychain_account):
    ev = (os.environ.get(env_name) or '').strip()
    if ev:
        return ev, 'env:' + env_name
    iv = (ini_value or '').strip()
    if iv.lower().startswith('keychain:'):
        acct = iv.split(':', 1)[1].strip() or keychain_account
        val = keychain_get(acct)
        return val, ('macOS Keychain (%s)' % acct) if val else 'missing (macOS Keychain)'
    if iv:
        return iv, 'config.ini'
    val = keychain_get(keychain_account)
    if val:
        return val, 'macOS Keychain (%s)' % keychain_account
    return '', 'not set'


def _blank_ini_key(section, key):
    if not os.path.isfile(CONFIG_PATH):
        return False
    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
        lines = f.readlines()
    in_sec = False
    changed = False
    out = []
    for line in lines:
        s = line.strip()
        if s.startswith('[') and s.endswith(']'):
            in_sec = (s[1:-1].strip().lower() == section.lower())
        elif in_sec and re.match(r'^' + re.escape(key) + r'\s*=', s, re.I):
            out.append('%s =\n' % key)
            changed = True
            continue
        out.append(line)
    if changed:
        with open(CONFIG_PATH, 'w', encoding='utf-8') as f:
            f.writelines(out)
        try:
            os.chmod(CONFIG_PATH, 0o600)
        except OSError:
            pass
    return changed


def load_config():
    cp = configparser.ConfigParser()
    cp.read_dict({
        'gmail': {'user': '', 'app_password': '', 'host': 'imap.gmail.com'},
        'scan': {'sender': 'scholaralerts-noreply@google.com', 'auto': 'true',
                 'daily_time': '07:00'},
        'abstracts': {'contact_email': '', 'openalex_api_key': ''},
        'review': {'port': '8766'},
        'vault': {
            'path': '',
            'queue_file': 'References to Capture.md',
            'kb_concepts_weight': '2.0',
            'kb_claims_weight': '2.0',
            'kb_literature_weight': '1.0',
            'kb_papers_weight': '3.0',
            'kb_prior_strength': '50',
            'miyo_url': 'http://127.0.0.1:8742',
            'miyo_folder': 'Work-Vault',
        },
    })
    cp.read(CONFIG_PATH, encoding='utf-8-sig')  # utf-8-sig: Windows Notepad may add a BOM
    app_pw_raw, app_pw_src = _resolve_secret('SCHOLAR_APP_PASSWORD', cp['gmail']['app_password'], 'gmail_app_password')
    oa_key, oa_src = _resolve_secret('SCHOLAR_OPENALEX_KEY', cp['abstracts']['openalex_api_key'], 'openalex_api_key')
    return {
        'user': os.environ.get('SCHOLAR_GMAIL_USER') or cp['gmail']['user'].strip(),
        # Gmail app password (myaccount.google.com/apppasswords): read mail over IMAP, no weekly re-login.
        'app_password': re.sub(r'\s+', '', app_pw_raw),
        'app_password_source': app_pw_src,
        'host': cp['gmail']['host'].strip(),
        'sender': cp['scan']['sender'].strip().lower(),
        'archive': False,
        'auto': cp['scan'].getboolean('auto'),
        'daily_time': cp['scan']['daily_time'].strip(),
        'contact_email': cp['abstracts']['contact_email'].strip(),
        'openalex_key': oa_key,
        'openalex_key_source': oa_src,
        'port': cp['review'].getint('port'),
        'vault_path': os.path.expanduser(os.environ.get('SCHOLAR_VAULT_PATH') or cp['vault']['path'].strip()),
        'vault_queue_file': cp['vault']['queue_file'].strip() or 'References to Capture.md',
        'kb_concepts_weight': cp['vault'].getfloat('kb_concepts_weight'),
        'kb_claims_weight': cp['vault'].getfloat('kb_claims_weight'),
        'kb_literature_weight': cp['vault'].getfloat('kb_literature_weight'),
        'kb_papers_weight': cp['vault'].getfloat('kb_papers_weight'),
        'kb_prior_strength': cp['vault'].getfloat('kb_prior_strength'),
        'miyo_url': cp['vault']['miyo_url'].strip().rstrip('/'),
        'miyo_folder': cp['vault']['miyo_folder'].strip() or 'Work-Vault',
    }


def gmail_ready(cfg):
    """Gmail can be read: an app password (IMAP), or a Google sign-in (token.json from gmail_client.py)."""
    return bool(cfg.get('app_password') and cfg.get('user')) or os.path.isfile(os.path.join(HERE, 'token.json'))


def require_gmail(cfg):
    if not gmail_ready(cfg):
        raise RuntimeError('Gmail is not set up: put your Gmail address and an app password under [gmail] in config.ini.')


# ───────────────────────── small helpers ─────────────────────────

def utcnow():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def norm(s):
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return re.sub(r'[^a-z0-9]', '', s)


def plain(s):
    return re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]*>', ' ', s or ''))).strip()


def query_param(url, name):
    try:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(str(url or '')).query, keep_blank_values=True)
    except ValueError:
        return ''
    v = q.get(name)
    return v[0] if v else ''


def arxiv_id(s):
    m = re.search(
        r'(?:arxiv[:/]|arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.)(\d{4}\.\d{4,5}|[a-z-]+/\d{7})(?:v\d+)?',
        str(s or ''), re.I,
    )
    return m.group(1) if m else ''


def doi_of(s):
    m = re.search(r'10\.\d{4,9}/[^\s?#<>"\']+', str(s or ''), re.I)
    return re.sub(r'[.,;)\]]+$', '', m.group(0)).lower() if m else ''


def paper_keys(p):
    keys = []
    joined = ' '.join(str(p.get(k) or '') for k in ('id', 'url', 'publication'))
    a, d = arxiv_id(joined), doi_of(joined)
    g = query_param(p.get('scholar_url'), 'd')
    if a:
        keys.append('arxiv:' + a)
    if d:
        keys.append('doi:' + d)
    if re.fullmatch(r'\d+', g or ''):
        keys.append('scholar:' + g)
    if p.get('title') and norm(p['title']):
        keys.append('title:' + norm(p['title']))
    if p.get('id'):
        keys.append(str(p['id']))
    keys += p.get('extra_keys') or []
    return list(dict.fromkeys(keys))


def add_unique(a, b):
    items = []
    for x in (a, b):
        items += [y.strip() for y in str(x or '').split(' | ')]
    return ' | '.join(dict.fromkeys(y for y in items if y))


def min_date(a, b):
    return b if not a else a if not b else min(a, b)


def max_date(a, b):
    return b if not a else a if not b else max(a, b)


def alert_type(subject):
    s = str(subject or '').lower()
    if 'citation' in s:
        return 'Citation'
    if 'related research' in s:
        return 'Related research'
    if 'new articles' in s:
        return 'New articles'
    if 'new results' in s:
        return 'Search alert'
    return 'Other'


# ───────────────────────── Scholar email parser ─────────────────────────

A_RE = re.compile(r'<a\b([^>]*)>(.*?)</a>', re.I | re.S)
HREF_RE = re.compile(r'''\bhref\s*=\s*["']([^"']+)["']''', re.I)
# Scholar puts "Authors - Venue, Year" (or just "Authors") in a green div right after the title link.
AUTHORS_RE = re.compile(r'<div[^>]*color\s*:\s*#006621[^>]*>(.*?)</div>', re.I | re.S)
SNIPPET_RE = re.compile(r'<div[^>]*class=["\'][^"\']*gse_alrt_sni[^"\']*["\'][^>]*>(.*?)</div>', re.I | re.S)
FOOTER_RE = re.compile(r'This message was sent by Google Scholar|See all recommendations|Cancel alert|<hr\b', re.I)
SKIP_LINE_RE = re.compile(r'^(?:Save|Quick read|Cites:|Twitter|LinkedIn|Facebook)\b', re.I)


def parse_scholar(h):
    """Extract papers from the HTML body of one Scholar alert email."""
    links = []
    for m in A_RE.finditer(h):
        hm = HREF_RE.search(m.group(1))
        if not hm:
            continue
        u = html.unescape(hm.group(1))
        if not re.search(r'scholar\.google\.[a-z.]+/scholar_url\?', u, re.I):
            continue
        if query_param(u, 'oi') != 'scholaralrt' or not re.fullmatch(r'\d+', query_param(u, 'pos')):
            continue
        title = re.sub(r'^\[(?:PDF|HTML|CITATION|BOOK|B)\]\s*', '', plain(m.group(2)), flags=re.I)
        if len(title) < 8:
            continue
        links.append({'title': title, 'url': u, 'start': m.start(), 'end': m.end()})

    seen, out = set(), []
    for i, l in enumerate(links):
        section = h[l['end']:links[i + 1]['start'] if i + 1 < len(links) else len(h)]
        if i + 1 == len(links):
            f = FOOTER_RE.search(section)
            if f:
                section = section[:f.start()]
        t = re.sub(r'<br\s*/?>', '\n', section, flags=re.I)
        t = re.sub(r'</(?:div|p|tr|td|table|h3|li)>', '\n', t, flags=re.I)
        t = html.unescape(re.sub(r'<[^>]+>', ' ', t))
        lines = [x for x in (re.sub(r'\s+', ' ', y).strip() for y in t.split('\n')) if x]
        am = AUTHORS_RE.search(section)
        if am:
            meta = re.sub(r'\s+', ' ', html.unescape(re.sub(r'<[^>]+>', ' ', am.group(1)))).strip()
        else:  # older/other layouts: first line before the snippet that looks like "Authors - Venue"
            sn0 = SNIPPET_RE.search(section)
            head = plain(section[:sn0.start()]) if sn0 else None
            meta = next((x for x in lines if re.search(r'\s[-–]\s', x) and (head is None or x in head)), '')
        parts = re.split(r'\s[-–]\s', meta) if meta else ['']
        years = re.findall(r'\b(?:19|20)\d{2}\b', meta)
        cite = re.search(r'Cites:\s*(.*?)(?:\s+Save\b|\s+Quick read\b|$)', plain(section), re.I)
        sn = SNIPPET_RE.search(section)
        if sn:
            snippet = plain(sn.group(1))
        else:
            start = lines.index(meta) + 1 if meta in lines else 0
            snippet = ' '.join([x for x in lines[start:] if not SKIP_LINE_RE.match(x)][:10])
        p = {
            'title': l['title'],
            'authors': parts[0].strip(),
            'publication': ' - '.join(parts[1:]).strip(),
            'year': years[-1] if years else '',
            'url': query_param(l['url'], 'url') or l['url'],
            'scholar_url': l['url'],
            'snippet': snippet[:2000],
            'cited_work': cite.group(1).strip()[:500] if cite else '',
        }
        p['id'] = (paper_keys(p) or ['title:' + norm(p['title'])])[0]
        k = norm(p['title'])
        if not k or k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


# ───────────────────────── database ─────────────────────────

SCHEMA = """
CREATE TABLE IF NOT EXISTS papers(
  paper_id INTEGER PRIMARY KEY,
  canonical_key TEXT NOT NULL UNIQUE,
  title TEXT NOT NULL,
  title_key TEXT NOT NULL,
  authors TEXT NOT NULL DEFAULT '',
  year TEXT NOT NULL DEFAULT '',
  publication TEXT NOT NULL DEFAULT '',
  url TEXT NOT NULL DEFAULT '',
  scholar_url TEXT NOT NULL DEFAULT '',
  snippet TEXT NOT NULL DEFAULT '',
  first_seen TEXT,
  last_seen TEXT,
  alert_types TEXT NOT NULL DEFAULT '',
  alert_subjects TEXT NOT NULL DEFAULT '',
  cited_works TEXT NOT NULL DEFAULT '',
  abstract TEXT NOT NULL DEFAULT '',
  abstract_source TEXT NOT NULL DEFAULT '',
  abstract_status TEXT NOT NULL DEFAULT 'Pending',
  created_at TEXT
);
CREATE TABLE IF NOT EXISTS aliases(
  alias TEXT PRIMARY KEY,
  paper_id INTEGER NOT NULL REFERENCES papers(paper_id)
);
CREATE TABLE IF NOT EXISTS mentions(
  mention_id INTEGER PRIMARY KEY,
  paper_id INTEGER NOT NULL REFERENCES papers(paper_id),
  email_id TEXT NOT NULL,
  email_date TEXT,
  subject TEXT,
  alert_type TEXT,
  cited_work TEXT,
  paper_title TEXT,
  title_key TEXT NOT NULL,
  UNIQUE(email_id, title_key)
);
CREATE INDEX IF NOT EXISTS mentions_paper ON mentions(paper_id);
CREATE TABLE IF NOT EXISTS emails(
  email_id TEXT PRIMARY KEY,
  email_date TEXT,
  subject TEXT,
  papers_found INTEGER,
  processed_at TEXT
);
CREATE TABLE IF NOT EXISTS decisions(
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id),
  status TEXT NOT NULL CHECK(status IN ('Interested','Maybe','Not interested')),
  priority TEXT NOT NULL DEFAULT '',
  notes TEXT NOT NULL DEFAULT '',
  reviewed_at TEXT,
  rating INTEGER
);
CREATE TABLE IF NOT EXISTS errors(
  error_id INTEGER PRIMARY KEY,
  ref TEXT,
  kind TEXT,
  error TEXT,
  at TEXT
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS cited_titles(  -- full titles for "Cites: ..." titles that Scholar cut off with "…"
  short TEXT PRIMARY KEY,
  full TEXT NOT NULL DEFAULT '',          -- '' = looked up, not found
  checked_at TEXT
);
CREATE TABLE IF NOT EXISTS follows(
  author_id TEXT PRIMARY KEY,          -- OpenAlex author id, e.g. A5020769134
  name TEXT NOT NULL,
  institution TEXT NOT NULL DEFAULT '',
  papers INTEGER NOT NULL DEFAULT 1,   -- import papers they wrote
  citations INTEGER NOT NULL DEFAULT 0,-- import papers that cite their work
  since TEXT NOT NULL,                 -- only papers published on/after this date (YYYY-MM-DD)
  added_at TEXT,
  last_import TEXT,
  last_result TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS paper_scores(  -- interest model: how well each paper matches your past "Interested" choices
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id) ON DELETE CASCADE,
  score REAL NOT NULL,
  top_pct REAL NOT NULL,               -- 1 = in the best-matching 1% of all papers
  kb_terms TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS captures(
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  captured_at TEXT
);
CREATE TABLE IF NOT EXISTS miyo_cache(
  paper_id INTEGER PRIMARY KEY REFERENCES papers(paper_id) ON DELETE CASCADE,
  score REAL NOT NULL DEFAULT 0,
  matches_json TEXT NOT NULL DEFAULT '[]',
  updated_at TEXT
);
"""


def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA busy_timeout=30000')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.executescript(SCHEMA)
    cols = {r[1] for r in conn.execute('PRAGMA table_info(paper_scores)')}
    if 'kb_terms' not in cols:
        conn.execute("ALTER TABLE paper_scores ADD COLUMN kb_terms TEXT NOT NULL DEFAULT ''")
    dcols = {r[1] for r in conn.execute('PRAGMA table_info(decisions)')}
    if 'rating' not in dcols:
        conn.execute('ALTER TABLE decisions ADD COLUMN rating INTEGER')
    return conn


def get_meta(conn, key):
    r = conn.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return r[0] if r else None


def set_meta(conn, key, value):
    with conn:
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     (key, value))


def log_error(conn, ref, kind, err):
    with conn:
        conn.execute('INSERT INTO errors(ref,kind,error,at) VALUES(?,?,?,?)', (str(ref), kind, str(err)[:2000], utcnow()))


class Busy(Exception):
    pass


class JobLock:
    """Cross-process lock so `scan`, `abstracts` and `init` never run at the same time."""

    def __enter__(self):
        self.f = open(LOCK_PATH, 'a+')
        try:
            if fcntl:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)  # lock the first byte, fail at once if taken
        except OSError:  # BlockingIOError on Linux/macOS, PermissionError on Windows
            self.f.close()
            raise Busy('Another scan / abstracts job is already running')
        return self

    def __exit__(self, *exc):
        if fcntl:
            fcntl.flock(self.f, fcntl.LOCK_UN)
        else:
            self.f.seek(0)
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        self.f.close()


# ───────────────────────── importing one email ─────────────────────────

class NotScholar(Exception):
    pass


class NoPapers(Exception):
    pass


def email_date_iso(msg):
    try:
        d = email.utils.parsedate_to_datetime(str(msg.get('Date')))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except Exception:
        return utcnow()


def store_paper(conn, p, source_id, date, subject, atype):
    """Save one paper sighting (from an alert email or an OpenAlex follow), merging with known papers.
    Call inside a transaction. Returns (new_paper, new_mention) as 0/1. Re-storing the same sighting changes nothing."""
    keys = paper_keys(p)
    pid = None
    for k in keys:
        r = conn.execute('SELECT paper_id FROM aliases WHERE alias=?', (k,)).fetchone()
        if r:
            pid = r[0]
            break
    new_paper = 0
    if pid is None:
        cur = conn.execute(
            'INSERT INTO papers(canonical_key,title,title_key,authors,year,publication,url,scholar_url,'
            'snippet,first_seen,last_seen,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
            (p['id'], p['title'], norm(p['title']), p['authors'], p['year'], p['publication'], p['url'],
             p['scholar_url'], p['snippet'], date, date, utcnow()))
        pid = cur.lastrowid
        new_paper = 1
    else:
        # Fill in anything the first sighting was missing.
        conn.execute(
            "UPDATE papers SET authors=CASE WHEN authors='' THEN ? ELSE authors END,"
            " year=CASE WHEN year='' THEN ? ELSE year END,"
            " publication=CASE WHEN publication='' THEN ? ELSE publication END,"
            " url=CASE WHEN url='' THEN ? ELSE url END,"
            " snippet=CASE WHEN length(snippet)<length(?) THEN ? ELSE snippet END"
            " WHERE paper_id=?",
            (p['authors'], p['year'], p['publication'], p['url'], p['snippet'], p['snippet'], pid))
    if p.get('abstract'):  # OpenAlex results come with the full abstract
        conn.execute("UPDATE papers SET abstract=?,abstract_source=?,abstract_status='Complete' "
                     "WHERE paper_id=? AND abstract_status!='Complete'", (p['abstract'], p['abstract_source'], pid))
    conn.executemany('INSERT OR IGNORE INTO aliases(alias,paper_id) VALUES(?,?)', [(k, pid) for k in keys])
    cur = conn.execute(
        'INSERT OR IGNORE INTO mentions(paper_id,email_id,email_date,subject,alert_type,cited_work,'
        'paper_title,title_key) VALUES(?,?,?,?,?,?,?,?)',
        (pid, source_id, date, subject, atype, p['cited_work'], p['title'], norm(p['title'])))
    new_mention = cur.rowcount
    if not new_mention:  # already recorded (e.g. a daily follow import finding the same paper again): nothing changes
        return new_paper, new_mention
    r = conn.execute('SELECT first_seen,last_seen,alert_types,alert_subjects,cited_works FROM papers '
                     'WHERE paper_id=?', (pid,)).fetchone()
    conn.execute('UPDATE papers SET first_seen=?,last_seen=?,alert_types=?,alert_subjects=?,cited_works=? '
                 'WHERE paper_id=?',
                 (min_date(r[0], date), max_date(r[1], date), add_unique(r[2], atype),
                  add_unique(r[3], subject), add_unique(r[4], p['cited_work']), pid))
    return new_paper, new_mention


def process_message(conn, email_id, raw, sender):
    """Store all papers from one raw email. Idempotent: re-importing the same email changes nothing."""
    msg = email.message_from_bytes(raw, policy=email.policy.default)
    frm = email.utils.parseaddr(str(msg.get('From', '')))[1].lower()
    if frm != sender:
        raise NotScholar('Not from %s (from %s)' % (sender, frm))
    subject = str(msg.get('Subject', '') or '')
    date = email_date_iso(msg)
    body = msg.get_body(preferencelist=('html',))
    if body is None:
        raise NoPapers('No HTML body')
    found = parse_scholar(body.get_content())
    if not found:
        raise NoPapers('No papers extracted')
    atype = alert_type(subject)
    new_papers = new_mentions = 0
    with conn:
        for p in found:
            np, nm = store_paper(conn, p, email_id, date, subject, atype)
            new_papers += np
            new_mentions += nm
        conn.execute('INSERT INTO emails(email_id,email_date,subject,papers_found,processed_at) VALUES(?,?,?,?,?) '
                     'ON CONFLICT(email_id) DO UPDATE SET papers_found=excluded.papers_found,'
                     'processed_at=excluded.processed_at',
                     (email_id, date, subject, len(found), utcnow()))
    return {'found': len(found), 'new_papers': new_papers, 'new_mentions': new_mentions}


# ───────────────────────── Gmail over IMAP ─────────────────────────

def run_init(cfg, force=False, confirm=None, gmail_factory=None):
    return run_scan(cfg, gmail_factory=gmail_factory)


GMAIL_RATE_WAITS = (60, 60, 90, 120, 180)  # seconds; Gmail's limit is per minute, so wait a full window


def gmail_rate_limited(e):
    """True for Gmail's short-term rate limits (worth waiting out), not daily quotas or other errors."""
    status = getattr(getattr(e, 'resp', None), 'status', None)
    if status == 429:
        return True
    content = getattr(e, 'content', b'') or b''
    if isinstance(content, bytes):
        content = content.decode('utf-8', 'replace')
    return status == 403 and ('rateLimitExceeded' in content or 'userRateLimitExceeded' in content)


def gmail_execute(make_request, sleep=time.sleep, waits=GMAIL_RATE_WAITS):
    """Run a Gmail API request, waiting out per-minute rate limits instead of failing the whole scan."""
    from googleapiclient.errors import HttpError
    for attempt in range(len(waits) + 1):
        try:
            return make_request().execute(num_retries=3)
        except HttpError as e:
            if not gmail_rate_limited(e) or attempt == len(waits):
                raise
            sleep(waits[attempt])


IMAP_LIST_RE = re.compile(rb'\((?P<flags>[^)]*)\) "(?:[^"]*)" (?P<name>.+)$')
IMAP_MSGID_RE = re.compile(rb'X-GM-MSGID (\d+)')
IMAP_UID_RE = re.compile(rb'UID (\d+)')


def imap_all_mail(M):
    """Gmail's "All Mail" folder (its name depends on the account language), so archived alerts count too."""
    typ, boxes = M.list()
    for b in boxes or []:
        m = IMAP_LIST_RE.match(b or b'')
        if m and b'\\All' in m.group('flags'):
            return m.group('name').decode()
    return '"[Gmail]/All Mail"'


def run_scan_imap(cfg, progress=None, imap_factory=None):
    """Same as run_scan, reading Gmail over IMAP with an app password. Read-only: the folder is opened
    read-only and bodies are fetched with BODY.PEEK, so nothing is marked read or moved."""
    user, account = cfg['user'], cfg['user'].lower()
    with JobLock():
        M = (imap_factory or (lambda: imaplib.IMAP4_SSL(cfg.get('host') or 'imap.gmail.com', timeout=60)))()
        try:
            try:
                M.login(user, cfg['app_password'])
            except imaplib.IMAP4.error as e:
                raise RuntimeError('Gmail did not accept the app password for %s (%s). Check [gmail] user and '
                                   'app_password in config.ini, or create a new one at '
                                   'myaccount.google.com/apppasswords.' % (user, e))
            typ, _ = M.select(imap_all_mail(M), readonly=True)
            if typ != 'OK':
                raise RuntimeError('Could not open the Gmail "All Mail" folder')
            conn = db()
            try:
                previous = get_meta(conn, 'gmail_account')
                if previous and previous.lower() != account:
                    raise RuntimeError('Gmail account differs from database account')
                set_meta(conn, 'gmail_account', user)
                typ, data = M.uid('SEARCH', 'X-GM-RAW', '"from:%s"' % cfg['sender'])
                uids = (data[0] or b'').split() if typ == 'OK' else []
                # Gmail's X-GM-MSGID is the same number the API version stored, so nothing is imported twice.
                ids = []
                for i in range(0, len(uids), 500):
                    typ, rows = M.uid('FETCH', b','.join(uids[i:i + 500]).decode(), '(X-GM-MSGID)')
                    for row in rows or []:
                        line = row[0] if isinstance(row, tuple) else row
                        mm, mu = IMAP_MSGID_RE.search(line or b''), IMAP_UID_RE.search(line or b'')
                        if mm and mu:
                            ids.append((mm.group(1).decode(), mu.group(1).decode()))
                known = {r[0] for r in conn.execute('SELECT email_id FROM emails')}
                ids = [(eid, uid) for eid, uid in dict(ids).items() if eid not in known]
                st = dict(total=len(ids), done=0, emails=0, papers=0, mentions=0, archived=0, errors=0, skipped=0)
                if progress: progress(st)
                for eid, uid in ids:
                    try:
                        typ, data = M.uid('FETCH', uid, '(BODY.PEEK[])')
                        raw = next((d[1] for d in data or [] if isinstance(d, tuple)), None)
                        if typ != 'OK' or raw is None:
                            raise RuntimeError('Could not read message %s' % eid)
                        res = process_message(conn, eid, raw, cfg['sender'])
                        st['emails'] += 1
                        st['papers'] += res['new_papers']
                        st['mentions'] += res['new_mentions']
                    except NotScholar:
                        st['skipped'] += 1
                    except (imaplib.IMAP4.abort, OSError):
                        raise
                    except Exception as e:
                        log_error(conn, eid, 'scan', e)
                        st['errors'] += 1
                    st['done'] += 1
                    if progress: progress(st)
                set_meta(conn, 'init_done', utcnow())
                set_meta(conn, 'last_scan', utcnow())
                set_meta(conn, 'last_scan_summary', json.dumps(st))
                return st
            finally:
                conn.close()
        finally:
            try:
                M.logout()
            except Exception:
                pass


def run_scan(cfg, progress=None, gmail_factory=None, sleep=time.sleep):
    if cfg.get('app_password') and not gmail_factory:
        return run_scan_imap(cfg, progress)
    require_gmail(cfg)
    import base64
    if gmail_factory is None:
        try:  # older Google sign-in method (token.json); not needed with an app password
            from gmail_client import get_gmail_service
        except ImportError:
            raise RuntimeError('Gmail is not set up: put your Gmail address and an app password under [gmail] in config.ini.')
    with JobLock():
        service = (gmail_factory or get_gmail_service)()
        users = service.users()
        account = users.getProfile(userId='me').execute()['emailAddress']
        conn = db()
        try:
            previous = get_meta(conn, 'gmail_account')
            if previous and previous.lower() != account.lower():
                raise RuntimeError('Gmail account differs from database account')
            if cfg['user'] and cfg['user'].lower() != account.lower():
                raise RuntimeError('Gmail account differs from configured account')
            set_meta(conn, 'gmail_account', account)
            ids = []
            page = None
            while True:
                r = gmail_execute(lambda: users.messages().list(
                    userId='me', q='from:' + cfg['sender'], maxResults=500, pageToken=page), sleep)
                ids.extend(m['id'] for m in r.get('messages', []))
                page = r.get('nextPageToken')
                if not page:
                    break
            known = {r[0] for r in conn.execute('SELECT email_id FROM emails')}
            ids = [i for i in dict.fromkeys(ids) if str(int(i, 16)) not in known]
            st = dict(total=len(ids), done=0, emails=0, papers=0, mentions=0, archived=0, errors=0, skipped=0)
            if progress: progress(st)
            for mid in ids:
                eid = str(int(mid, 16))
                try:
                    r = gmail_execute(lambda: users.messages().get(userId='me', id=mid, format='raw'), sleep)
                    raw = base64.urlsafe_b64decode(r['raw'] + '=' * (-len(r['raw']) % 4))
                    res = process_message(conn, eid, raw, cfg['sender'])
                    st['emails'] += 1
                    st['papers'] += res['new_papers']
                    st['mentions'] += res['new_mentions']
                except NotScholar:
                    st['skipped'] += 1
                except Exception as e:
                    from googleapiclient.errors import HttpError
                    if isinstance(e, HttpError): raise
                    log_error(conn, eid, 'scan', e)
                    st['errors'] += 1
                st['done'] += 1
                if progress: progress(st)
            set_meta(conn, 'init_done', utcnow())
            set_meta(conn, 'last_scan', utcnow())
            set_meta(conn, 'last_scan_summary', json.dumps(st))
            return st
        finally:
            conn.close()


class RateLimited(RuntimeError):
    """A source keeps refusing requests (HTTP 429/503); stop and try again on a later run."""


HTTP_RATE_WAITS = (5, 20, 60, 120)  # seconds between retries when no Retry-After is given
HTTP_MAX_WAIT = 300                 # a longer Retry-After means a daily limit: give up for this run


def retry_after_seconds(value):
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def http_get(url, accept='application/json', contact='', sleep=time.sleep, waits=HTTP_RATE_WAITS, headers=None):
    ua = 'scholar-reviewer/1.0' + (' (mailto:%s)' % contact if contact else '')
    req = urllib.request.Request(url, headers=dict({'User-Agent': ua, 'Accept': accept}, **(headers or {})))
    for attempt in range(len(waits) + 1):
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            if e.code not in (429, 503):
                return e.code, ''
            wait = retry_after_seconds(e.headers.get('Retry-After') if e.headers else None)
            if attempt == len(waits) or (wait is not None and wait > HTTP_MAX_WAIT):
                raise RateLimited('%s HTTP %s (rate limited)' % (urllib.parse.urlsplit(url).hostname, e.code))
            sleep(wait if wait is not None else waits[attempt])


def clean_abstract(s):
    s = re.sub(r'^\s*(?:abstract)[\s:.]*', '', plain(s), flags=re.I)
    return s


def fetch_arxiv(aid, contact=''):
    code, body = http_get('https://export.arxiv.org/api/query?id_list=' + urllib.parse.quote(aid),
                          'application/atom+xml', contact)
    if code != 200:
        raise RuntimeError('arXiv HTTP %s' % code)
    ns = {'a': 'http://www.w3.org/2005/Atom'}
    for entry in ET.fromstring(body).findall('a:entry', ns):
        s = entry.find('a:summary', ns)
        if s is not None and s.text:
            text = clean_abstract(s.text)
            if len(text) > 80:
                return {'abstract': text, 'source': 'arXiv'}
    return None


def openalex_abstract(work):
    idx = work.get('abstract_inverted_index')
    if not idx:
        return ''
    words = {}
    for word, positions in idx.items():
        for pos in positions:
            if isinstance(pos, int) and 0 <= pos < 20000:
                words[pos] = word
    return clean_abstract(' '.join(words[k] for k in sorted(words)))


def openalex_headers(key):
    # Without a key, OpenAlex only allows a small free daily budget shared by everyone on this IP address.
    return {'Authorization': 'Bearer ' + key} if key else {}


def fetch_openalex_doi(doi, contact='', key=''):
    url = 'https://api.openalex.org/works/https://doi.org/' + urllib.parse.quote(doi, safe='/')
    if contact:
        url += '?mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact, headers=openalex_headers(key))
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    text = openalex_abstract(json.loads(body))
    return {'abstract': text, 'source': 'OpenAlex (DOI)'} if len(text) > 80 else None


def title_tokens(s):
    s = unicodedata.normalize('NFKD', str(s or '').lower())
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return set(re.findall(r'[a-z0-9]{2,}', s))


def title_matches(a, b):
    na, nb = norm(a), norm(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
    if len(shorter) >= 24 and longer.startswith(shorter):
        return True
    ta, tb = title_tokens(a), title_tokens(b)
    if len(ta) >= 3 and len(tb) >= 3:
        if len(ta & tb) / len(ta | tb) >= 0.85:
            return True
    return False


def fetch_openalex_title(title, contact='', key=''):
    url = 'https://api.openalex.org/works?search=' + urllib.parse.quote(title) + '&per-page=5'
    if contact:
        url += '&mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact, headers=openalex_headers(key))
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    results = json.loads(body).get('results') or []
    for exact in (True, False):
        for w in results:
            cand = w.get('display_name') or w.get('title')
            if exact and norm(cand) != norm(title):
                continue
            if not exact and not title_matches(cand, title):
                continue
            text = openalex_abstract(w)
            if len(text) > 80:
                return {'abstract': text, 'source': 'OpenAlex'}
    return None


def fetch_crossref_doi(doi, contact=''):
    url = 'https://api.crossref.org/works/' + urllib.parse.quote(doi, safe='/')
    if contact:
        url += '?mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact)
    if code == 404:
        return None
    if code != 200:
        raise RuntimeError('Crossref HTTP %s' % code)
    msg = (json.loads(body) or {}).get('message') or {}
    text = clean_abstract(msg.get('abstract') or '')
    return {'abstract': text, 'source': 'Crossref (DOI)'} if len(text) > 80 else None


def fetch_crossref_title(title, contact=''):
    url = 'https://api.crossref.org/works?query.title=' + urllib.parse.quote(title) + '&rows=3'
    if contact:
        url += '&mailto=' + urllib.parse.quote(contact)
    code, body = http_get(url, contact=contact)
    if code != 200:
        raise RuntimeError('Crossref HTTP %s' % code)
    items = ((json.loads(body) or {}).get('message') or {}).get('items') or []
    for it in items:
        cand = ' '.join(it.get('title') or [])
        if not title_matches(cand, title):
            continue
        text = clean_abstract(it.get('abstract') or '')
        if len(text) > 80:
            return {'abstract': text, 'source': 'Crossref'}
    return None


def run_abstracts(cfg, progress=None, include_unavailable=False):
    """Fetch abstracts for papers that are Pending (or Retry later). arXiv -> OpenAlex -> Crossref."""
    with JobLock():
        conn = db()
        try:
            statuses = ['Pending', 'Retry later'] + (['Not available'] if include_unavailable else [])
            rows = conn.execute('SELECT paper_id,canonical_key,title,url,publication FROM papers WHERE abstract_status '
                                'IN (%s) ORDER BY paper_id' % ','.join('?' * len(statuses)), statuses).fetchall()
            st = {'total': len(rows), 'done': 0, 'completed': 0, 'unavailable': 0, 'errors': 0}
            try:
                st['fullTitles'] = resolve_cited_titles(cfg, conn)
            except Exception as e:  # e.g. OpenAlex limit reached: titles stay short until next time
                log_error(conn, 'cited_titles', 'abstract', e)
            if progress:
                progress(st)
            contact = cfg['contact_email']
            key = cfg.get('openalex_key', '')
            for r in rows:
                aliases = [a[0] for a in conn.execute('SELECT alias FROM aliases WHERE paper_id=?', (r['paper_id'],))]
                joined = ' '.join([r['canonical_key'], r['url'], r['publication']] + aliases)
                try:
                    result = None
                    aid, d = arxiv_id(joined), doi_of(joined)
                    if aid:
                        time.sleep(3)  # arXiv asks for >=3 s between API calls
                        result = fetch_arxiv(aid, contact)
                    if not result and d:
                        time.sleep(0.2)
                        result = fetch_openalex_doi(d, contact, key)
                    if not result:
                        time.sleep(0.2)
                        result = fetch_openalex_title(r['title'], contact, key)
                    if not result and d:
                        time.sleep(0.2)
                        result = fetch_crossref_doi(d, contact)
                    if not result:
                        time.sleep(0.2)
                        result = fetch_crossref_title(r['title'], contact)
                    with conn:
                        if result:
                            conn.execute("UPDATE papers SET abstract=?,abstract_source=?,abstract_status='Complete' "
                                         "WHERE paper_id=?", (result['abstract'], result['source'], r['paper_id']))
                            st['completed'] += 1
                        else:
                            conn.execute("UPDATE papers SET abstract_status='Not available' WHERE paper_id=?",
                                         (r['paper_id'],))
                            st['unavailable'] += 1
                except RateLimited as e:
                    log_error(conn, r['paper_id'], 'abstract', e)
                    st['stopped'] = str(e)
                    if 'openalex' in st['stopped'] and not key:
                        st['stopped'] += ('. OpenAlex needs a free API key (https://help.openalex.org/api/authentication): '
                                          'add openalex_api_key = YOUR_KEY under [abstracts] in config.ini')
                    if progress:
                        progress(st)
                    break
                except Exception as e:
                    with conn:
                        conn.execute("UPDATE papers SET abstract_status='Retry later' WHERE paper_id=?", (r['paper_id'],))
                    log_error(conn, r['paper_id'], 'abstract', e)
                    st['errors'] += 1
                st['done'] += 1
                if progress:
                    progress(st)
            return st
        finally:
            conn.close()


# ───────────────────────── followed researchers (OpenAlex) ─────────────────────────

FOLLOW_CAP = 1000          # most papers imported per researcher and kind in one run (newest first)
CITES_CHUNK = 50           # OpenAlex allows up to 100 OR-ed ids per filter; 50 keeps URLs short
WORK_FIELDS = 'id,doi,display_name,publication_date,authorships,primary_location,abstract_inverted_index,ids,referenced_works'
AUTHOR_ID_RE = re.compile(r'A\d{4,12}')
DATE_RE = re.compile(r'\d{4}-\d{2}-\d{2}')


def openalex_get(cfg, path, params):
    """GET an OpenAlex API path and return the JSON. Raises RateLimited / RuntimeError like the abstract lookups."""
    qs = urllib.parse.urlencode(dict(params, **({'mailto': cfg['contact_email']} if cfg.get('contact_email') else {})),
                                safe=':,|*')
    code, body = http_get('https://api.openalex.org' + path + '?' + qs, contact=cfg.get('contact_email', ''),
                          headers=openalex_headers(cfg.get('openalex_key', '')))
    if code != 200:
        raise RuntimeError('OpenAlex HTTP %s' % code)
    return json.loads(body)


def short_id(openalex_url):
    return str(openalex_url or '').rsplit('/', 1)[-1]


def search_authors(cfg, q):
    q = str(q or '').strip()
    if len(q) < 2:
        raise ValueError('Type at least 2 letters of the name')
    d = openalex_get(cfg, '/authors', {'search': q, 'per-page': 12,
                                       'select': 'id,display_name,works_count,cited_by_count,last_known_institutions,topics'})
    out = []
    for a in d.get('results') or []:
        inst = [i.get('display_name') for i in (a.get('last_known_institutions') or []) if i.get('display_name')]
        out.append({'id': short_id(a['id']), 'name': a.get('display_name') or '', 'institution': ', '.join(inst[:2]),
                    'works': a.get('works_count') or 0, 'citedBy': a.get('cited_by_count') or 0,
                    'topics': [t.get('display_name') for t in (a.get('topics') or [])[:3] if t.get('display_name')]})
    return out


def clean_follow(data):
    aid = str(data.get('author_id') or '').strip()
    if not AUTHOR_ID_RE.fullmatch(aid):
        raise ValueError('Invalid OpenAlex author id')
    since = str(data.get('since') or '').strip()
    if not DATE_RE.fullmatch(since):
        raise ValueError('Date must look like 2025-01-01')
    return {'author_id': aid, 'name': str(data.get('name') or aid)[:200], 'institution': str(data.get('institution') or '')[:300],
            'papers': 1 if data.get('papers') else 0, 'citations': 1 if data.get('citations') else 0, 'since': since}


# Keyboard shortcuts for the review page, edited on the Settings page. Keys are KeyboardEvent.code values
# (physical keys, so they work with any keyboard layout, e.g. Hebrew). Several keys per action.
SHORTCUT_ACTIONS = [
    ('maybe', 'Maybe', ['Minus', 'NumpadSubtract']),
    ('reject', 'Reject', ['Digit0', 'Numpad0']),
    ('back', 'Back (previous paper)', ['KeyR', 'ArrowLeft']),
    ('forward', 'Forward (next paper)', ['KeyF', 'ArrowRight']),
    ('open', 'Open the paper', ['KeyE', 'KeyO']),
    ('pdf', 'Open arXiv PDF', ['KeyP']),
    ('queue', 'Queue to Vault', ['KeyQ']),
    ('undo', 'Undo last decision', ['KeyU', 'KeyZ']),
    ('abstract', 'Show / hide the full abstract', ['KeyA']),
    ('mentions', 'Show / hide Scholar mentions', ['KeyM']),
    ('theme', 'Dark / light mode', ['KeyL']),
]
KEY_CODE_RE = re.compile(r'^[A-Za-z][A-Za-z0-9]{0,24}$')
RESERVED_KEYS = {'Escape', 'Tab', 'Enter', 'NumpadEnter', 'Space'}


def get_shortcuts(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='shortcuts'").fetchone()
    try:
        saved = json.loads(row[0]) if row else {}
    except ValueError:
        saved = {}
    return {'actions': [{'id': a, 'label': label, 'keys': saved.get(a, keys) if isinstance(saved.get(a, keys), list) else keys,
                         'defaults': keys} for a, label, keys in SHORTCUT_ACTIONS]}


def save_shortcuts(conn, data):
    if data.get('reset'):
        conn.execute("DELETE FROM meta WHERE key='shortcuts'")
        conn.commit()
        return get_shortcuts(conn)
    keys = data.get('keys')
    if not isinstance(keys, dict):
        raise ValueError('keys must be an object')
    clean, used = {}, {}
    for a, label, _ in SHORTCUT_ACTIONS:
        lst = keys.get(a, [])
        if not isinstance(lst, list) or len(lst) > 8:
            raise ValueError('Bad key list for ' + label)
        out = []
        for k in lst:
            if not isinstance(k, str) or not KEY_CODE_RE.match(k) or k in RESERVED_KEYS:
                raise ValueError('Key not allowed: %s' % k)
            if k in used and used[k] != a:
                raise ValueError('%s is used twice' % k)
            if k not in out:
                out.append(k)
                used[k] = a
        clean[a] = out
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('shortcuts', ?)", (json.dumps(clean),))
    conn.commit()
    return get_shortcuts(conn)


def list_follows(conn):
    return [dict(r) for r in conn.execute('SELECT * FROM follows ORDER BY name COLLATE NOCASE')]


def save_follow(conn, data):
    f = clean_follow(data)
    with conn:
        conn.execute('INSERT INTO follows(author_id,name,institution,papers,citations,since,added_at) VALUES(?,?,?,?,?,?,?) '
                     'ON CONFLICT(author_id) DO UPDATE SET name=excluded.name,institution=excluded.institution,'
                     'papers=excluded.papers,citations=excluded.citations,since=excluded.since',
                     (f['author_id'], f['name'], f['institution'], f['papers'], f['citations'], f['since'], utcnow()))
    return {'ok': True}


def follow_only_papers(conn, aid):
    """Papers that are in the list only because of this follow (no Scholar alert, no other followed researcher),
    with their decision: [(paper_id, status)]."""
    return conn.execute("""
        SELECT p.paper_id, coalesce(d.status, '') FROM papers p LEFT JOIN decisions d USING(paper_id)
        WHERE EXISTS (SELECT 1 FROM mentions m WHERE m.paper_id=p.paper_id AND m.email_id LIKE ?)
          AND NOT EXISTS (SELECT 1 FROM mentions m WHERE m.paper_id=p.paper_id AND m.email_id NOT LIKE ?)""",
        ('openalex:%s:%%' % aid, 'openalex:%s:%%' % aid)).fetchall()


def follow_impact(conn, data):
    """What unfollowing would leave behind: papers only this follow brought in, and how many of them you kept."""
    rows = follow_only_papers(conn, str(data.get('author_id') or ''))
    kept = sum(1 for _, st in rows if st in ('Interested', 'Maybe'))
    return {'papers': len(rows), 'kept': kept, 'deletable': len(rows) - kept}


def delete_follow(conn, data):
    """Stop following. With delete_papers, also delete the papers only this follow brought in,
    except ones you marked Interested or Maybe."""
    aid = str(data.get('author_id') or '')
    deleted = 0
    with conn:
        if data.get('delete_papers'):
            ids = [(pid,) for pid, st in follow_only_papers(conn, aid) if st not in ('Interested', 'Maybe')]
            for table in ('miyo_cache', 'captures', 'paper_scores', 'decisions', 'aliases', 'mentions'):
                conn.executemany('DELETE FROM %s WHERE paper_id=?' % table, ids)
            conn.executemany('DELETE FROM papers WHERE paper_id=?', ids)
            deleted = len(ids)
        conn.execute('DELETE FROM follows WHERE author_id=?', (aid,))
    return {'ok': True, 'deleted': deleted}


def author_work_titles(cfg, aid):
    """{work id: title} for everything the author wrote (needed to find papers that cite them)."""
    titles, cursor = {}, '*'
    while cursor:
        d = openalex_get(cfg, '/works', {'filter': 'author.id:' + aid, 'per-page': 200, 'cursor': cursor,
                                         'select': 'id,display_name'})
        for w in d.get('results') or []:
            titles[short_id(w['id'])] = w.get('display_name') or ''
        cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
        if len(titles) > 5000:
            break
    return titles


def follow_counts(cfg, data):
    """How many papers an import would bring (for the settings page). Citing counts are an upper estimate:
    a paper citing several of their works in different batches is counted once per batch."""
    f = clean_follow(dict(data, papers=1, citations=1))
    since = 'from_publication_date:' + f['since']
    out = {'papers': openalex_get(cfg, '/works', {'filter': 'author.id:%s,%s' % (f['author_id'], since),
                                                  'per-page': 1, 'select': 'id'})['meta']['count']}
    ids = list(author_work_titles(cfg, f['author_id']))
    citing = 0
    for i in range(0, len(ids), CITES_CHUNK):
        citing += openalex_get(cfg, '/works', {'filter': 'cites:%s,%s' % ('|'.join(ids[i:i + CITES_CHUNK]), since),
                                               'per-page': 1, 'select': 'id'})['meta']['count']
    out['citing'] = citing
    out['cap'] = FOLLOW_CAP
    return out


def work_to_paper(w, cited_work=''):
    authors = [((a.get('author') or {}).get('display_name') or '') for a in (w.get('authorships') or [])]
    authors = [a for a in authors if a]
    loc = w.get('primary_location') or {}
    venue = (loc.get('source') or {}).get('display_name') or ''
    year = (w.get('publication_date') or '')[:4]
    arx = arxiv_id(json.dumps(w.get('ids') or {}) + ' ' + (loc.get('landing_page_url') or ''))
    url = w.get('doi') or loc.get('landing_page_url') or ('https://arxiv.org/abs/' + arx if arx else '') or w.get('id') or ''
    abstract = openalex_abstract(w)
    return {
        'id': 'openalex:' + short_id(w.get('id')),
        'title': plain(w.get('display_name') or ''),
        'authors': ', '.join(authors[:8]) + (', …' if len(authors) > 8 else ''),
        'year': year,
        'publication': ', '.join(x for x in (venue, year) if x),
        'url': url,
        'scholar_url': '',
        'snippet': '',
        'cited_work': cited_work,
        'abstract': abstract if len(abstract) > 80 else '',
        'abstract_source': 'OpenAlex',
        'extra_keys': ['arxiv:' + arx] if arx else [],  # match the same paper seen in a Scholar alert as an arXiv link
    }


def store_work(conn, w, source_id, subject, atype, cited_work=''):
    p = work_to_paper(w, cited_work)
    if not p['title'] or len(p['title']) < 4:
        return 0, 0
    with conn:  # "seen" = when it reached your list (today), not OpenAlex's publication date of its latest version
        return store_paper(conn, p, source_id, utcnow(), subject, atype)


def run_follows(cfg, progress=None, only=None):
    """Import papers by, and papers citing, the researchers on the settings page."""
    with JobLock():
        conn = db()
        try:
            follows = [f for f in list_follows(conn) if (f['papers'] or f['citations']) and (not only or f['author_id'] == only)]
            st = {'total': len(follows), 'done': 0, 'fetched': 0, 'papers': 0, 'mentions': 0, 'errors': 0}
            if progress:
                progress(st)
            for f in follows:
                aid, since, res = f['author_id'], 'from_publication_date:' + f['since'], {}
                try:
                    if f['papers']:
                        n, cursor = 0, '*'
                        while cursor and n < FOLLOW_CAP:
                            d = openalex_get(cfg, '/works', {'filter': 'author.id:%s,%s' % (aid, since), 'per-page': 200,
                                                             'cursor': cursor, 'sort': 'publication_date:desc',
                                                             'select': WORK_FIELDS})
                            for w in d.get('results') or []:
                                a, b = store_work(conn, w, 'openalex:%s:papers' % aid, 'New paper by %s (OpenAlex)' % f['name'],
                                                  'Author paper')
                                n += 1; st['fetched'] += 1; st['papers'] += a; st['mentions'] += b
                            cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
                            if progress:
                                progress(st)
                        res['papers'] = n
                    if f['citations']:
                        titles = author_work_titles(cfg, aid)
                        ids, n, seen = list(titles), 0, set()
                        for i in range(0, len(ids), CITES_CHUNK):
                            chunk, cursor = ids[i:i + CITES_CHUNK], '*'
                            while cursor and n < FOLLOW_CAP:
                                d = openalex_get(cfg, '/works', {'filter': 'cites:%s,%s' % ('|'.join(chunk), since),
                                                                 'per-page': 200, 'cursor': cursor,
                                                                 'sort': 'publication_date:desc', 'select': WORK_FIELDS})
                                for w in d.get('results') or []:
                                    wid = short_id(w.get('id'))
                                    if wid in seen:
                                        continue
                                    seen.add(wid)
                                    cited = [titles[x] for x in map(short_id, w.get('referenced_works') or []) if x in titles]
                                    a, b = store_work(conn, w, 'openalex:%s:cites' % aid, 'Cites %s (OpenAlex)' % f['name'],
                                                      'Citation', cited[0] if cited else '')
                                    n += 1; st['fetched'] += 1; st['papers'] += a; st['mentions'] += b
                                cursor = (d.get('meta') or {}).get('next_cursor') if d.get('results') else None
                                if progress:
                                    progress(st)
                        res['citing'] = n
                    if any(v >= FOLLOW_CAP for v in res.values()):
                        res['capped'] = FOLLOW_CAP
                except RateLimited as e:
                    log_error(conn, aid, 'follows', e)
                    st['stopped'] = str(e)
                    if 'openalex' in st['stopped'] and not cfg.get('openalex_key'):
                        st['stopped'] += '. OpenAlex needs a free API key: add openalex_api_key under [abstracts] in config.ini'
                    res['error'] = str(e)
                except Exception as e:
                    log_error(conn, aid, 'follows', e)
                    st['errors'] += 1
                    res['error'] = str(e)
                with conn:
                    conn.execute('UPDATE follows SET last_import=?,last_result=? WHERE author_id=?',
                                 (utcnow(), json.dumps(res), aid))
                st['done'] += 1
                if progress:
                    progress(st)
                if st.get('stopped'):
                    break
            return st
        finally:
            conn.close()


# ───────────────────────── reviewer API ─────────────────────────

REASON_PATTERNS = [  # (pattern on the alert subject, kind); the group is the researcher (or search words)
    (re.compile(r'new citations? to articles by (.+)$', re.I), 'cites'),
    (re.compile(r'^Cites (.+) \(OpenAlex\)$'), 'cites'),
    (re.compile(r'^(.+?) - new articles$', re.I), 'paper'),
    (re.compile(r'^New paper by (.+) \(OpenAlex\)$'), 'paper'),
    (re.compile(r'^(.+?) - new related research$', re.I), 'related'),
    (re.compile(r'^(.+?) - new results$', re.I), 'search'),
]


def mention_reason(subject, cited_work):
    """Why a paper is in the list, from one sighting: {kind, person, citedWork}."""
    subject = str(subject or '').strip()
    cited = re.sub(r'[\u200e\u200f\u202a-\u202e]', '', str(cited_work or '')).strip()  # Scholar wraps titles in bidi marks
    cited = re.sub(r'\s*\[(?:PDF|HTML|CITATION|BOOK|B|TXT|DOC|DOCX|PS|RTF)\]\s*$', '', cited, flags=re.I)  # "Title [PDF]" -> "Title"
    for rx, kind in REASON_PATTERNS:
        m = rx.search(subject)
        if m:
            return {'kind': kind, 'person': m.group(1).strip(), 'citedWork': cited if kind == 'cites' else ''}
    return {'kind': 'other', 'person': '', 'citedWork': cited, 'subject': subject}


def is_cut_off(title):
    return str(title or '').rstrip().endswith(('…', '...'))


def find_full_title(cfg, short, person):
    """Full title of a work Scholar cut off, via OpenAlex: same start, and the researcher among its authors."""
    prefix = re.sub(r'\s*(…|\.\.\.)\s*$', '', short).strip()
    if len(norm(prefix)) < 12:
        return ''
    query = re.sub(r'[,:|()"]', ' ', re.sub(r"\\['`^\"~]\{?([A-Za-z])\}?", r'\1', prefix))  # R\'enyi -> Renyi
    d = openalex_get(cfg, '/works', {'filter': 'title.search:' + query, 'per-page': 25,
                                     'select': 'display_name,authorships'})
    surname = norm(str(person or '').split()[-1]) if person else ''
    for w in d.get('results') or []:
        t = plain(w.get('display_name') or '')
        names = ' '.join(norm((a.get('author') or {}).get('display_name')) for a in (w.get('authorships') or []))
        if norm(t).startswith(norm(prefix)) and (not surname or surname in names):
            return t
    return ''


def resolve_cited_titles(cfg, conn, progress=None):
    """Look up full titles for cut-off "Cites" titles not tried yet. Returns how many were found."""
    tried = {r[0] for r in conn.execute('SELECT short FROM cited_titles')}
    todo = {}
    for subject, cited in conn.execute('SELECT subject, cited_work FROM mentions'):
        r = mention_reason(subject, cited)
        if r['kind'] == 'cites' and is_cut_off(r['citedWork']) and r['citedWork'] not in tried:
            todo.setdefault(r['citedWork'], r['person'])
    found = 0
    for i, (short, person) in enumerate(todo.items()):
        full = find_full_title(cfg, short, person)   # RateLimited stops the loop; the rest wait for next time
        found += bool(full)
        with conn:
            conn.execute('INSERT OR REPLACE INTO cited_titles(short,full,checked_at) VALUES(?,?,?)', (short, full, utcnow()))
        if progress:
            progress({'total': len(todo), 'done': i + 1, 'found': found})
    return found


def paper_reasons(conn):
    """{paper_id: [reasons]}, each distinct reason once, in the order first seen."""
    out = {}
    full = dict(conn.execute("SELECT short, full FROM cited_titles WHERE full!=''"))
    for pid, subject, cited in conn.execute('SELECT paper_id, subject, cited_work FROM mentions ORDER BY email_date'):
        r = mention_reason(subject, cited)
        r['citedWork'] = full.get(r['citedWork'], r['citedWork'])
        lst = out.setdefault(pid, [])
        if r not in lst:
            lst.append(r)
    return out


# ---------------------------------------------------------------------------------------------------------------
# Interest model: learns from your decisions which papers you mark Interested, and scores every paper.
# Logistic regression on title/abstract words, author surnames and the "Why it's here" reasons. Standard library
# only; everything stays on this computer. Retrained in the background after imports and every few decisions.
MODEL_MIN_YES, MODEL_MIN_NO, MODEL_RETRAIN_EVERY = 5, 20, 5
MODEL_STOP = set('the of and a an in to for on with by is are we this that from as be at or our it its can which '
                 'via using these their into than has have been also both such two one new show how not'.split())
KB_STOP = MODEL_STOP | set(
    'theorem lemma proposition corollary claim concept definition remark example proof section paper note vault '
    'true false draft ready status state aliases created updated history related pages background derivation '
    'operational meaning https http arxiv doi cite ref eqref text math begin end left right align aligned '
    'where when given let then hence thus since because every each any all some more most only other well '
    'case cases form type same special general result results study work works based between under over '
    'first second third used use uses using used-by cites citing cited '
    'gives give exact input output bound bounds open relevant number value values order large small finite '
    'class space time rate rates problem problems method methods model models system systems process '
    'state states quantum'.split()
)
_model_lock = threading.Lock()


def _clean_md_for_kb(text):
    text = re.sub(r'```[\s\S]*?```', ' ', text)
    text = re.sub(r'https?://\S+', ' ', text)
    text = re.sub(r'\[\[([^|\]]+\|)?([^\]]+)\]\]', r' \2 ', text)
    text = re.sub(r'\\[a-zA-Z]+\*?', ' ', text)
    text = re.sub(r'[$\\{}^_~`#*<>|[\]()]', ' ', text)
    return text


def kb_tokens(text):
    words = [w.strip('-') for w in re.findall(r'[a-z][a-z-]{2,}', _clean_md_for_kb(text).lower())]
    words = [w for w in words if len(w) >= 3 and w not in KB_STOP]
    bigrams = ['%s_%s' % (words[i], words[i + 1]) for i in range(len(words) - 1)]
    return words, bigrams


def _parse_frontmatter(text):
    if not text.startswith('---\n'):
        return '', text
    end = text.find('\n---', 4)
    if end == -1:
        return '', text
    return text[4:end], text[end + 4:]


def build_kb_profile(cfg):
    """Build a weighted unigram/bigram/author profile from the Obsidian vault Knowledge Bank."""
    vault = cfg.get('vault_path') or ''
    if not vault or not os.path.isdir(vault):
        return {}, 0
    sources = [
        ('concepts', cfg.get('kb_concepts_weight', 2.0), False),
        ('claims', cfg.get('kb_claims_weight', 2.0), False),
        ('open-problems', cfg.get('kb_claims_weight', 2.0) * 1.25, False),
        ('literature', cfg.get('kb_literature_weight', 1.0), False),
        ('papers', cfg.get('kb_papers_weight', 3.0), True),
    ]
    now = time.time()
    profile = collections.defaultdict(float)
    note_count = 0
    for folder, weight, recursive in sources:
        if weight <= 0:
            continue
        root = os.path.join(vault, folder)
        if not os.path.isdir(root):
            continue
        paths = []
        if recursive:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith('.') and d.lower() not in ('archive', 'old', 'meta')]
                for fn in filenames:
                    if fn.endswith('.md'):
                        paths.append(os.path.join(dirpath, fn))
        else:
            for fn in os.listdir(root):
                if fn.endswith('.md'):
                    paths.append(os.path.join(root, fn))
        for path in paths:
            try:
                st = os.stat(path)
                if st.st_size > 250000:
                    continue
                with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                    raw = f.read(30000)
            except OSError:
                continue
            note_count += 1
            age_days = max(0.0, (now - st.st_mtime) / 86400.0)
            recency = 1.0 + 0.5 * math.exp(-age_days / 90.0)
            w_doc = weight * recency
            fm, body = _parse_frontmatter(raw)
            stem = os.path.splitext(os.path.basename(path))[0]
            if stem.startswith('@'):
                stem = ''
            # Extract aliases & authors from frontmatter
            aliases = []
            for m in re.finditer(r'^\s*-\s*(.+)$', fm, re.M):
                val = m.group(1).strip(' "\'')
                if val and not val.startswith('@'):
                    aliases.append(val)
            # Extract authors for literature notes
            au_m = re.search(r'^authors:\n((?:\s+-\s+.+\n)+)', fm, re.M)
            if au_m:
                for line in au_m.group(1).splitlines():
                    a = line.strip()[2:].strip(' "\'')
                    if ',' in a:
                        last = a.split(',', 1)[0].strip().split()[-1]
                    else:
                        parts = a.split()
                        last = parts[-1] if parts else ''
                    if len(last) >= 2:
                        profile['au:' + last.lower()] += w_doc * 0.8
            # Title & aliases get 3x weight; body gets 1x (log-dampened per note)
            title_text = ' '.join([stem] + aliases[:6])
            t_uni, t_bi = kb_tokens(title_text)
            b_uni, b_bi = kb_tokens(body[:8000])
            counts = collections.Counter()
            for u in t_uni:
                counts['w:' + u] += 3
            for bg in t_bi:
                counts['b:' + bg] += 4
            for u in b_uni:
                counts['w:' + u] += 1
            for bg in b_bi:
                counts['b:' + bg] += 1
            for feat, c in counts.items():
                mult = 1.5 if feat.startswith('b:') else 1.0
                profile[feat] += w_doc * mult * (1.0 + math.log(c))
    # Normalize profile vector to unit L2 norm
    norm_val = math.sqrt(sum(v * v for v in profile.values())) or 1.0
    return {k: v / norm_val for k, v in profile.items()}, note_count


def paper_kb_features(title, abstract, authors):
    f = collections.Counter()
    t_uni, t_bi = kb_tokens(title or '')
    a_uni, a_bi = kb_tokens(abstract or '')
    for u in t_uni:
        f['w:' + u] += 2
    for bg in t_bi:
        f['b:' + bg] += 3
    for u in a_uni:
        f['w:' + u] += 1
    for bg in a_bi:
        f['b:' + bg] += 1
    for a in (authors or '').split(','):
        parts = a.strip().rstrip('…').split()
        if parts and len(parts[-1]) >= 2:
            f['au:' + parts[-1].lower()] = 1
    return f


def _zscores(score_map):
    if not score_map:
        return {}
    vals = list(score_map.values())
    mean = sum(vals) / len(vals)
    var = sum((x - mean) ** 2 for x in vals) / len(vals)
    std = math.sqrt(var) or 1.0
    return {k: (v - mean) / std for k, v in score_map.items()}


MIYO_KIND_WEIGHTS = {
    'papers': 1.30,
    'open-problems': 1.25,
    'concepts': 1.15,
    'claims': 1.15,
    'literature': 0.90,
}


def miyo_query_paper(cfg, title, abstract=''):
    """Query local Miyo semantic search for a paper and return (weighted_score, top_matches)."""
    base = cfg.get('miyo_url') or 'http://127.0.0.1:8742'
    folder = cfg.get('miyo_folder') or 'Work-Vault'
    query = ('%s. %s' % (title or '', (abstract or '')[:500])).strip('. ')
    if not query:
        return 0.0, []
    body = json.dumps({'query': query, 'folder_name': folder, 'limit': 20}).encode('utf-8')
    req = urllib.request.Request(base + '/v0/search', data=body, headers={'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=15) as r:
        results = json.loads(r.read().decode('utf-8', 'replace')).get('results') or []
    by_path = {}
    for item in results:
        raw_path = item.get('path') or ''
        _, _, rel = raw_path.partition('/')
        if not rel or not rel.endswith('.md'):
            continue
        top = rel.split('/', 1)[0]
        if top not in MIYO_KIND_WEIGHTS:
            continue
        if '/_agent-runs/' in ('/' + rel) or '/archive/' in ('/' + rel.lower()):
            continue
        sc = float(item.get('score') or 0.0)
        wsc = sc * MIYO_KIND_WEIGHTS[top]
        prev = by_path.get(rel)
        if prev is None or wsc > prev['wscore']:
            stem = os.path.splitext(os.path.basename(rel))[0]
            snippet = ' '.join((item.get('chunk_text') or '').split())[:220]
            by_path[rel] = {
                'kind': top,
                'title': stem,
                'relPath': rel,
                'score': round(sc, 3),
                'wscore': wsc,
                'snippet': snippet,
            }
    ranked = sorted(by_path.values(), key=lambda x: x['wscore'], reverse=True)
    top_w = [x['wscore'] for x in ranked[:3]]
    agg = (sum(top_w) / len(top_w)) if top_w else 0.0
    matches = [{k: v for k, v in m.items() if k != 'wscore'} for m in ranked[:5]]
    return agg, matches


def get_paper_miyo_related(cfg, conn, pid, force=False):
    """Return cached or live Miyo semantic vault matches for one paper."""
    if not force:
        row = conn.execute('SELECT score, matches_json, updated_at FROM miyo_cache WHERE paper_id=?', (pid,)).fetchone()
        if row:
            return {
                'ok': True, 'cached': True, 'score': row['score'],
                'matches': json.loads(row['matches_json'] or '[]'),
                'vaultName': cfg.get('miyo_folder') or os.path.basename(cfg.get('vault_path') or 'Work-Vault'),
            }
    prow = conn.execute("SELECT title, coalesce(abstract, snippet, '') FROM papers WHERE paper_id=?", (pid,)).fetchone()
    if not prow:
        raise ValueError('Unknown paper')
    try:
        sc, matches = miyo_query_paper(cfg, prow[0], prow[1])
    except Exception as e:
        return {'ok': False, 'error': 'Miyo unreachable (%s)' % e, 'matches': []}
    with conn:
        conn.execute(
            'INSERT INTO miyo_cache(paper_id, score, matches_json, updated_at) VALUES(?,?,?,?) '
            'ON CONFLICT(paper_id) DO UPDATE SET score=excluded.score, matches_json=excluded.matches_json, updated_at=excluded.updated_at',
            (pid, sc, json.dumps(matches), utcnow()),
        )
    return {
        'ok': True, 'cached': False, 'score': sc, 'matches': matches,
        'vaultName': cfg.get('miyo_folder') or os.path.basename(cfg.get('vault_path') or 'Work-Vault'),
    }


def run_miyo_index(cfg, progress=None, refresh_all=False):
    """Incrementally query Miyo for papers not yet cached, then retrain the blended model."""
    with JobLock():
        conn = db()
        try:
            if refresh_all:
                rows = conn.execute("SELECT paper_id, title, coalesce(abstract, snippet, '') FROM papers ORDER BY paper_id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT paper_id, title, coalesce(abstract, snippet, '') FROM papers "
                    "WHERE paper_id NOT IN (SELECT paper_id FROM miyo_cache) ORDER BY paper_id"
                ).fetchall()
            st = {'total': len(rows), 'done': 0, 'indexed': 0, 'errors': 0}
            if progress:
                progress(st)
            for pid, title, abstract in rows:
                try:
                    sc, matches = miyo_query_paper(cfg, title, abstract)
                    with conn:
                        conn.execute(
                            'INSERT INTO miyo_cache(paper_id, score, matches_json, updated_at) VALUES(?,?,?,?) '
                            'ON CONFLICT(paper_id) DO UPDATE SET score=excluded.score, matches_json=excluded.matches_json, updated_at=excluded.updated_at',
                            (pid, sc, json.dumps(matches), utcnow()),
                        )
                    st['indexed'] += 1
                except Exception as e:
                    st['errors'] += 1
                    st['stopped'] = 'Miyo unreachable: %s' % e
                    if progress:
                        progress(st)
                    break
                st['done'] += 1
                if progress and (st['done'] % 5 == 0 or st['done'] == st['total']):
                    progress(st)
            st['train'] = train_model(conn, cfg)
            return st
        finally:
            conn.close()


def model_features(title, abstract, authors, reasons):
    f = collections.Counter()
    for w in re.findall(r'[a-z][a-z-]{2,}', ('%s %s %s' % (title, title, abstract)).lower()):
        if w not in MODEL_STOP:
            f['w:' + w] += 1
    for a in (authors or '').split(','):
        a = a.strip().rstrip('…').split()
        if a:
            f['au:' + a[-1].lower()] = 1
    for r in reasons:
        who = (r.get('person') or '').lower()
        f['why:' + r['kind']] = 1
        f['who:' + who] = 1
        f['whykind:%s:%s' % (r['kind'], who)] = 1
    return f


def train_model(conn, cfg=None):
    """Score every paper using the Knowledge-Bank prior blended with logistic regression on decisions."""
    cfg = cfg or load_config()
    reasons = paper_reasons(conn)
    rows = conn.execute("""SELECT p.paper_id, p.title, coalesce(p.abstract, p.snippet, ''), p.authors, d.status, d.rating
                           FROM papers p LEFT JOIN decisions d USING(paper_id)""").fetchall()
    if not rows:
        return {'trained': False, 'reason': 'no papers in database'}

    # 1. Knowledge-Bank TF-IDF prior
    kb_profile, kb_notes = build_kb_profile(cfg)
    kb_scores, kb_terms_map = {}, {}
    if kb_profile:
        kb_feats = {r[0]: paper_kb_features(r[1], r[2], r[3]) for r in rows}
        df_all = collections.Counter(feat for f in kb_feats.values() for feat in f)
        n_docs = len(rows)
        idf_all = {feat: math.log((n_docs + 1.0) / (c + 1.0)) + 1.0 for feat, c in df_all.items()}
        for pid, f in kb_feats.items():
            vec = {}
            for feat, c in f.items():
                if feat in kb_profile:
                    mult = 1.5 if feat.startswith('b:') else 1.0
                    vec[feat] = (1.0 + math.log(c)) * idf_all.get(feat, 1.0) * mult
            vnorm = math.sqrt(sum(x * x for x in vec.values())) or 1.0
            contribs = [(kb_profile[feat] * (x / vnorm), feat) for feat, x in vec.items()]
            kb_scores[pid] = sum(c for c, _ in contribs)
            # Top readable matched KB terms (prefer bigrams, skip author tags for display)
            contribs.sort(reverse=True)
            chosen, used_words = [], set()
            for val, feat in contribs:
                if val <= 0 or feat.startswith('au:'):
                    continue
                label = feat[2:].replace('_', ' ')
                words = set(label.split())
                if words <= used_words:
                    continue
                chosen.append(label)
                used_words.update(words)
                if len(chosen) >= 4:
                    break
            kb_terms_map[pid] = ' · '.join(chosen)

    # 2. Logistic regression on user decisions (when enough labels exist; 1-9 ratings weight positives)
    feats = {r[0]: model_features(r[1], r[2], r[3], reasons.get(r[0], [])) for r in rows}
    train = [
        (feats[r[0]], 1 if r[4] == 'Interested' else 0, (r[5] / 5.0) if (r[4] == 'Interested' and r[5]) else 1.0)
        for r in rows if r[4]
    ]
    yes = sum(y for _, y, _ in train)
    lr_scores = {}
    if yes >= MODEL_MIN_YES and len(train) - yes >= MODEL_MIN_NO:
        df = collections.Counter(w for f, _, _ in train for w in f)
        idf = {w: math.log(len(train) / c) for w, c in df.items() if c >= 2}

        def vec(f):
            v = {w: (1 + math.log(c)) * idf[w] for w, c in f.items() if w in idf}
            n = math.sqrt(sum(x * x for x in v.values())) or 1
            return {w: x / n for w, x in v.items()}

        data = [(vec(f), y, sw) for f, y, sw in train]
        pos_w_sum = sum(sw for _, y, sw in data if y) or 1.0
        neg_w_sum = sum(sw for _, y, sw in data if not y) or 1.0
        wpos = neg_w_sum / pos_w_sum
        rnd = random.Random(1)
        W, b, lr, lam = collections.defaultdict(float), 0.0, 0.5, 1e-4
        for _ in range(30):
            rnd.shuffle(data)
            for v, y, sw in data:
                z = b + sum(W[w] * x for w, x in v.items())
                p = 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))
                g = (p - y) * sw * (wpos if y else 1.0)
                b -= lr * g * 0.1
                for w, x in v.items():
                    W[w] -= lr * (g * x + lam * W[w])
        lr_scores = {pid: b + sum(W.get(w, 0) * x for w, x in vec(f).items()) for pid, f in feats.items()}

    if not kb_scores and not lr_scores:
        conn.execute('DELETE FROM paper_scores')
        conn.commit()
        return {'trained': False, 'reason': 'needs at least %d Interested and %d other decisions (or a configured [vault] Knowledge Bank)' % (MODEL_MIN_YES, MODEL_MIN_NO)}

    # 3. Blend standardized scores (TF-IDF KB + cached Miyo semantic score + LR decisions)
    z_tfidf = _zscores(kb_scores) if kb_scores else {}
    miyo_rows = dict(conn.execute('SELECT paper_id, score FROM miyo_cache').fetchall())
    use_miyo = len(miyo_rows) >= max(10, int(0.5 * len(rows)))
    z_miyo = _zscores(miyo_rows) if use_miyo else {}
    if z_tfidf and z_miyo:
        z_kb = {pid: 0.4 * z_tfidf.get(pid, 0.0) + 0.6 * z_miyo.get(pid, 0.0) for pid in feats}
        kb_label = 'KB+Miyo'
    elif z_miyo:
        z_kb = z_miyo
        kb_label = 'Miyo'
    else:
        z_kb = z_tfidf
        kb_label = 'KB'

    z_lr = _zscores(lr_scores) if lr_scores else {}
    prior_strength = max(1.0, cfg.get('kb_prior_strength', 50.0))
    if z_kb and z_lr:
        beta = len(train) / (len(train) + prior_strength)
        final = {pid: (1.0 - beta) * z_kb.get(pid, 0.0) + beta * z_lr.get(pid, 0.0) for pid in feats}
        mode = 'blended (%.0f%% decisions / %.0f%% %s)' % (100 * beta, 100 * (1 - beta), kb_label)
    elif z_kb:
        final = z_kb
        mode = kb_label
    else:
        final = z_lr
        mode = 'decisions'

    scores = sorted(((sc, pid) for pid, sc in final.items()), reverse=True)
    n = len(scores)
    with conn:
        conn.execute('DELETE FROM paper_scores')
        conn.executemany('INSERT INTO paper_scores(paper_id, score, top_pct, kb_terms) VALUES(?,?,?,?)',
                         [(pid, sc, max(1, math.ceil(100 * (i + 1) / n)), kb_terms_map.get(pid, ''))
                          for i, (sc, pid) in enumerate(scores)])
    set_meta(conn, 'model_decisions', str(len(train)))
    set_meta(conn, 'model_mode', mode)
    set_meta(conn, 'model_kb_notes', str(kb_notes))
    set_meta(conn, 'model_trained_at', utcnow())
    return {'trained': True, 'mode': mode, 'kb_notes': kb_notes, 'decisions': len(train), 'interested': yes, 'papers': n}


def retrain_model_async(force=False):
    """Retrain in a background thread if there are new papers or MODEL_RETRAIN_EVERY new decisions (or force)."""
    def run():
        if not _model_lock.acquire(blocking=False):
            return
        try:
            conn = db()
            try:
                decided = conn.execute("SELECT COUNT(*) FROM decisions WHERE status!=''").fetchone()[0]
                last = int(get_meta(conn, 'model_decisions') or 0)
                unscored = conn.execute('SELECT COUNT(*) FROM papers WHERE paper_id NOT IN (SELECT paper_id FROM paper_scores)').fetchone()[0]
                if force or unscored or decided - last >= MODEL_RETRAIN_EVERY or decided < last:
                    train_model(conn)
            finally:
                conn.close()
        except Exception as e:
            print('interest model: %s' % e, file=sys.stderr)
        finally:
            _model_lock.release()
    threading.Thread(target=run, daemon=True).start()


ARXIV_NEW_RE = re.compile(r'^arxiv:(\d{2})(\d{2})\.\d{4,5}')        # 2410.23064 = October 2024
ARXIV_OLD_RE = re.compile(r'^arxiv:[a-z.-]+/(\d{2})(\d{2})\d{3}')     # quant-ph/0101001 = January 2001


def first_posted(conn):
    """{paper_id: 'YYYY-MM'} of the earliest arXiv version, read from the arXiv number."""
    out = {}
    for alias, pid in conn.execute("SELECT alias, paper_id FROM aliases WHERE alias LIKE 'arxiv:%'"):
        m = ARXIV_NEW_RE.match(alias) or ARXIV_OLD_RE.match(alias)
        if not m or not 1 <= int(m.group(2)) <= 12:
            continue
        yy = int(m.group(1))
        ym = '%d-%s' % (2000 + yy if m.re is ARXIV_NEW_RE or yy < 91 else 1900 + yy, m.group(2))
        if pid not in out or ym < out[pid]:
            out[pid] = ym
    return out


def paper_aliases_map(conn):
    out = {}
    for pid, alias in conn.execute('SELECT paper_id, alias FROM aliases'):
        out.setdefault(pid, []).append(alias)
    return out


def extract_ids(row, aliases=None):
    joined = ' '.join([str(row['canonical_key'] or ''), str(row['url'] or ''), str(row['publication'] or '')] + (aliases or []))
    aid = arxiv_id(joined)
    d = doi_of(joined)
    if not d and aid:
        d = '10.48550/arxiv.' + aid.lower()
    return {
        'arxivId': aid,
        'doi': d,
        'arxivUrl': ('https://arxiv.org/abs/' + aid) if aid else '',
        'pdfUrl': ('https://arxiv.org/pdf/' + aid + '.pdf') if aid else '',
    }


def review_data(conn):
    rows = conn.execute("""
        SELECT p.*, d.status, d.priority, d.notes, d.rating,
               c.kind AS capture_kind, c.captured_at AS captured_at,
               (SELECT COUNT(*) FROM mentions m WHERE m.paper_id=p.paper_id) AS n_mentions
        FROM papers p
        LEFT JOIN decisions d ON d.paper_id=p.paper_id
        LEFT JOIN captures c ON c.paper_id=p.paper_id
        ORDER BY p.paper_id""").fetchall()
    reasons = paper_reasons(conn)
    score_rows = conn.execute('SELECT paper_id, top_pct, kb_terms FROM paper_scores').fetchall()
    match = {r[0]: r[1] for r in score_rows}
    kb_terms = {r[0]: r[2] for r in score_rows if r[2]}
    posted = first_posted(conn)
    aliases_map = paper_aliases_map(conn)
    arrived = dict(conn.execute("SELECT paper_id, MIN(email_date) FROM mentions WHERE email_id NOT LIKE 'openalex:%' "
                                "GROUP BY paper_id"))
    papers = []
    for r in rows:
        ids = extract_ids(r, aliases_map.get(r['paper_id']))
        papers.append({
            'key': str(r['paper_id']),
            'id': r['canonical_key'],
            'title': r['title'],
            'authors': r['authors'],
            'year': r['year'],
            'publication': r['publication'],
            'url': r['url'],
            'scholarUrl': r['scholar_url'],
            'arxivId': ids['arxivId'],
            'doi': ids['doi'],
            'arxivUrl': ids['arxivUrl'],
            'pdfUrl': ids['pdfUrl'],
            'abstract': r['abstract'] or r['snippet'],
            'abstractStatus': r['abstract_status'],
            'abstractSource': r['abstract_source'] or 'Google Scholar snippet',
            'mentions': r['n_mentions'],
            'alertTypes': r['alert_types'],
            'citedWorks': r['cited_works'],
            'reasons': reasons.get(r['paper_id'], []),
            'firstSeen': r['first_seen'] or '',
            'arrived': arrived.get(r['paper_id']) or r['created_at'] or r['first_seen'] or '',
            'lastSeen': r['last_seen'] or '',
            'status': r['status'] or '',
            'priority': r['priority'] or '',
            'rating': r['rating'],
            'notes': r['notes'] or '',
            'match': match.get(r['paper_id']),
            'kbTerms': kb_terms.get(r['paper_id'], ''),
            'firstPosted': posted.get(r['paper_id'], ''),
            'captureKind': r['capture_kind'] or '',
            'capturedAt': r['captured_at'] or '',
        })
    followed = {}
    for rs in reasons.values():
        for x in rs:
            if x['kind'] in ('paper', 'cites', 'related') and x['person']:
                followed.setdefault(x['person'].lower(), x['person'])
    for (name,) in conn.execute('SELECT name FROM follows'):
        if name:
            followed.setdefault(name.lower(), name)
    return {'papers': papers, 'followed': sorted(followed.values()), 'initDone': bool(get_meta(conn, 'init_done')), 'lastScan': get_meta(conn, 'last_scan')}


def list_errors(conn, limit=50):
    rows = conn.execute('SELECT error_id, ref, kind, error, at FROM errors ORDER BY error_id DESC LIMIT ?', (limit,)).fetchall()
    return [dict(r) for r in rows]


def clear_errors(conn):
    with conn:
        conn.execute('DELETE FROM errors')
    return {'ok': True}


def tail_server_log(lines=120):
    log_path = os.path.join(HERE, 'server.log')
    if not os.path.isfile(log_path):
        return ''
    try:
        with open(log_path, 'r', encoding='utf-8', errors='replace') as f:
            content = f.readlines()
        return ''.join(content[-lines:])
    except OSError:
        return ''


def _get_paper_row(conn, pid):
    row = conn.execute(
        'SELECT p.*, d.status, d.priority, d.notes FROM papers p '
        'LEFT JOIN decisions d ON d.paper_id=p.paper_id WHERE p.paper_id=?', (pid,)
    ).fetchone()
    if not row:
        raise ValueError('Unknown paper')
    aliases = [a[0] for a in conn.execute('SELECT alias FROM aliases WHERE paper_id=?', (pid,))]
    return row, extract_ids(row, aliases)


def queue_to_vault(cfg, conn, data):
    vault = cfg.get('vault_path')
    if not vault or not os.path.isdir(vault):
        raise RuntimeError('Vault path is not configured or does not exist. Set [vault] path in config.ini.')
    try:
        pid = int(data.get('key'))
    except (TypeError, ValueError):
        raise ValueError('Invalid paper')
    row, ids = _get_paper_row(conn, pid)
    qpath = os.path.join(vault, cfg.get('vault_queue_file') or 'References to Capture.md')
    existing = ''
    if os.path.isfile(qpath):
        with open(qpath, 'r', encoding='utf-8') as f:
            existing = f.read()
    already = False
    if ids['doi'] and ids['doi'].lower() in existing.lower():
        already = True
    elif ids['arxivId'] and ids['arxivId'].lower() in existing.lower():
        already = True
    else:
        t_norm = norm(row['title'])
        for m in re.finditer(r'^- \[[ xX]\] \*\*(.+?)\*\*', existing, re.M):
            if norm(m.group(1)) == t_norm:
                already = True
                break
    if not already:
        today = datetime.now().date().isoformat()
        heading = '### Scholar Reviewer (%s)' % today
        lines = ['- [ ] **%s**' % row['title']]
        if ids['doi']:
            lines.append('  - DOI: %s' % ids['doi'])
        if ids['arxivId']:
            lines.append('  - arXiv: %s' % ids['arxivId'])
        meta_bits = []
        if row['authors']:
            meta_bits.append(row['authors'])
        if row['year']:
            meta_bits.append('(%s)' % row['year'])
        if row['publication'] and row['publication'] != row['year']:
            meta_bits.append(row['publication'])
        summary = ' '.join(meta_bits)
        note_text = (data.get('notes') if data.get('notes') is not None else row['notes']) or ''
        if note_text.strip():
            summary = (summary + '. ' if summary else '') + note_text.strip().replace('\n', ' ')
        if summary:
            lines.append('  - %s' % summary)
        if row['url'] and not ids['doi'] and not ids['arxivId']:
            lines.append('  - URL: %s' % row['url'])
        entry = '\n'.join(lines) + '\n'
        with open(qpath, 'a', encoding='utf-8') as f:
            if existing and not existing.endswith('\n'):
                f.write('\n')
            if heading not in existing:
                f.write('\n%s\n\n' % heading)
            f.write(entry)
    with conn:
        conn.execute(
            'INSERT INTO captures(paper_id, kind, target, captured_at) VALUES(?,?,?,?) '
            'ON CONFLICT(paper_id) DO UPDATE SET kind=excluded.kind, target=excluded.target, captured_at=excluded.captured_at',
            (pid, 'queue', qpath, utcnow()),
        )
    return {'ok': True, 'alreadyQueued': already, 'target': qpath}


def _split_creators(authors_str):
    creators = []
    for raw in re.split(r',\s*|\s+and\s+', str(authors_str or '')):
        name = raw.strip().strip('…').strip('.')
        if not name or name.lower() in ('et al', 'others'):
            continue
        parts = name.split()
        if len(parts) == 1:
            creators.append({'creatorType': 'author', 'name': parts[0]})
        else:
            creators.append({'creatorType': 'author', 'firstName': ' '.join(parts[:-1]), 'lastName': parts[-1]})
    return creators or [{'creatorType': 'author', 'name': 'Unknown'}]


def build_zotero_record(cfg, row, ids):
    item = {
        'itemType': 'journalArticle',
        'title': row['title'],
        'date': row['year'] or str(datetime.now().year),
        'creators': _split_creators(row['authors']),
    }
    if ids['doi'] and not ids['doi'].startswith('10.48550/arxiv.'):
        item['DOI'] = ids['doi']
    if row['publication']:
        pub = re.sub(r',?\s*\b(?:19|20)\d{2}\b\s*$', '', row['publication']).strip(' ,-')
        if pub:
            item['publicationTitle'] = pub
    if row['url']:
        item['url'] = row['url']
    elif ids['arxivUrl']:
        item['url'] = ids['arxivUrl']
    if row['abstract']:
        item['abstractNote'] = row['abstract']
    if ids['arxivId']:
        item['extra'] = 'arXiv: ' + ids['arxivId']
        if not item.get('DOI'):
            item['itemType'] = 'preprint'
    if item.get('DOI'):
        try:
            url = 'https://api.crossref.org/works/' + urllib.parse.quote(item['DOI'], safe='/')
            if cfg.get('contact_email'):
                url += '?mailto=' + urllib.parse.quote(cfg['contact_email'])
            code, body = http_get(url, contact=cfg.get('contact_email', ''))
            if code == 200:
                msg = (json.loads(body) or {}).get('message') or {}
                if msg.get('title'):
                    item['title'] = plain(msg['title'][0]) or item['title']
                if msg.get('author'):
                    cs = []
                    for a in msg['author']:
                        if a.get('family'):
                            cs.append({'creatorType': 'author', 'firstName': a.get('given', ''), 'lastName': a['family']})
                        elif a.get('name'):
                            cs.append({'creatorType': 'author', 'name': a['name']})
                    if cs:
                        item['creators'] = cs
                if msg.get('container-title'):
                    item['publicationTitle'] = msg['container-title'][0]
                if msg.get('volume'):
                    item['volume'] = str(msg['volume'])
                if msg.get('issue'):
                    item['issue'] = str(msg['issue'])
                if msg.get('page'):
                    item['pages'] = str(msg['page'])
                for dk in ('published-print', 'published-online', 'issued', 'created'):
                    parts = ((msg.get(dk) or {}).get('date-parts') or [[]])[0]
                    if parts and parts[0]:
                        item['date'] = str(parts[0])
                        break
        except Exception:
            pass
    rec = {'item': item}
    if ids['arxivId']:
        rec['arxiv'] = ids['arxivId']
    else:
        rec['no_pdf'] = True
    return rec


def capture_to_zotero(cfg, conn, data):
    vault = cfg.get('vault_path')
    if not vault or not os.path.isdir(vault):
        raise RuntimeError('Vault path is not configured or does not exist. Set [vault] path in config.ini.')
    script = os.path.join(vault, 'scripts', 'zotero_capture.py')
    if not os.path.isfile(script):
        raise RuntimeError('zotero_capture.py not found at %s' % script)
    try:
        pid = int(data.get('key'))
    except (TypeError, ValueError):
        raise ValueError('Invalid paper')
    row, ids = _get_paper_row(conn, pid)
    rec = build_zotero_record(cfg, row, ids)
    cap_dir = os.path.join(HERE, 'captures')
    os.makedirs(cap_dir, exist_ok=True)
    manifest = os.path.join(cap_dir, 'paper-%d.json' % pid)
    with open(manifest, 'w', encoding='utf-8') as f:
        json.dump([rec], f, indent=2, ensure_ascii=False)
    proc = subprocess.run(
        [sys.executable, script, manifest, '--apply'],
        cwd=vault,
        capture_output=True,
        text=True,
        timeout=240,
    )
    out = (proc.stdout or '').strip()
    err = (proc.stderr or '').strip()
    # If Obsidian CLI briefly timed out on the final YAML verify after Extract Paper succeeded, retry once (idempotent).
    if proc.returncode == 2 and 'timed out' in (out + err).lower() and 'obsidian' in (out + err).lower():
        proc = subprocess.run(
            [sys.executable, script, manifest, '--apply'],
            cwd=vault,
            capture_output=True,
            text=True,
            timeout=120,
        )
        out = (proc.stdout or '').strip()
        err = (proc.stderr or '').strip()
    if proc.returncode != 0:
        msg = (err or out or ('zotero_capture.py exited with code %d' % proc.returncode))
        raise RuntimeError(msg[:1200])
    with conn:
        conn.execute(
            'INSERT INTO captures(paper_id, kind, target, captured_at) VALUES(?,?,?,?) '
            'ON CONFLICT(paper_id) DO UPDATE SET kind=excluded.kind, target=excluded.target, captured_at=excluded.captured_at',
            (pid, 'zotero', manifest, utcnow()),
        )
    return {'ok': True, 'output': out[:1200]}


def sync_vault_literature(cfg, conn):
    """Match papers in scholar.db against Work-Vault/literature/*.md: mark as captured in Zotero and Interested if unreviewed."""
    vault = cfg.get('vault_path') or ''
    lit_dir = os.path.join(vault, 'literature') if vault else ''
    if not lit_dir or not os.path.isdir(lit_dir):
        return {'matched': 0, 'marked_interested': 0}
    lit_arxiv, lit_doi, lit_title = {}, {}, {}
    for fn in os.listdir(lit_dir):
        if not fn.endswith('.md'):
            continue
        path = os.path.join(lit_dir, fn)
        try:
            with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                txt = f.read(4000)
        except OSError:
            continue
        for m in re.finditer(r'(?:arxiv[:/\s]+|arxiv\.org/(?:abs|pdf|html)/|10\.48550/arxiv\.)(\d{4}\.\d{4,5}|[a-z-]+/\d{7})', txt, re.I):
            lit_arxiv[m.group(1).lower()] = path
        for m in re.finditer(r'10\.\d{4,9}/[^\s\])\"\'<>]+', txt, re.I):
            d = re.sub(r'[.,;)\]]+$', '', m.group(0)).lower()
            lit_doi[d] = path
        hm = re.search(r'^#\s+(.+)$', txt, re.M)
        if hm:
            lit_title[norm(hm.group(1))] = path
    rows = conn.execute(
        'SELECT p.paper_id, p.canonical_key, p.title, p.url, p.publication, d.status, c.kind '
        'FROM papers p LEFT JOIN decisions d ON d.paper_id=p.paper_id '
        'LEFT JOIN captures c ON c.paper_id=p.paper_id'
    ).fetchall()
    aliases_map = paper_aliases_map(conn)
    matched = marked = 0
    now = utcnow()
    with conn:
        for r in rows:
            pid = r['paper_id']
            ids = extract_ids(r, aliases_map.get(pid))
            aid = (ids['arxivId'] or '').lower()
            d = (ids['doi'] or '').lower()
            tn = norm(r['title'])
            note = (lit_arxiv.get(aid) if aid else None) or (lit_doi.get(d) if d else None) or lit_title.get(tn)
            if not note:
                continue
            matched += 1
            if r['kind'] != 'zotero':
                conn.execute(
                    'INSERT INTO captures(paper_id, kind, target, captured_at) VALUES(?,?,?,?) '
                    'ON CONFLICT(paper_id) DO UPDATE SET kind=excluded.kind, target=excluded.target, captured_at=excluded.captured_at',
                    (pid, 'zotero', note, now),
                )
            if not r['status']:
                conn.execute(
                    'INSERT OR IGNORE INTO decisions(paper_id, status, priority, notes, reviewed_at) VALUES(?,?,?,?,?)',
                    (pid, 'Interested', '', 'Already in Work-Vault/literature/', now),
                )
                marked += 1
    return {'matched': matched, 'marked_interested': marked}


def _bibtex_escape(s):
    return str(s or '').replace('{', '\\{').replace('}', '\\}')


def export_papers(conn, fmt='bibtex', status_filter='interested'):
    data = review_data(conn)['papers']
    if status_filter == 'interested':
        items = [p for p in data if p['status'] == 'Interested']
    elif status_filter == 'interested_uncaptured':
        items = [p for p in data if p['status'] == 'Interested' and p.get('captureKind') != 'zotero']
    elif status_filter == 'maybe':
        items = [p for p in data if p['status'] == 'Maybe']
    elif status_filter == 'rejected':
        items = [p for p in data if p['status'] == 'Not interested']
    elif status_filter == 'unreviewed':
        items = [p for p in data if not p['status']]
    else:
        items = data
    if fmt == 'markdown':
        lines = ['# Scholar Reviewer Export (%s)\n' % status_filter]
        for p in items:
            lines.append('- **%s**' % p['title'])
            if p['authors']:
                lines.append('  - Authors: %s' % p['authors'])
            if p['year'] or p['publication']:
                lines.append('  - Venue: %s' % (p['publication'] or p['year']))
            if p['doi']:
                lines.append('  - DOI: %s' % p['doi'])
            if p['arxivId']:
                lines.append('  - arXiv: %s' % p['arxivId'])
            if p['url']:
                lines.append('  - URL: %s' % p['url'])
            if p.get('rating'):
                lines.append('  - Rating: %s/9' % p['rating'])
            if p['priority']:
                lines.append('  - Priority: %s' % p['priority'])
            if p['notes']:
                lines.append('  - Notes: %s' % p['notes'].replace('\n', ' '))
        return ('scholar-%s.md' % status_filter, 'text/markdown; charset=utf-8', '\n'.join(lines) + '\n')
    entries = []
    for p in items:
        first_author = re.sub(r'[^a-z]', '', (p['authors'].split(',')[0].split()[-1] if p['authors'] else 'paper').lower()) or 'paper'
        key = '%s%s_%s' % (first_author, p['year'] or 'nd', p['key'])
        fields = [
            ('title', '{%s}' % _bibtex_escape(p['title'])),
            ('author', '{%s}' % _bibtex_escape(p['authors'].replace(', ', ' and '))),
        ]
        if p['year']:
            fields.append(('year', '{%s}' % p['year']))
        if p['publication']:
            fields.append(('journal', '{%s}' % _bibtex_escape(p['publication'])))
        if p['doi']:
            fields.append(('doi', '{%s}' % p['doi']))
        if p['arxivId']:
            fields.append(('eprint', '{%s}' % p['arxivId']))
            fields.append(('archivePrefix', '{arXiv}'))
        if p['url']:
            fields.append(('url', '{%s}' % p['url']))
        if p['notes']:
            fields.append(('note', '{%s}' % _bibtex_escape(p['notes'].replace('\n', ' '))))
        body = ',\n'.join('  %s = %s' % (k, v) for k, v in fields)
        entries.append('@article{%s,\n%s\n}' % (key, body))
    return ('scholar-%s.bib' % status_filter, 'application/x-bibtex; charset=utf-8', '\n\n'.join(entries) + ('\n' if entries else ''))


def save_decision(conn, data):
    try:
        pid = int(data.get('key'))
    except (TypeError, ValueError):
        raise ValueError('Invalid paper')
    if not conn.execute('SELECT 1 FROM papers WHERE paper_id=?', (pid,)).fetchone():
        raise ValueError('Unknown paper')
    status = data.get('status') or ''
    rating = data.get('rating')
    if rating in ('', None):
        rating = None
    else:
        try:
            rating = int(rating)
            if not 1 <= rating <= 9:
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError('Rating must be 1..9')
    if status != 'Interested':
        rating = None
    with conn:
        if status == '':
            conn.execute('DELETE FROM decisions WHERE paper_id=?', (pid,))
        elif status in STATUSES:
            conn.execute('INSERT INTO decisions(paper_id,status,priority,notes,reviewed_at,rating) VALUES(?,?,?,?,?,?) '
                         'ON CONFLICT(paper_id) DO UPDATE SET status=excluded.status,priority=excluded.priority,'
                         'notes=excluded.notes,reviewed_at=excluded.reviewed_at,rating=excluded.rating',
                         (pid, status, str(data.get('priority') or ''), str(data.get('notes') or ''), utcnow(), rating))
        else:
            raise ValueError('Invalid status')
    return {'ok': True}


def paper_mentions(conn, pid):
    rows = conn.execute('SELECT email_date,subject,alert_type,cited_work FROM mentions WHERE paper_id=? '
                        'ORDER BY email_date DESC', (pid,)).fetchall()
    return [{'date': r[0] or '', 'subject': r[1] or '', 'type': r[2] or '', 'citedWork': r[3] or ''} for r in rows]


class JobRunner:
    """One background job (scan or abstracts) at a time, with progress the page can poll."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {'name': None, 'running': False, 'progress': {}, 'error': None}

    def start(self, name, fn):
        with self.lock:
            if self.state['running']:
                return False
            self.state = {'name': name, 'running': True, 'progress': {}, 'error': None, 'startedAt': utcnow()}

        def update(p):
            with self.lock:
                self.state['progress'] = dict(p)

        def run():
            try:
                res = fn(update)
                with self.lock:
                    self.state['progress'] = dict(res or {})
            except BaseException as e:  # SystemExit from config errors included
                with self.lock:
                    self.state['error'] = str(e)
            finally:
                with self.lock:
                    self.state['running'] = False
                    self.state['finishedAt'] = utcnow()

        threading.Thread(target=run, daemon=True).start()
        return True

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.state))


class Handler(BaseHTTPRequestHandler):
    cfg = None
    jobs = None
    server_version = 'ScholarReviewer'

    def log_message(self, *args):
        pass

    def _host_ok(self):
        host = (self.headers.get('Host') or '').rsplit(':', 1)[0]
        return host in ('127.0.0.1', 'localhost')

    def _send(self, code, body, ctype='application/json; charset=utf-8'):
        data = body if isinstance(body, bytes) else json.dumps(body).encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {'error': 'Forbidden host'})
        path, _, qs = self.path.partition('?')
        try:
            if path in ('/', '/index.html'):
                with open(REVIEWER_PATH, 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if path == '/api/papers':
                conn = db()
                try:
                    return self._send(200, review_data(conn))
                finally:
                    conn.close()
            if path == '/api/mentions':
                pid = int(urllib.parse.parse_qs(qs).get('key', ['0'])[0])
                conn = db()
                try:
                    return self._send(200, paper_mentions(conn, pid))
                finally:
                    conn.close()
            if path in ('/settings', '/settings.html'):
                with open(SETTINGS_PATH, 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if path == '/api/follows':
                conn = db()
                try:
                    return self._send(200, {'follows': list_follows(conn), 'hasKey': bool(load_config().get('openalex_key'))})
                finally:
                    conn.close()
            if path == '/api/shortcuts':
                conn = db()
                try:
                    return self._send(200, get_shortcuts(conn))
                finally:
                    conn.close()
            if path == '/api/authors':
                return self._send(200, search_authors(load_config(), urllib.parse.parse_qs(qs).get('q', [''])[0]))
            if path == '/api/jobs':
                return self._send(200, self.jobs.snapshot())
            if path == '/api/errors':
                conn = db()
                try:
                    return self._send(200, {'errors': list_errors(conn)})
                finally:
                    conn.close()
            if path == '/api/logs':
                return self._send(200, {'log': tail_server_log()})
            if path == '/api/export':
                q = urllib.parse.parse_qs(qs)
                fmt = q.get('format', ['bibtex'])[0]
                flt = q.get('filter', ['interested'])[0]
                conn = db()
                try:
                    fname, ctype, text = export_papers(conn, fmt=fmt, status_filter=flt)
                finally:
                    conn.close()
                data = text.encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', ctype)
                self.send_header('Content-Disposition', 'attachment; filename="%s"' % fname)
                self.send_header('Content-Length', str(len(data)))
                self.send_header('Cache-Control', 'no-store')
                self.end_headers()
                self.wfile.write(data)
                return
            if path == '/api/vault/related':
                q = urllib.parse.parse_qs(qs)
                pid = int(q.get('key', ['0'])[0])
                force = q.get('refresh', ['0'])[0] == '1'
                conn = db()
                try:
                    return self._send(200, get_paper_miyo_related(load_config(), conn, pid, force=force))
                finally:
                    conn.close()
            if path == '/api/config':
                cfg = load_config()
                vpath = cfg.get('vault_path') or ''
                vready = bool(vpath and os.path.isdir(vpath))
                zready = bool(vready and os.path.isfile(os.path.join(vpath, 'scripts', 'zotero_capture.py')))
                conn = db()
                try:
                    m_mode = get_meta(conn, 'model_mode') or ''
                    m_kb = int(get_meta(conn, 'model_kb_notes') or 0)
                    m_at = get_meta(conn, 'model_trained_at') or ''
                    miyo_cached = conn.execute('SELECT COUNT(*) FROM miyo_cache').fetchone()[0]
                    papers_total = conn.execute('SELECT COUNT(*) FROM papers').fetchone()[0]
                finally:
                    conn.close()
                return self._send(200, {'configured': gmail_ready(cfg), 'user': cfg['user'],
                                        'auto': cfg['auto'], 'dailyTime': cfg['daily_time'],
                                        'archive': cfg['archive'],
                                        'vaultPath': vpath, 'vaultQueueFile': cfg.get('vault_queue_file') or '',
                                        'vaultReady': vready, 'zoteroReady': zready,
                                        'modelMode': m_mode, 'modelKbNotes': m_kb, 'modelTrainedAt': m_at,
                                        'miyoCached': miyo_cached, 'papersTotal': papers_total})
            return self._send(404, {'error': 'Not found'})
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        except Exception as e:
            return self._send(500, {'error': str(e)})

    def do_POST(self):
        if not self._host_ok() or self.headers.get('X-Scholar') != '1':
            return self._send(403, {'error': 'Forbidden'})
        try:
            n = int(self.headers.get('Content-Length') or 0)
            data = json.loads(self.rfile.read(n) or b'{}') if n else {}
            if self.path == '/api/decision':
                conn = db()
                try:
                    out = save_decision(conn, data)
                    retrain_model_async()  # retrains only every MODEL_RETRAIN_EVERY new decisions
                    return self._send(200, out)
                finally:
                    conn.close()
            if self.path in ('/api/follows/save', '/api/follows/delete', '/api/follows/impact'):
                conn = db()
                try:
                    fn = {'save': save_follow, 'delete': delete_follow, 'impact': follow_impact}[self.path.rsplit('/', 1)[1]]
                    return self._send(200, fn(conn, data))
                finally:
                    conn.close()
            if self.path == '/api/shortcuts':
                conn = db()
                try:
                    return self._send(200, save_shortcuts(conn, data))
                finally:
                    conn.close()
            if self.path == '/api/follows/counts':
                return self._send(200, follow_counts(load_config(), data))
            if self.path == '/api/errors/clear':
                conn = db()
                try:
                    return self._send(200, clear_errors(conn))
                finally:
                    conn.close()
            if self.path == '/api/restart':
                # Send 200 first, then exit cleanly so macOS LaunchAgent (KeepAlive) respawns the server.
                self._send(200, {'ok': True, 'restarting': True})
                def _restart():
                    time.sleep(0.15)
                    os._exit(0)
                threading.Thread(target=_restart, daemon=True).start()
                return
            if self.path == '/api/vault/queue':
                conn = db()
                try:
                    return self._send(200, queue_to_vault(load_config(), conn, data))
                finally:
                    conn.close()
            if self.path == '/api/vault/capture':
                conn = db()
                try:
                    return self._send(200, capture_to_zotero(load_config(), conn, data))
                finally:
                    conn.close()
            jobs = {'scan': scan_job, 'abstracts': abstracts_job, 'init': init_job, 'daily': daily_job,
                    'follows': follows_job, 'train': train_job, 'miyo': miyo_job}
            name = self.path.rsplit('/', 1)[-1]
            if self.path.startswith('/api/jobs/') and name in jobs:
                ok = self.jobs.start(name, jobs[name])
                return self._send(200 if ok else 409, {'ok': ok} if ok else {'error': 'A job is already running'})
            return self._send(404, {'error': 'Not found'})
        except ValueError as e:
            return self._send(400, {'error': str(e)})
        except Exception as e:
            return self._send(500, {'error': str(e)})


def phased(cb, phase):
    return lambda p: cb(dict(p, phase=phase))


def miyo_job(cb):
    return dict(run_miyo_index(load_config(), phased(cb, 'miyo')), phase='miyo-done')


def train_job(cb):
    cb({'phase': 'train'})
    cfg = load_config()
    conn = db()
    try:
        sync_vault_literature(cfg, conn)
        return dict(train_model(conn, cfg), phase='train-done')
    finally:
        conn.close()


def scan_job(cb):
    cfg = load_config()
    try:
        res = dict(run_scan(cfg, phased(cb, 'scan')), phase='scan')
        conn = db()
        try:
            sync_vault_literature(cfg, conn)
        finally:
            conn.close()
        return res
    finally:
        retrain_model_async()


def abstracts_job(cb):
    try:
        return dict(run_abstracts(load_config(), phased(cb, 'abstracts')), phase='abstracts')
    finally:
        retrain_model_async(force=True)


def follows_job(cb):
    """Settings page "Import now": followed researchers, then abstracts for anything still missing one."""
    cfg = load_config()
    f = run_follows(cfg, phased(cb, 'follows'))
    a = run_abstracts(cfg, phased(cb, 'abstracts')) if not f.get('stopped') else {}
    conn = db()
    try:
        sync_vault_literature(cfg, conn)
    finally:
        conn.close()
    retrain_model_async(force=True)  # abstracts changed: rescore
    return dict(f, abstracts=a, phase='follows-done')


def init_job(cb):
    """Button on the page: mark all Scholar alerts unread once, then import them all, then fetch abstracts."""
    cb({'phase': 'init'})
    return scan_job(cb)


def daily_job(cb):
    cfg = load_config()
    conn = db()
    try:
        set_meta(conn, 'last_auto_run', datetime.now().date().isoformat())
    finally:
        conn.close()
    scan_error = None
    if gmail_ready(cfg):
        try:
            run_scan(cfg, phased(cb, 'scan'))
        except Exception as e:  # e.g. Gmail login expired: still import followed researchers and abstracts
            scan_error = e
    f = run_follows(cfg, phased(cb, 'follows'))
    a = run_abstracts(cfg, phased(cb, 'abstracts'))
    conn = db()
    try:
        sync_vault_literature(cfg, conn)
    finally:
        conn.close()
    retrain_model_async(force=True)
    if scan_error:
        raise scan_error
    return dict(run_scan_summary(), follows=f, abstracts=a, phase='done')


def run_scan_summary():
    conn = db()
    try:
        return json.loads(get_meta(conn, 'last_scan_summary') or '{}')
    finally:
        conn.close()


def scheduler(jobs):
    """While the reviewer is running, scan + fetch abstracts once a day after daily_time (local time)."""
    while True:
        time.sleep(30)
        try:
            cfg = load_config()
            if not cfg['auto']:
                continue
            conn = db()
            try:
                gmail_on = gmail_ready(cfg) and get_meta(conn, 'init_done')
                has_follows = conn.execute('SELECT 1 FROM follows WHERE papers=1 OR citations=1 LIMIT 1').fetchone()
                if not (gmail_on or has_follows):
                    continue
                now = datetime.now()
                today = now.date().isoformat()
                if now.strftime('%H:%M') >= cfg['daily_time'] and get_meta(conn, 'last_auto_run') != today:
                    if jobs.start('daily', daily_job):
                        set_meta(conn, 'last_auto_run', today)
            finally:
                conn.close()
        except Exception as e:
            print('scheduler: %s' % e, file=sys.stderr)


def serve(cfg, port, open_browser=True):
    db().close()
    Handler.cfg = cfg
    Handler.jobs = JobRunner()
    try:
        httpd = ThreadingHTTPServer(('127.0.0.1', port), Handler)
    except OSError:
        print('Port %d is busy — the reviewer is probably already running at http://127.0.0.1:%d/' % (port, port))
        if open_browser:
            webbrowser.open('http://127.0.0.1:%d/' % port)
        return
    threading.Thread(target=scheduler, args=(Handler.jobs,), daemon=True).start()
    retrain_model_async()
    url = 'http://127.0.0.1:%d/' % port
    print('Reviewer running at %s  (Ctrl+C to stop)' % url)
    if open_browser:
        threading.Timer(0.6, webbrowser.open, [url]).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\nStopped.')
    finally:
        httpd.server_close()


# ───────────────────────── CLI ─────────────────────────

def print_progress(prefix):
    def cb(st):
        total = st.get('total') or 0
        extra = ', '.join('%s %s' % (v, k) for k, v in st.items() if k not in ('total', 'done'))
        sys.stdout.write('\r%s %d/%d  (%s)   ' % (prefix, st.get('done', 0), total, extra))
        sys.stdout.flush()
    return cb


def cmd_status():
    conn = db()
    try:
        q = lambda sql: conn.execute(sql).fetchone()[0]
        print('Database:        %s' % DB_PATH)
        print('Init done:       %s' % (get_meta(conn, 'init_done') or 'no — click IMPORT ALL SCHOLAR ALERTS, or run `python3 scholar.py scan`'))
        print('Last scan:       %s' % (get_meta(conn, 'last_scan') or 'never'))
        print('Emails imported: %d' % q('SELECT COUNT(*) FROM emails'))
        print('Papers:          %d' % q('SELECT COUNT(*) FROM papers'))
        print('Mentions:        %d' % q('SELECT COUNT(*) FROM mentions'))
        for s in STATUSES:
            print('  %-15s %d' % (s + ':', conn.execute('SELECT COUNT(*) FROM decisions WHERE status=?', (s,)).fetchone()[0]))
        print('  %-15s %d' % ('Unreviewed:', q('SELECT COUNT(*) FROM papers WHERE paper_id NOT IN (SELECT paper_id FROM decisions)')))
        for r in conn.execute('SELECT abstract_status, COUNT(*) FROM papers GROUP BY abstract_status'):
            print('Abstracts %-13s %d' % (r[0] + ':', r[1]))
        print('Queued/Captured: %d' % q('SELECT COUNT(*) FROM captures'))
        print('Errors logged:   %d' % q('SELECT COUNT(*) FROM errors'))
    finally:
        conn.close()


def cmd_secrets(action, target=None):
    mapping = {
        'openalex': ('abstracts', 'openalex_api_key', 'openalex_api_key', 'OpenAlex API key'),
        'gmail': ('gmail', 'app_password', 'gmail_app_password', 'Gmail app password'),
    }
    if action == 'status':
        cfg = load_config()
        print('OpenAlex API key:   %s (%s)' % ('set' if cfg['openalex_key'] else 'NOT SET', cfg['openalex_key_source']))
        print('Gmail app password: %s (%s)' % ('set' if cfg['app_password'] else 'NOT SET', cfg['app_password_source']))
        return
    if action == 'migrate':
        cp = configparser.ConfigParser()
        cp.read(CONFIG_PATH, encoding='utf-8-sig')
        moved = []
        for name, (sec, ini_key, kc_acct, label) in mapping.items():
            val = (cp.get(sec, ini_key, fallback='') or '').strip()
            if val and not val.lower().startswith('keychain:'):
                if name == 'gmail':
                    val = re.sub(r'\s+', '', val)
                keychain_set(kc_acct, val)
                _blank_ini_key(sec, ini_key)
                moved.append(label)
        if moved:
            print('Moved to macOS Keychain (%s) and cleared from config.ini: %s' % (KEYCHAIN_SERVICE, ', '.join(moved)))
        else:
            print('No plaintext secrets found in config.ini.')
        return
    if target not in mapping:
        raise RuntimeError('Specify target: openalex or gmail')
    sec, ini_key, kc_acct, label = mapping[target]
    if action == 'set':
        val = getpass.getpass('Enter %s (hidden): ' % label).strip()
        if not val:
            raise RuntimeError('Empty value — nothing changed.')
        if target == 'gmail':
            val = re.sub(r'\s+', '', val)
        keychain_set(kc_acct, val)
        if _blank_ini_key(sec, ini_key):
            print('Saved %s to macOS Keychain (%s / %s) and cleared plaintext from config.ini.' % (label, KEYCHAIN_SERVICE, kc_acct))
        else:
            print('Saved %s to macOS Keychain (%s / %s).' % (label, KEYCHAIN_SERVICE, kc_acct))
    elif action == 'delete':
        keychain_delete(kc_acct)
        print('Deleted %s from macOS Keychain (%s / %s).' % (label, KEYCHAIN_SERVICE, kc_acct))


def main(argv=None):
    if sys.stdout is None:  # started without a console (Windows pythonw / pyw): log to server.log instead
        sys.stdout = sys.stderr = open(os.path.join(HERE, 'server.log'), 'a', encoding='utf-8', buffering=1)
    for stream in (sys.stdout, sys.stderr):  # never crash on "—" or "…" in a console that can't show them
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description='Local Google Scholar alert reviewer')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('init', help='one-time: import Scholar alert history')
    p.add_argument('--force', action='store_true', help='run again even if init already ran')
    p.add_argument('--yes', action='store_true', help='do not ask for confirmation')
    sub.add_parser('scan', help='import unread Scholar alerts, without changing Gmail')
    p = sub.add_parser('abstracts', help='fetch full abstracts from arXiv / OpenAlex / Crossref')
    p.add_argument('--include-unavailable', action='store_true', help='also retry papers marked "Not available"')
    p = sub.add_parser('review', help='open the reviewer page')
    p.add_argument('--port', type=int)
    p.add_argument('--no-browser', action='store_true')
    sub.add_parser('follows', help='import papers by / citing the researchers on the settings page')
    sub.add_parser('status', help='show database counts')
    sub.add_parser('train', help='retrain the interest model on your decisions now')
    p = sub.add_parser('secrets', help='manage API keys/passwords in macOS Keychain')
    p.add_argument('action', choices=['status', 'set', 'migrate', 'delete'])
    p.add_argument('target', nargs='?', choices=['openalex', 'gmail'])
    args = ap.parse_args(argv)
    if args.cmd == 'secrets':
        try:
            cmd_secrets(args.action, args.target)
            return
        except RuntimeError as e:
            raise SystemExit('Error: %s' % e)
    cfg = load_config()

    try:
        if args.cmd == 'init':
            print(run_init(cfg))
        elif args.cmd == 'scan':
            st = run_scan(cfg, print_progress('Emails'))
            print('\nDone: %(emails)d emails imported, %(papers)d new papers, %(mentions)d new mentions, '
                  '%(errors)d errors (retry on next scan).' % st)
            if st['errors']:
                print('See errors with: sqlite3 scholar.db "SELECT * FROM errors ORDER BY error_id DESC LIMIT 20"')
        elif args.cmd == 'abstracts':
            st = run_abstracts(cfg, print_progress('Papers'), args.include_unavailable)
            print('\nDone: %(completed)d abstracts retrieved, %(unavailable)d not available, %(errors)d errors.' % st)
            if st.get('stopped'):
                print('Stopped early: %s. %d papers left for the next run.' % (st['stopped'], st['total'] - st['done']))
        elif args.cmd == 'review':
            serve(cfg, args.port or cfg['port'], not args.no_browser)
        elif args.cmd == 'follows':
            st = run_follows(cfg, print_progress('Researchers'))
            print('\nDone: %(fetched)d papers checked, %(papers)d new, %(mentions)d new mentions, %(errors)d errors.' % st)
            if st.get('stopped'):
                print('Stopped early: %s' % st['stopped'])
        elif args.cmd == 'status':
            cmd_status()
        elif args.cmd == 'train':
            conn = db()
            try:
                t0 = time.time()
                sync = sync_vault_literature(cfg, conn)
                st = train_model(conn, cfg)
            finally:
                conn.close()
            if sync['marked_interested']:
                print('Synced Work-Vault/literature/: %d matched, %d newly marked Interested.' % (sync['matched'], sync['marked_interested']))
            if st['trained']:
                print('Trained (%s, %d KB notes, %d decisions / %d Interested); scored %d papers in %.1f s.' % (
                    st.get('mode', ''), st.get('kb_notes', 0), st['decisions'], st['interested'], st['papers'], time.time() - t0))
            else:
                print('Not trained: %s in %.1f s.' % (st['reason'], time.time() - t0))
    except (Busy, RuntimeError) as e:  # setup problems (Gmail, OpenAlex limits): show the message, not a traceback
        raise SystemExit('Error: %s' % e)
    except KeyboardInterrupt:
        print('\nInterrupted. Everything imported so far is saved; run the command again to continue.')


if __name__ == '__main__':
    main()
