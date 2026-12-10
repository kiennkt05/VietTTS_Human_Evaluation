#!/usr/bin/env python3
"""Vietnamese TTS Human Annotation — dependency-free local/LAN web server.

Run: python server.py --host 127.0.0.1 --port 8765
On first run, set TTS_ADMIN_PASSWORD environment variable or use generated password printed once.
"""
from __future__ import annotations

import argparse
import base64
import csv
import fnmatch
import hashlib
import hmac
import io
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.parse
import wave
from collections import Counter, defaultdict
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from sample_mixing import evaluator_order, make_sessions

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get('TTS_DATA_DIR', str(ROOT / 'data'))).resolve()
MEDIA = DATA / 'media'
DBPATH = DATA / 'annotations.db'
HTML = ROOT / 'index.html'
MANIFEST_TEMPLATE = ROOT / 'manifest_template.json'
LOCK = threading.RLock()
MAX_UPLOAD = 60 * 1024 * 1024
MAX_JSON = 4 * 1024 * 1024
DATASET = 'main'  # Legacy SQLite columns retain one internal value after migration.
DEFAULT_MIX_SESSIONS = 10
MAX_MIX_SESSIONS = 1000
ACTIVE_WORKFLOW = 'single_micro_macro'
LEGACY_WORKFLOW = 'single'
WORKFLOWS = {ACTIVE_WORKFLOW}
MICRO_GROUPS = {
    'reading_pronunciation': {'omission', 'insertion', 'substitution', 'repetition', 'unclear_pronunciation'},
    'timing': {'wrong_pause', 'pause_duration', 'speed'},
    'signal': {'distortion', 'volume_jump', 'extraneous_sound'},
}
SCORES = ['pause_placement', 'rhythm_speed', 'emphasis']
DEFAULT_ANALYSIS_GROUP = 'kind_model'
ANALYSIS_GROUPS = {DEFAULT_ANALYSIS_GROUP, 'style_id', 'script_group', 'style_instruction'}
MAX_CLASSIFICATION_PART = 200
UNCLASSIFIED = 'Chưa phân loại'
EVALUATOR_EVENTS = {'audio_play', 'audio_pause', 'step_change'}
CONFIDENCE = {'low', 'medium', 'high'}
SINGLE_EXPORT_COLUMNS = ['sample_id','username','workflow','status','status_reason',
                         *MICRO_GROUPS,*SCORES,'confidence','note',
                         'started_at','submitted_at','duration_seconds']
LEGACY_EXPORT_COLUMNS = ['sample_id','username','workflow','status','status_reason',
                         'text_accuracy','error_types','pronunciation','intonation','pacing',
                         'audio_quality','naturalness','confidence','note',
                         'started_at','submitted_at','duration_seconds']
USER_RE = re.compile(r'^[a-zA-Z0-9._-]{3,40}$')
ID_RE = re.compile(r'^[A-Za-z0-9._:-]{1,100}$')
AUDIO_EXT = {'.mp3', '.wav', '.ogg', '.m4a', '.aac', '.webm', '.flac', '.opus'}
AUDIO_MIME = {'.mp3': 'audio/mpeg', '.wav': 'audio/wav', '.ogg': 'audio/ogg',
              '.m4a': 'audio/mp4', '.aac': 'audio/aac', '.webm': 'audio/webm',
              '.flac': 'audio/flac', '.opus': 'audio/ogg'}
_SECRET = None


def utcnow():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def db():
    conn = sqlite3.connect(DBPATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=20000')
    return conn


def json_dumps(v):
    return json.dumps(v, ensure_ascii=False, separators=(',', ':'))


def fail(message, status=400):
    raise ApiError(message, status)


def reject_phase(value):
    if 'phase' in value:
        fail('Ứng dụng dùng một bộ dữ liệu; bỏ trường phase khỏi yêu cầu.')


class ApiError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def pw_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    key = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 350000)
    return f'pbkdf2_sha256$350000${salt.hex()}${key.hex()}'


