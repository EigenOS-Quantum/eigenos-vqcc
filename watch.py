#!/usr/bin/env python3
"""
eig-vqcc-watch - free, cloud-side watchdog for the Kaggle VQCC competition.

WHAT IT DOES
  Every run (GitHub Actions cron, default every 30 min):
    1. reads our own submission list  -> our score, our status, our submission count
    2. reads the public leaderboard   -> our rank, the leader's score, the gap
    3. tries the leaderboard CSV      -> per-task columns if the file has them
    4. diffs the result against the previous run and ALERTS ONLY ON A CHANGE
    5. writes watch-status.json so you can read the state without parsing logs

WHAT IT DELIBERATELY DOES NOT DO
  - it never submits anything. There is no verified-better candidate to submit,
    and burning a submission slot on the same bytes would be pointless.
  - it never spends Kaggle compute credits. It is pure HTTP reads.
  - it never writes to your repo except the status file the workflow uploads.

Standard library only. Python 3.8+. No pip install.

TOKEN
  Resolution order, and only a token that AUTHENTICATES is ever used:
    1. KAGGLE_TOKEN environment variable (this is what the GitHub Actions
       secret feeds it). If it is set but rejected, the run FAILS LOUDLY
       instead of quietly falling back to some other file.
    2. TOKEN_FILE environment variable (a path to a token file).
    3. ~/.kaggle/access_token.txt, access_token, kaggle.json, credentials,
       and any other file in ~/.kaggle.
    4. this script's own folder (access_token.txt / access_token / kaggle.json).
    5. ~/Downloads, ~/Desktop, ~/Documents - files named access_token*.
    6. any .kaggle* folder one level under the home folder.

ENVIRONMENT
  KAGGLE_TOKEN        optional here, REQUIRED in practice (repo secret).
  COMPETITION         default google-verifiable-quantum-circuit-compilation
  OUR_TEAM            default EigenOS
  STATE_FILE          default ./watch-status.json
  TELEGRAM_BOT_TOKEN  optional. Bot token from @BotFather
  TELEGRAM_CHAT_ID    optional. Your chat id
  DISCORD_WEBHOOK_URL optional. A Discord channel webhook
EXIT CODES: 0 ok, 1 something failed (the Actions run goes red, which is the point)
"""
import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile

API = os.environ.get('KAGGLE_API_BASE', 'https://api.kaggle.com/v1')
COMP = os.environ.get('COMPETITION', 'google-verifiable-quantum-circuit-compilation')
TEAM = os.environ.get('OUR_TEAM', 'EigenOS')
STATE = os.environ.get('STATE_FILE', 'watch-status.json')
SVC = 'competitions.CompetitionApiService'

# The published frontier we measured against, and what we hold.
# Cost-style scores: LOWER is better.
PUBLISHED_FRONTIER = {
    'chemistry': 244296642.6406359,   # goodpjw2008 v4
    'invsqrt':   60127.7627607106,     # Kozykorpesh
}
OURS = {
    'chemistry': 244296642.5880023,   # our OWL-QN refit, verifier-scored
    'invsqrt':   60127.749136279774,   # VAR1, verifier-scored
}
OUR_REFS = ['59395246', '59345818']   # our two selected submissions
MARKER = 'EigenOS Quantum - second submission.'

TOKEN = ''
TOKEN_SOURCE = ''
TOKEN_PROBLEM = ''
LOG = []


def log(msg):
    LOG.append(str(msg))
    print(msg, flush=True)


# ---------------------------------------------------------------- transport

def _api_post(service, method, body, token, timeout=120):
    """One JSON POST to the Kaggle API. Returns (http_code, parsed_json)."""
    url = API + '/' + service + '/' + method
    data = json.dumps(body).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST')
    req.add_header('Content-Type', 'application/json')
    req.add_header('User-Agent', 'eigenos-vqcc-watch/1.1')
    if token:
        req.add_header('Authorization', 'Bearer ' + token)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode('utf-8', 'replace')
            status = r.status
        return status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        body_txt = e.read().decode('utf-8', 'replace')[:200]
        return e.code, {'error': body_txt}
    except Exception as e:
        return 0, {'error': str(e)[:200]}


