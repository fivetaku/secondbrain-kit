"""2026-11-29 sb_onto(위키 온톨로지 읽기 전용 검사·색인) 계약.
임시 볼트·임시 색인만 쓴다 — 운영 SB_HOME 과 실제 볼트는 건드리지 않는다."""

import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_onto  # noqa: E402

SCHEMA = """---
title: 스키마
version: 1
migration_status: %s
---

# 스키마

## 1. 유형

| 순서 | type | 판정 질문 | 예 |
|---|---|---|---|
| 1 | `troubleshooting` | q | - |
| 2 | `project` | q | - |
| 3 | `tool` | q | - |
| 4 | `pattern` | q | - |
| 5 | `concept` | q | - |

## 2. 관계

| relation | 뜻 | 허용 A | 허용 B | 역방향 이름 |
|---|---|---|---|---|
| `uses` | m | project · pattern | tool | `used-by` |
| `applied-in` | m | concept · pattern | project | `applies` |
| `part-of` | m | 전체 | 전체 | `has-part` |
| `alternative-to` | m | tool · pattern | tool · pattern | `alternative-to` |
| `supersedes` | m | 전체 | A와 같은 유형 | `superseded-by` |

## 5. 검사 심각도

| 심각도 | 항목 |
|---|---|
| ERROR | x |
"""


def page(type_=None, extra='', body='본문'):
    fm = 'title: t\n' + (f'type: {type_}\n' if type_ else '') + extra
    return f'---\n{fm}---\n\n{body}\n'


class OntoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = base / 'vault'
        (self.vault / 'wiki' / 'digests').mkdir(parents=True)
        self.index = base / 'home' / 'index' / 'ontology.sqlite'
        self.env = patch.dict(os.environ, {'SB_ONTO_VAULT': str(self.vault), 'SB_ONTO_INDEX': str(self.index),
                                           'SB_HOME': str(base / 'home')})
        self.env.start()
        self.schema('draft')

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def schema(self, status):
        (self.vault / 'ontology.md').write_text(SCHEMA % status)

    def write(self, stem, text, sub='wiki'):
        (self.vault / sub / f'{stem}.md').write_text(text)

    def levels(self, r, level):
        return [f"{f['page']}: {f['msg']}" for f in r['findings'] if f['level'] == level]


class SchemaTest(OntoCase):
    def test_reads_types_relations_and_inverse_from_tables(self):
        s = sb_onto.load_schema(self.vault)
        self.assertEqual(s['types'], ['troubleshooting', 'project', 'tool', 'pattern', 'concept'])
        self.assertEqual(s['relations']['uses']['src'], {'project', 'pattern'})
        self.assertEqual(s['relations']['part-of']['src'], sb_onto.ALL)
        self.assertEqual(s['relations']['supersedes']['dst'], sb_onto.SAME)
        self.assertEqual(s['symmetric'], {'alternative-to'})
        self.assertEqual(s['version'], 1)

    def test_missing_tables_fail_loudly(self):
        (self.vault / 'ontology.md').write_text('---\nversion: 1\n---\n# 빈 스키마\n')
        with self.assertRaises(sb_onto.OntoError):
            sb_onto.load_schema(self.vault)


