"""2026-11-17 단계별 탈락 계측 — 회수 훅(trace·skip)·회수 서버(judge_id·vectors·rerank·lex_rank)·세션 시작(층별 기록).

계약: 주입 동작은 한 글자도 바뀌지 않는다(같은 입력에 같은 주입 id·같은 출력 문자열). 기록에는 본문·제목·프롬프트 원문이 없다.
격리 홈(임시 HOME·SB_HOME·claude-mem DB)에서만 돈다. 회수 서버는 가짜 응답으로 바꿔 끼운다."""
import datetime
import io
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / 'bin'))
sys.path.insert(0, str(KIT / 'hooks'))
sys.path.insert(0, str(KIT / 'tests'))
import sb_health  # noqa: E402
import sb_recall  # noqa: E402
import sb_recalld  # noqa: E402
import sb_setup  # noqa: E402
from test_memory_briefing import BriefingBase, loop  # noqa: E402
from test_recalld_hybrid import engine  # noqa: E402
from test_sb_setup import SetupEnv  # noqa: E402

CLEAN_KEYS = ('CLAUDE_MEM_INTERNAL', 'SB_RECALL', 'SB_RECALL_TRACE', 'SB_RECALL_AUTOMATION', 'SB_RECALL_SKIP_PROJECTS',
              'SB_RECALL_AUTOMATION_CORRECTION', 'SB_RECALL_ENRICH_FAIL_OPEN', 'SB_CLAUDE_MEM_DB', 'SB_SCOPE_NORM',
              'SB_PROJECT_ALIASES', 'SB_HOME_ALIASES', 'SB_RECALLD_TIMEOUT', 'SB_RECALL_DEBUG', 'SB_RECALL_GATE_DIR')
PROMPT = '거래처 단가 계약 갱신 조건 정리해줘'
CWD = '/Users/x/alpha'
SID = 's-trace-1'
DAY_MS = 86400 * 1000
BASE_MS = 1788220800000   # 2026-09-01T00:00:00Z
# (id, project, 제목, 기록 날짜(9월 n일), 서버 pass, 서버 키워드 순위)
ROWS = [
    (101, 'alpha', '거래처 단가 계약 초안', 1, True, 1),          # 이 세션이 만든 기록
    (102, 'alpha', '거래처 단가 계약 실시간 메모', 2, True, 2),   # 방금(20분 안) 생긴 기록
    (103, 'alpha', '거래처 단가 계약 옛 판', 3, True, 3),         # 새 판으로 대체된 메모리
    (104, 'alpha', 'Daily 브리핑 거래처 매출', 4, False, 4),      # 정기 브리핑 제목
    (105, 'beta', '운동 일정 메모', 5, False, None),              # 다른 프로젝트 + 제목 겹침 없음
    (106, 'alpha', '거래처 단가 계약 1차', 6, True, 5),           # 이 세션에 이미 주입
    (107, 'alpha', '거래처 단가 계약 2차', 7, True, 6),
    (108, 'beta', '거래처 단가 계약 타사 사례', 8, True, None),   # 다른 프로젝트지만 제목 단어 3개 겹침 → 남는다
    (109, 'alpha', '거래처 단가 계약 3차', 9, True, 7),
    (110, 'alpha', '거래처 단가 계약 4차', 10, True, 8),
]
ALL = [r[0] for r in ROWS]
# 계측을 넣기 전(7e6140e) 훅이 같은 입력에 낸 출력 — 한 글자도 달라지면 안 된다.
GOLDEN = ('[세컨브레인 회수] 이 프롬프트와 관련 있을 수 있는 과거 기록(상위 3건은 요지 포함). '
          '실제로 관련 있으면 get_observations([ID])로 본문을 가져오고, 아니면 무시한다.\n'
          '- #110 09-10 alpha · 거래처 단가 계약 4차\n    ↳ 요지 110\n'
          '- #109 09-09 alpha · 거래처 단가 계약 3차\n    ↳ 요지 109\n'
          '- #107 09-07 alpha · 거래처 단가 계약 2차\n    ↳ 요지 107')
GOLDEN_IDS = [110, 109, 107]
STAGES = {101: 'own_session', 102: 'fresh', 103: 'superseded', 104: 'brief_title', 105: 'cross_project',
          106: 'seen', 107: 'injected', 108: 'max_items', 109: 'injected', 110: 'injected'}


def day(n: int) -> str:
    return '2026-09-%02d' % n