def rpc(service, method, body, timeout=120):
    return _api_post(service, method, body, TOKEN, timeout)


def get_bytes(url, auth=True, timeout=300):
    """GET a URL. auth=False for SIGNED urls: they carry their own signature
    and an extra Authorization header can make the signature mismatch."""
    req = urllib.request.Request(url, headers={'User-Agent': 'eigenos-vqcc-watch/1.1'})
    if auth and TOKEN:
        req.add_header('Authorization', 'Bearer ' + TOKEN)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


# ---------------------------------------------------------------- token hunt

def _read_text(path):
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            return f.read(20000)
    except Exception:
        return ''


def _dig_token(o, keys):
    if isinstance(o, dict):
        for k in keys:
            v = o.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        for v in o.values():
            r = _dig_token(v, keys)
            if r:
                return r
    elif isinstance(o, list):
        for v in o:
            r = _dig_token(v, keys)
            if r:
                return r
    return ''


def _token_from_text(text):
    """Pull a token out of raw file text: a plain token file, or a kaggle.json.

    No length or shape guessing here. A candidate is only ever USED if it
    authenticates, so the real test is probe(), not a regex."""
    t = (text or '').strip()
    if not t:
        return ''
    try:
        j = json.loads(t)
    except Exception:
        j = None
    if j is not None:
        return _dig_token(j, ('token', 'access_token', 'api_token', 'key'))
    for line in t.splitlines():
        line = line.strip().strip('"').strip("'").strip()
        if not line or line.startswith('#'):
            continue
        return line
    return ''


def _candidate_token_files():
    home = os.path.expanduser('~')
    cands = []
    env_tf = os.environ.get('TOKEN_FILE', '').strip()
    if env_tf:
        cands.append(env_tf)
    kdir = os.path.join(home, '.kaggle')
    for n in ('access_token.txt', 'access_token', 'kaggle.json', 'credentials',
              'token.txt', 'token'):
        cands.append(os.path.join(kdir, n))
    try:
        for n in sorted(os.listdir(kdir)):
            p = os.path.join(kdir, n)
            if os.path.isfile(p):
                cands.append(p)
    except Exception:
        pass
    here = os.path.dirname(os.path.abspath(__file__))
    for n in ('access_token.txt', 'access_token', 'kaggle.json',
              os.path.join('.kaggle', 'access_token')):
        cands.append(os.path.join(here, n))
    for d in ('Downloads', 'Desktop', 'Documents'):
        dd = os.path.join(home, d)
        try:
            for n in sorted(os.listdir(dd)):
                low = n.lower()
                if low.startswith('access_token') or low.startswith('kaggle_token'):
                    cands.append(os.path.join(dd, n))
        except Exception:
            pass
    try:
        for n in sorted(os.listdir(home)):
            p = os.path.join(home, n)
            if os.path.isdir(p) and n.lower().startswith('.kaggle'):
                for f in sorted(os.listdir(p)):
                    cands.append(os.path.join(p, f))
    except Exception:
        pass
    out, seen = [], set()
    for p in cands:
        try:
            k = os.path.normcase(os.path.abspath(p))
        except Exception:
            continue
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def probe(token):
    """Does this token actually authenticate? Cheap read, no side effects."""
    code, _ = _api_post(SVC, 'GetSubmissionLimits', {'competitionName': COMP},
                         token, timeout=60)
    return code == 200, code


def resolve_token():
    """Return (token, source). Only an AUTHENTICATING token is accepted."""
    global TOKEN, TOKEN_SOURCE, TOKEN_PROBLEM
    env = os.environ.get('KAGGLE_TOKEN', '').strip()
    if env:
        ok, code = probe(env)
        if ok:
            TOKEN_SOURCE = 'the KAGGLE_TOKEN environment variable (repo secret)'
            TOKEN = env
            return TOKEN, TOKEN_SOURCE
        TOKEN_PROBLEM = ('KAGGLE_TOKEN was set but Kaggle answered HTTP %s - '
                         'that token is wrong, expired or revoked' % code)
        return '', TOKEN_SOURCE
    rejected = []
    for p in _candidate_token_files():
        t = _token_from_text(_read_text(p))
        if not t:
            continue
        ok, code = probe(t)
        if ok:
            TOKEN = t
            TOKEN_SOURCE = p
            return TOKEN, TOKEN_SOURCE
        rejected.append('%s -> HTTP %s' % (p, code))
    TOKEN_PROBLEM = 'no token file found that authenticates'
    if rejected:
        TOKEN_PROBLEM += ' (tried: %s)' % '; '.join(rejected[:6])
    return '', TOKEN_SOURCE