class CheckTest(OntoCase):
    def test_valid_graph_has_no_errors_or_warnings(self):
        self.write('hub', page('project', 'uses: ["[[mem]]"]\n'))
        self.write('mem', page('tool'))
        self.write('idem', page('pattern', 'applied-in:\n  - "[[hub]]"\n'))
        r = sb_onto.check()
        self.assertEqual((r['errors'], r['warnings']), (0, 0), r['findings'])
        self.assertEqual(r['edges'], 2)

    def test_errors_for_vocab_dead_target_self_and_bad_values(self):
        self.write('a', page('widget', 'uses: ["[[nope]]"]\npart-of: ["[[a]]"]\n'))
        self.write('b', page('tool', 'part-of: "[[a]]"\n'))
        self.write('c', page('tool', 'part-of: ["[[a|별칭]]", "a"]\n'))
        errs = self.levels(sb_onto.check(), 'ERROR')
        joined = '\n'.join(errs)
        self.assertIn("어휘 밖 type: 'widget'", joined)
        self.assertIn('없는 페이지를 가리킴 uses→nope', joined)
        self.assertIn('자기 참조 part-of', joined)
        self.assertIn('b: part-of: 따옴표 링크 문자열 목록이 아님', joined)
        self.assertEqual(sum('링크 형식 아님' in e for e in errs), 2)

    def test_broken_yaml_and_duplicate_keys_are_errors(self):
        self.write('bad', '---\ntitle: t\nsources:\n  - "인용" 뒤에 글\n---\n본문\n')
        self.write('dup', page('tool', 'type: tool\n'))
        errs = '\n'.join(self.levels(sb_onto.check(), 'ERROR'))
        self.assertIn('bad: YAML 오류', errs)
        self.assertIn('dup: YAML 오류', errs)

    def test_non_text_type_is_error_not_crash(self):
        self.write('x', '---\ntitle: t\ntype: [tool, pattern]\n---\n본문\n')
        self.assertIn('텍스트 1개가 아님', '\n'.join(self.levels(sb_onto.check(), 'ERROR')))

    def test_missing_type_is_info_in_draft_and_error_when_complete(self):
        self.write('x', page())
        self.assertIn('x: type 없음', self.levels(sb_onto.check(), 'INFO'))
        self.schema('complete')
        self.assertIn('x: type 없음', self.levels(sb_onto.check(), 'ERROR'))

    def test_range_violations_and_symmetric_duplicate_are_warnings(self):
        self.write('t1', page('tool', 'applied-in: ["[[c1]]"]\nalternative-to: ["[[t2]]"]\n'))
        self.write('t2', page('tool', 'alternative-to: ["[[t1]]"]\n'))
        self.write('c1', page('concept', 'supersedes: ["[[t2]]"]\n'))
        warns = '\n'.join(self.levels(sb_onto.check(), 'WARN'))
        self.assertIn('허용 밖 출발 유형 tool applied-in→c1', warns)
        self.assertIn('허용 밖 도착 유형 applied-in→c1(concept)', warns)
        self.assertIn('허용 밖 도착 유형 supersedes→t2(tool)', warns)
        self.assertEqual(warns.count('양쪽 중복 선언'), 1)

    def test_too_many_edges_warns(self):
        for i in range(9):
            self.write(f't{i}', page('tool'))
        targets = ', '.join(f'"[[t{i}]]"' for i in range(9))
        self.write('p', page('pattern', f'uses: [{targets}]\n'))
        self.assertIn('p: 관계 9개(>8)', self.levels(sb_onto.check(), 'WARN'))

    def test_supersedes_cycle_is_error(self):
        self.write('a', page('tool', 'supersedes: ["[[b]]"]\n'))
        self.write('b', page('tool', 'supersedes: ["[[a]]"]\n'))
        errs = self.levels(sb_onto.check(), 'ERROR')
        self.assertEqual(sorted(e for e in errs if '순환' in e), ['a: supersedes 순환', 'b: supersedes 순환'])

    def test_unknown_frontmatter_keys_are_not_relations(self):
        self.write('a', page('tool', 'deploy: ["[[nope]]"]\nsources: ["[[nope]]"]\n'))
        r = sb_onto.check()
        self.assertEqual((r['errors'], r['edges']), (0, 0))

    def test_digests_and_root_files_are_out_of_scope(self):
        self.write('d', page('widget'), sub='wiki/digests')
        r = sb_onto.check()
        self.assertEqual((r['pages'], r['errors']), (0, 0))

    def test_check_never_writes_to_vault(self):
        self.write('hub', page('project'))
        before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.vault.rglob('*') if p.is_file()}
        sb_onto.check()
        sb_onto.build()
        after = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.vault.rglob('*') if p.is_file()}
        self.assertEqual(before, after)


class BodyLinkTest(OntoCase):
    def test_code_and_comments_are_excluded_and_aliases_resolved(self):
        body = ('실제 [[a]] 와 [[b|별칭]] 와 [[c#제목]]\n`[[문법예제]]`\n```\n[[펜스]]\n```\n<!-- [[주석]] -->\n%%[[숨김]]%%\n')
        self.assertEqual(sb_onto.body_links(body), ['a', 'b', 'c'])

    def test_unresolved_body_link_is_info_only(self):
        self.write('a', page('tool', body='[[AGENTS.md]] [[없는쪽]]'))
        r = sb_onto.check()
        self.assertEqual(r['errors'], 0)
        self.assertEqual(len(self.levels(r, 'INFO')), 2)


