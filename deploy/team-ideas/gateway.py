#!/usr/bin/env python3
import base64
import contextlib
import fcntl
import hashlib
import json
import hmac
import http.cookies
import ipaddress
import math
import mimetypes
import os
import posixpath
import re
import secrets
import threading
import time
import urllib.parse
import subprocess
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SITE_ROOT = Path(os.environ.get('SITE_ROOT', '/var/www/signal.sandalsrocks.com')).resolve()
ACCESS_CODE = os.environ['PORTAL_ACCESS_CODE']
SESSION_SECRET = os.environ['PORTAL_SESSION_SECRET'].encode('utf-8')
COOKIE_NAME = os.environ.get('PORTAL_COOKIE_NAME', 'signal_sandals_session')
SESSION_TTL = int(os.environ.get('PORTAL_SESSION_TTL', '604800'))
BRAND_NAME = os.environ.get('PORTAL_BRAND_NAME', 'Signal Desk')
PORT = int(os.environ.get('PORT', '8321'))
REFRESH_RUNNER = Path(os.environ.get('SIGNAL_DESK_REFRESH_RUNNER', '/opt/signal-desk-data/refresh_api_runner.py')).resolve()
REFRESH_STATUS = Path(os.environ.get('SIGNAL_DESK_REFRESH_STATUS', '/opt/signal.sandalsrocks.com/refresh_status.json')).resolve()
REFRESH_START_LOCK_PATH = Path(os.environ.get('SIGNAL_DESK_REFRESH_START_LOCK', str(REFRESH_STATUS.with_suffix('.start.lock')))).resolve()
TEAM_IDEAS_PATH = Path(os.environ.get('SIGNAL_DESK_TEAM_IDEAS', '/opt/signal-desk-data/team_ideas.json')).resolve()
TEAM_IDEAS_LOCK_PATH = Path(os.environ.get('SIGNAL_DESK_TEAM_IDEAS_LOCK', str(TEAM_IDEAS_PATH.with_suffix('.lock')))).resolve()
TEAM_IDEA_SETUPS = {'Momentum', 'Swing', 'Event-driven', 'Longer-term watch'}
TEAM_IDEA_TICKER = re.compile(r'^[A-Z][A-Z0-9.-]{0,9}$')
TEAM_IDEAS_THREAD_LOCK = threading.Lock()
REFRESH_START_THREAD_LOCK = threading.Lock()
MAX_TEAM_IDEAS = 50
LOGIN_MAX_FAILURES = int(os.environ.get('PORTAL_LOGIN_MAX_FAILURES', '5'))
LOGIN_BACKOFF_BASE = float(os.environ.get('PORTAL_LOGIN_BACKOFF_BASE', '1'))
LOGIN_BACKOFF_MAX = float(os.environ.get('PORTAL_LOGIN_BACKOFF_MAX', '30'))
LOGIN_ATTEMPT_WINDOW = float(os.environ.get('PORTAL_LOGIN_ATTEMPT_WINDOW', '300'))
REFRESH_START_TIMEOUT = float(os.environ.get('SIGNAL_DESK_REFRESH_START_TIMEOUT', '30'))
LOGIN_FAILURES = {}
LOGIN_FAILURES_LOCK = threading.Lock()


def utc_now() -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


class RequestError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def login_retry_after(client: str, now: float | None = None) -> int:
    current = time.monotonic() if now is None else now
    with LOGIN_FAILURES_LOCK:
        state = LOGIN_FAILURES.get(client)
        if not state:
            return 0
        if current - state['last_failure'] > LOGIN_ATTEMPT_WINDOW:
            LOGIN_FAILURES.pop(client, None)
            return 0
        return max(0, math.ceil(state['blocked_until'] - current))


def record_login_failure(client: str, now: float | None = None) -> None:
    current = time.monotonic() if now is None else now
    with LOGIN_FAILURES_LOCK:
        stale = [key for key, value in LOGIN_FAILURES.items() if current - value['last_failure'] > LOGIN_ATTEMPT_WINDOW]
        for key in stale:
            LOGIN_FAILURES.pop(key, None)
        state = LOGIN_FAILURES.get(client, {'failures': 0, 'last_failure': current, 'blocked_until': current})
        failures = state['failures'] + 1
        delay = 0.0
        if failures >= LOGIN_MAX_FAILURES:
            delay = min(LOGIN_BACKOFF_MAX, LOGIN_BACKOFF_BASE * (2 ** (failures - LOGIN_MAX_FAILURES)))
        LOGIN_FAILURES[client] = {
            'failures': failures,
            'last_failure': current,
            'blocked_until': current + delay,
        }