# ---------------------------------------------------------------- the reads

def read_our_submissions():
    out = {'ok': False, 'submissions': [], 'today': None, 'allowed': None}
    c, j = rpc(SVC, 'ListSubmissions', {'competitionName': COMP})
    if c != 200:
        out['error'] = 'ListSubmissions HTTP %s %s' % (c, j.get('error', ''))
        return out
    subs = j.get('submissions') or []
    out['ok'] = True
    out['total'] = len(subs)
    for s in subs[:6]:
        out['submissions'].append({
            'ref': s.get('ref'),
            'date': (s.get('date') or '')[:19],
            'score': s.get('publicScore'),
            'status': s.get('status'),
            'bytes': s.get('totalBytes'),
            'variant': MARKER in (s.get('description') or ''),
            'selected': str(s.get('ref')) in OUR_REFS,
        })
    c, lim = rpc(SVC, 'GetSubmissionLimits', {'competitionName': COMP})
    if c == 200:
        out['today'] = lim.get('numToday')
        out['allowed'] = lim.get('numAllowedNow')
        out['numTotal'] = lim.get('numTotal')
    return out


def read_leaderboard():
    """Page the board until we find our team or run out of pages."""
    out = {'ok': False, 'our_rank': None, 'our_score': None, 'top': [], 'total': None}
    page = None
    rank = 0
    for _ in range(40):
        body = {'competitionName': COMP, 'pageSize': 100}
        if page:
            body['pageToken'] = page
        c, j = rpc(SVC, 'GetLeaderboard', body)
        if c != 200:
            out['error'] = 'GetLeaderboard HTTP %s %s' % (c, j.get('error', ''))
            return out
        items = j.get('submissions') or []
        if not items:
            break
        for it in items:
            rank += 1
            name = (it.get('teamName') or '')
            score = it.get('score')
            if rank <= 5:
                out['top'].append({'rank': rank, 'team': name, 'score': score})
            if name.strip().lower() == TEAM.strip().lower():
                out['our_rank'] = rank
                out['our_score'] = score
                out['ok'] = True
        page = j.get('nextPageToken')
        if not page:
            break
    out['total'] = rank
    if out['our_rank'] is None:
        out['error'] = 'our team not found in %d rows' % rank
    return out


TASK_HINTS = ('invsqrt', 'inverse', 'chemistry', 'dqi', 'dfthcsos')


def read_leaderboard_csv():
    """The CSV may carry per-task columns. That is the ONLY programmatic route
    to the per-task pools, so try it and report whatever it gives."""
    out = {'ok': False, 'per_task': None, 'headers': None, 'note': ''}
    c, j = rpc(SVC, 'DownloadLeaderboard', {'competitionName': COMP})
    if c != 200:
        out['note'] = 'DownloadLeaderboard HTTP %s %s' % (c, j.get('error', ''))
        return out
    url = j.get('url') or j.get('downloadUrl') or j.get('redirectUrl') or ''
    if not url:
        out['note'] = 'no url in DownloadLeaderboard response: %s' % str(j)[:200]
        return out
    try:
        blob = get_bytes(url, auth=False)
    except Exception as e:
        out['note'] = 'download failed: %s' % str(e)[:160]
        return out
    try:
        z = zipfile.ZipFile(io.BytesIO(blob))
        names = z.namelist()
        out['ok'] = True
        out['files'] = names[:20]
        rows = []
        for n in names:
            if not n.lower().endswith('.csv'):
                continue
            with z.open(n) as f:
                txt = io.TextIOWrapper(f, encoding='utf-8', errors='replace')
                rd = list(csv.DictReader(txt))
                if rd:
                    out['headers'] = list(rd[0].keys())
                    rows.extend(rd)
        if not out['headers']:
            out['note'] = 'no csv rows in the download'
            return out
        task_cols = {}
        for h in out['headers']:
            hl = (h or '').lower()
            for t in TASK_HINTS:
                if t in hl:
                    task_cols[t] = h
        if not task_cols:
            out['note'] = 'csv has no per-task columns (headers: %s)' % ', '.join(out['headers'][:8])
            return out
        ours = None
        best = {}
        for r in rows:
            tname = str(r.get('teamName') or r.get('team_name') or r.get('team') or '')
            if ours is None and tname.strip().lower() == TEAM.strip().lower():
                ours = r
            for t, col in task_cols.items():
                v = r.get(col)
                if v in (None, '', '-'):
                    continue
                try:
                    fv = float(v)
                except ValueError:
                    continue
                if t not in best or fv < best[t][0]:
                    best[t] = (fv, tname)
        out['per_task'] = {
            'our_row': {t: ours.get(col) for t, col in task_cols.items()} if ours else None,
            'best': {t: {'score': v[0], 'team': v[1]} for t, v in best.items()},
        }
        out['note'] = 'per-task columns found: %s' % ', '.join(task_cols.values())
    except Exception as e:
        out['note'] = 'csv parse failed: %s' % str(e)[:160]
    return out


