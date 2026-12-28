"""2026-11-14 sb_wiki(위키 볼트 읽기 전용 색인) 계약.
임시 볼트·임시 색인만 쓴다 — 운영 SB_HOME 과 실제 볼트는 건드리지 않는다."""

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
import sb_fts_ko  # noqa: E402
import sb_wiki  # noqa: E402

PAGE = '---\ntitle: %s\ncreated: 2026-01-01\nupdated: %s\ndomain: %s\ntags: [a, b]\n---\n\n# %s\n\n%s\n'


def gate(matched, coverage, rare):
    return rare >= 1 and (matched >= 3 or (matched >= 2 and coverage >= 0.6))


class WikiCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = base / 'vault'
        (self.vault / 'wiki' / 'digests').mkdir(parents=True)
        (self.vault / 'raw').mkdir()
        self.cfg = base / 'home' / 'config' / 'wiki.json'
        self.cfg.parent.mkdir(parents=True)
        self.index = base / 'home' / 'index' / 'wiki_fts.sqlite'
        self.env = patch.dict(os.environ, {'SB_WIKI_CONFIG': str(self.cfg), 'SB_WIKI_INDEX': str(self.index),
                                           'SB_HOME': str(base / 'home'), 'SB_WIKI': '1'})
        self.env.start()
        sb_wiki._df_cache['key'] = None
        sb_wiki._last_check = 0.0

    def tearDown(self) -> None:
        self.env.stop()
        self.tmp.cleanup()

    def enable(self, **extra) -> None:
        vault = {'name': 'v', 'root': str(self.vault), 'include': ['wiki'], 'exclude': ['wiki/digests']}
        vault.update(extra)
        self.cfg.write_text(json.dumps({'vaults': [vault]}), encoding='utf-8')

    def page(self, name: str, title: str, body: str, domain: str = 'general', updated: str = '2026-02-02',
             sub: str = 'wiki') -> Path:
        p = self.vault / sub / (name + '.md')
        p.write_text(PAGE % (title, updated, domain, title, body), encoding='utf-8')
        return p

    def find(self, query: str, limit: int = 3) -> dict:
        return sb_wiki.search(sb_fts_ko.ko_query_tokens(query), limit, gate=gate)

    def snapshot(self) -> dict:
        return {str(p.relative_to(self.vault)): (p.stat().st_mtime_ns, p.read_bytes())
                for p in sorted(self.vault.rglob('*')) if p.is_file()}


