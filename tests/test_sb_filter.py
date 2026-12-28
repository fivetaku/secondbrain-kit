"""상태층 조건 필터(sb_filter) — 조건별 판정, 추정 연결이 제외를 만들지 못함, 색인 손상 시 동작, 조회 범위 닫힘."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(KIT / 'bin'))
import sb_filter  # noqa: E402
import sb_state  # noqa: E402

NOW_MS = int(time.time() * 1000)
DAY = 86_400_000
OLD = NOW_MS - 30 * DAY


class FilterCase(unittest.TestCase):
    """SB_HOME·claude-mem 을 임시 폴더로 돌리고, 사실 3건·관측 8건짜리 작은 기록층을 만든다."""

    ENV = ('SB_FILTER_CONFIG', 'SB_HOME', 'SB_CLAUDE_MEM_DIR', 'SB_CLAUDE_MEM_DB', 'SB_STATE_DB', 'SB_FILTER', 'SB_FILTER_INDEX',
           'SB_ALLOWED_SCOPES', 'SB_RECALL_POLICY', 'SB_FILTER_LOG', 'SB_PROJECT_ALIASES')

    def setUp(self):
        self.saved = {k: os.environ.get(k) for k in self.ENV}
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.mem = root / 'sb', root / 'mem'
        for d in (self.home / 'index', self.home / 'config', self.home / 'logs', self.mem, root / 'work' / 'alpha',
                  root / 'work' / 'beta'):
            d.mkdir(parents=True)
        for k in self.ENV:
            os.environ.pop(k, None)
        os.environ.update(SB_HOME=str(self.home), SB_CLAUDE_MEM_DIR=str(self.mem), SB_FILTER='on')
        self.alpha, self.beta = str((root / 'work' / 'alpha').resolve()), str((root / 'work' / 'beta').resolve())

        with sqlite3.connect(str(self.mem / 'claude-mem.db')) as db:
            db.executescript(
                'CREATE TABLE observations(id INTEGER PRIMARY KEY, memory_session_id TEXT, project TEXT, type TEXT, '
                'title TEXT, subtitle TEXT, narrative TEXT, created_at TEXT, created_at_epoch INTEGER, metadata TEXT);'
                'CREATE TABLE sdk_sessions(id INTEGER PRIMARY KEY, project TEXT, cwd TEXT);')
            db.executemany('INSERT INTO sdk_sessions(project, cwd) VALUES (?,?)',
                           [('alpha', self.alpha), ('beta', self.beta), ('gone', '/no/such/dir/gone')])
            rows = [(1, 'alpha', 'decision', OLD), (2, 'alpha', 'discovery', OLD), (3, 'alpha', 'change', OLD),
                    (4, 'alpha', 'change', OLD), (5, 'beta', 'change', OLD), (6, 'gone', 'change', OLD),
                    (7, 'alpha', 'change', NOW_MS - 60_000), (8, 'alpha', 'change', NOW_MS - 400 * DAY)]
            db.executemany('INSERT INTO observations(id, project, type, title, created_at_epoch, metadata) '
                           "VALUES (?,?,?,'t',?,'{}')", rows)

        # SB_HOME 아래 state.db 는 '운영 DB'로 보호돼 migrate 가 거부한다 — 시험용은 다른 경로에 둔다
        self.state = root / 'state' / 'state.db'
        state = str(self.state)
        os.environ['SB_STATE_DB'] = state
        sb_state.migrate(state)
        with sqlite3.connect(state) as db:
            def put(sid, key, version, head, body, ref=None, by=None):
                db.execute('INSERT INTO state(id, memory_kind, scope_id, fact_key, version, is_head, observation_ref, '
                           'observed_at, recorded_at, body, source, write_id, dedup_key, superseded_by) '
                           "VALUES (?,'fact',?,?,?,?,?,?,?,?,'s',?,?,?)",
                           (sid, self.alpha, key, version, head, ref, '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z',
                            body, 'w%d' % sid, 'd%d' % sid, by))
            put(10, 'k.retired', 1, 1, '텔레그램 진입로는 쓰지 않는다')
            put(11, 'k.port', 1, 0, '포트는 8080', ref='observation:2', by=12)
            put(12, 'k.port', 2, 1, '포트는 9090')
            db.execute("INSERT INTO state_link(state_id, scope_id, obs_id, relation, origin, created_at) "
                       "VALUES (10, ?, 1, 'invalidates', 'explicit', 'now')", (self.alpha,))
        self.meta = {i: {'project': p, 'type': t, 'epoch': e, 'live': True} for i, p, t, e in rows}
        self.build()

    def tearDown(self):
        for k, v in self.saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def build(self, derived=()):
        out = sb_filter.build(derive=False)
        if derived:   # 파생 연결은 벡터가 필요해 시험에서는 색인에 직접 넣는다
            with sqlite3.connect(out['index']) as db:
                db.executemany("INSERT INTO link VALUES (?,?,'covers','derived',0.8)", derived)
        return out

    def apply(self, ids, purpose='inject', scope='alpha', **kw):
        ctx = sb_filter.Ctx(purpose=purpose, scope_id=self.alpha if scope == 'alpha' else scope, project='alpha', **kw)
        return sb_filter.apply(ids, self.meta, ctx, dead=set())


class Conditions(FilterCase):
    def test_build_maps_projects_by_session_cwd(self):
        index = sb_filter.load_index()
        self.assertTrue(index.ok)
        self.assertEqual(index.scopes_of('alpha'), {sb_filter._scope_key(self.alpha)})
        self.assertIsNone(index.scopes_of('gone'))       # 이 기기에 없는 경로는 대응을 만들지 않는다
        self.assertEqual(sb_filter.stats()['unmapped_projects'], 1)

    def test_explicit_invalidates_drops_on_inject_but_only_marks_on_search(self):
        r = self.apply([1, 3])
        self.assertEqual(r.kept, [3])
        self.assertEqual(r.dropped, [(1, 'invalidates')])
        r = self.apply([1, 3], purpose='search')
        self.assertEqual(r.kept, [1, 3])
        self.assertEqual(r.notes[1]['reason'], 'invalidates')
        self.assertIn('폐기됨', r.notes[1]['note'])

    def test_evidence_of_superseded_fact_is_demoted_and_marked(self):
        r = self.apply([2, 3, 4])
        self.assertEqual(r.kept, [3, 4, 2])
        self.assertEqual(r.notes[2]['verdict'], 'demoted')
        self.assertIn('이후 대체됨', r.notes[2]['note'])

    def test_demotion_stays_inside_the_limit_window(self):
        """뒤로 내린 관측이 내보낼 개수 밖으로 밀려나 사실상 제외되면 안 된다."""
        ctx = sb_filter.Ctx(purpose='inject', scope_id=self.alpha, project='alpha')
        r = sb_filter.apply([2, 5, 3, 4, 8], self.meta, ctx, dead=set(), limit=3)
        self.assertEqual(r.kept, [3, 2, 5])              # 앞의 3건(2·5·3)을 고른 뒤 그 안에서만 순서를 바꾼다
        self.assertEqual(r.dropped, [])
        r = sb_filter.apply([1, 2, 3, 4], self.meta, ctx, dead=set(), limit=2)
        self.assertEqual((r.kept, r.dropped), ([3, 2], [(1, 'invalidates')]))   # 제외된 자리는 다음 후보가 채운다

    def test_derived_link_never_drops(self):
        self.build(derived=[(3, 10)])
        r = self.apply([3, 4])
        self.assertEqual(r.kept, [3, 4])                 # 순서도 그대로
        self.assertEqual(r.dropped, [])
        self.assertEqual(r.notes[3]['reason'], 'covers')
        self.assertIn('이후 확정', r.notes[3]['note'])

    def test_derived_invalidates_cannot_become_a_drop(self):
        """색인에 추정 출처의 invalidates 가 섞여 들어와도 제외 근거로 쓰지 않는다."""
        out = self.build()
        with sqlite3.connect(out['index']) as db:
            db.execute("INSERT INTO link VALUES (4, 10, 'invalidates', 'derived', 0.9)")
        self.assertEqual(self.apply([4]).kept, [4])

    def test_state_db_rejects_non_explicit_invalidates(self):
        with sqlite3.connect(str(self.state)) as db:
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("INSERT INTO state_link(state_id, scope_id, obs_id, relation, origin, created_at) "
                           "VALUES (10, ?, 3, 'invalidates', 'verification', 'now')", (self.alpha,))

    def test_out_of_scope_is_demoted_unknown_is_left_alone(self):
        r = self.apply([5, 6, 3])
        self.assertEqual(r.kept, [6, 3, 5])              # beta(다른 scope 확인됨)만 뒤로, gone(모름)은 그대로
        self.assertEqual(r.notes[5]['reason'], 'out_of_scope')
        self.assertNotIn(6, r.notes)

    def test_fresh_live_observation_is_dropped_for_recall_not_for_search(self):
        self.assertEqual(self.apply([7, 3]).dropped, [(7, 'fresh')])
        self.assertEqual(self.apply([7, 3], purpose='search').kept, [7, 3])

    def test_superseded_memory_is_dropped(self):
        ctx = sb_filter.Ctx(purpose='inject', scope_id=self.alpha, project='alpha')
        r = sb_filter.apply([3, 4], self.meta, ctx, dead={4})
        self.assertEqual((r.kept, r.dropped), ([3], [(4, 'superseded_memory')]))

    def test_policy(self):
        policy = {self.alpha: {'exclude_projects': ['gone'], 'exclude_types': ['discovery'], 'max_age_days': 180,
                               'inject_cross_scope': False}}
        (self.home / 'config' / 'recall_policy.json').write_text(json.dumps(policy), encoding='utf-8')
        r = self.apply([2, 3, 5, 6, 8])
        self.assertEqual(r.kept, [3])
        self.assertEqual(dict(r.dropped), {2: 'policy_type', 5: 'policy_cross_scope', 6: 'policy_project',
                                           8: 'policy_age'})
        self.assertIn(5, self.apply([5], purpose='search').kept)   # scope 밖 차단은 주입에만 건다


class Range(FilterCase):
    def test_allowed_scopes_drop_everything_outside_including_unknown(self):
        r = self.apply([3, 5, 6], allowed_scopes=[self.alpha])
        self.assertEqual(r.kept, [3])
        self.assertEqual(dict(r.dropped), {5: 'out_of_range', 6: 'out_of_range'})

    def test_range_is_enforced_in_every_mode(self):
        for value in ('off', 'shadow'):
            os.environ['SB_FILTER'] = value
            self.assertEqual(self.apply([3, 5], allowed_scopes=[self.alpha]).kept, [3], value)

    def test_range_closes_when_index_is_missing(self):
        os.environ['SB_FILTER_INDEX'] = str(self.home / 'index' / 'absent.sqlite')
        r = self.apply([3, 5], allowed_scopes=[self.alpha])
        self.assertEqual(r.kept, [])
        self.assertEqual(len(r.dropped), 2)


    def test_path_scopes_are_compared_exactly(self):
        """이름 규칙('_'·'-'·대소문자를 같게 봄)은 이름형 scope 에만 쓴다 — 경로가 닮았다고 범위 안이 되지 않는다."""
        twin = self.alpha.replace('alpha', 'al_pha')
        with sqlite3.connect(str(sb_filter.index_path())) as db:
            db.execute("INSERT INTO project_scope VALUES ('twin', ?, 'session_cwd')", (twin,))
            db.execute("INSERT INTO project_scope VALUES ('named', 'My_App', 'alias')")
        meta = {**self.meta, 21: {'project': 'twin', 'epoch': OLD}, 22: {'project': 'named', 'epoch': OLD}}
        ctx = lambda allowed: sb_filter.Ctx(purpose='inject', allowed_scopes=allowed)   # noqa: E731
        self.assertEqual(sb_filter.apply([21], meta, ctx([twin.replace('al_pha', 'al-pha')]), dead=set()).kept, [])
        self.assertEqual(sb_filter.apply([21], meta, ctx([twin + '/']), dead=set()).kept, [21])
        self.assertEqual(sb_filter.apply([22], meta, ctx(['my-app']), dead=set()).kept, [22])   # 이름형은 이름 규칙대로

    def test_note_of_a_fact_outside_the_range_is_not_shown(self):
        self.assertIn('note', self.apply([2], purpose='recall', allowed_scopes=[self.alpha]).notes[2])
        with sqlite3.connect(str(sb_filter.index_path())) as db:
            db.execute("UPDATE fact SET scope_id='/elsewhere/secret' WHERE state_id=11")
        note = self.apply([2], purpose='recall', allowed_scopes=[self.alpha]).notes[2]
        self.assertEqual(note, {'verdict': 'demoted', 'reason': 'superseded_fact'})   # 판정은 그대로, 본문·키는 없음

    def test_value_without_any_scope_allows_nothing(self):
        os.environ['SB_ALLOWED_SCOPES'] = ' , '
        self.assertEqual(sb_filter.allowed_scopes_env(), [])
        params = sb_filter.request_params('inject')
        self.assertEqual(params['allowed'], sb_filter.ALLOW_NONE)
        # 서버가 읽는 방식 그대로: 빈 값도 남기고 해석한다
        from urllib.parse import parse_qs, urlencode
        for wire in (urlencode(params), 'allowed='):
            qs = parse_qs(wire, keep_blank_values=True)
            self.assertEqual(sb_filter.decode_allowed(qs['allowed'][0] if 'allowed' in qs else None), [], wire)
        self.assertIsNone(sb_filter.decode_allowed(None))
        self.assertEqual(sb_filter.decode_allowed('a, b'), ['a', 'b'])
        self.assertEqual(self.apply([3], allowed_scopes=[]).kept, [])

    def test_range_enforced_needs_the_filter_field(self):
        self.assertTrue(sb_filter.range_enforced({'q': 'x'}, {'items': []}))                      # 범위를 안 걸었으면 무관
        self.assertFalse(sb_filter.range_enforced({'allowed': 'a'}, {'items': [{'id': 1}]}))      # 옛 서버
        self.assertTrue(sb_filter.range_enforced({'allowed': 'a'}, {'items': [], 'filter': {'status': 'off'}}))

    def test_bad_number_in_env_does_not_break_import(self):
        os.environ['SB_FILTER_COVERS_MIN'] = 'high'
        try:
            self.assertEqual(sb_filter._env_float('SB_FILTER_COVERS_MIN', 0.65), 0.65)
        finally:
            os.environ.pop('SB_FILTER_COVERS_MIN', None)


class Modes(FilterCase):
    def test_shadow_changes_nothing_but_logs(self):
        os.environ['SB_FILTER'] = 'shadow'
        r = self.apply([1, 2, 3])
        self.assertEqual((r.kept, r.dropped, r.notes, r.status), ([1, 2, 3], [], {}, 'shadow'))
        events = [json.loads(line) for line in (self.home / 'logs' / 'sb-filter.jsonl').read_text('utf-8').splitlines()]
        self.assertEqual(events[-1]['would_drop'], [[1, 'invalidates']])
        self.assertEqual(events[-1]['would_order'], [3, 2])
        self.assertEqual(events[-1]['would_note'], {'2': {'verdict': 'demoted', 'reason': 'superseded_fact'}})   # 사실 본문은 남기지 않는다
        self.assertNotIn('8080', (self.home / 'logs' / 'sb-filter.jsonl').read_text('utf-8'))

    def test_off_applies_only_legacy_conditions(self):
        os.environ['SB_FILTER'] = 'off'
        r = self.apply([1, 7, 3])
        self.assertEqual((r.kept, r.dropped), ([1, 3], [(7, 'fresh')]))

    def test_broken_index_passes_through_as_degraded(self):
        sb_filter.index_path().write_text('not a database', encoding='utf-8')
        r = self.apply([1, 2, 3])
        self.assertEqual((r.kept, r.dropped, r.status), ([1, 2, 3], [], 'degraded'))

    def test_mode_file_is_used_when_env_is_unset_and_env_wins(self):
        os.environ.pop('SB_FILTER', None)
        self.assertEqual(sb_filter.mode(), 'off')                        # 파일도 환경변수도 없으면 꺼짐
        self.assertEqual(sb_filter.set_mode('on')['effective'], 'on')
        self.assertEqual(self.apply([1, 3]).dropped, [(1, 'invalidates')])   # 다시 띄우지 않아도 다음 호출부터 적용
        os.environ['SB_FILTER'] = 'off'
        self.assertEqual(sb_filter.mode(), 'off')
        self.assertIn('warning', sb_filter.set_mode('shadow'))
        with self.assertRaises(ValueError):
            sb_filter.set_mode('maybe')

    def test_unknown_mode_value_falls_back_to_off(self):
        os.environ['SB_FILTER'] = 'yes-please'
        self.assertEqual(sb_filter.mode(), 'off')


class Defaults(FilterCase):
    """설정이 없는 PC(환경변수·config/filter.json 없음)는 필터를 넣기 전과 같아야 한다."""

    def setUp(self):
        super().setUp()
        os.environ.pop('SB_FILTER', None)

    def test_only_legacy_conditions_apply(self):
        r = self.apply([1, 2, 3, 5, 6])      # 1 은 명시 폐기, 2 는 대체된 사실의 근거, 5·6 은 scope 밖
        self.assertEqual((r.kept, r.dropped, r.notes, r.status), ([1, 2, 3, 5, 6], [], {}, 'off'))
        self.assertFalse((self.home / 'logs' / 'sb-filter.jsonl').exists())

    @staticmethod
    def run_cli(*argv):
        with contextlib.redirect_stdout(io.StringIO()):
            return sb_filter.main(list(argv))

    def test_request_params_add_nothing(self):
        self.assertEqual(sb_filter.request_params('inject', self.alpha), {})

    def test_request_params_carry_range_even_when_off(self):
        os.environ['SB_ALLOWED_SCOPES'] = 'alpha, beta'
        self.assertEqual(sb_filter.request_params('inject'), {'purpose': 'inject', 'allowed': 'alpha,beta'})

    def test_request_params_carry_scope_when_filter_is_on(self):
        os.environ['SB_FILTER'] = 'shadow'
        self.assertEqual(sb_filter.request_params('context', self.alpha), {'purpose': 'context', 'scope': self.alpha})

    def test_build_if_enabled_skips_without_index(self):
        sb_filter.index_path().unlink()
        self.assertFalse(sb_filter.enabled())
        self.assertEqual(self.run_cli('build', '--if-enabled'), 0)
        self.assertFalse(sb_filter.index_path().exists())

    def test_build_if_enabled_refreshes_an_existing_index(self):
        before = sb_filter.index_path().stat().st_mtime_ns     # 조회 범위용으로 직접 만든 색인은 꺼져 있어도 갱신한다
        time.sleep(0.01)
        self.assertEqual(self.run_cli('build', '--if-enabled', '--no-derive'), 0)
        self.assertGreater(sb_filter.index_path().stat().st_mtime_ns, before)

    def test_build_if_enabled_builds_when_mode_is_not_off(self):
        sb_filter.index_path().unlink()
        os.environ['SB_FILTER'] = 'shadow'
        self.assertEqual(self.run_cli('build', '--if-enabled', '--no-derive'), 0)
        self.assertTrue(sb_filter.index_path().exists())


class Build(FilterCase):
    def test_rebuild_keeps_derived_links_and_picks_up_new_explicit_links(self):
        out = self.build(derived=[(3, 10)])
        with sqlite3.connect(out['index']) as db:
            db.execute("INSERT INTO derived_done VALUES (10, ?, 'now', 1)", (sb_filter.RULE_VERSION,))
        sb_state.link(12, [4], 'invalidates', db_path=str(self.state))
        again = sb_filter.build(derive=False)
        self.assertEqual(again['derived_links'], 1)
        self.assertEqual(self.apply([3, 4]).dropped, [(4, 'invalidates')])

    def test_interrupted_build_keeps_what_it_computed(self):
        """파생 연결 계산 도중 끊겨도(야간 배치 시간 제한) 중간 저장한 만큼은 남고, 다음 생성이 이어서 한다."""
        calls = []

        def derive(fact, projects):
            calls.append(fact['id'])
            if len(calls) == 2:
                raise KeyboardInterrupt      # 시간 제한에 걸려 프로세스가 끊긴 것을 흉내
            return [(3, 0.9)]

        saved = sb_filter._derive_covers, sb_filter.CHECKPOINT_SECONDS
        sb_filter._derive_covers, sb_filter.CHECKPOINT_SECONDS = derive, 1e-9
        try:
            with self.assertRaises(KeyboardInterrupt):
                sb_filter.build()
            with sqlite3.connect(str(sb_filter.index_path())) as db:
                done = [r[0] for r in db.execute('SELECT state_id FROM derived_done')]
                meta = dict(db.execute('SELECT key, value FROM meta'))
                links = db.execute("SELECT obs_id, state_id FROM link WHERE origin='derived'").fetchall()
            self.assertEqual((done, meta['partial'], links), ([calls[0]], '1', [(3, calls[0])]))
            self.assertEqual(self.apply([1, 3]).dropped, [(1, 'invalidates')])   # 중간 저장본도 명시 연결은 온전하다

            sb_filter._derive_covers = lambda fact, projects: calls.append(fact['id']) or []
            out = sb_filter.build()
            self.assertEqual(calls[2:], [calls[1]])                 # 끊긴 사실만 다시 계산한다
            self.assertEqual((out['derived_facts_new'], out['derived_links']), (1, 1))
            with sqlite3.connect(str(sb_filter.index_path())) as db:
                self.assertEqual(dict(db.execute('SELECT key, value FROM meta'))['partial'], '0')
        finally:
            sb_filter._derive_covers, sb_filter.CHECKPOINT_SECONDS = saved

    def test_link_command_validates(self):
        db = str(self.state)
        with self.assertRaises(sb_state.StateError):
            sb_state.link(10, [999], 'invalidates', db_path=db)     # 없는 관측
        with self.assertRaises(sb_state.StateError):
            sb_state.link(999, [3], 'invalidates', db_path=db)      # 없는 사실
        first = sb_state.link(10, [3], 'evidence', db_path=db)
        self.assertEqual((first['created'], sb_state.link(10, [3], 'evidence', db_path=db)['created']), (1, 0))

    def test_link_needs_migrated_schema(self):
        with sqlite3.connect(str(self.state)) as db:
            db.execute('DROP TABLE state_link')                     # 이전 판 state.db 흉내
        with self.assertRaises(sb_state.StateError) as caught:
            sb_state.link(10, [3], 'evidence', db_path=str(self.state))
        self.assertEqual(caught.exception.code, 'schema_missing')
        self.assertEqual(sb_filter.build(derive=False)['status'], 'ok')   # 색인 생성은 표가 없어도 된다

    def test_explain_gives_only_the_verdict_for_an_observation_outside_the_range(self):
        os.environ['SB_ALLOWED_SCOPES'] = self.alpha
        inside, outside = sb_filter.explain(1, self.alpha), sb_filter.explain(5, self.alpha)
        self.assertEqual(inside['title'], 't')
        self.assertEqual(outside['by_purpose']['inject'], {'verdict': 'drop', 'reason': 'out_of_range'})
        self.assertFalse({'title', 'project', 'project_scopes', 'links'} & set(outside))

    def test_explain(self):
        out = sb_filter.explain(1, self.alpha)
        self.assertEqual(out['by_purpose']['inject'], {'verdict': 'drop', 'reason': 'invalidates'})
        self.assertEqual(out['by_purpose']['search']['reason'], 'invalidates')


if __name__ == '__main__':
    unittest.main()