class IndexTest(OntoCase):
    def setUp(self) -> None:
        super().setUp()
        self.write('hub', page('project', 'uses: ["[[mem]]"]\n', body='[[idem]] 참고'))
        self.write('mem', page('tool'))
        self.write('idem', page('pattern', 'applied-in: ["[[hub]]"]\n'))

    def test_build_counts_typed_and_body_edges_separately(self):
        r = sb_onto.build()
        self.assertEqual((r['pages'], r['typed_edges'], r['body_edges']), (3, 2, 1))
        self.assertTrue(self.index.exists())

    def test_show_computes_inverse_names(self):
        sb_onto.build()
        r = sb_onto.show('hub')
        self.assertEqual(r['type'], 'project')
        self.assertEqual(r['out'], [{'rel': 'uses', 'page': 'mem', 'type': 'tool'}])
        self.assertEqual(r['in'], [{'rel': 'applies', 'page': 'idem', 'type': 'pattern', 'stored_as': 'applied-in'}])
        self.assertEqual(r['related'], ['idem'])
        self.assertEqual(sb_onto.show('mem')['in'][0]['rel'], 'used-by')

    def test_show_unknown_page_raises(self):
        sb_onto.build()
        with self.assertRaises(sb_onto.OntoError):
            sb_onto.show('없음')

    def test_stats(self):
        sb_onto.build()
        s = sb_onto.stats()
        self.assertEqual(s['types'], {'project': 1, 'tool': 1, 'pattern': 1})
        self.assertEqual(s['relations'], {'uses': 1, 'applied-in': 1})
        self.assertEqual(s['body_links'], 1)

    def test_cli_exit_codes(self):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(sb_onto.main(['check']), 0)
            self.write('bad', page('widget'))
            self.assertEqual(sb_onto.main(['check']), 1)
            with patch.dict(os.environ, {'SB_ONTO_VAULT': str(self.vault / 'none')}):
                self.assertEqual(sb_onto.main(['check']), 2)