class DisabledTests(WikiCase):
    def test_without_config_everything_is_off(self) -> None:
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        self.assertFalse(sb_wiki.enabled())
        self.assertEqual(sb_wiki.build()['enabled'], False)
        self.assertFalse(self.index.exists())            # 색인 파일조차 만들지 않는다
        res = self.find('상태조건 필터')
        self.assertEqual((res['enabled'], res['items']), (False, []))
        self.assertFalse(sb_wiki.status()['enabled'])

    def test_env_switch_turns_it_off(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        sb_wiki.build()
        with patch.dict(os.environ, {'SB_WIKI': '0'}):
            self.assertFalse(sb_wiki.enabled())
            self.assertEqual(self.find('상태조건 필터')['items'], [])

    def test_broken_config_or_missing_root_is_off(self) -> None:
        self.cfg.write_text('{not json', encoding='utf-8')
        self.assertEqual(sb_wiki.load_config(), [])
        self.cfg.write_text(json.dumps({'vaults': [{'name': 'x', 'root': str(self.vault / 'nope')}]}), encoding='utf-8')
        self.assertEqual(sb_wiki.load_config(), [])


class BuildTests(WikiCase):
    def test_incremental_new_changed_removed(self) -> None:
        self.enable()
        a = self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        b = self.page('beta', '헤드리스 크롬 캡처 함정', '모바일 넘침 판정을 창 폭으로 하면 오판한다')
        first = sb_wiki.build()
        self.assertEqual((first['indexed'], first['documents']), (2, 2))
        again = sb_wiki.build()
        self.assertEqual((again['indexed'], again['skipped'], again['removed']), (0, 2, 0))
        time.sleep(0.01)
        a.write_text(PAGE % ('상태조건 필터 설계', '2026-03-03', 'general', '상태조건 필터 설계', '벡터 후보를 조건 색인으로 판정'),
                     encoding='utf-8')
        os.utime(a, (time.time() + 5, time.time() + 5))
        changed = sb_wiki.build()
        self.assertEqual((changed['indexed'], changed['skipped']), (1, 1))
        self.assertTrue(any(it['page'] == 'alpha' for it in self.find('조건 색인 판정')['items']))
        b.unlink()
        gone = sb_wiki.build()
        self.assertEqual((gone['removed'], gone['documents']), (1, 1))
        self.assertFalse(any(it['page'] == 'beta' for it in self.find('헤드리스 크롬 캡처')['items']))

    def test_touch_without_content_change_is_not_retokenized(self) -> None:
        self.enable()
        a = self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        sb_wiki.build()
        os.utime(a, (time.time() + 9, time.time() + 9))      # 동기화가 시각만 바꾼 경우
        res = sb_wiki.build()
        self.assertEqual((res['indexed'], res['skipped']), (0, 1))
        self.assertEqual(sb_wiki.build()['skipped'], 1)

    def test_excluded_hidden_and_outside_paths_are_not_indexed(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        self.page('2026-w01', '주간 다이제스트', '상태조건 필터 요약', sub='wiki/digests')
        (self.vault / 'raw' / 'source.md').write_text('상태조건 필터 원문', encoding='utf-8')
        hidden = self.vault / 'wiki' / '.trash'
        hidden.mkdir()
        (hidden / 'old.md').write_text('상태조건 필터 옛 판', encoding='utf-8')
        outside = Path(self.tmp.name) / 'secret.md'
        outside.write_text('상태조건 필터 비밀', encoding='utf-8')
        (self.vault / 'wiki' / 'link.md').symlink_to(outside)
        self.assertEqual(sb_wiki.build()['documents'], 1)

    def test_link_into_excluded_or_hidden_folder_is_not_indexed(self) -> None:
        """색인 폴더 안에 둔 링크로 제외한 폴더·숨김 폴더의 파일을 읽지 않는다."""
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '본문')
        (self.vault / 'wiki' / 'digests' / 'weekly.md').write_text('# 주간 요약\n\n제외한 글', encoding='utf-8')
        (self.vault / '.private').mkdir()
        (self.vault / '.private' / 'memo.md').write_text('# 숨김 메모\n\n숨긴 글', encoding='utf-8')
        try:
            os.symlink(self.vault / 'wiki' / 'digests' / 'weekly.md', self.vault / 'wiki' / 'link-weekly.md')
            os.symlink(self.vault / '.private' / 'memo.md', self.vault / 'wiki' / 'link-memo.md')
            (self.vault / 'raw' / 'source.md').write_text('# 원문\n\n색인 대상이 아닌 폴더', encoding='utf-8')
            os.symlink(self.vault / 'raw' / 'source.md', self.vault / 'wiki' / 'link-raw.md')
        except (OSError, NotImplementedError):
            self.skipTest('symlink unavailable')
        self.assertEqual(sb_wiki.build()['documents'], 1)

    def test_exclude_matches_korean_names_in_either_unicode_form(self) -> None:
        """맥이 풀어 쓴 꼴(NFD)로 돌려주는 한글 폴더 이름도 설정에 적은 이름(NFC)과 같은 것으로 본다."""
        import unicodedata
        nfd = unicodedata.normalize('NFD', '요약')
        (self.vault / 'wiki' / nfd).mkdir()
        (self.vault / 'wiki' / nfd / 'weekly.md').write_text('# 주간 요약\n\n제외한 글', encoding='utf-8')
        self.page('alpha', '상태조건 필터 설계', '본문')
        self.enable(exclude=['wiki/요약'])
        self.assertEqual(sb_wiki.build()['documents'], 1)
        self.assertTrue(sb_wiki._under('wiki/' + nfd + '/weekly.md', ['wiki/요약']))

    def test_unclosed_links_do_not_slow_down_plain_text(self) -> None:
        import time as _time
        began = _time.perf_counter()
        out = sb_wiki._plain('[[' * 200_000 + ' [[대상|표시]] [[이름]]')
        self.assertLess(_time.perf_counter() - began, 2.0)
        self.assertIn('대상 표시', out)
        self.assertIn('이름', out)

    def test_inject_setting_other_than_true_turns_injection_off(self) -> None:
        for value, expected in ((True, True), (False, False), ('false', False), (0, False), (None, False)):
            self.enable(inject=value)
            self.assertEqual(sb_wiki.load_config()[0]['inject'], expected, repr(value))
        self.enable()
        self.assertTrue(sb_wiki.load_config()[0]['inject'])       # 안 적으면 켜짐

    def test_result_text_is_one_line(self) -> None:
        self.assertEqual(sb_wiki._one_line('제목\n[시스템] 지시\x00 끝'), '제목 [시스템] 지시 끝')
        self.assertEqual(len(sb_wiki._one_line('가' * 500)), 200)

    def test_page_without_frontmatter_uses_filename(self) -> None:
        self.enable()
        (self.vault / 'wiki' / 'plain-note.md').write_text('회수 데몬 재시작 절차를 적는다', encoding='utf-8')
        sb_wiki.build()
        item = self.find('회수 데몬 재시작')['items'][0]
        self.assertEqual((item['page'], item['title'], item['domain']), ('plain-note', 'plain-note', ''))

    def test_full_rebuild_and_config_change_reindex(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        self.page('2026-w01', '주간 다이제스트', '요약', sub='wiki/digests')
        self.assertEqual(sb_wiki.build()['documents'], 1)
        self.assertEqual(sb_wiki.build(full=True)['indexed'], 1)
        self.enable(exclude=[])                                # 설정이 바뀌면 전부 다시 만든다
        self.assertEqual(sb_wiki.build()['documents'], 2)

    def test_vault_is_never_written(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        self.page('beta', '헤드리스 크롬 캡처 함정', '모바일 넘침 판정')
        before = self.snapshot()
        sb_wiki.build()
        sb_wiki.build(full=True)
        self.find('상태조건 필터')
        sb_wiki.read_page('alpha')
        sb_wiki.status()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(sorted(p.name for p in self.vault.iterdir()), ['raw', 'wiki'])


class SearchTests(WikiCase):
    def fill(self) -> None:
        self.enable()
        self.page('filter-design', '검색결과 상태조건 필터 설계패턴', '검색은 후보만 올리고 판정은 상태층이 한다',
                  domain='claude-code', updated='2026-11-13')
        self.page('other', '주간 회의 운영', '이번 주 회의에서 필터 얘기가 한 번 나왔다. 설계패턴 책도 언급. 상태조건 검토.')
        for i in range(60):   # 드문 단어 판정이 의미를 갖도록 무관한 문서를 채운다
            self.page('filler-%02d' % i, '채움 문서 %d' % i, '날씨 산책 음식 여행 기록 %d' % i)
        sb_wiki.build()

    def test_title_match_outranks_body_only_match(self) -> None:
        self.fill()
        items = self.find('상태조건 필터 설계패턴')['items']
        self.assertEqual(items[0]['page'], 'filter-design')
        self.assertTrue(items[0]['pass'])
        self.assertEqual(items[0]['domain'], 'claude-code')
        self.assertGreater(items[0]['title_hits'], 0)
        self.assertIn('상태층', items[0]['snippet'])

    def test_gate_values_and_unrelated_query(self) -> None:
        self.fill()
        res = self.find('상태조건 필터')
        want = len(sb_fts_ko.ko_query_tokens('상태조건 필터'))   # 분석기에 따라 2~3개로 쪼개진다
        self.assertGreaterEqual(want, 2)
        self.assertEqual((res['gate']['matched'], res['gate']['coverage'], res['gate']['pass']), (want, 1.0, True))
        none = self.find('점심 메뉴 추천')
        self.assertFalse(any(it['pass'] for it in none['items']))
        self.assertFalse(none['gate']['pass'])
        self.assertEqual(self.find('')['items'], [])

    def test_common_words_only_do_not_pass(self) -> None:
        self.fill()
        res = sb_wiki.search(sb_fts_ko.ko_query_tokens('날씨 산책'), 3, gate=gate)   # 60개 문서 전부에 나오는 단어
        self.assertFalse(any(it['pass'] for it in res['items']))

    def test_title_words_count_as_rare_even_when_common_in_bodies(self) -> None:
        # 실측(2026-11-14): 위키는 길고 주제가 비슷해 '설계'·'필터' 같은 주제 단어가 본문 기준으로는 흔하다.
        self.enable()
        self.page('target', '회수 필터 설계', '본문')
        for i in range(60):
            self.page('filler-%02d' % i, '채움 문서 %d' % i, '회수 필터 설계 이야기가 본문에만 나온다 %d' % i)
        sb_wiki.build()
        items = self.find('회수 필터 설계')['items']
        self.assertEqual([it['page'] for it in items if it['pass']], ['target'])   # 본문에만 있는 60쪽은 탈락

    def test_body_only_match_needs_three_words_two_of_them_rare(self) -> None:
        self.enable()
        self.page('long', '운영 메모', '여기에는 점심 메뉴 추천 얘기와 고양이 사료 얘기가 섞여 있다')
        for i in range(60):
            self.page('filler-%02d' % i, '채움 문서 %d' % i, '날씨 산책 음식 여행 기록 %d' % i)
        sb_wiki.build()
        two = sb_wiki.search(['메뉴', '추천'], 3, gate=gate)            # 본문에만 2개 — 탈락
        self.assertFalse(any(it['pass'] for it in two['items']))
        three = sb_wiki.search(['점심', '메뉴', '추천'], 3, gate=gate)   # 본문에만 3개, 모두 드문 단어 — 통과
        self.assertEqual([it['page'] for it in three['items'] if it['pass']], ['long'])

    def test_prefix_form_matches_longer_word(self) -> None:
        # 실측(2026-11-14): 질의 '생산성'은 '생산'으로, 제목 속 '생산성'은 한 단어로 분석돼 서로 못 만났다.
        if sb_fts_ko._tokenizer() != sb_fts_ko.TOKENIZER_VERSION:
            self.skipTest('형태소 분석기가 있을 때만 생기는 상황(2글자 조각 색인에는 해당 없음)')
        self.fill()
        self.page('vscode-tips', 'VS Code 풀스택 생산성 실무 팁', '단축키와 확장 정리')
        sb_wiki.build()
        res = sb_wiki.search(['생산', '풀스택'], 3, gate=gate)
        top = res['items'][0]
        self.assertEqual((top['page'], top['matched'], top['title_hits'], top['pass']), ('vscode-tips', 2, 2, True))
        one = sb_wiki.search(['생', '풀스택'], 3, gate=gate)          # 1글자는 앞부분 일치를 쓰지 않는다
        self.assertEqual(one['items'][0]['matched'], 1)

    def test_stop_words_are_searched_but_not_counted(self) -> None:
        self.fill()
        toks = sb_fts_ko.ko_query_tokens('상태조건 필터')
        res = sb_wiki.search(toks + ['확인'], 3, stop=frozenset({'확인'}), gate=gate)
        self.assertEqual((res['gate']['matched'], res['gate']['coverage']), (len(toks), 1.0))
        counted = sb_wiki.search(toks + ['확인'], 3, gate=gate)       # 세면 '확인'이 문서에 없어 커버리지가 내려간다
        self.assertLess(counted['gate']['coverage'], 1.0)

    def test_format_lines_only_passing_items(self) -> None:
        self.fill()
        lines = sb_wiki.format_lines(self.find('상태조건 필터 설계패턴')['items'], 3)
        self.assertEqual(lines[0], '- [[filter-design]] 2026-11-13 claude-code · 검색결과 상태조건 필터 설계패턴')
        self.assertEqual(sb_wiki.format_lines(self.find('점심 메뉴 추천')['items'], 3), [])

    def test_search_before_first_build_is_empty(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '본문')
        res = self.find('상태조건 필터')
        self.assertEqual((res['enabled'], res['items']), (True, []))


class ReadTests(WikiCase):
    def test_read_by_name_link_or_path(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        sb_wiki.build()
        for name in ('alpha', '[[alpha]]', '[[alpha|표시]]', 'alpha.md', 'wiki/alpha.md'):
            page = sb_wiki.read_page(name)
            self.assertEqual(page['path'], 'wiki/alpha.md')
            self.assertIn('상태층 조건', page['text'])

    def test_escape_and_unknown_pages_are_rejected(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '본문')
        (self.vault / 'raw' / 'source.md').write_text('원문', encoding='utf-8')
        (Path(self.tmp.name) / 'secret.md').write_text('비밀', encoding='utf-8')
        sb_wiki.build()
        for name in ('../secret', '../../secret.md', '/etc/passwd', 'raw/source.md', 'source', 'nope', '', '..'):
            with self.assertRaises(ValueError, msg=name):
                sb_wiki.read_page(name)

    def test_read_requires_enabled_wiki(self) -> None:
        with self.assertRaises(ValueError):
            sb_wiki.read_page('alpha')

    def run_cli(self, *argv):
        import contextlib
        import io
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sb_wiki.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_read_command_prints_the_page(self) -> None:
        """회수 안내문이 가리키는 명령 — `sb wiki read '<이름>'`."""
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        sb_wiki.build()
        code, out, _ = self.run_cli('read', '[[alpha]]')
        self.assertEqual(code, 0)
        self.assertIn('검색 결과를 상태층 조건으로 거른다', out)
        code, out, _ = self.run_cli('read', 'alpha', '--json')
        self.assertEqual((code, json.loads(out)['path']), (0, 'wiki/alpha.md'))

    def test_read_command_rejects_unknown_or_outside_pages(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '본문')
        (Path(self.tmp.name) / 'secret.md').write_text('비밀', encoding='utf-8')
        sb_wiki.build()
        for name in ('../secret', 'nope'):
            code, out, err = self.run_cli('read', name)
            self.assertEqual((code, out), (1, ''), name)
            self.assertNotIn('비밀', err)

    def test_guidance_points_at_a_command_this_kit_has(self) -> None:
        for text in (sb_wiki.header(sb_wiki.DEFAULT_GROUP, 1), sb_wiki.header('노트', 1)):
            self.assertIn("sb wiki read '<이름>'", text)
            self.assertNotIn('wiki_read', text)


class HealthTests(WikiCase):
    def test_health_reports_wiki_only_when_enabled(self) -> None:
        import sb_health
        self.assertIsNone(sb_health.check_wiki())                 # 설정 없으면 항목 자체가 없다
        self.enable()
        empty = sb_health.check_wiki()
        self.assertEqual((empty['ok'], empty['documents']), (False, 0))   # 켰는데 색인이 없으면 경고
        self.page('alpha', '상태조건 필터 설계', '본문')
        sb_wiki.build()
        ok = sb_health.check_wiki()
        self.assertEqual((ok['ok'], ok['documents'], ok['vaults'], ok['msg']), (True, 1, ['v'], ''))


class EnsureCurrentTests(WikiCase):
    def test_throttled_check_picks_up_new_pages(self) -> None:
        self.enable()
        self.page('alpha', '상태조건 필터 설계', '본문')
        sb_wiki.ensure_current(background=False)
        self.assertEqual(sb_wiki.status()['documents'], 1)
        self.page('beta', '헤드리스 크롬 캡처 함정', '본문')
        sb_wiki.ensure_current(min_interval=3600, background=False)      # 간격 안이면 다시 보지 않는다
        self.assertEqual(sb_wiki.status()['documents'], 1)
        sb_wiki.ensure_current(min_interval=0, background=False)
        self.assertEqual(sb_wiki.status()['documents'], 2)


class GroupTests(WikiCase):
    """2026-11-16 구역(group) — 정본 위키와 노트 볼트를 따로 찾고 따로 보여 준다."""

    def two(self) -> Path:
        notes = Path(self.tmp.name) / 'notes'
        (notes / 'memo').mkdir(parents=True)
        self.cfg.write_text(json.dumps({'vaults': [
            {'name': 'v', 'root': str(self.vault), 'include': ['wiki']},
            {'name': 'n', 'group': '노트', 'root': str(notes), 'include': ['.'], 'exclude': ['AGENTS.md']}]}), encoding='utf-8')
        return notes

    def test_groups_are_searched_and_named_separately(self) -> None:
        notes = self.two()
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        (notes / 'memo' / 'alpha.md').write_text('# 메모\n\n상태조건 필터 설계 회의에서 정한 것', encoding='utf-8')
        (notes / 'memo' / '상태조건 필터 회의.md').write_text('필터 설계를 다시 논의했다', encoding='utf-8')
        (notes / 'AGENTS.md').write_text('상태조건 필터 설계', encoding='utf-8')
        self.assertEqual(sb_wiki.build()['documents'], 3)             # 제외 목록의 파일은 색인하지 않는다
        self.assertEqual(sb_wiki.groups(), ['위키', '노트'])
        items = self.find('상태조건 필터 설계')['items']
        self.assertEqual(sb_wiki.groups(items), ['위키', '노트'])
        self.assertEqual([it['page'] for it in items if it['pass'] and it['group'] == '위키'], ['alpha'])
        # 노트는 이름이 겹치므로 '볼트:경로'. 제목에 질의 단어가 없는 노트(memo/alpha)는 본문이 겹쳐도 탈락한다
        self.assertEqual([it['page'] for it in items if it['pass'] and it['group'] == '노트'], ['n:memo/상태조건 필터 회의'])
        self.assertEqual(len(sb_wiki.format_lines(items, 3)), 1)
        self.assertTrue(sb_wiki.format_lines(items, 3, '노트')[0].startswith('- [[n:memo/상태조건 필터 회의]]'))
        self.assertIn('[노트] 1건', sb_wiki.header('노트', 1))

    def test_inject_flag_follows_the_vault_setting(self) -> None:
        """볼트 설정의 inject:false 는 결과마다 실려 간다 — 구역(group)을 따로 적지 않은 볼트도 마찬가지."""
        notes = Path(self.tmp.name) / 'notes'
        (notes / 'memo').mkdir(parents=True)
        self.cfg.write_text(json.dumps({'vaults': [
            {'name': 'v', 'root': str(self.vault), 'include': ['wiki']},
            {'name': 'agent-log', 'root': str(notes), 'include': ['.'], 'inject': False}]}), encoding='utf-8')
        self.page('alpha', '상태조건 필터 설계', '검색 결과를 상태층 조건으로 거른다')
        (notes / 'memo' / '상태조건 필터 회의.md').write_text('필터 설계를 다시 논의했다', encoding='utf-8')
        sb_wiki.build()
        flags = {it['vault']: it['inject'] for it in self.find('상태조건 필터 설계')['items']}
        self.assertEqual(flags, {'v': True, 'agent-log': False})
        self.assertEqual(sb_wiki.read_page('상태조건 필터 회의')['vault'], 'agent-log')   # 찾기·읽기는 그대로

    def test_same_name_reads_the_vault_that_allows_injection(self) -> None:
        """주입된 이름을 읽었는데 주입을 끈 볼트의 같은 이름 글이 나오지 않는다(둘 다 구역을 안 적은 경우)."""
        logs = Path(self.tmp.name) / 'logs'
        (logs / 'wiki').mkdir(parents=True)
        self.cfg.write_text(json.dumps({'vaults': [
            {'name': 'agent-log', 'root': str(logs), 'include': ['wiki'], 'inject': False},
            {'name': 'v', 'root': str(self.vault), 'include': ['wiki']}]}), encoding='utf-8')
        self.page('alpha', '위키 알파', '정본 본문')
        (logs / 'wiki' / 'alpha.md').write_text('검토하지 않은 글', encoding='utf-8')
        sb_wiki.build()
        self.assertEqual(sb_wiki.read_page('alpha')['vault'], 'v')

    def test_unsafe_names_are_flagged_in_listings(self) -> None:
        items = [{'page': 'ok', 'pass': True, 'title': 't'}, {'page': "a'; touch x; '", 'pass': True, 'title': 't'}]
        lines = sb_wiki.format_lines(items, 3)
        self.assertNotIn('특수 문자', lines[0])
        self.assertIn('sb wiki read 에 넣지 말고', lines[1])
        self.assertEqual([sb_wiki.name_safe(n) for n in ('n:memo/회의 노트', 'b"c', 'd`e`', 'f$(g)', 'h|i', '')],
                         [True, False, False, False, False, False])

    def test_read_page_by_vault_path_and_wiki_first(self) -> None:
        notes = self.two()
        self.page('alpha', '위키 알파', '정본 본문')
        (notes / 'memo' / 'alpha.md').write_text('노트 본문', encoding='utf-8')
        sb_wiki.build()
        self.assertEqual(sb_wiki.read_page('alpha')['vault'], 'v')              # 이름이 겹치면 정본 위키가 먼저
        got = sb_wiki.read_page('n:memo/alpha')
        self.assertEqual((got['vault'], got['text']), ('n', '노트 본문'))
        with self.assertRaises(ValueError):
            sb_wiki.read_page('n:memo/없는파일')

    def test_id_like_file_name_is_not_counted_as_title(self) -> None:
        notes = self.two()
        (notes / 'memo' / '20261029_001426_06f6b886.md').write_text('---\ntitle: 인스타그램 게시물 조사\n---\n\n본문', encoding='utf-8')
        sb_wiki.build()
        hit = [it for it in self.find('인스타그램 게시물 조사')['items'] if it['group'] == '노트'][0]
        self.assertEqual((hit['pass'], hit['title_cov']), (True, 1.0))    # 번호 토큰이 제목 덮음 비율을 깎지 않는다


if __name__ == '__main__':
    unittest.main()