def build_status():
    st = {'when': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
          'competition': COMP, 'team': TEAM}
    st['submissions'] = read_our_submissions()
    st['leaderboard'] = read_leaderboard()
    st['leaderboard_csv'] = read_leaderboard_csv()
    st['expected'] = {'chemistry': OURS['chemistry'], 'invsqrt': OURS['invsqrt'],
                      'published_frontier': PUBLISHED_FRONTIER}
    verdicts = []
    pt = (st['leaderboard_csv'] or {}).get('per_task')
    if pt and pt.get('best'):
        for task, info in pt['best'].items():
            ours = (pt.get('our_row') or {}).get(task)
            try:
                ours_f = float(ours)
            except (TypeError, ValueError):
                verdicts.append('%s: our value not readable from the csv' % task)
                continue
            best_f = info.get('score')
            if ours_f is None or best_f is None:
                verdicts.append('%s: our value not readable from the csv' % task)
                continue
            if ours_f <= best_f:
                verdicts.append('%s: WE ARE FIRST (ours %s vs best %s by %s)' %
                                (task, ours_f, best_f, best_f - ours_f))
            else:
                verdicts.append('%s: BEATEN (ours %s vs %s at %s, gap %s)' %
                                (task, ours_f, best_f, info.get('team'), ours_f - best_f))
    else:
        verdicts.append('per-task pools NOT readable by the API - check the pool tabs in the browser '
                        '(our numbers: invsqrt %s, chemistry %s)' %
                        (OURS['invsqrt'], OURS['chemistry']))
    st['verdict'] = verdicts
    return st


def material(a, b):
    """What counts as a change worth waking someone for."""
    if not isinstance(b, dict):
        return True
    ka = a.get('leaderboard') or {}
    kb = b.get('leaderboard') or {}
    if ka.get('our_rank') != kb.get('our_rank'):
        return True
    if ka.get('our_score') != kb.get('our_score'):
        return True
    if [t.get('team') for t in (ka.get('top') or [])] != [t.get('team') for t in (kb.get('top') or [])]:
        return True
    ta = (ka.get('top') or [{}])[0].get('score')
    tb = (kb.get('top') or [{}])[0].get('score')
    if ta != tb:
        return True
    if a.get('verdict') != b.get('verdict'):
        return True
    sa = a.get('submissions') or {}
    sb = b.get('submissions') or {}
    if sa.get('total') != sb.get('total'):
        return True
    for x, y in zip(sa.get('submissions') or [], sb.get('submissions') or []):
        if x.get('score') != y.get('score') or x.get('status') != y.get('status'):
            return True
    return False