class ReviewRegressionTest(OntoCase):
    """2026-11-29 Codex 리뷰(REQUEST CHANGES) 지적별 회귀 시험."""

    def run_cli(self, *argv):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return sb_onto.main(list(argv))

    # HIGH 1 — 볼트 안 색인 경로 거부
    def test_index_inside_vault_is_rejected_and_vault_untouched(self):
        self.write('a', page('tool'))
        before = (self.vault / 'wiki' / 'a.md').read_bytes()
        link = Path(self.tmp.name) / 'link'
        link.symlink_to(self.vault)
        for target in (self.vault / 'wiki' / 'a.md', link / 'wiki' / 'x.sqlite'):
            with patch.dict(os.environ, {'SB_ONTO_INDEX': str(target)}):
                with self.assertRaises(sb_onto.OntoError):
                    sb_onto.build()
                self.assertEqual(self.run_cli('build'), 2)
        self.assertEqual((self.vault / 'wiki' / 'a.md').read_bytes(), before)

    # HIGH 2 — 스키마 메타 오류는 설정 오류(2)
    def test_schema_meta_errors_exit_2(self):
        for meta in ('version: 1\nmigration_status: completed', 'version: 2026-01-01\nmigration_status: draft',
                     'version: 1\nmigration_status: [complete', 'version: true\nmigration_status: draft'):
            (self.vault / 'ontology.md').write_text(SCHEMA.replace('version: 1\nmigration_status: %s', meta))
            self.assertEqual(self.run_cli('check'), 2, meta)

    # HIGH 3 — 표 행 하나라도 못 읽으면 실패
    def test_unparseable_or_unknown_rows_fail(self):
        bad_rows = [('| `uses` | m | project · pattern | tool | `used-by` |', '| `uses` | m | project · pattern | tool | used-by |'),
                    ('| `uses` | m | project · pattern | tool |', '| `uses` | m | projekt · pattern | tool |'),
                    ('| `applied-in` |', '| `uses` |')]
        for old, new in bad_rows:
            (self.vault / 'ontology.md').write_text((SCHEMA % 'draft').replace(old, new))
            with self.assertRaises(sb_onto.OntoError, msg=new):
                sb_onto.load_schema(self.vault)

    # HIGH 4 — 이상한 YAML 하나가 검사 전체를 멈추지 않음
    def test_odd_yaml_values_become_page_errors(self):
        self.write('src', page('pattern', 'uses: ["[[lst]]", "[[obj]]"]\n'))
        self.write('lst', '---\ntitle: t\ntype: [tool]\n---\n')
        self.write('obj', '---\ntitle: t\ntype: {role: tool}\n---\n')
        self.write('lkey', '---\ntitle: t\n[a, b]: 1\n---\n')
        self.write('date', '---\ntitle: t\ncreated: 2026-99-99\ntype: tool\n---\n')
        r = sb_onto.check()
        errs = '\n'.join(self.levels(r, 'ERROR'))
        for stem in ('lst', 'obj', 'lkey', 'date'):
            self.assertIn(f'{stem}:', errs)
        sb_onto.build()  # 색인도 멈추지 않음

    # HIGH 5 — 빌드마다 고유 임시 파일, 실패해도 기존 색인 유지
    def test_build_leaves_no_temp_files_and_keeps_index_on_failure(self):
        self.write('a', page('tool'))
        sb_onto.build()
        sb_onto.build()
        leftovers = [p.name for p in self.index.parent.iterdir() if p.name != self.index.name]
        self.assertEqual(leftovers, [])
        good = self.index.read_bytes()
        with patch.object(sb_onto, '_fill', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                sb_onto.build()
        self.assertEqual(self.index.read_bytes(), good)
        self.assertEqual([p.name for p in self.index.parent.iterdir()], [self.index.name])

    # MEDIUM 6 — 대칭 관계는 쌍 하나로
    def test_symmetric_relation_is_stored_once_and_shown_as_outgoing(self):
        self.write('t1', page('tool', 'alternative-to: ["[[t2]]"]\n'))
        self.write('t2', page('tool', 'alternative-to: ["[[t1]]"]\n'))
        self.assertEqual(sb_onto.build()['typed_edges'], 1)
        self.assertEqual(sb_onto.stats()['relations'], {'alternative-to': 1})
        for me, other in (('t1', 't2'), ('t2', 't1')):
            r = sb_onto.show(me)
            self.assertEqual(r['out'], [{'rel': 'alternative-to', 'page': other, 'type': 'tool'}])
            self.assertEqual(r['in'], [])
        self.assertEqual(sb_onto.check()['edges'], 1)

    # MEDIUM 7 — 코드·주석 경계
    def test_body_link_code_edge_cases(self):
        cases = {
            '``코드 [[가짜1]] ` 안``  [[진짜1]]': ['진짜1'],
            '`여러\n줄 [[가짜2]]` [[진짜2]]': ['진짜2'],
            '   ```\n[[가짜3]]\n   ```\n[[진짜3]]': ['진짜3'],
            '```\n[[가짜4]]\n닫히지 않음': [],
            '````\n```\n[[가짜5]]\n```\n````\n[[진짜5]]': ['진짜5'],
            '<!-- ` --> [[진짜6]] `': ['진짜6'],
            '`짝 없는 백틱 [[진짜7]]': ['진짜7'],
        }
        for body, want in cases.items():
            self.assertEqual(sb_onto.body_links(body), want, body)

    # MEDIUM 8 — frontmatter 경계
    def test_frontmatter_closing_at_eof_and_unclosed_opener(self):
        self.write('eof', '---\ntitle: t\ntype: tool\n---')
        self.write('open', '---\ntitle: t\ntype: [broken\n본문만 있음\n')
        r = sb_onto.check()
        self.assertNotIn('eof: type 없음', self.levels(r, 'INFO'))
        self.assertIn('open: frontmatter 가 닫히지 않음(--- 없음)', self.levels(r, 'ERROR'))

    # MEDIUM 9 — 볼트 설정 오류는 2
    def test_bad_vault_config_exits_2(self):
        cfg = Path(self.tmp.name) / 'wiki.json'
        with patch.dict(os.environ, {'SB_WIKI_CONFIG': str(cfg)}):
            os.environ.pop('SB_ONTO_VAULT')
            for body in ('[]', '{"vaults":[{}]}', '{"vaults":[null]}', '{"vaults":[{"root":3}]}', '{'):
                cfg.write_text(body)
                self.assertEqual(self.run_cli('check'), 2, body)
            cfg.write_text(json.dumps({'vaults': [{'root': str(self.vault)}]}))
            self.assertEqual(self.run_cli('check'), 0)
        nowiki = Path(self.tmp.name) / 'nowiki'
        nowiki.mkdir()
        (nowiki / 'ontology.md').write_text(SCHEMA % 'draft')
        with patch.dict(os.environ, {'SB_ONTO_VAULT': str(nowiki)}):
            self.assertEqual(self.run_cli('check'), 2)

    # MEDIUM 10 — 빈 목록 허용, type: null 은 오류
    def test_empty_relation_list_ok_and_null_type_error(self):
        self.write('a', page('tool', 'uses: []\n'))
        self.write('b', '---\ntitle: t\ntype:\n---\n')
        r = sb_onto.check()
        errs = self.levels(r, 'ERROR')
        self.assertFalse([e for e in errs if e.startswith('a:')], errs)
        self.assertIn('b: type 이 텍스트 1개가 아님: None', errs)

    # LOW 11 — 관계 항목은 따옴표 문자열만
    def test_unquoted_relation_items_are_errors(self):
        self.write('t', page('tool'))
        self.write('p', page('pattern', 'uses:\n  - >-\n    [[t]]\n'))
        self.assertIn("p: uses: 따옴표 없는 링크 '[[t]]'", self.levels(sb_onto.check(), 'ERROR'))


class ConfirmationRegressionTest(OntoCase):
    """2026-11-29 Codex 확인 리뷰에서 새로 찾은 사례."""

    # 새 HIGH 1 — 볼트 안의 링크(밖을 가리킴)로 색인 경로를 잡으면 거부
    def test_index_symlink_inside_vault_pointing_outside_is_rejected(self):
        self.write('a', page('tool'))
        outside = Path(self.tmp.name) / 'outside.sqlite'
        link = self.vault / 'index.sqlite'
        link.symlink_to(outside)
        with patch.dict(os.environ, {'SB_ONTO_INDEX': str(link)}):
            with self.assertRaises(sb_onto.OntoError):
                sb_onto.build()
        self.assertTrue(link.is_symlink())
        self.assertEqual(sorted(p.name for p in self.vault.iterdir()), ['index.sqlite', 'ontology.md', 'wiki'])

    def test_index_path_that_is_a_symlink_outside_vault_is_rejected(self):
        self.write('a', page('tool'))
        real = Path(self.tmp.name) / 'real.sqlite'
        link = Path(self.tmp.name) / 'link.sqlite'
        link.symlink_to(real)
        with patch.dict(os.environ, {'SB_ONTO_INDEX': str(link)}):
            with self.assertRaises(sb_onto.OntoError):
                sb_onto.build()

    # 새 HIGH 2 — 표 중간 행이 깨지면 뒤 행이 조용히 빠지지 않고 실패
    def test_broken_middle_row_or_extra_cells_fail(self):
        for old, new in (('| `applied-in` |', '`applied-in` |'),
                         ('| tool | `used-by` |', '| tool | `used-by` | 여분 |'),
                         ('| 3 | `tool` | q | - |', '| 3 | `tool` | q |')):
            (self.vault / 'ontology.md').write_text((SCHEMA % 'draft').replace(old, new))
            with self.assertRaises(sb_onto.OntoError, msg=new):
                sb_onto.load_schema(self.vault)

    # 새 MEDIUM 3·4 — 펜스·주석·인라인 코드를 한 번에, 이스케이프·문단 경계 반영
    def test_body_link_scanner_contexts(self):
        cases = {
            '<!--\n```\n-->\n[[real1]]': ['real1'],
            '`inline\n~~~\n[[fake]]`\n[[real2]]': ['real2'],
            '\\` [[real3]] `code`': ['real3'],
            '`unmatched\n\n[[real4]] `other`': ['real4'],
            '%%\n[[숨김]]\n%%\n[[real5]]': ['real5'],
            '```\n<!--\n```\n[[real6]]': ['real6'],
        }
        for body, want in cases.items():
            self.assertEqual(sb_onto.body_links(body), want, body)

    # 새 LOW 5 — 텍스트가 아닌 키로 따옴표 검사를 우회하지 못함
    def test_non_text_frontmatter_key_is_error(self):
        self.write('b', page('tool'))
        self.write('p', page('pattern', 'uses:\n  - >-\n    [[b]]\n!!binary dXNlcw==: ["[[ignored]]"]\n'))
        r = sb_onto.check()
        self.assertTrue(any(e.startswith('p: frontmatter 키가 텍스트가 아님') for e in self.levels(r, 'ERROR')))
        self.assertEqual(r['edges'], 0)


if __name__ == '__main__':
    unittest.main()