def clear_login_failures(client: str) -> None:
    with LOGIN_FAILURES_LOCK:
        LOGIN_FAILURES.pop(client, None)


def read_team_ideas() -> dict:
    if not TEAM_IDEAS_PATH.exists():
        return {'version': 1, 'updated_at': None, 'ideas': []}
    try:
        payload = json.loads(TEAM_IDEAS_PATH.read_text())
        ideas = payload.get('ideas') if isinstance(payload, dict) else []
        if not isinstance(ideas, list):
            raise ValueError('ideas must be a list')
        return {'version': 1, 'updated_at': payload.get('updated_at'), 'ideas': ideas}
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f'Team Ideas store is invalid: {exc}') from exc


def write_team_ideas(payload: dict) -> None:
    TEAM_IDEAS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TEAM_IDEAS_PATH.with_name(f'.{TEAM_IDEAS_PATH.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(payload, indent=2) + '\n')
    os.chmod(tmp, 0o640)
    tmp.replace(TEAM_IDEAS_PATH)


@contextlib.contextmanager
def team_ideas_transaction():
    with TEAM_IDEAS_THREAD_LOCK:
        TEAM_IDEAS_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with TEAM_IDEAS_LOCK_PATH.open('a+') as lock_file:
            os.chmod(TEAM_IDEAS_LOCK_PATH, 0o640)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def refresh_start_transaction():
    with REFRESH_START_THREAD_LOCK:
        REFRESH_START_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        with REFRESH_START_LOCK_PATH.open('a+') as lock_file:
            os.chmod(REFRESH_START_LOCK_PATH, 0o640)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{threading.get_ident()}.tmp')
    tmp.write_text(json.dumps(payload, indent=2) + '\n')
    tmp.replace(path)


LOGIN_HTML = '''<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{brand} · Private Preview</title>
  <style>
    :root {{ --ink:#101828; --text:#243044; --muted:#667085; --line:#d9e1ee; --blue:#3157d5; --green:#13875b; --bg:#f6f8fc; --card:#ffffff; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; min-height:100vh; font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; color:var(--text); background:radial-gradient(circle at 20% 0%,#edf3ff 0,#f7f8fb 34%,#f7f8fb 100%); display:grid; place-items:center; padding:24px; }}
    .shell {{ width:min(500px,100%); }}
    .mark {{ width:54px; height:54px; border-radius:16px; background:linear-gradient(135deg,#111827,#2442a7); color:white; display:grid; place-items:center; font:900 17px ui-monospace,"SF Mono",Menlo,monospace; box-shadow:0 18px 44px rgba(29,41,57,.12); margin:0 auto 18px; }}
    .card {{ background:rgba(255,255,255,.9); border:1px solid var(--line); border-radius:24px; padding:32px; box-shadow:0 24px 80px rgba(29,41,57,.12); backdrop-filter:blur(16px); }}
    .eyebrow {{ color:var(--blue); text-transform:uppercase; letter-spacing:.16em; font:800 11px ui-monospace,"SF Mono",Menlo,monospace; text-align:center; margin-bottom:10px; }}
    h1 {{ margin:0; color:var(--ink); font-size:clamp(34px,8vw,52px); line-height:.95; letter-spacing:-.06em; text-align:center; }}
    p {{ margin:16px auto 26px; color:var(--muted); line-height:1.55; text-align:center; max-width:36ch; font-weight:600; }}
    form {{ display:grid; gap:12px; }}
    label {{ font:800 12px ui-monospace,"SF Mono",Menlo,monospace; color:var(--muted); text-transform:uppercase; letter-spacing:.08em; }}
    input {{ width:100%; border:1px solid var(--line); background:#fff; border-radius:16px; padding:16px 17px; font-size:18px; outline:none; color:var(--ink); }}
    input:focus {{ border-color:var(--blue); box-shadow:0 0 0 4px rgba(49,87,213,.12); }}
    button {{ border:0; border-radius:16px; background:#101828; color:white; font-weight:900; font-size:16px; padding:16px 20px; cursor:pointer; }}
    button:hover {{ background:var(--blue); }}
    .error {{ background:#fff7ed; color:#b86b00; border:1px solid #f4d6a6; padding:12px 14px; border-radius:14px; font-weight:800; text-align:center; margin-bottom:14px; }}
    .foot {{ margin-top:16px; color:#8a94a6; font-size:12px; text-align:center; }}
  </style>
</head>
<body>
  <main class="shell">
    <div class="mark">SD</div>
    <section class="card">
      <div class="eyebrow">Private trading desk preview</div>
      <h1>{brand}</h1>
      <p>Private preview for invited friends. Enter the shared access code to view the mockup.</p>
      {error}
      <form method="post" action="/login">
        <label for="code">Access code</label>
        <input id="code" name="code" type="password" autocomplete="current-password" autofocus>
        <button type="submit">Open Signal Desk</button>
      </form>
    </section>
    <div class="foot">Research mockup only · no live trading connection</div>
  </main>
</body>
</html>'''

def sign(payload: str) -> str:
    return hmac.new(SESSION_SECRET, payload.encode('utf-8'), hashlib.sha256).hexdigest()

def make_token() -> str:
    exp = str(int(time.time()) + SESSION_TTL)
    payload = f'v1:{exp}'
    raw = f'{payload}:{sign(payload)}'.encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii')

def valid_token(token: str) -> bool:
    try:
        raw = base64.urlsafe_b64decode(token.encode('ascii')).decode('utf-8')
        version, exp, sig = raw.split(':', 2)
        payload = f'{version}:{exp}'
        return version == 'v1' and int(exp) >= int(time.time()) and hmac.compare_digest(sig, sign(payload))
    except Exception:
        return False

def login_page(error='') -> bytes:
    if error == 'rate':
        msg = '<div class="error">Too many attempts. Wait briefly and try again.</div>'
    else:
        msg = '<div class="error">Try that access code again.</div>' if error else ''
    return LOGIN_HTML.format(brand=BRAND_NAME, error=msg).encode('utf-8')

class Handler(BaseHTTPRequestHandler):
    server_version = 'SignalDeskGateway/1.0'

    def log_message(self, fmt, *args):
        print(f'{self.address_string()} - {fmt % args}', flush=True)

    def authed(self) -> bool:
        cookie = http.cookies.SimpleCookie(self.headers.get('Cookie', ''))
        morsel = cookie.get(COOKIE_NAME)
        return bool(morsel and valid_token(morsel.value))

    def login_client_key(self) -> str:
        peer = str(self.client_address[0])
        if peer not in {'127.0.0.1', '::1'}:
            return peer
        forwarded = self.headers.get('X-Forwarded-For', '').strip()
        if ',' in forwarded:
            return peer
        try:
            return str(ipaddress.ip_address(forwarded)) if forwarded else peer
        except ValueError:
            return peer

    def send_common_headers(self):
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Referrer-Policy', 'strict-origin-when-cross-origin')
        self.send_header('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')

    def send_json(self, payload, status=200):
        body = json.dumps(payload, indent=2).encode('utf-8')
        self.send_response(status)
        self.send_common_headers()
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def refresh_status_payload(self):
        if REFRESH_STATUS.exists():
            try:
                payload = json.loads(REFRESH_STATUS.read_text())
            except Exception as exc:  # noqa: BLE001
                payload = {'status': 'unknown', 'error': str(exc)}
        else:
            payload = {'status': 'idle'}
        if payload.get('status') == 'running':
            try:
                pid_value = payload.get('pid')
                pid = int(pid_value) if pid_value else 0
                if pid:
                    os.kill(pid, 0)
                elif payload.get('source') == 'gateway':
                    started = datetime.fromisoformat(payload.get('started_at', '').replace('Z', '+00:00'))
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=timezone.utc)
                    if (datetime.now(timezone.utc) - started).total_seconds() > REFRESH_START_TIMEOUT:
                        payload = {**payload, 'status': 'error', 'error': 'refresh runner did not start'}
            except Exception:
                payload = {**payload, 'status': 'error', 'error': 'refresh process is no longer running'}
        return payload

    def handle_refresh_status(self):
        self.send_json(self.refresh_status_payload())

    def start_refresh(self):
        with refresh_start_transaction():
            current = self.refresh_status_payload()
            if current.get('status') == 'running':
                return current, 202
            if not REFRESH_RUNNER.exists():
                return {'status': 'error', 'error': 'refresh runner is not installed'}, 500
            run_id = f"{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}-{secrets.token_hex(4)}"
            started_at = utc_now()
            payload = {
                'run_id': run_id,
                'status': 'running',
                'started_at': started_at,
                'pid': None,
                'source': 'gateway',
            }
            try:
                write_json_atomic(REFRESH_STATUS, payload)
                env = {
                    **os.environ,
                    'SIGNAL_DESK_REFRESH_RUN_ID': run_id,
                    'SIGNAL_DESK_REFRESH_STARTED_AT': started_at,
                }
                proc = subprocess.Popen(['/usr/bin/python3', str(REFRESH_RUNNER)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, env=env)
            except Exception as exc:  # noqa: BLE001
                error = {**payload, 'status': 'error', 'finished_at': utc_now(), 'error': f'could not start refresh: {exc}'}
                write_json_atomic(REFRESH_STATUS, error)
                return error, 500
            return {**payload, 'pid': proc.pid}, 202

    def handle_refresh_start(self):
        payload, status = self.start_refresh()
        self.send_json(payload, status=status)

    def read_json_body(self, max_bytes=4096):
        raw = self.read_request_body(max_bytes)
        try:
            payload = json.loads(raw.decode('utf-8'))
        except Exception as exc:  # noqa: BLE001
            raise RequestError('Request body must be valid JSON') from exc
        if not isinstance(payload, dict):
            raise RequestError('JSON body must be an object')
        return payload

    def read_request_body(self, max_bytes=4096):
        try:
            length = int(self.headers.get('Content-Length', '0') or '0')
        except ValueError as exc:
            raise RequestError('Invalid Content-Length') from exc
        if length <= 0:
            raise RequestError('Request body is required')
        if length > max_bytes:
            raise RequestError('Request is too large', status=413)
        body = self.rfile.read(length)
        if len(body) != length:
            raise RequestError('Request body is incomplete')
        return body

    def handle_team_ideas_get(self):
        try:
            with team_ideas_transaction():
                payload = read_team_ideas()
            payload['ideas'] = sorted(payload['ideas'], key=lambda item: item.get('updated_at') or '', reverse=True)
            self.send_json(payload)
        except ValueError as exc:
            self.send_json({'status': 'error', 'error': str(exc)}, status=500)

    def handle_team_ideas_post(self):
        try:
            body = self.read_json_body()
            ticker = str(body.get('ticker') or '').strip().upper()
            setup = str(body.get('setup') or '').strip()
            note = ' '.join(str(body.get('note') or '').split())
            if not TEAM_IDEA_TICKER.fullmatch(ticker):
                raise ValueError('Ticker must contain 1-10 letters, numbers, dots, or hyphens')
            if setup not in TEAM_IDEA_SETUPS:
                raise ValueError('Setup type is not supported')
            if not note:
                raise ValueError('Why it is interesting is required')
            if len(note) > 180:
                raise ValueError('Why it is interesting must be 180 characters or fewer')
            now = utc_now()
            with team_ideas_transaction():
                store = read_team_ideas()
                ideas = store['ideas']
                index = next((i for i, item in enumerate(ideas) if str(item.get('ticker', '')).upper() == ticker), -1)
                if index < 0 and len(ideas) >= MAX_TEAM_IDEAS:
                    self.send_json({'status': 'error', 'error': f'Team Ideas is limited to {MAX_TEAM_IDEAS} active tickers'}, status=409)
                    return
                prior = ideas[index] if index >= 0 else {}
                idea = {
                    'ticker': ticker,
                    'setup': setup,
                    'note': note,
                    'submitted_at': prior.get('submitted_at') or now,
                    'updated_at': now,
                    'status': 'queued',
                    'analysis': None,
                    'error': None,
                }
                if index >= 0:
                    ideas[index] = idea
                else:
                    ideas.append(idea)
                store['updated_at'] = now
                write_team_ideas(store)
            refresh, refresh_status = self.start_refresh()
            response_status = 202 if refresh_status < 400 else refresh_status
            self.send_json({'status': 'queued', 'idea': idea, 'refresh': refresh}, status=response_status)
        except RequestError as exc:
            self.send_json({'status': 'error', 'error': str(exc)}, status=exc.status)
        except ValueError as exc:
            self.send_json({'status': 'error', 'error': str(exc)}, status=400)

    def handle_team_idea_delete(self, ticker):
        ticker = urllib.parse.unquote(ticker).strip().upper()
        if not TEAM_IDEA_TICKER.fullmatch(ticker):
            self.send_json({'status': 'error', 'error': 'Invalid ticker'}, status=400)
            return
        with team_ideas_transaction():
            try:
                store = read_team_ideas()
            except ValueError as exc:
                self.send_json({'status': 'error', 'error': str(exc)}, status=500)
                return
            before = len(store['ideas'])
            store['ideas'] = [item for item in store['ideas'] if str(item.get('ticker', '')).upper() != ticker]
            if len(store['ideas']) == before:
                self.send_json({'status': 'not_found', 'ticker': ticker}, status=404)
                return
            store['updated_at'] = utc_now()
            write_team_ideas(store)
        refresh, refresh_status = self.start_refresh()
        response_status = 202 if refresh_status < 400 else refresh_status
        self.send_json({'status': 'deleted', 'ticker': ticker, 'refresh': refresh}, status=response_status)

    def send_login(self, status=200, error='', retry_after=0):
        body = login_page(error)
        self.send_response(status)
        self.send_common_headers()
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        if retry_after:
            self.send_header('Retry-After', str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def redirect_login(self):
        self.send_response(302)
        self.send_common_headers()
        self.send_header('Location', '/login')
        self.end_headers()

    def do_HEAD(self):
        self.do_GET(head_only=True)

    def do_GET(self, head_only=False):
        path = urllib.parse.urlparse(self.path).path
        if path == '/login':
            if self.authed():
                self.send_response(302); self.send_common_headers(); self.send_header('Location','/'); self.end_headers()
            else:
                self.send_login()
            return
        if not self.authed():
            if path.startswith('/api/'):
                self.send_json({'status': 'unauthorized'}, status=401)
            else:
                self.redirect_login()
            return
        if path == '/api/refresh/status':
            self.handle_refresh_status()
            return
        if path == '/api/team-ideas':
            self.handle_team_ideas_get()
            return
        self.serve_static(path, head_only=head_only)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if path == '/api/refresh':
            if not self.authed():
                self.send_json({'status': 'unauthorized'}, status=401)
                return
            self.handle_refresh_start()
            return
        if path == '/api/team-ideas':
            if not self.authed():
                self.send_json({'status': 'unauthorized'}, status=401)
                return
            self.handle_team_ideas_post()
            return
        if path != '/login':
            self.send_error(404)
            return
        client = self.login_client_key()
        retry_after = login_retry_after(client)
        if retry_after:
            self.send_login(429, error='rate', retry_after=retry_after)
            return
        try:
            body = self.read_request_body().decode('utf-8', 'ignore')
        except RequestError as exc:
            self.send_login(exc.status, error='1')
            return
        fields = urllib.parse.parse_qs(body)
        code = (fields.get('code', [''])[0] or '').strip()
        if hmac.compare_digest(code.lower(), ACCESS_CODE.lower()):
            clear_login_failures(client)
            self.send_response(302)
            self.send_common_headers()
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', f'{COOKIE_NAME}={make_token()}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; Secure; SameSite=Lax')
            self.end_headers()
        else:
            record_login_failure(client)
            self.send_login(401, error='1')

    def do_DELETE(self):
        path = urllib.parse.urlparse(self.path).path
        if not self.authed():
            self.send_json({'status': 'unauthorized'}, status=401)
            return
        prefix = '/api/team-ideas/'
        if path.startswith(prefix) and len(path) > len(prefix):
            self.handle_team_idea_delete(path[len(prefix):])
            return
        self.send_error(404)

    def serve_static(self, request_path, head_only=False):
        clean = posixpath.normpath(urllib.parse.unquote(request_path)).lstrip('/')
        if clean in ('', '.'):
            clean = 'index.html'
        full = (SITE_ROOT / clean).resolve()
        if not str(full).startswith(str(SITE_ROOT)) or not full.exists() or full.is_dir():
            self.send_error(404)
            return
        ctype = mimetypes.guess_type(str(full))[0] or 'application/octet-stream'
        data = b'' if head_only else full.read_bytes()
        size = full.stat().st_size
        self.send_response(200)
        self.send_common_headers()
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(size))
        if ctype.startswith('text/html') or clean.endswith('.json'):
            self.send_header('Cache-Control', 'no-store')
        else:
            self.send_header('Cache-Control', 'public, max-age=3600')
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

if __name__ == '__main__':
    ThreadingHTTPServer(('127.0.0.1', PORT), Handler).serve_forever()