def notify(st, old):
    lines = []
    lb = st.get('leaderboard') or {}
    lines.append('VQCC watch: %s' % st['when'])
    if lb.get('our_rank'):
        lines.append('  overall rank %s   score %s   (leader %s)' % (
            lb.get('our_rank'), lb.get('our_score'),
            (lb.get('top') or [{}])[0].get('score')))
    else:
        lines.append('  overall rank: not readable (%s)' % lb.get('error'))
    for v in st.get('verdict') or []:
        lines.append('  ' + v)
    sub = st.get('submissions') or {}
    lines.append('  submissions today %s of %s allowed, %s total' % (
        sub.get('today'), sub.get('allowed'), sub.get('total')))
    for s in (sub.get('submissions') or [])[:2]:
        lines.append('   ref %s %s status=%s score=%s%s' % (
            s.get('ref'), s.get('date'), s.get('status'), s.get('score'),
            '  [SELECTED]' if s.get('selected') else ''))
    text = '\n'.join(lines)

    tg_tok = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
    tg_chat = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
    dc = os.environ.get('DISCORD_WEBHOOK_URL', '').strip()
    sent = []
    if tg_tok and tg_chat:
        try:
            req = urllib.request.Request(
                'https://api.telegram.org/bot%s/sendMessage' % tg_tok,
                data=json.dumps({'chat_id': tg_chat, 'text': text}).encode(),
                method='POST')
            req.add_header('Content-Type', 'application/json')
            urllib.request.urlopen(req, timeout=60).read()
            sent.append('telegram')
        except Exception as e:
            log('  telegram failed: %s' % str(e)[:160])
    if dc:
        try:
            req = urllib.request.Request(
                dc, data=json.dumps({'content': text}).encode(), method='POST')
            req.add_header('Content-Type', 'application/json')
            urllib.request.urlopen(req, timeout=60).read()
            sent.append('discord')
        except Exception as e:
            log('  discord failed: %s' % str(e)[:160])
    return text, sent


def main():
    token, source = resolve_token()
    if not token:
        print('FAIL: no working Kaggle token.')
        if TOKEN_PROBLEM:
            print('  reason: %s' % TOKEN_PROBLEM)
        print('  checked: KAGGLE_TOKEN env, TOKEN_FILE env, ~/.kaggle/*, this '
              'folder, ~/Downloads, ~/Desktop, ~/Documents, ~/.kaggle* dirs')
        print('  make a fresh token: Kaggle -> Settings -> API -> Create New Token')
        print('  nothing was written, no alert was sent, the old state is untouched.')
        return 1
    print('token source: %s' % source)
    st = build_status()
    subs = st.get('submissions') or {}
    if not subs.get('ok'):
        print('FAIL: the Kaggle API did not accept the token.')
        print('  %s' % subs.get('error'))
        print('  nothing was written, no alert was sent, the old state is untouched.')
        return 1
    with open(STATE, 'w', encoding='utf-8') as f:
        json.dump(st, f, indent=1)
    print('')
    print('=== VQCC WATCH STATUS ===')
    for v in st.get('verdict') or []:
        print(' ', v)
    lb = st.get('leaderboard') or {}
    print('  overall: rank %s score %s (leader %s)' % (
        lb.get('our_rank'), lb.get('our_score'),
        (lb.get('top') or [{}])[0].get('score')))
    print('  submissions: today %s / %s allowed, total %s' % (
        subs.get('today'), subs.get('allowed'), subs.get('total')))
    for s in (subs.get('submissions') or [])[:4]:
        print('   ref %-10s %s %-9s score=%s%s' % (
            s.get('ref'), s.get('date'), s.get('status'), s.get('score'),
            '  [SELECTED]' if s.get('selected') else ''))
    print('  csv note: %s' % (st.get('leaderboard_csv') or {}).get('note'))

    old = None
    try:
        with open(STATE + '.prev', encoding='utf-8') as f:
            old = json.load(f)
    except Exception:
        pass
    if old is not None and not material(st, old):
        print('')
        print('  no material change since the last run - no alert sent')
        return 0
    if old is not None:
        text, sent = notify(st, old)
        print('')
        print('  CHANGE DETECTED - alert sent via %s' % (', '.join(sent) or 'NO WEBHOOK CONFIGURED'))
        for line in text.splitlines():
            print('   ' + line)
    else:
        print('')
        print('  first run - status written, no alert (nothing changed yet)')
    try:
        with open(STATE + '.prev', 'w', encoding='utf-8') as f:
            json.dump(st, f, indent=1)
    except Exception:
        pass
    return 0


if __name__ == '__main__':
    sys.exit(main())