def pw_verify(password, stored):
    try:
        algorithm, iterations, salt, expected = stored.split('$')
        if algorithm != 'pbkdf2_sha256':
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(actual, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def setup():
    global _SECRET
    secret_file = DATA / '.server_secret'
    if DBPATH.is_file() and not secret_file.is_file():
        raise SystemExit('Existing annotations.db requires data/.server_secret. Restore both from the same backup to preserve open task tokens.')
    DATA.mkdir(parents=True, exist_ok=True)
    MEDIA.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS users (
          id INTEGER PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL,
          role TEXT NOT NULL CHECK(role IN ('admin','evaluator')), created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sessions (
          token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS samples (
          sample_id TEXT PRIMARY KEY, target_text TEXT NOT NULL, audio_url TEXT NOT NULL,
          style_instruction TEXT NOT NULL DEFAULT '', reference_audio_url TEXT NOT NULL DEFAULT '',
          phase TEXT NOT NULL CHECK(phase IN ('pilot','main')),
          kind TEXT NOT NULL DEFAULT '', model TEXT NOT NULL DEFAULT '',
          private_metadata TEXT NOT NULL DEFAULT '{}',
          created_at TEXT NOT NULL, duration_seconds REAL
        );
        CREATE TABLE IF NOT EXISTS drafts (
          user_id INTEGER NOT NULL REFERENCES users(id), workflow TEXT NOT NULL,
          item_id TEXT NOT NULL, content TEXT NOT NULL DEFAULT '{}',
          started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
          PRIMARY KEY (user_id,workflow,item_id)
        );
        CREATE TABLE IF NOT EXISTS submissions (
          id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          workflow TEXT NOT NULL, item_id TEXT NOT NULL, phase TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('completed','invalid','skipped')),
          labels_json TEXT NOT NULL, display_swapped INTEGER NOT NULL DEFAULT 0,
          status_reason TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, submitted_at TEXT NOT NULL,
          duration_seconds INTEGER NOT NULL, UNIQUE(user_id,workflow,item_id)
        );
        CREATE INDEX IF NOT EXISTS idx_submissions_item ON submissions(workflow,item_id,status);
        CREATE TABLE IF NOT EXISTS review_flags (
          user_id INTEGER NOT NULL REFERENCES users(id), item_id TEXT NOT NULL REFERENCES samples(sample_id),
          PRIMARY KEY(user_id,item_id)
        );
        CREATE TABLE IF NOT EXISTS submission_revisions (
          id INTEGER PRIMARY KEY, submission_id INTEGER NOT NULL REFERENCES submissions(id),
          previous_record TEXT NOT NULL, revised_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS evaluator_events (
          id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
          item_id TEXT NOT NULL REFERENCES samples(sample_id), phase TEXT NOT NULL,
          event_type TEXT NOT NULL, step INTEGER, occurred_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_events_user_phase ON evaluator_events(user_id,phase,occurred_at);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS mix_batches (
          id INTEGER PRIMARY KEY, phase TEXT NOT NULL, seed TEXT NOT NULL,
          issued INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS mix_items (
          sample_id TEXT PRIMARY KEY REFERENCES samples(sample_id),
          batch_id INTEGER NOT NULL REFERENCES mix_batches(id) ON DELETE CASCADE,
          session_number INTEGER NOT NULL, source_position INTEGER NOT NULL,
          kind_model TEXT NOT NULL, script_key TEXT NOT NULL,
          duration_seconds REAL NOT NULL, duration_source TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_mix_items_batch ON mix_items(batch_id,session_number);
        CREATE TABLE IF NOT EXISTS mix_orders (
          user_id INTEGER NOT NULL REFERENCES users(id),
          sample_id TEXT NOT NULL REFERENCES mix_items(sample_id) ON DELETE CASCADE,
          position INTEGER NOT NULL, session_position INTEGER NOT NULL,
          PRIMARY KEY(user_id,sample_id)
        );
        ''')
        c.execute('BEGIN')
        if 'workflow' not in {row['name'] for row in c.execute('PRAGMA table_info(evaluator_events)')}:
            c.execute("ALTER TABLE evaluator_events ADD COLUMN workflow TEXT NOT NULL DEFAULT 'single'")
        migrate_sample_classification(c)
        migrate_unified_dataset(c)
        if 'duration_seconds' not in {row['name'] for row in c.execute('PRAGMA table_info(samples)')}:
            c.execute('ALTER TABLE samples ADD COLUMN duration_seconds REAL')
        c.execute('INSERT OR IGNORE INTO settings(key,value) VALUES (?,?)',
                  ('interaction_log_started_at',utcnow()))
        existing = c.execute('SELECT id FROM users WHERE role=? LIMIT 1', ('admin',)).fetchone()
        if not existing:
            pw = os.environ.get('TTS_ADMIN_PASSWORD')
            generated = not pw
            if not pw:
                pw = secrets.token_urlsafe(15)
            if len(pw) < 8:
                raise SystemExit('TTS_ADMIN_PASSWORD must be at least 8 characters')
            c.execute('INSERT INTO users (username,password_hash,role,created_at) VALUES (?,?,?,?)',
                      ('admin', pw_hash(pw), 'admin', utcnow()))
            print('\n' + '='*68, flush=True)
            print('First-run admin account: admin', flush=True)
            print('Admin password: ' + pw, flush=True)
            print('SAVE THIS PASSWORD NOW. It will not be displayed again.', flush=True)
            print('='*68 + '\n', flush=True)
    if secret_file.exists():
        _SECRET = secret_file.read_bytes()
    else:
        _SECRET = secrets.token_bytes(32)
        secret_file.write_bytes(_SECRET)
        try: secret_file.chmod(0o600)
        except OSError: pass


def get_target(c):
    return c.execute("SELECT COUNT(*) FROM users WHERE role='evaluator'").fetchone()[0]


def sample_kind_model(sample):
    kind, model = sample['kind'], sample['model']
    return f'{kind}_{model}' if kind and model else UNCLASSIFIED


def migrate_sample_classification(c):
    columns = {row['name'] for row in c.execute('PRAGMA table_info(samples)')}
    if 'kind' not in columns:
        c.execute("ALTER TABLE samples ADD COLUMN kind TEXT NOT NULL DEFAULT ''")
    if 'model' not in columns:
        c.execute("ALTER TABLE samples ADD COLUMN model TEXT NOT NULL DEFAULT ''")
    if not {'kind','model'} <= columns:
        legacy_kind = 'category' if 'category' in columns else "'' AS category"
        rows = c.execute(f'SELECT sample_id,kind,model,private_metadata,{legacy_kind} FROM samples').fetchall()

        def first_known(*values):
            for value in values:
                if isinstance(value,str) and (value := normalized_text(value)):
                    return value[:MAX_CLASSIFICATION_PART]
            return ''

        for row in rows:
            try:
                metadata = json.loads(row['private_metadata'])
            except (ValueError,TypeError):
                metadata = {}
            if not isinstance(metadata,dict):
                metadata = {}
            kind = first_known(row['kind'],metadata.get('kind'),metadata.get('kind_id'),
                               metadata.get('style_id'),row['category'])
            model = first_known(row['model'],metadata.get('model'),metadata.get('tts_model'),
                                metadata.get('model_id'))
            c.execute('UPDATE samples SET kind=?,model=? WHERE sample_id=?',(kind,model,row['sample_id']))
    if 'category_key' in {row['name'] for row in c.execute('PRAGMA table_info(mix_items)')}:
        c.execute('ALTER TABLE mix_items RENAME COLUMN category_key TO kind_model')
        # An issued order keeps the same positions. An unissued preview can be rebuilt.
        c.execute('DELETE FROM mix_batches WHERE issued=0')
        rows = c.execute('SELECT s.sample_id,s.kind,s.model FROM samples s JOIN mix_items USING(sample_id)').fetchall()
        c.executemany('UPDATE mix_items SET kind_model=? WHERE sample_id=?',
                      ((sample_kind_model(row),row['sample_id']) for row in rows))


def migrate_unified_dataset(c):
    """Combine former collections without changing labels or per-user relative orders."""
    if c.execute("SELECT 1 FROM settings WHERE key='unified_dataset_v1'").fetchone():
        return
    items = c.execute('''SELECT m.sample_id,m.session_number,m.source_position,b.phase
                         FROM mix_items m JOIN mix_batches b ON b.id=m.batch_id''').fetchall()
    session_keys = sorted({(row['phase'],row['session_number']) for row in items},
                          key=lambda key: (key[0] != 'pilot',key[1]))
    session_numbers = {key:index for index,key in enumerate(session_keys,1)}
    ordered_items = sorted(items,key=lambda row:
                           (row['phase'] != 'pilot',row['source_position'],row['sample_id']))
    for position,row in enumerate(ordered_items,1):
        c.execute('UPDATE mix_items SET session_number=?,source_position=? WHERE sample_id=?',
                  (session_numbers[row['phase'],row['session_number']],position,row['sample_id']))
    user_ids = [row[0] for row in c.execute('SELECT DISTINCT user_id FROM mix_orders')]
    for user_id in user_ids:
        orders = c.execute('''SELECT o.sample_id,o.position,b.phase FROM mix_orders o
                              JOIN mix_items m USING(sample_id) JOIN mix_batches b ON b.id=m.batch_id
                              WHERE o.user_id=?''',(user_id,)).fetchall()
        for position,row in enumerate(sorted(orders,key=lambda row:
                                              (row['phase'] != 'pilot',row['position'])),1):
            c.execute('UPDATE mix_orders SET position=? WHERE user_id=? AND sample_id=?',
                      (position,user_id,row['sample_id']))
    for table in ('samples','submissions','evaluator_events','mix_batches'):
        c.execute(f"UPDATE {table} SET phase=? WHERE phase<>?",(DATASET,DATASET))
    configured = c.execute("SELECT value FROM settings WHERE key='mix_sessions_main'").fetchone()
    pilot = c.execute("SELECT value FROM settings WHERE key='mix_sessions_pilot'").fetchone()
    value = configured['value'] if configured else pilot['value'] if pilot else str(DEFAULT_MIX_SESSIONS)
    c.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('mix_sessions',?)",(value,))
    c.execute("DELETE FROM settings WHERE key IN ('mix_sessions_main','mix_sessions_pilot')")
    c.execute("INSERT INTO settings(key,value) VALUES('unified_dataset_v1',?)",(utcnow(),))


def auth(h, admin=False):
    raw = h.headers.get('Cookie','')
    cookie = SimpleCookie()
    try: cookie.load(raw)
    except Exception: pass
    if 'tts_session' not in cookie:
        fail('Cần đăng nhập.', 401)
    token = cookie['tts_session'].value
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()
    with db() as c:
        row = c.execute('''SELECT u.id, u.username, u.role FROM sessions s
          JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires>?''',
          (digest,time.time())).fetchone()
    if not row:
        fail('Phiên đăng nhập đã hết hạn.', 401)
    result = dict(row)
    if admin and result['role']!='admin':
        fail('Chỉ quản trị viên được thực hiện thao tác này.', 403)
    return result


def check_origin(h):
    origin = h.headers.get('Origin')
    if origin:
        expect = ('https' if h.headers.get('X-Forwarded-Proto')=='https' else 'http') + '://' + h.headers.get('Host','')
        if origin != expect:
            fail('Yêu cầu không cùng nguồn bị từ chối.',403)


def body_json(h):
    length = int(h.headers.get('Content-Length','0'))
    if length <= 0 or length > MAX_JSON:
        fail('JSON rỗng hoặc vượt quá giới hạn 4 MB.',413)
    data = h.rfile.read(length)
    try:
        obj = json.loads(data.decode('utf-8'))
        if not isinstance(obj,dict):
            fail('Body JSON phải là object.')
        return obj
    except (UnicodeDecodeError,json.JSONDecodeError):
        fail('JSON không hợp lệ.')


def normalize_sample(o, *, from_manifest=False):
    if not isinstance(o,dict): fail('Mỗi sample phải là object.')
    if not isinstance(o.get('sample_id'),str): fail('sample_id phải là chuỗi.')
    sid = o['sample_id'].strip()
    if not ID_RE.fullmatch(sid): fail('sample_id chỉ gồm chữ, số, dấu . _ : - và tối đa 100 ký tự.')
    if not isinstance(o.get('target_text'),str): fail('target_text phải là chuỗi.')
    target = o['target_text'].strip()
    if not target: fail('Thiếu target_text cho sample '+sid)
    if len(target)>20000: fail('Văn bản mục tiêu quá dài.')
    if not isinstance(o.get('audio_url'),str): fail('audio_url phải là chuỗi.')
    audio_url = o['audio_url'].strip()
    if not audio_url: fail('Thiếu audio_url cho '+sid)
    if not valid_audio_url(audio_url): fail('audio_url phải là /media/... hoặc URL HTTPS cho '+sid)
    if o.get('reference_audio_url') is not None and not isinstance(o['reference_audio_url'],str):
        fail('reference_audio_url phải là chuỗi.')
    ref = (o.get('reference_audio_url') or '').strip()
    if ref and not valid_audio_url(ref): fail('reference_audio_url phải là /media/... hoặc URL HTTPS')
    if 'phase' in o: fail('Manifest và mẫu mới không còn trường phase.')
    if o.get('style_instruction') is not None and not isinstance(o['style_instruction'],str):
        fail('style_instruction phải là chuỗi.')
    style = (o.get('style_instruction') or '').strip()
    meta = o.get('private_metadata',{})
    if not isinstance(meta,dict): fail('private_metadata phải là object JSON')
    kind_model_parts = []
    for field in ('kind','model'):
        value = o.get(field)
        if not isinstance(value,str) or not (value := normalized_text(value)):
            fail(f'Sample {sid} cần trường {field} là chuỗi không rỗng.')
        if len(value)>MAX_CLASSIFICATION_PART:
            fail(f'{field} của sample {sid} tối đa {MAX_CLASSIFICATION_PART} ký tự.')
        kind_model_parts.append(value)
    kind, model = kind_model_parts
    duration_field = 'duration' if from_manifest else 'duration_seconds'
    duration = o.get(duration_field)
    if from_manifest and duration is None:
        fail(f'Sample {sid} cần trường duration (số giây).')
    if duration is not None and (type(duration) not in (int, float) or not 0 < duration <= 86400):
        fail(f'{duration_field} của sample {sid} phải là số giây lớn hơn 0 và tối đa 86400.')
    return (sid,target,audio_url,style,ref,DATASET,kind,model,json_dumps(meta),utcnow(),duration)


def valid_audio_url(url):
    if url.startswith('/media/'):
        name=url[len('/media/'):]
        return bool(re.fullmatch(r'[a-f0-9]{32}\.(?:mp3|wav|ogg|m4a|aac|webm|flac|opus)',name)) and (MEDIA/name).is_file()
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme=='https' and bool(parsed.hostname) and not parsed.username and not parsed.password


def looks_like_audio(content,ext):
    if ext=='.wav': return content.startswith(b'RIFF') and content[8:12]==b'WAVE'
    if ext=='.mp3': return content.startswith(b'ID3') or (len(content)>1 and content[0]==255 and content[1]&0xe0==0xe0)
    if ext=='.ogg': return content.startswith(b'OggS')
    if ext=='.opus': return content.startswith(b'OggS') and b'OpusHead' in content[:256]
    if ext=='.m4a': return content[4:8]==b'ftyp'
    if ext=='.aac': return content.startswith(b'ADIF') or (len(content)>1 and content[0]==255 and content[1]&0xf0==0xf0)
    if ext=='.webm': return content.startswith(b'\x1a\x45\xdf\xa3')
    if ext=='.flac': return content.startswith(b'fLaC')
    return False


def task_token(user_id,workflow,item_id):
    msg=f'task:{user_id}:{workflow}:{item_id}'.encode('utf-8')
    return hmac.new(_SECRET,msg,hashlib.sha256).hexdigest()


def mix_session_count(c, phase):
    value = c.execute("SELECT value FROM settings WHERE key='mix_sessions'").fetchone()
    return int(value['value']) if value else DEFAULT_MIX_SESSIONS


def normalized_text(value):
    return ' '.join(unicodedata.normalize('NFC', value).split())


def mix_duration(sample, ffprobe):
    """Use uploaded media or declared duration, with a marked text-based estimate."""
    if sample['duration_seconds'] is not None:
        return sample['duration_seconds'], 'declared'
    url = sample['audio_url']
    if url.startswith('/media/'):
        path = MEDIA / Path(url).name
        if path.suffix == '.wav':
            try:
                with wave.open(str(path), 'rb') as audio:
                    duration = audio.getnframes() / audio.getframerate()
                    if duration > 0:
                        return duration, 'measured'
            except (OSError, EOFError, wave.Error):
                pass
        if ffprobe and path.is_file():
            try:
                result = subprocess.run(
                    [ffprobe, '-v', 'error', '-protocol_whitelist', 'file', '-show_entries', 'format=duration',
                     '-of', 'default=noprint_wrappers=1:nokey=1', str(path)],
                    capture_output=True, text=True, check=True, timeout=4,
                    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                duration = float(result.stdout.strip())
                if math.isfinite(duration) and duration > 0:
                    return duration, 'measured'
            except (OSError, ValueError, subprocess.SubprocessError):
                pass
    return max(1.0, len(sample['target_text'].split()) / 3), 'estimated'


def ensure_mix(c, phase):
    """Plan pending samples once. An issued batch and its positions stay fixed."""
    has_pending = c.execute('''SELECT 1 FROM samples s LEFT JOIN mix_items m USING(sample_id)
                               WHERE s.phase=? AND m.sample_id IS NULL LIMIT 1''', (phase,)).fetchone()
    if not has_pending:
        return
    # Rebalance an unpublished preview together with the newly imported data.
    c.execute('DELETE FROM mix_batches WHERE phase=? AND issued=0', (phase,))
    pending = c.execute('''SELECT s.* FROM samples s LEFT JOIN mix_items m USING(sample_id)
                           WHERE s.phase=? AND m.sample_id IS NULL ORDER BY s.rowid''', (phase,)).fetchall()
    original = c.execute('''SELECT COALESCE(MAX(m.session_number),0),COALESCE(MAX(m.source_position),0)
                            FROM mix_items m JOIN mix_batches b ON b.id=m.batch_id WHERE b.phase=?''', (phase,)).fetchone()
    seed = secrets.token_hex(16)
    batch_id = c.execute('INSERT INTO mix_batches(phase,seed) VALUES (?,?)', (phase,seed)).lastrowid
    ffprobe = shutil.which('ffprobe')
    samples = []
    for position, sample in enumerate(pending, original[1] + 1):
        metadata = json.loads(sample['private_metadata'])
        script_id = metadata.get('script_id')
        script_id = normalized_text(script_id) if isinstance(script_id,str) else ''
        script = ('id:' + script_id) if script_id else ('text:' + normalized_text(sample['target_text']))
        duration, source = mix_duration(sample, ffprobe)
        samples.append({'sample_id':sample['sample_id'], 'source_position':position,
                        'kind_model':sample_kind_model(sample),
                        'script_key':hashlib.sha256(script.encode('utf-8')).hexdigest(),
                        'duration_seconds':duration, 'duration_source':source})
    sessions = make_sessions(samples, mix_session_count(c, phase), seed)
    c.executemany('''INSERT INTO mix_items(sample_id,batch_id,session_number,source_position,
                     kind_model,script_key,duration_seconds,duration_source) VALUES(?,?,?,?,?,?,?,?)''',
                  ((s['sample_id'],batch_id,number,s['source_position'],s['kind_model'],
                    s['script_key'],s['duration_seconds'],s['duration_source'])
                   for number, rows in enumerate(sessions,original[0]+1) for s in rows))


def issue_mix(c, phase, user_id):
    ensure_mix(c, phase)
    pending = c.execute('''SELECT m.*,b.seed FROM mix_items m JOIN mix_batches b ON b.id=m.batch_id
        LEFT JOIN mix_orders o ON o.sample_id=m.sample_id AND o.user_id=?
        WHERE b.phase=? AND o.sample_id IS NULL ORDER BY m.session_number,m.source_position''',
        (user_id,phase)).fetchall()
    if not pending:
        return
    by_session = defaultdict(list)
    for row in pending:
        by_session[row['session_number']].append(row)
    prior = defaultdict(lambda: defaultdict(list))
    for row in c.execute('''SELECT m.session_number,o.user_id,o.sample_id FROM mix_orders o
        JOIN mix_items m USING(sample_id) JOIN mix_batches b ON b.id=m.batch_id
        WHERE b.phase=? ORDER BY o.session_position''', (phase,)):
        if row['session_number'] in by_session:
            prior[row['session_number']][row['user_id']].append(row['sample_id'])
    position = c.execute('''SELECT COALESCE(MAX(o.position),0) FROM mix_orders o
        JOIN mix_items m USING(sample_id) JOIN mix_batches b ON b.id=m.batch_id
        WHERE o.user_id=? AND b.phase=?''', (user_id,phase)).fetchone()[0]
    for number, rows in by_session.items():
        used = {tuple(order) for order in prior[number].values()}
        order = evaluator_order(rows, f"{rows[0]['seed']}:{number}:{user_id}", used)
        c.executemany('INSERT INTO mix_orders(user_id,sample_id,position,session_position) VALUES(?,?,?,?)',
                      ((user_id,sample_id,position+i,i) for i,sample_id in enumerate(order,1)))
        position += len(order)
    c.execute('UPDATE mix_batches SET issued=1 WHERE phase=? AND issued=0', (phase,))


def admin_mix_settings(c, phase):
    issued = c.execute('SELECT 1 FROM mix_batches WHERE phase=? AND issued=1 LIMIT 1',
                       (phase,)).fetchone() is not None
    return {'session_count':mix_session_count(c,phase),'issued':issued}


def evaluator_item_rows(c,user,phase):
    if user['role']!='evaluator': fail('Chỉ annotator có thể xem tiến độ.',403)
    issue_mix(c, phase, user['id'])
    rows=c.execute('''SELECT o.sample_id,o.position,o.session_position,m.session_number,s.status,
        EXISTS(SELECT 1 FROM review_flags f WHERE f.user_id=o.user_id AND f.item_id=o.sample_id) AS flagged
        FROM mix_orders o JOIN mix_items m USING(sample_id) JOIN mix_batches b ON b.id=m.batch_id
        LEFT JOIN submissions s ON s.user_id=o.user_id AND s.workflow=? AND s.item_id=o.sample_id
        WHERE o.user_id=? AND b.phase=? ORDER BY o.position''',
        (ACTIVE_WORKFLOW,user['id'],phase)).fetchall()
    active = next((row['session_number'] for row in rows if row['status'] is None), None)
    return [{'position':row['position'],'session':row['session_number'],'session_position':row['session_position'],
             'item_token':task_token(user['id'],ACTIVE_WORKFLOW,row['sample_id']),
             'status':row['status'],'flagged':bool(row['flagged']),
             'available':active is None or row['session_number']<=active or row['status'] is not None}
            for row in rows]


def item_id_for_token(c,user,phase,token):
    if not isinstance(token,str) or not re.fullmatch(r'[a-f0-9]{64}',token):
        fail('Mã mẫu không hợp lệ.')
    for row in c.execute('SELECT sample_id FROM samples WHERE phase=? ORDER BY created_at,sample_id',(phase,)):
        if hmac.compare_digest(task_token(user['id'],ACTIVE_WORKFLOW,row['sample_id']),token):
            return row['sample_id']
    fail('Mẫu không tồn tại trong giai đoạn này.',404)


def evaluator_progress(user,phase):
    with LOCK,db() as c:
        items=evaluator_item_rows(c,user,phase)
    active = next((item['session'] for item in items if not item['status']), None)
    return {'completed':sum(x['status']=='completed' for x in items),
            'handled':sum(x['status'] is not None for x in items),
            'active_session':active,'session_count':items[-1]['session'] if items else 0,
            'total':len(items),'items':items}


def open_evaluator_item(user,phase,token):
    if user['role']!='evaluator': fail('Chỉ annotator có thể mở mẫu.',403)
    with LOCK,db() as c:
        item_id=item_id_for_token(c,user,phase,token)
        items=evaluator_item_rows(c,user,phase)
        position=next(x['position'] for x in items if x['item_token']==token)
        entry=items[position-1]
        submitted=c.execute('''SELECT * FROM submissions WHERE user_id=? AND workflow=? AND item_id=?''',
                            (user['id'],ACTIVE_WORKFLOW,item_id)).fetchone()
        if not entry['available']:
            fail('Hoàn tất phiên hiện tại trước khi mở phiên này.',409)
        now=utcnow()
        seed=submitted['labels_json'] if submitted else '{}'
        c.execute('''INSERT OR IGNORE INTO drafts(user_id,workflow,item_id,content,started_at,updated_at)
            VALUES(?,?,?,?,?,?)''',(user['id'],ACTIVE_WORKFLOW,item_id,seed,now,now))
        draft=c.execute('''SELECT content FROM drafts WHERE user_id=? AND workflow=? AND item_id=?''',
                        (user['id'],ACTIVE_WORKFLOW,item_id)).fetchone()
        item=dict(c.execute('''SELECT target_text,audio_url FROM samples WHERE sample_id=?''',
                            (item_id,)).fetchone())
        c.execute('''INSERT INTO evaluator_events(user_id,item_id,phase,workflow,event_type,step,occurred_at)
            VALUES(?,?,?,?,?,?,?)''',(user['id'],item_id,phase,ACTIVE_WORKFLOW,'sample_open',None,utcnow()))
    return {'item':item,'task_token':token,'position':position,'total':len(items),
            'session':entry['session'],'session_position':entry['session_position'],
            'draft':json.loads(draft['content']),
            'submission':{'status':submitted['status'],'status_reason':submitted['status_reason']}
                         if submitted else None,'read_only':False,'flagged':entry['flagged']}


def draft_item_for_token(c,user_id,workflow,token):
    if not isinstance(token,str) or not re.fullmatch(r'[a-f0-9]{64}',token):
        fail('Mã phiếu không hợp lệ.')
    for row in c.execute('SELECT item_id FROM drafts WHERE user_id=? AND workflow=?',(user_id,workflow)):
        if hmac.compare_digest(task_token(user_id,workflow,row['item_id']),token):
            return row['item_id']
    fail('Phiếu chưa được mở hoặc đã gửi.',409)


def queue_next(user, workflow, phase):
    if workflow not in WORKFLOWS: fail('Hiện chỉ hỗ trợ đánh giá Single Audio.',409)
    with LOCK:
        progress = evaluator_progress(user,phase)
        entry = next((item for item in progress['items'] if not item['status']), None)
        result = open_evaluator_item(user,phase,entry['item_token']) if entry else {'item':None}
        with db() as c:
            target = get_target(c)
        result['progress'] = {'completed_by_you':progress['completed'],
                              'total_items':progress['total'],'target_per_item':target}
        return result


def normalize_submission(user,payload):
    workflow=str(payload.get('workflow','')).strip()
    item_id=str(payload.get('item_id','')).strip()
    status=str(payload.get('status','completed')).strip()
    if workflow not in WORKFLOWS or not ID_RE.fullmatch(item_id): fail('workflow hoặc item_id không hợp lệ.')
    if status not in {'completed','invalid','skipped'}: fail('status không hợp lệ.')
    status_reason=str(payload.get('status_reason') or '').strip()
    if status!='completed' and len(status_reason)<3:
        fail('Invalid/Skipped phải có lý do cụ thể (ít nhất 3 ký tự).')
    if len(status_reason)>2000: fail('Lý do quá dài.')
    labels={}
    if status=='completed':
        if any(key in payload for key in ('text_accuracy','error_types','pronunciation',
                                          'intonation','pacing','audio_quality','naturalness',
                                          'expressiveness')):
            fail('Phiếu này dùng rubric Micro/Macro; không nhận trường của rubric cũ.')
        confidence = payload.get('confidence')
        if confidence is not None and confidence!='' and (not isinstance(confidence,str) or confidence not in CONFIDENCE):
            fail('confidence phải là low, medium, high hoặc để trống')
        labels['confidence'] = confidence or None
        labels['note']=str(payload.get('note') or '').strip()[:4000]
        for group, choices in MICRO_GROUPS.items():
            values=payload.get(group)
            if not isinstance(values,list) or any(type(value) is not str or value not in choices
                                                    for value in values):
                fail('Micro: cần hoàn tất nhóm '+group+' bằng danh sách lỗi hoặc Không có lỗi.')
            labels[group]=list(dict.fromkeys(values))
        for score in SCORES:
            val=payload.get(score)
            if type(val) is not int or not (0<=val<=2):
                fail('Macro: '+score+' phải là số nguyên từ 0 đến 2.')
            labels[score]=val
    else:
        confidence=payload.get('confidence')
        if confidence is not None and confidence!='' and (not isinstance(confidence,str) or confidence not in CONFIDENCE):
            fail('confidence phải là low, medium, high hoặc để trống')
        labels={'confidence':confidence or None,'note':str(payload.get('note') or '').strip()[:4000]}
    return workflow,item_id,status,status_reason,labels


def all_status(c,phase):
    rows=c.execute('''SELECT i.sample_id AS id,
      SUM(CASE WHEN s.status='completed' THEN 1 ELSE 0 END) AS done,
      SUM(CASE WHEN s.status='invalid' THEN 1 ELSE 0 END) AS invalid,
      SUM(CASE WHEN s.status='skipped' THEN 1 ELSE 0 END) AS skipped
      FROM samples i LEFT JOIN submissions s ON s.workflow=? AND s.item_id=i.sample_id
      WHERE i.phase=? GROUP BY i.sample_id ORDER BY i.created_at,i.sample_id''',(ACTIVE_WORKFLOW,phase)).fetchall()
    return [{**dict(x),'done':x['done'] or 0,'invalid':x['invalid'] or 0,
             'skipped':x['skipped'] or 0} for x in rows]


def aggregate(c,phase):
    target=get_target(c)
    states=all_status(c,phase)
    rows=c.execute('''SELECT status,labels_json,item_id FROM submissions
                      WHERE workflow=? AND phase=?''',(ACTIVE_WORKFLOW,phase)).fetchall()
    completed=[json.loads(x['labels_json']) for x in rows if x['status']=='completed']
    grouped={}
    for x in rows:
        if x['status']=='completed':
            grouped.setdefault(x['item_id'],[]).append(json.loads(x['labels_json']))
    repeated=[v for v in grouped.values() if len(v)>=2]
    data={
        'total_items':len(states),
        'items':states,
        'items_at_target':sum(target>0 and x['done']>=target for x in states),
        'completed_items':sum(target>0 and x['done']>=target for x in states),
        'needs_labels':sum(max(0,target-x['done']) for x in states),
        'status_counts':{k:sum(x['status']==k for x in rows) for k in ('completed','invalid','skipped')},
        'score_means':{s:round(sum(x[s] for x in completed)/len(completed),3) if completed else None for s in SCORES},
        'score_distributions':{s:{str(v):sum(x[s]==v for x in completed) for v in range(3)} for s in SCORES},
        'micro_error_counts':{group:{choice:sum(choice in x[group] for x in completed)
                                     for choice in sorted(choices)}
                              for group,choices in MICRO_GROUPS.items()},
        'micro_no_error_counts':{group:sum(not x[group] for x in completed) for group in MICRO_GROUPS},
        'items_with_multiple_labels':len(repeated),
        'micro_full_agreement':{group:sum(len({tuple(sorted(t[group])) for t in v})==1
                                         for v in repeated) for group in MICRO_GROUPS},
        'score_average_spread':{s:round(sum(max(t[s] for t in v)-min(t[s] for t in v) for v in repeated)/len(repeated),3) if repeated else None for s in SCORES},
    }
    return {'target_annotations':target,'single':data}


def analysis_context(c,phase,group_by=DEFAULT_ANALYSIS_GROUP):
    if group_by not in ANALYSIS_GROUPS: fail('Phân loại không hợp lệ.')
    samples=[]
    for row in c.execute('''SELECT sample_id,style_instruction,kind,model,private_metadata
                            FROM samples WHERE phase=? ORDER BY created_at,sample_id''',(phase,)):
        sample=dict(row)
        metadata=json.loads(sample.pop('private_metadata'))
        sample['kind_model']=sample_kind_model(sample)
        if group_by==DEFAULT_ANALYSIS_GROUP:
            sample['group']=sample['kind_model']
        else:
            raw=sample[group_by] if group_by=='style_instruction' else metadata.get(group_by)
            sample['group']=(str(raw).strip()[:200] if raw is not None else '') or UNCLASSIFIED
        samples.append(sample)
    submissions=[]
    for row in c.execute('''SELECT s.*,u.username FROM submissions s JOIN users u ON u.id=s.user_id
        WHERE s.workflow=? AND s.phase=? ORDER BY s.submitted_at,s.id''',(ACTIVE_WORKFLOW,phase)):
        submission=dict(row)
        submission['labels']=json.loads(submission.pop('labels_json'))
        submissions.append(submission)
    events=[dict(row) for row in c.execute('''SELECT e.user_id,e.item_id,e.event_type,e.step,e.occurred_at,
        u.username FROM evaluator_events e JOIN users u ON u.id=e.user_id
        WHERE e.phase=? AND e.workflow=? ORDER BY e.occurred_at,e.id''',(phase,ACTIVE_WORKFLOW))]
    revisions=Counter(row['username'] for row in c.execute('''SELECT u.username FROM submission_revisions r
        JOIN submissions s ON s.id=r.submission_id JOIN users u ON u.id=s.user_id
        WHERE s.phase=? AND s.workflow=?''',(phase,ACTIVE_WORKFLOW)))
    flags=Counter(row['username'] for row in c.execute('''SELECT u.username FROM review_flags f
        JOIN users u ON u.id=f.user_id JOIN samples i ON i.sample_id=f.item_id
        WHERE i.phase=?''',(phase,)))
    users=[dict(row) for row in c.execute("SELECT id,username FROM users WHERE role='evaluator' ORDER BY username")]
    started=c.execute("SELECT value FROM settings WHERE key='interaction_log_started_at'").fetchone()
    return {'samples':samples,'submissions':submissions,'events':events,'revisions':revisions,
            'flags':flags,'users':users,'target':get_target(c),
            'interaction_log_started_at':started['value'] if started else None}


def analysis_mean(values):
    return round(sum(values)/len(values),2) if values else None


def analysis_stats(samples,submissions,target):
    completed=[row for row in submissions if row['status']=='completed']
    counts=Counter(row['item_id'] for row in completed)
    return {
        'sample_count':len(samples),
        'completed_samples':sum(target>0 and counts[s['sample_id']]>=target for s in samples),
        'completed_labels':len(completed),
        'target_labels':len(samples)*target,
        'missing_labels':sum(max(0,target-counts[s['sample_id']]) for s in samples),
        'status_counts':{status:sum(row['status']==status for row in submissions)
                         for status in ('completed','invalid','skipped')},
        'score_means':{key:analysis_mean([row['labels'][key] for row in completed]) for key in SCORES},
        'score_distributions':{key:{str(n):sum(row['labels'][key]==n for row in completed)
                                    for n in range(3)} for key in SCORES},
        'micro_error_counts':{group:{choice:sum(choice in row['labels'][group] for row in completed)
                                     for choice in sorted(choices)}
                              for group,choices in MICRO_GROUPS.items()},
        'micro_no_error_counts':{group:sum(not row['labels'][group] for row in completed)
                                 for group in MICRO_GROUPS},
        'confidence':{key:sum(row['labels'].get('confidence')==key for row in completed)
                      for key in ('low','medium','high')},
    }


def admin_dashboard(c,phase,group_by):
    context=analysis_context(c,phase,group_by)
    samples=context['samples'];submissions=context['submissions'];target=context['target']
    groups=[]
    for group in sorted({sample['group'] for sample in samples},key=str.casefold):
        subset=[sample for sample in samples if sample['group']==group]
        ids={sample['sample_id'] for sample in subset}
        groups.append({'group':group,**analysis_stats(subset,[row for row in submissions if row['item_id'] in ids],target)})
    evaluators=[]
    for user in context['users']:
        mine=[row for row in submissions if row['user_id']==user['id']]
        completed=[row for row in mine if row['status']=='completed']
        evaluators.append({'username':user['username'],'completed':len(completed),
            'invalid':sum(row['status']=='invalid' for row in mine),
            'skipped':sum(row['status']=='skipped' for row in mine),
            'total_samples':len(samples),
            'score_means':{key:analysis_mean([row['labels'][key] for row in completed]) for key in SCORES},
            'mean_duration_seconds':analysis_mean([row['duration_seconds'] for row in mine]),
            'revisions':context['revisions'][user['username']],
            'audio_plays':sum(event['user_id']==user['id'] and event['event_type']=='audio_play'
                              for event in context['events'])})
    return {'group_by':group_by,'target_annotations':target,
            'interaction_log_started_at':context['interaction_log_started_at'],
            'overall':analysis_stats(samples,submissions,target),
            'groups':groups,'evaluators':evaluators}


def admin_evaluator_analysis(c,phase,username,group_by=DEFAULT_ANALYSIS_GROUP):
    context=analysis_context(c,phase,group_by)
    user=next((row for row in context['users'] if row['username']==username),None)
    if user is None: fail('Evaluator không tồn tại.',404)
    mine=[row for row in context['submissions'] if row['user_id']==user['id']]
    events=[row for row in context['events'] if row['user_id']==user['id']]
    sample_by_id={sample['sample_id']:sample for sample in context['samples']}
    daily=[]
    for day in sorted({row['submitted_at'][:10] for row in mine}):
        rows=[row for row in mine if row['submitted_at'].startswith(day)]
        daily.append({'day':day,**analysis_stats([],rows,context['target'])})
    groups=[]
    for group in sorted({sample['group'] for sample in context['samples']},key=str.casefold):
        rows=[row for row in mine if sample_by_id[row['item_id']]['group']==group]
        if rows:
            groups.append({'group':group,**analysis_stats([],rows,context['target'])})
    samples=[{'sample_id':row['item_id'],'group':sample_by_id[row['item_id']]['group'],
              'kind_model':sample_by_id[row['item_id']]['kind_model'],
              'status':row['status'],'status_reason':row['status_reason'],
              'submitted_at':row['submitted_at'],'duration_seconds':row['duration_seconds'],
              'labels':row['labels']} for row in reversed(mine)]
    return {'group_by':group_by,'username':username,'total_samples':len(context['samples']),
            'summary':analysis_stats(context['samples'],mine,context['target']),
            'mean_duration_seconds':analysis_mean([row['duration_seconds'] for row in mine]),
            'revisions':context['revisions'][username],'flags':context['flags'][username],
            'interaction_log_started_at':context['interaction_log_started_at'],
            'event_counts':dict(Counter(row['event_type'] for row in events)),
            'recent_events':[{'sample_id':row['item_id'],'event_type':row['event_type'],
                              'step':row['step'],'occurred_at':row['occurred_at']}
                             for row in reversed(events[-80:])],
            'daily':daily,'groups':groups,'samples':samples}


def admin_group_analysis(c,phase,group_by,group,pattern,score_metric,minimum,maximum):
    context=analysis_context(c,phase,group_by)
    if len(group)>2*MAX_CLASSIFICATION_PART+1 or len(pattern)>100: fail('Bộ lọc quá dài.')
    if score_metric and score_metric not in SCORES: fail('Tiêu chí điểm không hợp lệ.')
    if (minimum is not None or maximum is not None) and not score_metric:
        fail('Chọn tiêu chí trước khi lọc điểm.')
    if minimum is not None and (minimum<0 or minimum>2): fail('Điểm tối thiểu không hợp lệ.')
    if maximum is not None and (maximum<0 or maximum>2): fail('Điểm tối đa không hợp lệ.')
    if minimum is not None and maximum is not None and minimum>maximum: fail('Khoảng điểm không hợp lệ.')
    groups={sample['group'] for sample in context['samples']}
    if group and group not in groups: fail('Nhóm không tồn tại.',404)
    by_sample=defaultdict(list)
    for row in context['submissions']: by_sample[row['item_id']].append(row)
    filtered=[]
    for sample in context['samples']:
        if group and sample['group']!=group: continue
        name=sample['sample_id'].casefold()
        query=pattern.casefold()
        if query and not (fnmatch.fnmatchcase(name,query) if any(ch in query for ch in '*?[]') else query in name):
            continue
        if score_metric:
            values=[row['labels'][score_metric] for row in by_sample[sample['sample_id']]
                    if row['status']=='completed']
            mean=analysis_mean(values)
            if mean is None or minimum is not None and mean<minimum or maximum is not None and mean>maximum:
                continue
        filtered.append(sample)
    selected={sample['sample_id'] for sample in filtered}
    submissions=[row for row in context['submissions'] if row['item_id'] in selected]
    sample_rows=[]
    for sample in filtered:
        rows=by_sample[sample['sample_id']]
        stats=analysis_stats([sample],rows,context['target'])
        sample_rows.append({'sample_id':sample['sample_id'],'group':sample['group'],
                            'kind_model':sample['kind_model'],'kind':sample['kind'],'model':sample['model'],
                            'status_counts':stats['status_counts'],
                            'score_means':stats['score_means'],
                            'micro_error_counts':stats['micro_error_counts'],
                            'annotations':[{'username':row['username'],'status':row['status'],
                                'status_reason':row['status_reason'],'labels':row['labels'],
                                'submitted_at':row['submitted_at']} for row in rows]})
    return {'group_by':group_by,'group':group,
            'filters':{'pattern':pattern,'score_metric':score_metric,'minimum':minimum,'maximum':maximum},
            'available_samples':sum(not group or sample['group']==group for sample in context['samples']),
            'target_annotations':context['target'],
            'summary':analysis_stats(filtered,submissions,context['target']),
            'samples':sample_rows}


def admin_sample_rows(c):
    rows = []
    for record in c.execute('''SELECT sample_id,target_text,audio_url,style_instruction,reference_audio_url,
                               kind,model,private_metadata,created_at,duration_seconds
                               FROM samples ORDER BY created_at,sample_id'''):
        sample = dict(record)
        sample['kind_model'] = sample_kind_model(sample)
        sample['private_metadata'] = json.loads(sample['private_metadata'])
        rows.append(sample)
    return rows


def export_rows(c,kind):
    if kind=='samples':
        return admin_sample_rows(c)
    if kind=='evaluator_events':
        return [dict(row) for row in c.execute('''SELECT u.username,e.item_id AS sample_id,
            e.workflow,e.event_type,e.step,e.occurred_at FROM evaluator_events e
            JOIN users u ON u.id=e.user_id ORDER BY e.id''')]
    if kind=='submission_revisions':
        result=[]
        for x in c.execute('''SELECT r.id AS revision_id,r.previous_record,r.revised_at,u.username
            FROM submission_revisions r JOIN submissions s ON s.id=r.submission_id
            JOIN users u ON u.id=s.user_id ORDER BY r.id'''):
            previous=json.loads(x['previous_record'])
            labels=json.loads(previous['labels_json'])
            result.append({'revision_id':x['revision_id'],'username':x['username'],
                           'sample_id':previous['item_id'],
                           'workflow':previous['workflow'],
                           'status':previous['status'],'status_reason':previous['status_reason'],
                           'started_at':previous['started_at'],'submitted_at':previous['submitted_at'],
                           'duration_seconds':previous['duration_seconds'],
                           'revised_at':x['revised_at'],**labels})
        return result
    result=[]
    workflow = LEGACY_WORKFLOW if kind=='legacy_single_annotations' else ACTIVE_WORKFLOW
    for x in c.execute('''SELECT s.*,u.username FROM submissions s JOIN users u ON u.id=s.user_id
                          WHERE s.workflow=? ORDER BY s.item_id,s.submitted_at''',(workflow,)):
        d=dict(x)
        labels=json.loads(d.pop('labels_json'))
        d.pop('user_id',None)
        d.pop('id',None)
        d.pop('display_swapped',None)
        d.pop('phase',None)
        d['sample_id']=d.pop('item_id')
        d.update(labels)
        result.append(d)
    return result


class Handler(BaseHTTPRequestHandler):
    server_version = 'TTSAnnotation/1.0'

    def log_message(self, fmt, *args):
        sys.stderr.write('[%s] %s\n' % (self.log_date_time_string(), fmt%args))

    def send_bytes(self,data,ctype='application/json; charset=utf-8',status=200,extra=None):
        self.send_response(status)
        self.send_header('Content-Type',ctype)
        self.send_header('Content-Length',str(len(data)))
        self.send_header('Cache-Control','no-store')
        self.send_header('X-Content-Type-Options','nosniff')
        self.send_header('Referrer-Policy','no-referrer')
        self.send_header('X-Frame-Options','DENY')
        for key,value in (extra or {}).items(): self.send_header(key,str(value))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self,o,status=200,extra=None):
        self.send_bytes(json_dumps(o).encode('utf-8'),status=status,extra=extra)

    def do_GET(self):
        try: self.route_get()
        except ApiError as e: self.send_json({'error':str(e)},e.status)
        except (sqlite3.IntegrityError,ValueError) as e: self.send_json({'error':str(e)},400)
        except Exception:
            import traceback; traceback.print_exc();self.send_json({'error':'Lỗi máy chủ.'},500)

    def do_POST(self):
        try: check_origin(self);self.route_post()
        except ApiError as e: self.send_json({'error':str(e)},e.status)
        except (sqlite3.IntegrityError,ValueError) as e: self.send_json({'error':str(e)},400)
        except Exception:
            import traceback;traceback.print_exc();self.send_json({'error':'Lỗi máy chủ.'},500)

    def parsed(self):
        p=urllib.parse.urlsplit(self.path)
        return p.path,urllib.parse.parse_qs(p.query)

    def route_get(self):
        path,qs=self.parsed()
        if path=='/':
            data=HTML.read_bytes()
            script=re.search(rb'<script>(.*?)</script>',data,re.DOTALL)
            if not script: fail('Thiếu JavaScript giao diện.',500)
            # HTML parsing normalizes CRLF before browsers verify CSP hashes.
            script_hash=base64.b64encode(hashlib.sha256(script.group(1).replace(b'\r\n',b'\n')).digest()).decode('ascii')
            csp=("default-src 'self'; script-src 'self' 'sha256-"+script_hash+"'; "
                 "style-src 'self' 'unsafe-inline'; media-src 'self' https:; "
                 "connect-src 'self'; img-src 'self' data:; object-src 'none'; "
                 "frame-ancestors 'none'; base-uri 'none'")
            self.send_bytes(data,'text/html; charset=utf-8',extra={'Content-Security-Policy':csp})
            return
        if path=='/favicon.ico':
            self.send_bytes(b'',status=204);return
        if path=='/api/admin/manifest-template':
            auth(self,True)
            self.send_bytes(MANIFEST_TEMPLATE.read_bytes(),'application/json; charset=utf-8',
                            extra={'Content-Disposition':'attachment; filename="tts_manifest_template.json"'})
            return
        if path.startswith('/media/'):
            auth(self)
            name=path[len('/media/'):]
            if not re.fullmatch(r'[a-f0-9]{32}\.(?:mp3|wav|ogg|m4a|aac|webm|flac|opus)',name): fail('Audio không tồn tại',404)
            src=MEDIA/name
            if not src.is_file(): fail('Audio không tồn tại',404)
            self.send_media(src)
            return
        if path=='/api/me':
            user=auth(self);self.send_json({'user':user});return
        if path=='/api/next':
            user=auth(self)
            reject_phase(qs)
            wf=qs.get('workflow',[ACTIVE_WORKFLOW])[0]
            self.send_json(queue_next(user,wf,DATASET));return
        if path=='/api/evaluator/progress':
            user=auth(self)
            reject_phase(qs)
            self.send_json(evaluator_progress(user,DATASET));return
        if path=='/api/evaluator/item':
            user=auth(self)
            reject_phase(qs)
            token=qs.get('token',[''])[0]
            self.send_json(open_evaluator_item(user,DATASET,token));return
        if path=='/api/admin/data':
            auth(self,True)
            with db() as c:
                self.send_json({'samples':admin_sample_rows(c),'target_annotations':get_target(c)})
            return
        if path=='/api/admin/users':
            auth(self,True)
            with db() as c:
                rows=[dict(x) for x in c.execute('SELECT username,role,created_at FROM users ORDER BY created_at')]
                target=get_target(c)
            self.send_json({'users':rows,'target_annotations':target});return
        if path=='/api/admin/quality':
            auth(self,True)
            reject_phase(qs)
            with db() as c: self.send_json(aggregate(c,DATASET))
            return
        if path=='/api/admin/dashboard':
            auth(self,True)
            reject_phase(qs)
            group_by=qs.get('group_by',[DEFAULT_ANALYSIS_GROUP])[0]
            with db() as c: self.send_json(admin_dashboard(c,DATASET,group_by))
            return
        if path=='/api/admin/mixing':
            auth(self,True)
            reject_phase(qs)
            with db() as c:
                result=admin_mix_settings(c,DATASET)
            self.send_json(result);return
        if path=='/api/admin/dashboard/evaluator':
            auth(self,True)
            reject_phase(qs)
            username=qs.get('username',[''])[0]
            group_by=qs.get('group_by',[DEFAULT_ANALYSIS_GROUP])[0]
            with db() as c: self.send_json(admin_evaluator_analysis(c,DATASET,username,group_by))
            return
        if path in ('/api/admin/dashboard/detail','/api/admin/dashboard/group'):
            auth(self,True)
            reject_phase(qs)
            group_by=qs.get('group_by',[DEFAULT_ANALYSIS_GROUP])[0]
            group=qs.get('group',[''])[0]
            pattern=qs.get('pattern',[''])[0]
            score_metric=qs.get('score_metric',[''])[0]
            try:
                minimum=int(qs['minimum'][0]) if 'minimum' in qs else None
                maximum=int(qs['maximum'][0]) if 'maximum' in qs else None
            except ValueError: fail('Khoảng điểm không hợp lệ.')
            with db() as c:
                self.send_json(admin_group_analysis(c,DATASET,group_by,group,pattern,
                                                    score_metric,minimum,maximum))
            return
        if path=='/api/admin/submissions':
            auth(self,True)
            reject_phase(qs)
            with db() as c:
                rows=[]
                for x in c.execute('''SELECT s.*,u.username FROM submissions s JOIN users u ON u.id=s.user_id
                                      WHERE s.workflow=? ORDER BY s.submitted_at DESC''',(ACTIVE_WORKFLOW,)):
                    item=dict(x);item.pop('user_id');item.pop('phase',None);item['labels']=json.loads(item.pop('labels_json'));rows.append(item)
            self.send_json({'submissions':rows});return
        if path=='/api/admin/export':
            auth(self,True)
            kind=qs.get('kind',[''])[0]
            if kind not in {'samples','single_annotations','single_annotations_csv',
                            'legacy_single_annotations','legacy_single_annotations_csv',
                            'submission_revisions','evaluator_events'}:
                fail('Export không hợp lệ.')
            with db() as c:
                rawkind=kind.removesuffix('_csv')
                rows=export_rows(c,rawkind)
            if kind.endswith('_csv'):
                buf=io.StringIO()
                keys=LEGACY_EXPORT_COLUMNS if kind=='legacy_single_annotations_csv' else SINGLE_EXPORT_COLUMNS
                w=csv.DictWriter(buf,fieldnames=keys,extrasaction='ignore');w.writeheader()
                for row in rows: w.writerow({k:json_dumps(v) if isinstance(v,(list,dict)) else v for k,v in row.items()})
                data=('\ufeff'+buf.getvalue()).encode('utf-8')
                typ='text/csv; charset=utf-8'
                name=kind+'.csv' if not kind.endswith('_csv') else kind[:-4]+'.csv'
            else:
                data=('\n'.join(json_dumps(x) for x in rows)+'\n').encode('utf-8') if rows else b''
                typ='application/x-ndjson; charset=utf-8';name=kind+'.jsonl'
            self.send_bytes(data,typ,extra={'Content-Disposition':f'attachment; filename="{name}"'})
            return
        fail('Không tìm thấy đường dẫn.',404)

    def send_media(self,src):
        size=src.stat().st_size
        mime=AUDIO_MIME[src.suffix.lower()]
        start=0;end=size-1;status=200
        rng=self.headers.get('Range','')
        if rng:
            m=re.fullmatch(r'bytes=(\d*)-(\d*)',rng.strip())
            if m:
                if m.group(1): start=int(m.group(1))
                if m.group(2): end=min(size-1,int(m.group(2)))
                if not m.group(1) and m.group(2): start=max(0,size-int(m.group(2)));end=size-1
                if start>=size or end<start: fail('Range không hợp lệ',416)
                status=206
        self.send_response(status)
        self.send_header('Content-Type',mime)
        self.send_header('Content-Length',str(end-start+1))
        self.send_header('Accept-Ranges','bytes')
        self.send_header('Cache-Control','private,max-age=300')
        self.send_header('X-Content-Type-Options','nosniff')
        if status==206: self.send_header('Content-Range',f'bytes {start}-{end}/{size}')
        self.end_headers()
        with src.open('rb') as f:
            f.seek(start)
            remaining=end-start+1
            while remaining>0:
                chunk=f.read(min(1024*256,remaining))
                if not chunk: break
                self.wfile.write(chunk);remaining-=len(chunk)

    def route_post(self):
        path,qs=self.parsed()
        if path=='/api/login':
            d=body_json(self)
            username=str(d.get('username','')).strip();password=str(d.get('password',''))
            with db() as c:
                row=c.execute('SELECT * FROM users WHERE username=?',(username,)).fetchone()
                if not row or not pw_verify(password,row['password_hash']): fail('Tên đăng nhập hoặc mật khẩu không đúng.',401)
                token=secrets.token_urlsafe(36)
                digest=hashlib.sha256(token.encode()).hexdigest()
                c.execute('DELETE FROM sessions WHERE expires<?',(time.time(),))
                c.execute('INSERT INTO sessions(token_hash,user_id,expires) VALUES(?,?,?)',(digest,row['id'],time.time()+14*24*3600))
            ck=f'tts_session={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age={14*24*3600}'
            if self.headers.get('X-Forwarded-Proto')=='https': ck+='; Secure'
            self.send_json({'user':{'id':row['id'],'username':row['username'],'role':row['role']}},extra={'Set-Cookie':ck})
            return
        if path=='/api/logout':
            user=auth(self)
            raw=self.headers.get('Cookie','');cookie=SimpleCookie()
            try: cookie.load(raw)
            except Exception: pass
            if 'tts_session' in cookie:
                digest=hashlib.sha256(cookie['tts_session'].value.encode()).hexdigest()
                with db() as c: c.execute('DELETE FROM sessions WHERE token_hash=?',(digest,))
            self.send_json({'ok':True},extra={'Set-Cookie':'tts_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0'});return
        if path=='/api/evaluator/flag':
            user=auth(self)
            if user['role']!='evaluator': fail('Chỉ annotator có thể đánh dấu mẫu.',403)
            d=body_json(self)
            reject_phase(d)
            flagged=d.get('flagged')
            if type(flagged) is not bool: fail('flagged phải là true hoặc false.')
            with LOCK,db() as c:
                item_id=item_id_for_token(c,user,DATASET,d.get('item_token'))
                if flagged:
                    c.execute('INSERT OR IGNORE INTO review_flags(user_id,item_id) VALUES(?,?)',
                              (user['id'],item_id))
                else:
                    c.execute('DELETE FROM review_flags WHERE user_id=? AND item_id=?',
                              (user['id'],item_id))
            self.send_json({'ok':True,'flagged':flagged});return
        if path=='/api/evaluator/event':
            user=auth(self)
            if user['role']!='evaluator': fail('Chỉ annotator có thể ghi thao tác.',403)
            d=body_json(self)
            reject_phase(d)
            event_type=d.get('event_type')
            step=d.get('step')
            if event_type not in EVALUATOR_EVENTS: fail('Loại thao tác không hợp lệ.')
            if event_type=='step_change':
                if type(step) is not int or not 0<=step<=6: fail('Bước không hợp lệ.')
            elif step is not None: fail('Thao tác audio không có bước.')
            with LOCK,db() as c:
                item_id=item_id_for_token(c,user,DATASET,d.get('item_token'))
                c.execute('''INSERT INTO evaluator_events(user_id,item_id,phase,workflow,event_type,step,occurred_at)
                    VALUES(?,?,?,?,?,?,?)''',(user['id'],item_id,DATASET,ACTIVE_WORKFLOW,event_type,step,utcnow()))
            self.send_json({'ok':True});return
        if path=='/api/draft':
            user=auth(self)
            if user['role']!='evaluator': fail('Chỉ annotator có thể lưu bản nháp.',403)
            d=body_json(self)
            wf=d.get('workflow')
            if wf not in WORKFLOWS: fail('Hiện chỉ hỗ trợ đánh giá Single Audio.',409)
            if not isinstance(wf,str) or wf not in WORKFLOWS: fail('Draft không hợp lệ.')
            content=d.get('content',{})
            if not isinstance(content,dict) or len(json_dumps(content))>20000: fail('Draft content không hợp lệ.')
            table,key='samples','sample_id'
            with LOCK, db() as c:
                item_id=draft_item_for_token(c,user['id'],wf,d.get('item_token'))
                exists=c.execute(f'SELECT 1 FROM {table} WHERE {key}=?',(item_id,)).fetchone()
                if not exists: fail('Item không tồn tại.',404)
                timestamp=utcnow()
                c.execute('''INSERT INTO drafts(user_id,workflow,item_id,content,started_at,updated_at)
                      VALUES(?,?,?,?,?,?) ON CONFLICT(user_id,workflow,item_id) DO UPDATE SET content=excluded.content,updated_at=excluded.updated_at''',
                      (user['id'],wf,item_id,json_dumps(content),timestamp,timestamp))
            self.send_json({'ok':True});return
        if path=='/api/submit':
            user=auth(self)
            if user['role']!='evaluator': fail('Chỉ annotator có thể gửi phiếu.',403)
            d=body_json(self)
            wf=d.get('workflow')
            if wf not in WORKFLOWS: fail('Hiện chỉ hỗ trợ đánh giá Single Audio.',409)
            if not isinstance(wf,str) or wf not in WORKFLOWS: fail('Workflow không hợp lệ.')
            with LOCK,db() as c:
                item_id=draft_item_for_token(c,user['id'],wf,d.get('item_token'))
                wf,item_id,status,reason,labels=normalize_submission(user,{**d,'item_id':item_id})
                table,key='samples','sample_id'
                row=c.execute(f'SELECT phase FROM {table} WHERE {key}=?',(item_id,)).fetchone()
                if not row: fail('Item không tồn tại.',404)
                old=c.execute('SELECT * FROM submissions WHERE user_id=? AND workflow=? AND item_id=?',
                              (user['id'],wf,item_id)).fetchone()
                editing=d.get('edit') is True
                if old and not editing: fail('Phiếu đã có; mở lại mẫu để sửa.',409)
                if editing and not old: fail('Chưa có phiếu để sửa.',409)
                entry=next(x for x in evaluator_item_rows(c,user,DATASET)
                           if x['item_token']==d['item_token'])
                if not entry['available']:
                    fail('Hoàn tất phiên hiện tại trước khi gửi phiếu này.',409)
                draft=c.execute('''SELECT started_at FROM drafts WHERE user_id=? AND workflow=? AND item_id=?''',
                                (user['id'],wf,item_id)).fetchone()
                if not draft: fail('Chưa mở item này trong phiên đánh giá.',409)
                started=draft['started_at'];submitted=utcnow()
                try:
                    t1=datetime.fromisoformat(started);t2=datetime.fromisoformat(submitted)
                    duration=max(0,int((t2-t1).total_seconds()))
                except Exception: duration=0
                if old:
                    c.execute('''INSERT INTO submission_revisions(submission_id,previous_record,revised_at)
                        VALUES(?,?,?)''',(old['id'],json_dumps(dict(old)),submitted))
                    duration+=old['duration_seconds']
                    c.execute('''UPDATE submissions SET status=?,labels_json=?,status_reason=?,submitted_at=?,
                        duration_seconds=? WHERE id=?''',
                        (status,json_dumps(labels),reason,submitted,duration,old['id']))
                else:
                    c.execute('''INSERT INTO submissions(user_id,workflow,item_id,phase,status,labels_json,display_swapped,
                          status_reason,started_at,submitted_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                          (user['id'],wf,item_id,DATASET,status,json_dumps(labels),0,reason,started,submitted,duration))
                c.execute('DELETE FROM drafts WHERE user_id=? AND workflow=? AND item_id=?',(user['id'],wf,item_id))
            self.send_json({'ok':True,'status':status,'submitted_at':submitted,
                            'duration_seconds':duration,'revised':bool(old)});return
        if path=='/api/admin/users':
            auth(self,True);d=body_json(self)
            username=str(d.get('username','')).strip();password=str(d.get('password',''))
            role=str(d.get('role','evaluator'))
            if not USER_RE.fullmatch(username): fail('Username: 3–40 ký tự a-z, A-Z, số, . _ -')
            if len(password)<8: fail('Mật khẩu tối thiểu 8 ký tự.')
            if role not in {'admin','evaluator'}: fail('Role không hợp lệ.')
            with db() as c:
                c.execute('INSERT INTO users(username,password_hash,role,created_at) VALUES(?,?,?,?)',
                          (username,pw_hash(password),role,utcnow()))
            self.send_json({'ok':True,'username':username},201);return
        if path=='/api/admin/target':
            auth(self,True)
            fail('Mục tiêu được tính theo số tài khoản evaluator.',409)
        if path=='/api/admin/mixing':
            auth(self,True);d=body_json(self)
            reject_phase(d)
            count=d.get('session_count')
            if type(count) is not int or not 1<=count<=MAX_MIX_SESSIONS:
                fail(f'Số phiên phải là số nguyên từ 1 đến {MAX_MIX_SESSIONS}.')
            with LOCK,db() as c:
                if count!=mix_session_count(c,DATASET):
                    c.execute('''INSERT INTO settings(key,value) VALUES(?,?)
                                 ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                              ('mix_sessions',str(count)))
                    c.execute('DELETE FROM mix_batches WHERE issued=0')
                result=admin_mix_settings(c,DATASET)
            self.send_json(result);return
        if path=='/api/admin/upload':
            auth(self,True)
            filename=qs.get('filename',['audio.wav'])[0]
            ext=Path(filename).suffix.lower()
            if ext not in AUDIO_EXT: fail('Chỉ nhận audio: '+', '.join(sorted(AUDIO_EXT)))
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=MAX_UPLOAD: fail('File audio vượt giới hạn 60 MB hoặc rỗng.',413)
            content=self.rfile.read(length)
            if not looks_like_audio(content,ext): fail('File không có header audio hợp lệ cho phần mở rộng đã chọn.')
            name=secrets.token_hex(16)+ext
            (MEDIA/name).write_bytes(content)
            self.send_json({'ok':True,'audio_url':'/media/'+name,'bytes':len(content)},201);return
        if path=='/api/admin/sample':
            auth(self,True);d=body_json(self)
            fields=normalize_sample(d)
            with LOCK,db() as c:
                c.execute('''INSERT INTO samples(sample_id,target_text,audio_url,style_instruction,reference_audio_url,
                          phase,kind,model,private_metadata,created_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?)''', fields)
            self.send_json({'ok':True,'sample_id':fields[0]},201);return
        if path=='/api/admin/pair':
            auth(self,True)
            fail('Hiện chỉ hỗ trợ đánh giá Single Audio; không tạo Pairwise mới.',409)
        if path=='/api/admin/import':
            auth(self,True);d=body_json(self)
            samples=d.get('samples',[])
            if not isinstance(samples,list): fail('samples phải là danh sách.')
            if 'pairs' in d: fail('Hiện chỉ hỗ trợ Single Audio; manifest không nhận pairs.',409)
            if not samples: fail('Manifest không có samples.')
            if len(samples)>10000: fail('Batch quá lớn, chia nhỏ dữ liệu.')
            with LOCK,db() as c:
                for raw in samples:
                    fields=normalize_sample(raw, from_manifest=True)
                    c.execute('''INSERT INTO samples(sample_id,target_text,audio_url,style_instruction,reference_audio_url,
                                    phase,kind,model,private_metadata,created_at,duration_seconds) VALUES(?,?,?,?,?,?,?,?,?,?,?)''',fields)
            self.send_json({'ok':True,'imported_samples':len(samples)},201);return
        fail('Không tìm thấy đường dẫn.',404)


def main():
    p=argparse.ArgumentParser(description='Vietnamese TTS Annotation web app')
    p.add_argument('--host',default='127.0.0.1')
    p.add_argument('--port',type=int,default=8765)
    args=p.parse_args()
    setup()
    server=ThreadingHTTPServer((args.host,args.port),Handler)
    print(f'Vietnamese TTS Annotation: http://127.0.0.1:{args.port}/',flush=True)
    if args.host not in ('127.0.0.1','localhost'):
        print('LAN mode enabled: trusted network only; use HTTPS for internet exposure.',flush=True)
    print(f'Storage: {DBPATH}',flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: print('\nShutting down…')
    finally: server.server_close()


if __name__=='__main__': main()