def response(ids=ALL, gate_pass=True, extra_gate=True):
    """가짜 recalld 응답 — 계측 필드가 있는 새 서버 모양(extra_gate=False 면 예전 서버 모양)."""
    by = {r[0]: r for r in ROWS}
    items = []
    for oid in ids:
        _, proj, title, n, ok, lx = by[oid]
        it = {'id': oid, 'score': 1.0, 'project': proj, 'title': title, 'date': day(n), 'pass': ok}
        if extra_gate:
            it['lex_rank'] = lx
        items.append(it)
    gate = {'matched': 3 if gate_pass else 1, 'coverage': 0.6 if gate_pass else 0.2, 'pass': gate_pass}
    if extra_gate:
        gate.update(judge_id=ids[0] if ids else None, vectors='on', rerank=True)
    return {'items': items, 'gate': gate, 'tokens': ['거래처', '단가', '계약']}


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _Home(unittest.TestCase):
    """임시 홈에 claude-mem DB·세션 원장·대체 목록을 두고 훅 main() 을 그대로 돌린다."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='sb-trace-test-')
        self.addCleanup(tmp.cleanup)
        self.home = Path(os.path.realpath(tmp.name)) / 'home'
        self.sb, self.cm = self.home / '.secondbrain', self.home / '.claude-mem'
        for d in (self.sb / 'index', self.sb / 'logs', self.cm):
            d.mkdir(parents=True)
        self.state = str(self.sb / 'index' / 'sb-recall-state')
        self.log = self.sb / 'logs' / 'recall.jsonl'
        clean = {k: v for k, v in os.environ.items() if k not in CLEAN_KEYS}
        clean.update(HOME=str(self.home), USERPROFILE=str(self.home), SB_HOME=str(self.sb),
                     SB_CLAUDE_MEM_DIR=str(self.cm), SB_RECALLD_AUTOSTART='0', SB_CORRECTION='0')
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.make_db()
        (self.sb / 'index' / 'automemory_state.json').write_text(json.dumps({'memory/a.md': {'supersedes': [103]}}),
                                                                 encoding='utf-8')
        os.makedirs(self.state)
        self.seed_seen([106])

    def make_db(self):
        con = sqlite3.connect(str(self.cm / 'claude-mem.db'))
        con.execute('CREATE TABLE sdk_sessions (memory_session_id TEXT, content_session_id TEXT)')
        con.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, title TEXT, '
                    'narrative TEXT, text TEXT, facts TEXT, created_at TEXT, created_at_epoch INTEGER, metadata TEXT)')
        con.execute('INSERT INTO sdk_sessions VALUES (?,?)', ('m-own', SID))
        now = int(time.time() * 1000)
        for oid, proj, title, n, _ok, _lx in ROWS:
            epoch = now if oid == 102 else BASE_MS + (n - 1) * DAY_MS
            created = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(epoch / 1000))
            con.execute('INSERT INTO observations VALUES (?,?,?,?,?,?,?,?,?,?)',
                        (oid, 'm-own' if oid == 101 else 'm-%d' % oid, proj, title, '요지 %d' % oid, '', '', created, epoch, '{}'))
        con.commit()
        con.close()

    def seed_seen(self, ids, sid=SID):
        with open(os.path.join(self.state, sid + '.json'), 'w', encoding='utf-8') as fh:
            json.dump({'ids': ids, 'last_prompt_sha': '', 'updated': 0}, fh)

    def state_ids(self, sid=SID):
        with open(os.path.join(self.state, sid + '.json'), encoding='utf-8') as fh:
            return json.load(fh)['ids']

    def rows(self):
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding='utf-8').splitlines() if x.strip()]

    def run_hook(self, resp=None, prompt=PROMPT, sid=SID, cwd=CWD, env=None, urlopen=None, argv=('sb_recall.py',),
                 max_items=3, fetch=10, patches=()):
        """훅 한 번 실행 → (주입 문자열, 이번 실행이 남긴 기록 줄들)."""
        before = len(self.rows())
        out = io.StringIO()
        body = json.dumps(response() if resp is None else resp, ensure_ascii=False).encode('utf-8')

        def fake(url, timeout=None):
            return _Resp(body)
        ctxs = [patch.dict(os.environ, env or {}),
                patch.object(sb_recall, 'STATE_DIR', self.state), patch.object(sb_recall, 'BACKEND', 'recalld'),
                patch.object(sb_recall, 'MAX_ITEMS', max_items), patch.object(sb_recall, 'FETCH', fetch),
                patch.object(sb_recall, 'BODIES', 3), patch.object(sb_recall, 'SKIP_PREFIXES', ('[auto]',)),
                patch.object(sb_recall, 'correction_note', return_value=''),
                patch.object(sb_recalld, 'ensure_running', return_value=False),
                patch.object(sb_recall.urllib.request, 'urlopen', urlopen or fake),
                patch('sys.argv', list(argv)),
                patch('sys.stdin', io.StringIO(json.dumps({'prompt': prompt, 'session_id': sid, 'cwd': cwd}, ensure_ascii=False))),
                patch('sys.stdout', out), patch('sys.stderr', io.StringIO())] + list(patches)
        for c in ctxs:
            c.start()
        try:
            sb_recall.main()
        finally:
            for c in reversed(ctxs):
                c.stop()
        raw = out.getvalue().strip()
        ctx = json.loads(raw)['hookSpecificOutput']['additionalContext'] if raw else ''
        return ctx, self.rows()[before:]

    def stage_map(self, row):
        return {t['id']: t['st'] for t in row['trace']}


# ── 탈락 단계마다 한 건씩 ─────────────────────────────────────────────────────────
class StageTests(_Home):
    def one(self, ids, **kw):
        ctx, rows = self.run_hook(response(ids), **kw)
        self.assertEqual(len(rows), 1)
        return ctx, rows[0]

    def test_gate_closed(self):
        ctx, rows = self.run_hook(response([107, 109], gate_pass=False))
        row = rows[0]
        self.assertEqual((ctx, len(rows)), ('', 1))
        self.assertEqual(self.stage_map(row), {107: 'gate_closed', 109: 'gate_closed'})
        self.assertEqual((row['ids'], row['kept'], row['cand'], row['gated']), ([], [], [107, 109], False))
        self.assertIs(row['gate']['pass'], False)

    def test_own_session(self):
        ctx, row = self.one([101])
        self.assertEqual((ctx, self.stage_map(row), row['ids']), ('', {101: 'own_session'}, []))

    def test_fresh(self):
        ctx, row = self.one([102])
        self.assertEqual((ctx, self.stage_map(row)), ('', {102: 'fresh'}))

    def test_superseded(self):
        ctx, row = self.one([103])
        self.assertEqual((ctx, self.stage_map(row)), ('', {103: 'superseded'}))

    def test_brief_title(self):
        ctx, row = self.one([104])
        self.assertEqual((ctx, self.stage_map(row)), ('', {104: 'brief_title'}))

    def test_cross_project(self):
        ctx, row = self.one([105])
        self.assertEqual((ctx, self.stage_map(row)), ('', {105: 'cross_project'}))
        self.assertIs(row['trace'][0]['sp'], False)

    def test_seen(self):
        ctx, row = self.one([106])
        self.assertEqual((ctx, self.stage_map(row), row['kept'], row['ids']), ('', {106: 'seen'}, [106], []))

    def test_max_items(self):
        ctx, row = self.one([107, 109], max_items=1)
        self.assertEqual(self.stage_map(row), {107: 'max_items', 109: 'injected'})   # 같은 프로젝트 안에서는 최신판이 먼저
        self.assertEqual(row['ids'], [109])
        self.assertIn('#109', ctx)
        self.assertNotIn('#107', ctx)

    def test_injected(self):
        ctx, row = self.one([107])
        self.assertEqual((self.stage_map(row), row['ids']), ({107: 'injected'}, [107]))
        self.assertIn('#107', ctx)

    def test_enrich_failed(self):
        os.remove(self.cm / 'claude-mem.db')
        ctx, row = self.one([107, 109])
        self.assertEqual(ctx, '')
        self.assertEqual(self.stage_map(row), {107: 'enrich_failed', 109: 'enrich_failed'})
        self.assertTrue(row['enrich_failed'])

    def test_every_stage_in_one_prompt_and_features(self):
        ctx, rows = self.run_hook()
        row = rows[0]
        self.assertEqual(self.stage_map(row), STAGES)
        self.assertEqual(sorted(set(STAGES.values()) | {'gate_closed', 'enrich_failed'}), sorted(sb_recall.TRACE_STAGES))
        self.assertEqual([t['id'] for t in row['trace']], row['cand'])           # 서버가 준 순서 그대로
        self.assertEqual([t['r'] for t in row['trace']], list(range(1, 11)))
        by = {t['id']: t for t in row['trace']}
        today = datetime.date.today()
        for oid, proj, _title, n, ok, lx in ROWS:
            with self.subTest(id=oid):
                t = by[oid]
                self.assertEqual(set(t), {'id', 'st', 'sp', 'age', 'p', 'r', 'lx'})
                self.assertIs(t['sp'], proj == 'alpha')
                self.assertEqual(t['age'], (today - datetime.date(2026, 9, n)).days)
                self.assertIsInstance(t['age'], int)
                self.assertIs(t['p'], ok)
                self.assertEqual(t['lx'], lx)
        self.assertEqual((row['backend'], row['gate']['judge_id'], row['gate']['vectors'], row['gate']['rerank']),
                         ('recalld', 101, 'on', True))
        self.assertNotIn('skip', row)

    def test_old_server_response_without_new_fields(self):
        """운영 서버가 아직 예전 판이어도(계측 필드 없음) 훅 계측은 돈다 — 모르는 값은 null."""
        _ctx, rows = self.run_hook(response(extra_gate=False))
        row = rows[0]
        self.assertEqual(self.stage_map(row), STAGES)
        self.assertEqual({t['lx'] for t in row['trace']}, {None})
        self.assertNotIn('judge_id', row['gate'])

    def test_no_title_body_or_prompt_in_log(self):
        self.run_hook()
        text = self.log.read_text(encoding='utf-8')
        for needle in ('거래처', '단가', '계약', '요지', '브리핑', '운동', PROMPT):
            self.assertNotIn(needle, text)


# ── 회수 자체를 건너뛴 사유 ───────────────────────────────────────────────────────
class SkipTests(_Home):
    def skip_of(self, **kw):
        ctx, rows = self.run_hook(**kw)
        self.assertEqual(len(rows), 1, rows)
        return ctx, rows[0]

    def test_prompt_gate_reasons(self):
        cases = [('짧은 말', 'short'), ('/compact 지금까지 한 일을 정리해 줘', 'command'), ('<task-notification>완료 알림 본문입니다', 'command'),
                 ('진행해', 'short_cmd'), ('[auto] 주기 점검을 돌리고 결과만 남겨줘', 'skip_prefix')]
        for prompt, why in cases:
            with self.subTest(why=why, prompt=prompt[:6]):
                ctx, row = self.skip_of(prompt=prompt)
                self.assertEqual(ctx, '')
                self.assertEqual(row['skip'], why)
                self.assertEqual(set(row), {'ts', 'sid', 'project', 'skip'})   # ids·ms·prompt_sha 없음
                self.assertEqual(row['project'], 'alpha')

    def test_gate_reason_agrees_with_gate(self):
        with patch.object(sb_recall, 'SKIP_PREFIXES', ('[auto]',)), patch.object(sb_recall, 'FOLLOWUP_CHARS', 30):
            for p in ('짧은 말', '/x', '<y>', 'ok', '진행시켜라', '[auto] 길게 적은 자동화 프롬프트입니다', PROMPT, '   ',
                      '열두 글자가 넘는 평범한 요청 문장입니다', '응 그렇게 수정해서 탭 추가해줘'):
                with self.subTest(p=p[:8]):
                    self.assertEqual(sb_recall.gate(p), not sb_recall.gate_skip_reason(p))

    def test_followup_skip_is_off_by_default_and_spares_names_and_history(self):
        follow = '응 그렇게 수정해서 탭 추가해줘'
        self.assertTrue(sb_recall.gate(follow))   # 기본 끔(FOLLOWUP_CHARS=0): 지금 동작 그대로
        with patch.object(sb_recall, 'FOLLOWUP_CHARS', 30):
            self.assertEqual(sb_recall.gate_skip_reason(follow), 'followup')
            for keep in ('AM~AP 열 참고해서 고쳐줘', '지난달에 어떻게 됐었지?', '원가율 분모를 어떤 기준으로 잡을지 정리해서 알려줘 전체적으로'):
                with self.subTest(keep=keep[:6]):
                    self.assertTrue(sb_recall.gate(keep))

    def test_followup_bad_value_does_not_break_hook_import(self):
        hook = Path(sb_recall.__file__)
        for bad in ('abc', '30자', '-5', '', '²'):
            with self.subTest(bad=bad):
                env = dict(os.environ, SB_RECALL_FOLLOWUP_CHARS=bad)
                code = 'import sys; sys.path[:0]=[%r, %r]; import sb_recall; print(sb_recall.FOLLOWUP_CHARS)' % (
                    str(hook.parent), str(hook.parent.parent / 'bin'))
                out = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True, env=env, timeout=60)
                self.assertEqual((out.returncode, out.stdout.strip()), (0, '0'), out.stderr[-300:])

    def test_automation_row_keeps_fields_and_adds_skip(self):
        ctx, row = self.skip_of(cwd='/private/tmp/run-1')
        self.assertEqual(ctx, '')
        self.assertEqual((row['automation'], row['why'], row['skip']), (True, 'tmp_cwd', 'automation'))
        self.assertNotIn('ids', row)

    def test_internal_session_writes_nothing(self):
        for env in ({'CLAUDE_MEM_INTERNAL': '1'}, {'SB_RECALL': '0'}):
            with self.subTest(env=env):
                ctx, rows = self.run_hook(env=env, prompt='짧은 말')
                self.assertEqual((ctx, rows), ('', []))

    def test_resubmit(self):
        first, rows1 = self.run_hook()
        again, rows2 = self.run_hook()
        self.assertTrue(first)
        self.assertEqual(again, '')
        self.assertEqual((len(rows1), [r.get('skip') for r in rows2]), (1, ['resubmit']))
        self.assertNotIn('ids', rows2[0])

    def test_lock_busy(self):
        ctx, row = self.skip_of(patches=[patch.object(sb_recall._Locked, '__enter__', side_effect=TimeoutError()),
                                         patch.object(sb_recall, '_lock_unsupported', return_value=False)])
        self.assertEqual((ctx, row['skip']), ('', 'lock_busy'))

    def test_codex_automation(self):
        fake = type(sys)('codex_hook')
        fake.is_automation = lambda raw: True
        with patch.dict(sys.modules, {'codex_hook': fake}):
            ctx, row = self.skip_of(argv=('sb_recall.py', 'codex'))
        self.assertEqual((ctx, row['skip']), ('', 'codex_automation'))
        self.assertNotIn('automation', row)   # 5단계·sb health 의 자동화 집계는 그대로

    def worker_items(self):
        return [{'id': 107, 'date': 'Sep 7, 2026', 'kind': '', 'title': '거래처 단가 계약 2차', 'project': 'alpha'},
                {'id': 105, 'date': 'Sep 5, 2026', 'kind': '', 'title': '운동 일정 메모'}]

    def test_worker_fallback_after_recalld_timeout(self):
        def timeout(url, timeout=None):
            raise socket.timeout('timed out')
        ctx, row = self.skip_of(urlopen=timeout, patches=[patch.object(sb_recall, 'search', return_value=self.worker_items())])
        self.assertIn('#107', ctx)
        self.assertEqual((row['skip'], row['recalld'], row['backend'], row['gated']), ('worker_fallback', 'timeout', 'worker', False))
        self.assertEqual(self.stage_map(row), {107: 'injected', 105: 'cross_project'})
        by = {t['id']: t for t in row['trace']}
        self.assertEqual(by[107]['age'], (datetime.date.today() - datetime.date(2026, 9, 7)).days)   # 워커 후보는 DB 날짜로
        self.assertEqual((by[107]['p'], by[107]['lx'], by[107]['sp'], by[105]['sp']), (None, None, True, False))

    def test_worker_fallback_reasons(self):
        def refused(url, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError(61, 'refused'))

        def slow_connect(url, timeout=None):
            raise urllib.error.URLError(socket.timeout('timed out'))

        def broken(url, timeout=None):
            return _Resp(b'not json')

        def other_db(url, timeout=None):
            return _Resp(json.dumps(dict(response(), db='/nonexistent/other.db')).encode('utf-8'))
        for fake, why in ((refused, 'down'), (slow_connect, 'timeout'), (broken, 'error'), (other_db, 'db')):
            with self.subTest(why=why):
                _ctx, row = self.skip_of(urlopen=fake, sid='s-' + why,
                                         patches=[patch.object(sb_recall, 'search', return_value=self.worker_items())])
                self.assertEqual((row['skip'], row['recalld'], row['backend']), ('worker_fallback', why, 'worker'))

    def test_backend_failed(self):
        def refused(url, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError(61, 'refused'))
        ctx, row = self.skip_of(urlopen=refused, patches=[patch.object(sb_recall, 'search', side_effect=RuntimeError('search failed'))])
        self.assertIn('회수 실패', ctx)
        self.assertEqual((row['failed'], row['skip'], row['recalld'], row['backend']), ('RuntimeError', 'backend_failed', 'down', 'none'))
        self.assertIn('ms', row)
        self.assertNotIn('trace', row)

    def test_worker_backend_by_config_is_not_a_skip(self):
        ctx, row = self.skip_of(patches=[patch.object(sb_recall, 'BACKEND', 'worker'),
                                         patch.object(sb_recall, 'search', return_value=self.worker_items())])
        self.assertIn('#107', ctx)
        self.assertEqual(row['backend'], 'worker')
        self.assertNotIn('skip', row)
        self.assertNotIn('recalld', row)


# ── 끄기 스위치·주입 불변·줄 크기 ─────────────────────────────────────────────────
class ParityTests(_Home):
    OLD_KEYS = ['ts', 'sid', 'project', 'ids', 'hint', 'gated', 'ms', 'prompt_sha', 'cand', 'gate', 'kept', 'max']

    def test_output_matches_pre_trace_golden(self):
        ctx, rows = self.run_hook()
        self.assertEqual(ctx, GOLDEN)
        self.assertEqual(rows[0]['ids'], GOLDEN_IDS)
        self.assertEqual(rows[0]['kept'], [110, 109, 107, 106, 108])
        self.assertEqual(self.state_ids(), [106, 107, 109, 110])

    def test_switch_off_restores_old_log_shape_and_same_injection(self):
        on_ctx, on_rows = self.run_hook(sid='s-on')
        off_ctx, off_rows = self.run_hook(sid='s-off', env={'SB_RECALL_TRACE': '0'})
        self.assertEqual(on_ctx, off_ctx)
        self.assertEqual(list(off_rows[0]), self.OLD_KEYS)                         # 예전 키·순서 그대로
        self.assertEqual(list(on_rows[0])[:len(self.OLD_KEYS)], self.OLD_KEYS)     # 켜도 앞쪽은 그대로, 뒤에 추가만
        self.assertEqual(list(on_rows[0])[len(self.OLD_KEYS):], ['backend', 'trace', 'client', 'arm'])
        drop = ('ts', 'ms', 'sid')
        self.assertEqual({k: v for k, v in on_rows[0].items() if k in self.OLD_KEYS and k not in drop},
                         {k: v for k, v in off_rows[0].items() if k not in drop})
        self.assertEqual(self.state_ids('s-on'), self.state_ids('s-off'))

    def test_switch_off_writes_no_skip_rows_or_fields(self):
        off = {'SB_RECALL_TRACE': '0'}
        self.assertEqual(self.run_hook(prompt='짧은 말', env=off), ('', []))
        self.run_hook(env=off)
        self.assertEqual(self.run_hook(env=off)[1], [])                              # 재제출
        _ctx, rows = self.run_hook(cwd='/private/tmp/run-1', env=off)
        self.assertEqual(set(rows[0]), {'ts', 'sid', 'project', 'automation', 'why'})

        def refused(url, timeout=None):
            raise urllib.error.URLError(ConnectionRefusedError(61, 'refused'))
        _ctx, rows = self.run_hook(env=off, sid='s-fail', urlopen=refused,
                                   patches=[patch.object(sb_recall, 'search', side_effect=RuntimeError('x'))])
        self.assertEqual(set(rows[0]), {'ts', 'sid', 'project', 'failed', 'ms'})

    def test_trace_failure_never_changes_injection(self):
        with patch.object(sb_recall, 'build_trace', side_effect=RuntimeError('boom')):
            ctx, rows = self.run_hook()
        self.assertEqual(ctx, GOLDEN)
        self.assertEqual(list(rows[0]), self.OLD_KEYS)   # 계측이 깨지면 예전 줄 그대로 남긴다

    def test_line_under_2kb_for_ten_candidates(self):
        self.run_hook()
        line = self.log.read_bytes().splitlines()[-1]
        self.assertLessEqual(len(line) + 1, 2000)
        self.assertEqual(len(json.loads(line)['trace']), 10)
        # 7자리 id·긴 한글 프로젝트 이름·세 자리 나이에서도 10건이 2KB 안
        cands = [{'id': 9000000 + i, 'project': '가' * 40, 'date': '2020-01-01', 'pass': False, 'lex_rank': 20 + i} for i in range(10)]
        ev = {'sid': 'a' * 12, 'project': '가' * 40, 'ids': [9000000, 9000001, 9000002], 'hint': True, 'gated': True, 'ms': 2999,
              'prompt_sha': 'b' * 12, 'cand': [c['id'] for c in cands],
              'gate': {'matched': 12, 'coverage': 0.67, 'pass': True, 'judge_id': 9000000, 'vectors': 'none', 'rerank': False},
              'kept': [c['id'] for c in cands], 'max': 3}
        with patch.dict(sb_recall.TRACE, {'drop': {c['id']: 'cross_project' for c in cands}}, clear=True):
            out = sb_recall._traced(dict(ev), cands, [], [], set(), '가' * 40, False)
        self.assertEqual(len(out['trace']), 10)
        self.assertNotIn('trace_cut', out)
        self.assertLessEqual(sb_recall._line_bytes(out), 2000)

    def test_oversized_trace_is_cut_not_written_long(self):
        cands = [{'id': 9000000 + i, 'project': 'p', 'date': '2020-01-01', 'pass': False, 'lex_rank': i} for i in range(20)]
        ev = {'sid': 'a' * 12, 'project': 'p', 'ids': [], 'cand': [c['id'] for c in cands], 'kept': [], 'max': 3}
        with patch.dict(sb_recall.TRACE, {}, clear=True):
            out = sb_recall._traced(dict(ev), cands, [], [], set(), 'p', False)
            self.assertEqual(out['trace_cut'], 1)
            self.assertEqual(set(out['trace'][0]), {'id', 'st'})
            self.assertLessEqual(sb_recall._line_bytes(out), 2000)
            huge = sb_recall._traced(dict(ev, project='가' * 500), cands, [], [], set(), 'p', False)
        self.assertEqual(huge['trace_cut'], 2)
        self.assertNotIn('trace', huge)


# ── 회수 서버 응답 ────────────────────────────────────────────────────────────────
class RecalldFieldTests(unittest.TestCase):
    LEX = [(10, -9.0, 'work', '거래처 단가 계약 갱신'), (11, -5.0, 'work', '거래처 메모')]

    def recall(self, e, patches):
        for p in patches:
            p.start()
        try:
            return e.recall('거래처 단가 계약 어떻게 됐어', '', 5)
        finally:
            for p in reversed(patches):
                p.stop()

    def test_hybrid_with_reranker(self):
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], order=[20, 10, 11], texts={10: 'a', 11: 'b', 20: 'c'})
        d = self.recall(e, patches)
        self.assertEqual(list(d['gate']), ['matched', 'coverage', 'pass', 'judge_id', 'vectors', 'rerank'])   # 기존 필드·순서 뒤에 추가
        self.assertEqual((d['gate']['judge_id'], d['gate']['vectors'], d['gate']['rerank']), (10, 'on', True))
        self.assertEqual(list(d['items'][0]), ['id', 'score', 'project', 'title', 'date', 'pass', 'lex_rank'])
        self.assertEqual([(it['id'], it['lex_rank']) for it in d['items']], [(20, None), (10, 1), (11, 2)])
        self.assertEqual([it['pass'] for it in d['items']], [False, True, False])

    def test_vectors_on_without_reranker_result(self):
        e, patches = engine(self.LEX, [(20, 0.9), (10, 0.5)], order=None, texts={10: 'a', 11: 'b', 20: 'c'})
        d = self.recall(e, patches)
        self.assertEqual((d['gate']['vectors'], d['gate']['rerank']), ('on', False))

    def test_vectors_off_when_unavailable(self):
        e, patches = engine(self.LEX, None)
        d = self.recall(e, patches)
        self.assertEqual((d['gate']['vectors'], d['gate']['rerank'], d['gate']['judge_id']), ('off', False, 10))
        self.assertEqual([(it['id'], it['lex_rank']) for it in d['items']], [(10, 1), (11, 2)])

    def test_vectors_none_when_hybrid_disabled(self):
        e, patches = engine(self.LEX, [(20, 0.9)])
        d = self.recall(e, patches + [patch.object(sb_recalld, 'HYBRID', False)])
        self.assertEqual((d['gate']['vectors'], d['gate']['rerank']), ('none', False))
        e.vectors.search.assert_not_called()

    def test_no_tokens_and_no_judge(self):
        e, patches = engine(self.LEX, None)
        d = self.recall(e, patches + [patch.object(sb_recalld.Engine, 'nouns', return_value=[])])
        self.assertEqual(d['gate'], {'matched': 0, 'coverage': 0.0, 'pass': False, 'judge_id': None, 'vectors': 'off', 'rerank': False})
        e, patches = engine([], None)
        d = self.recall(e, patches)
        self.assertEqual((d['items'], d['gate']['judge_id'], d['gate']['pass']), ([], None, False))

    def test_judge_is_first_surviving_keyword_row(self):
        meta = {10: {'live': True, 'epoch': 10 ** 14, 'title': 't10'}, 11: {'live': False, 'epoch': 0, 'title': 't11'}}
        e, patches = engine(self.LEX, None, meta=meta)
        d = self.recall(e, patches)
        self.assertEqual((d['gate']['judge_id'], [(it['id'], it['lex_rank']) for it in d['items']]), (11, [(11, 2)]))


# ── 기록을 읽는 쪽(5단계·sb health)이 새 필드에 깨지지 않는다 ─────────────────────
class ReaderCompatTests(SetupEnv):
    def log_rows(self, traced: bool):
        now = time.strftime('%Y-%m-%dT%H:%M:%S')
        extra = ({'backend': 'recalld', 'trace': [{'id': 1, 'st': 'injected', 'sp': True, 'age': 3, 'p': True, 'r': 1, 'lx': 1},
                                                  {'id': 101, 'st': 'cross_project', 'sp': False, 'age': 40, 'p': False, 'r': 2, 'lx': None}]}
                 if traced else {})
        gate = {'matched': 3, 'coverage': 0.6, 'pass': True, **({'judge_id': 1, 'vectors': 'off', 'rerank': False} if traced else {})}
        rows = [dict({'ts': now, 'project': 'alpha', 'ids': [1, 2], 'ms': 100 + i, 'gate': gate}, **extra) for i in range(9)]
        rows.append(dict({'ts': now, 'project': 'alpha', 'ids': [3, 101], 'ms': 120, 'gate': gate}, **extra))
        rows.append(dict({'ts': now, 'project': 'alpha', 'automation': True, 'why': 'tmp_cwd'}, **({'skip': 'automation'} if traced else {})))
        if traced:
            rows += [{'ts': now, 'sid': 's', 'project': 'alpha', 'skip': why} for why in ('short', 'command', 'resubmit', 'lock_busy',
                                                                                         'codex_automation')]
            rows.append({'ts': now, 'project': 'alpha', 'ids': [1], 'ms': 130, 'backend': 'worker', 'skip': 'worker_fallback',
                         'recalld': 'timeout', 'trace': [{'id': 1, 'st': 'injected'}], 'trace_cut': 1})
        return rows

    def stage5(self, rows):
        for st in (1, 2, 3, 4):
            sb_setup._record(sb_setup.load(), sb_setup.result(st, 'pass', []), 'x')
        doc = sb_setup.load()
        doc['current_stage'] = 5
        sb_setup.save(doc)
        db = Path(str(sb_setup.sb_config.claude_mem_db()))
        if not db.exists():
            db.parent.mkdir(parents=True, exist_ok=True)
            con = sqlite3.connect(str(db))
            con.execute('CREATE TABLE observations (id INTEGER PRIMARY KEY, project TEXT, title TEXT)')
            con.executemany('INSERT INTO observations VALUES (?,?,?)', [(i, 'alpha' if i < 100 else 'beta', 't') for i in (1, 2, 3, 101)])
            con.commit()
            con.close()
        log = sb_setup.injections_log()
        log.parent.mkdir(parents=True, exist_ok=True)
        log.write_text('\n'.join(json.dumps(r, ensure_ascii=False) for r in rows) + '\n', encoding='utf-8')
        r5 = sb_setup.run(from_stage=5, non_interactive=True)['results'][0]
        return r5['verdict'], {m['name']: (m['value'], m['pass']) for m in r5['metrics']}

    def test_stage5_same_verdict_with_trace_fields(self):
        old_verdict, old = self.stage5(self.log_rows(False))
        new_verdict, new = self.stage5(self.log_rows(True)[:11])            # 같은 줄 + 계측 필드만
        self.assertEqual((old_verdict, old), ('pass', new))
        self.assertEqual(new_verdict, 'pass')
        self.assertEqual(old['cross_scope_ratio'], (0.1, True))

    def test_stage5_ignores_skip_only_rows(self):
        verdict, got = self.stage5(self.log_rows(True))
        self.assertEqual(verdict, 'pass')
        self.assertEqual(got['recall_injections'][0], 11)               # 워커 폴백 주입 1건만 늘고, 건너뜀 줄은 세지 않는다
        self.assertEqual(got['automation_attempts'][0], 1)
        self.assertEqual(got['automation_injections'], (0, True))

    def test_health_usage_ignores_skip_only_rows(self):
        logs = self.sbhome / 'logs'
        logs.mkdir(parents=True, exist_ok=True)
        now = time.strftime('%Y-%m-%dT%H:%M:%S')
        rows = [{'ts': now, 'ids': [1], 'hint': True, 'backend': 'recalld', 'trace': []},
                {'ts': now, 'ids': [], 'backend': 'worker', 'skip': 'worker_fallback', 'recalld': 'timeout', 'trace': []},
                {'ts': now, 'failed': 'RuntimeError', 'ms': 5, 'backend': 'none', 'skip': 'backend_failed'},
                {'ts': now, 'automation': True, 'why': 'tmp_cwd', 'skip': 'automation'},
                {'ts': now, 'skip': 'short'}, {'ts': now, 'skip': 'resubmit'}, {'ts': now, 'skip': 'codex_automation'}]
        (logs / 'recall.jsonl').write_text('\n'.join(json.dumps(r) for r in rows), encoding='utf-8')
        u = sb_health.recall_usage(7)
        # 회수 시도 3건(주입 1·빈 결과 1·백엔드 실패 1) — 계측 전 기록과 같은 셈법. 건너뜀 줄 3건은 빠진다
        self.assertEqual((u['injections'], u['empty'], u['history_hints'], u['automation']), (3, 2, 1, 1))


# ── 세션 시작 브리핑: 층별 기록 ───────────────────────────────────────────────────
class SessionLayerLogTests(BriefingBase):
    def last(self):
        return json.loads(self.log.read_text(encoding='utf-8').strip().splitlines()[-1])

    def fill(self):
        self.write_loops([loop(21 + i, 'alpha', '트랙 %d' % i, 'open', 'medium', '행동 %d' % i) for i in range(5)]
                         + [loop(40, 'beta', '베타', 'open', 'high', 'x')])
        for i in range(6):
            self.put_head('alpha', 'fact.k%d' % i, '비밀값-%d' % i)
        rules = Path(self.env['SB_HOME']) / 'rules'
        rules.mkdir()
        import sb_rules
        blocks = ['## 규칙 %d\n본문 %d\n\n%s/work/alpha/memory/r%d.md\n' % (i, i, sb_rules.SOURCE, i) for i in range(7)]
        (rules / 'alpha.md').write_text('\n'.join([sb_rules.MARKER, sb_rules.HEADING + 'alpha', '', '설명', ''] + blocks),
                                        encoding='utf-8')

    def test_layers_logged_as_keys_and_ids_only(self):
        self.fill()
        text, _ = self.hook()
        rec = self.last()
        self.assertEqual(rec['l2_keys'], ['fact.k0', 'fact.k1', 'fact.k2', 'fact.k3'])   # 브리핑이 실은 앞 4건
        self.assertEqual((rec['l2_total'], rec['l1_total']), (6, 5))
        self.assertEqual(rec['l1_ids'], ['L0021', 'L0022', 'L0023'])
        self.assertEqual((rec['l3_titles'], rec['l3_total'], rec['rules']), (5, 7, 5))
        self.assertEqual(rec['corrections'], 0)
        for key in rec['l2_keys']:
            self.assertIn('  · %s = ' % key, text)
        self.assertNotIn('fact.k4', text)
        raw = self.log.read_text(encoding='utf-8')
        for needle in ('비밀값', '트랙 ', '규칙 ', '본문'):                               # 값·제목·본문은 기록하지 않는다
            self.assertNotIn(needle, raw)
        self.assertEqual((rec['context_chars'], rec['briefing']), (len(text), 1))        # 기존 필드 그대로

    def test_switch_off_restores_old_row_and_same_context(self):
        self.fill()
        on_text, _ = self.hook()
        on = self.last()
        self.env['SB_RECALL_TRACE'] = '0'
        off_text, _ = self.hook()
        off = self.last()
        self.assertEqual(on_text, off_text)                                              # 주입 내용은 그대로
        old = ['ts', 'harness', 'scope_id', 'scope_method', 'context_chars', 'items', 'omitted', 'briefing', 'rules']
        self.assertEqual(list(off), old)
        self.assertEqual(list(on)[:len(old)], old)
        self.assertEqual(list(on)[len(old):], ['l2_keys', 'l2_total', 'l1_ids', 'l1_total', 'l3_titles', 'l3_total', 'corrections'])

    def test_loops_only_path_and_correction_count(self):
        self.write_loops([loop(21 + i, 'alpha', '트랙 %d' % i, 'open', 'medium', '행동') for i in range(5)])
        queue = Path(self.env['SB_HOME']) / 'index' / 'correction_candidates.jsonl'
        queue.parent.mkdir(parents=True, exist_ok=True)
        now = time.strftime('%Y-%m-%dT%H:%M:%S')
        queue.write_text(''.join(json.dumps({'ts': now, 'sid': 'old', 'cwd': str(self.cwd), 'rule': '규칙 후보 %d' % i},
                                            ensure_ascii=False) + '\n' for i in range(2)), encoding='utf-8')
        self.hook(briefing='0')
        rec = self.last()
        self.assertEqual((rec['briefing'], rec['l2_keys'], rec['l2_total']), (0, [], 0))
        self.assertEqual((rec['l1_ids'], rec['l1_total']), (['L0021', 'L0022', 'L0023'], 5))
        self.assertEqual((rec['corrections'], rec['l3_titles'], rec['l3_total']), (2, 0, 0))


if __name__ == '__main__':
    unittest.main()
