# -*- coding: utf-8 -*-
"""D-04 提交后冒烟：真实认证 + 多教师隔离 + 越权拒绝 + 会话撤销。"""
import json, os, sys, tempfile, threading, urllib.request, urllib.error
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.pop("V2_AUTH_MODE", None); os.environ.pop("V2_ENV", None)
from src.api.app import V2Application, make_server
from src.auth.seed import seed_test_identities, SEED_PASSWORD

def call(base, path, token=None, method='GET', body=None):
    h = {'Content-Type': 'application/json'}
    if token: h['X-Session-Token'] = token
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base+path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try: return e.code, json.loads(e.read().decode())
        except Exception: return e.code, {}

tmp = tempfile.mkdtemp(prefix='d04_smoke_')
app = V2Application(os.path.join(tmp,'b.db'), os.path.join(tmp,'c.db'), os.path.join(tmp,'t.jsonl'))
with app.Session() as s: seed_test_identities(s)
srv = make_server(app, '127.0.0.1', 0)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = 'http://127.0.0.1:%d' % srv.server_address[1]
R = []
def ck(n, c, x=''):
    R.append((n, bool(c))); print(('[PASS] ' if c else '[FAIL] ') + n + ('  ' + str(x)[:80] if x else ''))

st, j = call(base, '/api/auth/login', None, 'POST', {'username':'teacher_a','password':SEED_PASSWORD})
ck('teacher_a login 200', st==200, st); ta = j.get('token') or ''
ck('identity.user_id = U-TEACH-A', (j.get('identity') or {}).get('user_id')=='U-TEACH-A')
ck('identity.scope = [C1-SYN]', (j.get('identity') or {}).get('class_scope_ids')==['C1-SYN'])
st, j = call(base, '/api/auth/login', None, 'POST', {'username':'teacher_b','password':SEED_PASSWORD})
tb = j.get('token') or ''
st, j = call(base, '/api/teacher/dashboard/classes', ta)
ck('teacher_a classes 200', st==200)
ck('teacher_a 只 C1', [c['class_id'] for c in (j.get('classes') or [])]==['C1-SYN'])
st, j = call(base, '/api/teacher/dashboard/classes', tb)
ck('teacher_b 只 C2', [c['class_id'] for c in (j.get('classes') or [])]==['C2-SYN'])
st, j = call(base, '/api/teacher/dashboard/tasks?class_id=C2-SYN', ta)
ck('teacher_a -> C2 403', st==403, st)
st, j = call(base, '/api/teacher/dashboard/classes')
ck('no token 401', st==401, st)
st, j = call(base, '/api/auth/login', None, 'POST', {'username':'teacher_a','password':'x','role':'admin'})
ck('inject role 400', st==400, st)
st, j = call(base, '/api/auth/me', ta)
ck('me 200', st==200, st)
call(base, '/api/auth/logout', ta, 'POST', {})
st, j = call(base, '/api/auth/me', ta)
ck('after logout 401', st==401, st)
st, j = call(base, '/api/auth/logout', ta, 'POST', {})
ck('logout idempotent 200', st==200, st)
st, j = call(base, '/api/session', tb)
ck('real mode: no demo tokens', not (j.get('demo_tokens') or []))
bad = [x for x in R if not x[1]]
print(); print('RESULT: %d/%d PASS' % (len(R)-len(bad), len(R)))