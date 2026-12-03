# -*- coding: utf-8 -*-
"""
画布局部比对 / 替换 回归测试（2026-12-02）

锁定的不变量：
1. 比对阶段纯读、零模型调用（不写任何业务表、不传视觉/融合配置、绕开 checkpoint）；
2. 按 page_id 精确定位 —— 同名画布只换指定那张，其余行一个字段都不动；
3. 任务级全局产物（requirement_summary / clarification_log / testcases_json /
   smoke_json / stage_confirmations）永远不清空；
4. extracted_json.pages 按 (page_no, page_name) 二元组精确替换；
5. 目标行只把 current_stage 归零，绝不写 needs_rerun（否则后续阶段聚合范围会被
   _selected_page_names() 错误收敛成「只有这几张」，全局摘要会少掉其余画布）。

用 SimpleTestCase + 假对象，不依赖数据库、不碰共享库。
"""
import json
import os
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.requirement_analysis import modao_workflow as mw


# ---------------------------------------------------------------------------
# 假对象：精确记录 save(update_fields=...) 到底更新了哪些字段
# ---------------------------------------------------------------------------
class _FakePage:
    def __init__(self, **kw):
        self.id = kw['id']
        self.page_no = kw['page_no']
        self.page_name = kw['page_name']
        self.text = kw.get('text', '旧原文')
        self.annotations = kw.get('annotations', '[]')
        self.screenshot = kw.get('screenshot', 'old.png')
        self.screenshot_segments = kw.get('screenshot_segments', '[]')
        self.page_summary = kw.get('page_summary', '旧结构化摘要')
        self.page_clarification = kw.get('page_clarification', '人工填的澄清结论')
        self.page_testpoints_json = kw.get('page_testpoints_json', '[{"t": 1}]')
        self.page_testcases_json = kw.get('page_testcases_json', '[{"c": 1}]')
        self.page_smoke_json = kw.get('page_smoke_json', '{}')
        self.page_ai_testcases_json = kw.get('page_ai_testcases_json', '[]')
        self.page_approved = kw.get('page_approved', False)
        self.parent_name = kw.get('parent_name', '')
        self.folder = kw.get('folder', '')
        self.selected = kw.get('selected', False)
        self.current_stage = kw.get('current_stage', 3)
        self.stage_status = kw.get('stage_status', 'done')
        self.rerun_stages = kw.get('rerun_stages', '[]')
        self.error_message = kw.get('error_message', '')
        self.recognition_note = kw.get('recognition_note', '旧备注')
        self.work_log = kw.get('work_log', '')
        self.saved_fields = None

    def save(self, update_fields=None):
        self.saved_fields = list(update_fields or [])

    def delete(self):
        # 供 delete_pages_for_proto 用：从所属管理器里移除自己
        mgr = getattr(self, '_manager', None)
        if mgr is not None and self in mgr._pages:
            mgr._pages.remove(self)
        self.deleted = True

    def snapshot(self):
        return {k: getattr(self, k) for k in (
            'text', 'annotations', 'screenshot', 'screenshot_segments',
            'page_summary', 'page_clarification', 'page_testpoints_json',
            'page_testcases_json', 'page_smoke_json', 'current_stage',
            'stage_status', 'rerun_stages', 'recognition_note')}


class _FakeQS:
    def __init__(self, items):
        self._items = list(items)

    def __iter__(self):
        return iter(self._items)

    def first(self):
        return self._items[0] if self._items else None


class _FakePages:
    def __init__(self, pages):
        self._pages = list(pages)
        for p in self._pages:
            p._manager = self

    def all(self):
        return self

    def __iter__(self):
        # 真实 QuerySet 可迭代，delete_pages_for_proto 统计存活画布名时会直接 for 它
        return iter(self._pages)

    def count(self):
        return len(self._pages)

    def order_by(self, *args):
        return sorted(self._pages, key=lambda p: p.page_no)

    def filter(self, **kw):
        result = self._pages
        if 'id' in kw:
            result = [p for p in result if p.id == kw['id']]
        if 'id__in' in kw:
            ids = set(kw['id__in'])
            result = [p for p in result if p.id in ids]
        return _FakeQS(result)

    def create(self, **kw):
        # 供 add_pages_for_proto 用：真实 ORM 是 proto.pages.create(**fields)
        kw.setdefault('id', max([getattr(p, 'id', 0) or 0 for p in self._pages] + [0]) + 1)
        new = _FakePage(**kw)
        new._manager = self
        self._pages.append(new)
        return new


class _FakeProto:
    def __init__(self, pages, extracted_json, **kw):
        self.id = 138
        self.pk = 138
        self.uuid = 'testuuid123456'
        self.url = 'https://modao.cc/proto/test/sharing?view_mode=read_only'
        self.source_type = 'modao'
        self.extracted_json = extracted_json
        self.work_log = '既有日志\n'
        self.requirement_summary = kw.get('requirement_summary', '全局摘要-旧')
        self.module_split = kw.get('module_split', '')
        self.dedup_audit_json = kw.get('dedup_audit_json', '[]')
        self.clarification_log = kw.get('clarification_log', '全局澄清-旧')
        self.pci_json = kw.get('pci_json', '')
        self.risks_json = kw.get('risks_json', '')
        self.testcases_json = kw.get('testcases_json', '全局用例-旧')
        self.smoke_json = kw.get('smoke_json', '全局冒烟-旧')
        self.final_testpoints_json = kw.get('final_testpoints_json', '')
        self.ai_testcases_json = kw.get('ai_testcases_json', '')
        self.merged_testcases_json = kw.get('merged_testcases_json', '')
        self.merged_smoke_json = kw.get('merged_smoke_json', '')
        self.excel_path = kw.get('excel_path', '')
        self.quality_report_json = kw.get('quality_report_json', '')
        self.stage_confirmations = '{"stage2_confirmed": true}'
        self.status = 'done'
        self.current_stage = 3
        self.pages = _FakePages(pages)
        self.saved_fields = None

    def save(self, update_fields=None):
        self.saved_fields = list(update_fields or [])


def _extracted(pages=None):
    return json.dumps({
        'urls': ['https://modao.cc/proto/test/sharing?view_mode=read_only'],
        'pages': pages if pages is not None else [
            {'page_no': 9, 'page_name': '教程说明', 'item_cid': 'CID-P9',
             'text': '旧P9', 'screenshot_sha256': 'a' * 64,
             'screenshot': 'old_p9.png', 'annotations': []},
            {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-P12',
             'text': '旧P12', 'screenshot_sha256': 'b' * 64,
             'screenshot': 'old_p12.png', 'annotations': []},
            {'page_no': 13, 'page_name': '器械识别页', 'item_cid': 'CID-P13',
             'text': '旧P13', 'screenshot_sha256': 'c' * 64,
             'screenshot': 'old_p13.png', 'annotations': []},
        ],
        'fused_requirements': [{'source_pages': ['教程说明'], 'requirement': '旧融合需求'}],
        'generation_meta': {'run_at': '2026-12-02 11:15:49'},
    }, ensure_ascii=False)


def _fake_new_pages():
    return [
        {'page_no': 9, 'page_name': '教程说明', 'item_cid': 'CID-P9',
         'text': '旧P9', 'dom_text': '旧P9', 'annotations': [],
         'screenshot': 'new_p9.png', 'screenshot_sha256': 'a' * 64},
        {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-P12',
         'text': '新P12内容', 'dom_text': '新P12内容', 'annotations': [{'n': '改了'}],
         'screenshot': 'new_p12.png', 'screenshot_sha256': 'd' * 64},
        {'page_no': 13, 'page_name': '器械识别页', 'item_cid': 'CID-P13',
         'text': '新P13内容', 'dom_text': '新P13内容', 'annotations': [],
         'screenshot': 'new_p13.png', 'screenshot_sha256': 'e' * 64},
    ]


class _FakeExtractor:
    init_kwargs = []
    sync_kwargs = []
    result = {'pages': [], 'warnings': []}

    def __init__(self, *args, **kwargs):
        _FakeExtractor.init_kwargs.append(kwargs)

    def extract_sync(self, **kwargs):
        _FakeExtractor.sync_kwargs.append(kwargs)
        return _FakeExtractor.result


def _make_proto():
    pages = [
        _FakePage(id=1, page_no=9, page_name='教程说明'),
        _FakePage(id=2, page_no=12, page_name='教程说明'),
        _FakePage(id=3, page_no=13, page_name='器械识别页'),
    ]
    return _FakeProto(pages, _extracted()), pages


# ---------------------------------------------------------------------------
# 纯函数：对齐与变化判定
# ---------------------------------------------------------------------------
class ComparePureFunctionTests(SimpleTestCase):
    def test_item_cid_wins_over_same_name_pages(self):
        """同名画布（P9/P12「教程说明」）靠 item_cid 精确定位，绝不按名字挑第一张。"""
        old = {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-P12'}
        new = [
            {'page_no': 9, 'page_name': '教程说明', 'item_cid': 'CID-P9'},
            {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-P12'},
        ]
        hit, by, cands = mw.cmp_match_new_page(old, new)
        self.assertEqual(by, 'item_cid')
        self.assertEqual(hit['page_no'], 12)
        self.assertEqual(cands, [])

    def test_ambiguous_when_same_name_and_cid_all_changed(self):
        """产品删了重建画布导致 cid 全变、页码也变、又有多张同名 → 必须交人工选，不能瞎猜。"""
        old = {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-OLD'}
        new = [
            {'page_no': 20, 'page_name': '教程说明', 'item_cid': 'CID-N1'},
            {'page_no': 21, 'page_name': '教程说明', 'item_cid': 'CID-N2'},
        ]
        hit, by, cands = mw.cmp_match_new_page(old, new)
        self.assertIsNone(hit)
        self.assertEqual(by, 'ambiguous')
        self.assertEqual(len(cands), 2)

    def test_cid_changed_but_page_no_stable_uses_page_no_name(self):
        """cid 全变但页码稳定的两张同名画布：「页码+名称」是可靠兜底，不误判为 ambiguous。"""
        old = {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-OLD'}
        new = [
            {'page_no': 9, 'page_name': '教程说明', 'item_cid': 'CID-N1'},
            {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-N2'},
        ]
        hit, by, _ = mw.cmp_match_new_page(old, new)
        self.assertEqual(by, 'page_no_name')
        self.assertEqual(hit['page_no'], 12)

    def test_page_no_name_fallback(self):
        old = {'page_no': 13, 'page_name': '器械识别页', 'item_cid': ''}
        new = [{'page_no': 13, 'page_name': '器械识别页', 'item_cid': 'X'}]
        hit, by, _ = mw.cmp_match_new_page(old, new)
        self.assertEqual(by, 'page_no_name')
        self.assertEqual(hit['page_no'], 13)

    def test_screenshot_sha_is_the_primary_judge(self):
        info = mw.cmp_change_info(
            {'text': '同', 'screenshot_sha256': 'a' * 64},
            {'text': '同', 'screenshot_sha256': 'b' * 64})
        self.assertTrue(info['changed'])
        self.assertEqual(info['basis'], 'screenshot_sha256')
        self.assertFalse(info['text_changed'])

    def test_text_only_change_does_not_trigger_replace(self):
        """截图哈希一致时，纯文本波动（OCR/视觉模型抖动）不能当作变化依据。"""
        info = mw.cmp_change_info(
            {'text': '旧文案', 'screenshot_sha256': 'a' * 64},
            {'text': '新文案', 'screenshot_sha256': 'a' * 64})
        self.assertFalse(info['changed'])
        self.assertTrue(info['text_changed'])
        self.assertEqual(info['basis'], 'screenshot_sha256')

    def test_missing_sha_falls_back_to_text_fingerprint(self):
        info = mw.cmp_change_info(
            {'text': '旧', 'screenshot_sha256': ''},
            {'text': '新', 'screenshot_sha256': ''})
        self.assertTrue(info['changed'])
        self.assertEqual(info['basis'], 'text_fallback')

    def test_path_prefixed_pseudo_sha_is_not_trusted(self):
        """_mark_duplicate_screenshots 在文件不可读时写 'path:' 伪摘要，不能当真实哈希。"""
        info = mw.cmp_change_info(
            {'text': '旧', 'screenshot_sha256': 'path:abc'},
            {'text': '新', 'screenshot_sha256': 'path:def'})
        self.assertIsNone(info['shot_changed'])
        self.assertEqual(info['basis'], 'text_fallback')

    def test_status_id_validation_blocks_path_traversal(self):
        self.assertTrue(mw._cmp_safe_id('a' * 12))
        self.assertFalse(mw._cmp_safe_id('../../etc/passwd'))
        self.assertFalse(mw._cmp_safe_id('ABCDEF123456'))


# ---------------------------------------------------------------------------
# 比对阶段：纯读 + 零模型调用 + 绕开 checkpoint
# ---------------------------------------------------------------------------
class CompareReadOnlyTests(SimpleTestCase):
    def setUp(self):
        _FakeExtractor.init_kwargs = []
        _FakeExtractor.sync_kwargs = []
        _FakeExtractor.result = {'pages': _fake_new_pages(), 'warnings': []}

    def test_compare_is_read_only_and_zero_model_calls(self):
        proto, pages = _make_proto()
        before_json = proto.extracted_json
        before_snaps = [p.snapshot() for p in pages]

        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mw, 'MEDIA_ROOT', tmp), \
             patch('apps.requirement_analysis.modao_extractor.ModaoExtractor', _FakeExtractor):
            payload = mw.compare_pages_for_proto(proto, [2, 3], 'abc123abc123')
            # ⑤ 结果落在 media 卷状态文件（不是数据库）——必须在临时目录销毁前读
            status = mw.read_compare_status(proto.uuid, 'abc123abc123')
            self.assertEqual(status['proto_id'], 138)
            self.assertEqual(len(status['new_pages']), 3)

        # ① 一行库都没写
        self.assertIsNone(proto.saved_fields)
        self.assertEqual(proto.extracted_json, before_json)
        for p, snap in zip(pages, before_snaps):
            self.assertIsNone(p.saved_fields)
            self.assertEqual(p.snapshot(), snap)

        # ② 零模型调用：不传视觉/OCR/融合配置
        self.assertEqual(len(_FakeExtractor.sync_kwargs), 1)
        kw = _FakeExtractor.sync_kwargs[0]
        self.assertIsNone(kw.get('vision_config'))
        self.assertIsNone(kw.get('ocr_vision_config'))
        self.assertIsNone(kw.get('fusion_config'))
        self.assertFalse(kw.get('dual_fusion'))
        self.assertNotIn('target_page_names', kw)

        # ③ 独立 run_id ⇒ 独立 shot_dir + 独立 checkpoint，天然绕开 done_cids 缓存
        self.assertTrue(_FakeExtractor.init_kwargs[0]['run_id'].endswith('__cmp_abc123abc123'))

        # ④ 只返回勾选的 2 张，且都判定为有变化
        self.assertEqual(payload['status'], 'done')
        self.assertTrue(payload['zero_model_calls'])
        self.assertEqual([i['page_id'] for i in payload['items']], [2, 3])
        self.assertTrue(all(i['changed'] for i in payload['items']))
        self.assertTrue(all(i['matched_by'] == 'item_cid' for i in payload['items']))

    def test_unchanged_page_is_reported_as_no_change(self):
        proto, _ = _make_proto()
        new = _fake_new_pages()
        # 让 P12 的截图哈希与旧基线一致 → 只有文本变了，不应判为有变化
        new[1]['screenshot_sha256'] = 'b' * 64
        _FakeExtractor.result = {'pages': new, 'warnings': []}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mw, 'MEDIA_ROOT', tmp), \
             patch('apps.requirement_analysis.modao_extractor.ModaoExtractor', _FakeExtractor):
            payload = mw.compare_pages_for_proto(proto, [2], 'def456def456')
        self.assertFalse(payload['items'][0]['changed'])
        self.assertTrue(payload['items'][0]['text_changed'])

    def test_spa_render_failure_marks_result_unreliable(self):
        """链接需登录时 SPA 不渲染、截图可能是空白页 → 必须标 unreliable，前端不自动勾选。"""
        proto, _ = _make_proto()
        _FakeExtractor.result = {
            'pages': _fake_new_pages(),
            'warnings': ['原型页面 SPA 未正常渲染（body 仅 0 字），可能需登录/密码或链接已失效'],
        }
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mw, 'MEDIA_ROOT', tmp), \
             patch('apps.requirement_analysis.modao_extractor.ModaoExtractor', _FakeExtractor):
            payload = mw.compare_pages_for_proto(proto, [2], 'aaaabbbbcccc')
        self.assertTrue(payload['unreliable'])
        self.assertTrue(any('SPA' in w for w in payload['warnings']))

    def test_short_read_is_flagged_with_page_counts(self):
        """新读取页数少于库中记录时，必须给出明确告警并带上页数，便于用户核对。"""
        proto, _ = _make_proto()
        _FakeExtractor.result = {'pages': _fake_new_pages()[:2], 'warnings': []}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mw, 'MEDIA_ROOT', tmp), \
             patch('apps.requirement_analysis.modao_extractor.ModaoExtractor', _FakeExtractor):
            payload = mw.compare_pages_for_proto(proto, [2], 'ddddeeeeffff')
        self.assertTrue(payload['unreliable'])
        self.assertEqual(payload['new_page_count'], 2)
        self.assertEqual(payload['db_page_count'], 3)
        self.assertTrue(any('少于库中已记录' in w for w in payload['warnings']))


# ---------------------------------------------------------------------------
# 替换阶段：按 id 精确替换，其余一切不动
# ---------------------------------------------------------------------------
class ApplyReplacementTests(SimpleTestCase):
    def _payload(self):
        return {
            'proto_id': 138,
            'items': [
                {'page_id': 2, 'page_no': 12, 'page_name': '教程说明',
                 'changed': True, 'basis': 'screenshot_sha256', 'new_page_no': 12},
                {'page_id': 3, 'page_no': 13, 'page_name': '器械识别页',
                 'changed': True, 'basis': 'screenshot_sha256', 'new_page_no': 13},
            ],
            'new_pages': _fake_new_pages(),
        }

    def test_only_selected_id_is_replaced_among_same_name_pages(self):
        """P9 / P12 都叫「教程说明」，只替换 id=2 的 P12，P9 与 P13 一个字段都不动。"""
        proto, pages = _make_proto()
        p9, p12, p13 = pages
        before_p9, before_p13 = p9.snapshot(), p13.snapshot()

        result = mw.apply_replacements_for_proto(proto, self._payload(), [2])

        self.assertEqual(result['updated'], 1)
        self.assertEqual(result['page_ids'], [2])
        self.assertEqual(p9.snapshot(), before_p9)
        self.assertEqual(p13.snapshot(), before_p13)
        self.assertIsNone(p9.saved_fields)
        self.assertIsNone(p13.saved_fields)
        # 目标行只覆盖原文/截图/阶段标记
        self.assertEqual(p12.text, '新P12内容')
        self.assertEqual(p12.screenshot, 'new_p12.png')
        self.assertEqual(p12.current_stage, 0)
        self.assertEqual(p12.stage_status, 'done')      # 绝不写 needs_rerun
        self.assertEqual(p12.rerun_stages, '[]')
        # 2026-12-03：本画布旧派生产物必须清空，否则重跑会直接复用旧内容
        self.assertIn('page_summary', p12.saved_fields)
        self.assertEqual(p12.page_summary, '')
        self.assertEqual(p12.page_clarification, '')
        self.assertEqual(p12.page_testpoints_json, '')
        self.assertEqual(p12.page_testcases_json, '')
        self.assertEqual(p12.page_smoke_json, '')
        self.assertEqual(p12.page_ai_testcases_json, '')

    def test_global_artifacts_are_never_cleared(self):
        proto, _ = _make_proto()
        before = (proto.requirement_summary, proto.clarification_log,
                  proto.testcases_json, proto.smoke_json,
                  proto.stage_confirmations, proto.status, proto.current_stage)

        mw.apply_replacements_for_proto(proto, self._payload(), [2, 3])

        after = (proto.requirement_summary, proto.clarification_log,
                 proto.testcases_json, proto.smoke_json,
                 proto.stage_confirmations, proto.status, proto.current_stage)
        self.assertEqual(after, before)
        # save 只更新 extracted_json + work_log，绝不整行 save() 覆盖全局产物
        self.assertEqual(proto.saved_fields, ['extracted_json', 'work_log'])

    def test_extracted_json_replaced_exactly_by_page_no_and_name(self):
        proto, _ = _make_proto()
        result = mw.apply_replacements_for_proto(proto, self._payload(), [2])
        data = json.loads(proto.extracted_json)
        pages = data['pages']
        self.assertEqual(len(pages), 3)
        by_key = {(p['page_no'], p['page_name']): p for p in pages}
        self.assertEqual(by_key[(9, '教程说明')]['text'], '旧P9')           # 同名 P9 原样
        self.assertEqual(by_key[(12, '教程说明')]['text'], '新P12内容')      # 只替换 P12
        self.assertEqual(by_key[(13, '器械识别页')]['text'], '旧P13')       # 未勾选 P13 原样
        # 2026-12-03：替换后旧融合需求必须摘掉，否则重跑结构化仍读旧需求（替换白做）。
        # ⚠️ source_pages 只有名字，P9 与 P12 同名「教程说明」→ 这条会被整条删除。
        self.assertEqual(data['fused_requirements'], [])
        self.assertEqual(result['purged_fused_dropped'], 1)
        self.assertEqual(data['generation_meta']['run_at'], '2026-12-02 11:15:49')


    def test_replace_subtracts_old_contributions_from_aggregates(self):
        """替换后任务级聚合里不该再有该画布的旧测试点/用例，其它画布的必须留。"""
        tp_old = {'id': 'TP-OLD', 'title': '旧点', 'module': 'M1'}
        tp_keep = {'id': 'TP-KEEP', 'title': '留点', 'module': 'M2'}
        case_old = {'title': '旧用例', 'module': 'M1'}
        case_keep = {'title': '留用例', 'module': 'M2'}
        pages = [
            _FakePage(id=2, page_no=12, page_name='教程说明',
                      page_testpoints_json=json.dumps([tp_old], ensure_ascii=False),
                      page_testcases_json=json.dumps([case_old], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_testpoints_json=json.dumps([tp_keep], ensure_ascii=False),
                      page_testcases_json=json.dumps([case_keep], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(),
                           final_testpoints_json=json.dumps([tp_old, tp_keep], ensure_ascii=False),
                           testcases_json=json.dumps([case_old, case_keep], ensure_ascii=False))

        result = mw.apply_replacements_for_proto(proto, self._payload(), [2])

        self.assertEqual([t['id'] for t in json.loads(proto.final_testpoints_json)], ['TP-KEEP'])
        self.assertEqual([c['title'] for c in json.loads(proto.testcases_json)], ['留用例'])
        self.assertEqual(result['purged_aggregate']['testpoints'], 1)
        self.assertEqual(result['purged_aggregate']['testcases'], 1)

    def test_replace_keeps_clarification_shared_with_other_page(self):
        """澄清：只由被替换画布提出的删掉；其它画布也提出过的保留。"""
        shared = {'location': '登录页/密码字段', 'issue': '密码规则是什么？'}
        only_replaced = {'location': '教程说明/播放按钮', 'issue': '播放失败怎么提示？'}
        pages = [
            _FakePage(id=2, page_no=12, page_name='教程说明',
                      page_clarification=json.dumps([shared, only_replaced], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_clarification=json.dumps([shared], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(), clarification_log=json.dumps(
            [shared, only_replaced], ensure_ascii=False))

        result = mw.apply_replacements_for_proto(proto, self._payload(), [2])

        self.assertEqual(result['purged_clarifications'], 1)
        self.assertEqual([x['issue'] for x in json.loads(proto.clarification_log)],
                         ['密码规则是什么？'])

    def test_replace_purges_summary_section_of_replaced_page(self):
        """需求摘要里被替换画布的段落要删（否则重跑结构化仍会看到旧摘要）。"""
        summary = ('# ===== 画布：器械识别页 =====\nname: 器械识别页\n\n'
                   '# ===== 画布：教程说明 =====\nname: 教程说明\n')
        pages = [
            _FakePage(id=2, page_no=12, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), requirement_summary=summary)

        result = mw.apply_replacements_for_proto(proto, self._payload(), [3])

        self.assertEqual(result['purged_summary_sections'], 1)
        self.assertEqual(proto.requirement_summary,
                         '# ===== 画布：教程说明 =====\nname: 教程说明')

    def test_unchanged_page_is_skipped_and_all_skipped_raises(self):
        proto, pages = _make_proto()
        payload = self._payload()
        payload['items'][0]['changed'] = False
        with self.assertRaises(ValueError) as ctx:
            mw.apply_replacements_for_proto(proto, payload, [2])
        self.assertIn('未检测到变化', str(ctx.exception))
        self.assertIsNone(pages[1].saved_fields)

    def test_ambiguous_mapping_is_applied(self):
        proto, pages = _make_proto()
        payload = self._payload()
        payload['items'][0]['matched_by'] = 'ambiguous'
        payload['items'][0]['new_page_no'] = None
        result = mw.apply_replacements_for_proto(proto, payload, [2], mapping={2: 12})
        self.assertEqual(result['updated'], 1)
        self.assertEqual(pages[1].text, '新P12内容')

    def test_page_not_belonging_to_compare_is_rejected(self):
        proto, _ = _make_proto()
        with self.assertRaises(ValueError):
            mw.apply_replacements_for_proto(proto, self._payload(), [999])


class CompareStatusFileTests(SimpleTestCase):
    def test_status_file_roundtrip_and_ttl_guard(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(mw, 'MEDIA_ROOT', tmp):
            cid = 'a1b2c3d4e5f6'
            mw.write_compare_status('uuid1', cid, {'proto_id': 1, 'status': 'done'})
            data = mw.read_compare_status('uuid1', cid)
            self.assertEqual(data['status'], 'done')
            self.assertIsNone(mw.read_compare_status('uuid1', 'bad/id'))
            self.assertIsNone(mw.read_compare_status('other-uuid', cid))

            path = mw.compare_status_path('uuid1', cid)
            old = os.path.getmtime(path)
            os.utime(path, (old - mw.COMPARE_STATUS_TTL - 10,
                            old - mw.COMPARE_STATUS_TTL - 10))
            self.assertIsNone(mw.read_compare_status('uuid1', cid))

    def test_prune_keeps_only_recent_files(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(mw, 'MEDIA_ROOT', tmp):
            for i in range(5):
                mw.write_compare_status('uuid1', f'{i:012x}', {'proto_id': 1})
            mw.prune_compare_status('uuid1', keep=2)
            d = os.path.join(tmp, 'modao', 'uuid1', mw.COMPARE_STATUS_DIR)
            self.assertEqual(len([f for f in os.listdir(d) if f.endswith('.json')]), 2)


# ---------------------------------------------------------------------------
# 替换身份键（2026-12-02 修复）：新原型改名/重排页码不能污染 extracted_json
# ---------------------------------------------------------------------------
class ApplyReplacementIdentityTests(SimpleTestCase):
    def _renamed_payload(self):
        """产品把 P12 改名成「新教程」并重排页码到 P9 —— 库里行仍叫 P12。"""
        return {
            'proto_id': 138,
            'items': [
                {'page_id': 2, 'page_no': 12, 'page_name': '教程说明',
                 'changed': True, 'basis': 'screenshot_sha256', 'new_page_no': 9},
            ],
            'new_pages': [
                {'page_no': 9, 'page_name': '新教程', 'item_cid': 'CID-BRAND-NEW',
                 'text': '新原型内容', 'annotations': [], 'screenshot': 'brand_new.png',
                 'screenshot_sha256': 'f' * 64},
            ],
        }

    def test_entry_identity_keeps_old_page_no_and_name(self):
        """extracted_json 条目身份必须跟着库里旧行走，不能写成新原型页码/名字。"""
        proto, _ = _make_proto()
        mw.apply_replacements_for_proto(proto, self._renamed_payload(), [2])
        data = json.loads(proto.extracted_json)
        self.assertEqual(len(data['pages']), 3)
        keys = [(p['page_no'], p['page_name']) for p in data['pages']]
        self.assertIn((12, '教程说明'), keys)
        self.assertNotIn((9, '新教程'), keys)
        # 内容确实更新了
        hit = next(p for p in data['pages'] if (p['page_no'], p['page_name']) == (12, '教程说明'))
        self.assertEqual(hit['text'], '新原型内容')
        self.assertEqual(hit['screenshot'], 'brand_new.png')

    def test_entry_keeps_old_item_cid_anchor(self):
        """item_cid 是下次比对的锚点，不能被新页的 cid 静默覆盖（会造成误对齐）。"""
        proto, _ = _make_proto()
        mw.apply_replacements_for_proto(proto, self._renamed_payload(), [2])
        data = json.loads(proto.extracted_json)
        hit = next(p for p in data['pages'] if p['page_no'] == 12)
        self.assertEqual(hit['item_cid'], 'CID-P12')

    def test_no_duplicate_entries_after_rename(self):
        """旧实现整条覆盖会产生同名重复条目，修复后每个身份键只出现一次。"""
        proto, _ = _make_proto()
        mw.apply_replacements_for_proto(proto, self._renamed_payload(), [2])
        data = json.loads(proto.extracted_json)
        keys = [(p['page_no'], p['page_name']) for p in data['pages']]
        self.assertEqual(len(keys), len(set(keys)))


# ---------------------------------------------------------------------------
# 删除画布（2026-12-02）：按 id 精确删、同步清洗读取产物、全局产物不动
# ---------------------------------------------------------------------------
class DeletePagesTests(SimpleTestCase):
    def test_purge_uses_page_no_name_not_just_name(self):
        """P9 / P12 同名，删 P12 时 P9 的条目必须保留。"""
        data = {
            'pages': [
                {'page_no': 9, 'page_name': '教程说明', 'item_cid': 'CID-P9'},
                {'page_no': 12, 'page_name': '教程说明', 'item_cid': 'CID-P12'},
                {'page_no': 13, 'page_name': '器械识别页', 'item_cid': 'CID-P13'},
            ]
        }
        kept, purged = mw.purge_pages_from_extracted_json(data, [(12, '教程说明')])
        self.assertEqual(purged, 1)
        self.assertEqual([(p['page_no'], p['page_name']) for p in kept],
                         [(9, '教程说明'), (13, '器械识别页')])

    def test_delete_only_specified_id_among_same_name_pages(self):
        """只删 id=2 的 P12，同名的 P9(id=1) 与 P13(id=3) 一个字段都不动。"""
        proto, pages = _make_proto()
        p9, p12, p13 = pages
        before_p9, before_p13 = p9.snapshot(), p13.snapshot()

        result = mw.delete_pages_for_proto(proto, [2])

        self.assertEqual(result['deleted'], 1)
        self.assertEqual(result['page_ids'], [2])
        self.assertTrue(getattr(p12, 'deleted', False))
        self.assertFalse(getattr(p9, 'deleted', False))
        self.assertFalse(getattr(p13, 'deleted', False))
        self.assertEqual(p9.snapshot(), before_p9)
        self.assertEqual(p13.snapshot(), before_p13)
        self.assertIsNone(p9.saved_fields)
        self.assertIsNone(p13.saved_fields)
        self.assertEqual(proto.pages.count(), 2)

    def test_delete_purges_extracted_json_entry(self):
        proto, _ = _make_proto()
        result = mw.delete_pages_for_proto(proto, [2])
        data = json.loads(proto.extracted_json)
        self.assertEqual(result['purged_entries'], 1)
        self.assertEqual([(p['page_no'], p['page_name']) for p in data['pages']],
                         [(9, '教程说明'), (13, '器械识别页')])
        # 删的是 P12「教程说明」，但同名的 P9 还活着 → 按名字摘会把 P9 的需求误删，
        # 所以这条融合需求必须原样保留（护栏见 purge_fused_requirements_for_pages）。
        self.assertEqual(data['fused_requirements'],
                         [{'source_pages': ['教程说明'], 'requirement': '旧融合需求'}])
        self.assertEqual(result['purged_fused_dropped'], 0)
        self.assertEqual(data['generation_meta']['last_page_delete_fused']['gone_names'], [])
        self.assertEqual(data['generation_meta']['run_at'], '2026-12-02 11:15:49')
        self.assertTrue(data['urls'])

    def test_delete_purges_fused_requirements_of_deleted_page(self):
        """「删除画布」= 该画布需求彻底消失：fused 里由它支撑的条目必须清掉。

        否则阶段1 结构化走「本画布无来源条目 → 退回全模块条目」的兜底路径时，
        已删画布的需求会被重新喂进 prompt。
        """
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        fused = [
            {'source_pages': ['器械识别页'], 'requirement': '器械识别需求'},
            {'source_pages': ['教程说明', '器械识别页'], 'requirement': '跨页需求'},
            {'source_pages': ['教程说明'], 'requirement': '教程需求'},
            {'requirement': '无来源的模型建议'},
        ]
        proto = _FakeProto(pages, json.dumps({
            'urls': ['u'], 'pages': [], 'fused_requirements': fused,
            'generation_meta': {},
        }, ensure_ascii=False))

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_fused_dropped'], 1)
        self.assertEqual(result['purged_fused_stripped'], 1)
        left = json.loads(proto.extracted_json)['fused_requirements']
        self.assertEqual(left, [
            {'source_pages': ['教程说明'], 'requirement': '跨页需求'},
            {'source_pages': ['教程说明'], 'requirement': '教程需求'},
            {'requirement': '无来源的模型建议'},
        ])
        self.assertIn('清理结构化需求 1 条', proto.work_log)
        self.assertIn('结构化需求 1 条', result['detail'])

    def test_purge_fused_helper_keeps_unattributed_and_partial(self):
        data = {'fused_requirements': [
            {'source_pages': [], 'requirement': '空来源'},
            {'source_pages': ['A', 'B'], 'requirement': '跨页'},
            {'source_pages': ['B'], 'requirement': '仅B'},
        ]}
        kept, stripped, dropped = mw.purge_fused_requirements_for_pages(data, ['B'])
        self.assertEqual((stripped, dropped), (1, 1))
        self.assertEqual(kept, [
            {'source_pages': [], 'requirement': '空来源'},
            {'source_pages': ['A'], 'requirement': '跨页'},
        ])
        # 不传 gone_names 时原样返回，调用点可无条件调用
        same, s2, d2 = mw.purge_fused_requirements_for_pages(data, [])
        self.assertEqual((s2, d2), (0, 0))
        self.assertEqual(same, data['fused_requirements'])

    # ---------- A 层：能精确归属到画布的聚合痕迹要清掉（2026-12-03） ----------
    def test_delete_purges_requirement_summary_section(self):
        """requirement_summary 是按 `# ===== 画布：<name> =====` 拼的，删画布要删整段。

        同时覆盖 legacy 段头 `画布：第13页 <name>`（只有名字没有 page_no 时按名字归一）。
        """
        summary = ('# ===== 画布：教程说明 =====\nname: 教程说明\nfeatures:\n  - 播放\n\n'
                   '# ===== 画布：器械识别页 =====\nname: 器械识别页\nfeatures:\n  - 识别\n\n'
                   '# ===== 画布：第13页 器械识别页 =====\nname: 旧格式遗留段\n')
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), requirement_summary=summary)

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_summary_sections'], 2)
        self.assertEqual(proto.requirement_summary,
                         '# ===== 画布：教程说明 =====\nname: 教程说明\nfeatures:\n  - 播放')
        self.assertIn('requirement_summary', proto.saved_fields)

    def test_delete_keeps_summary_when_same_name_page_survives(self):
        """同名画布还有存活 → 不能按名字删段（段头只有名字，无法区分是哪一张）。"""
        summary = '# ===== 画布：教程说明 =====\nname: 教程说明\n'
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=2, page_no=12, page_name='教程说明'),
        ]
        proto = _FakeProto(pages, _extracted(), requirement_summary=summary)

        result = mw.delete_pages_for_proto(proto, [2])

        self.assertEqual(result['purged_summary_sections'], 0)
        self.assertEqual(proto.requirement_summary, summary)
        self.assertEqual(proto.saved_fields, ['extracted_json', 'work_log'])

    def test_delete_purges_module_split_sub_pages(self):
        """module_split(YAML) 的 sub_pages 是画布名清单，删画布要摘掉对应名字。"""
        import yaml
        split = ('modules:\n'
                 '- name: 器械模块\n'
                 '  sub_pages:\n'
                 '  - 教程说明\n'
                 '  - 器械识别页\n'
                 '  entry_path: 首页\n')
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), module_split=split)

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_module_sub_pages'], 1)
        parsed = yaml.safe_load(proto.module_split)
        self.assertEqual(parsed['modules'][0]['sub_pages'], ['教程说明'])
        self.assertEqual(parsed['modules'][0]['entry_path'], '首页')
        self.assertIn('module_split', proto.saved_fields)

    def test_delete_purges_dedup_audit_page_entries(self):
        """只有「仅画布模式」的审计条目带 page，模块级条目必须原样保留。"""
        audit = json.dumps([
            {'stage': 'pre_merge', 'module': '器械模块', 'removed': 1},
            {'stage': 'pre_merge', 'page': '器械识别页', 'removed': 2},
            {'stage': 'pre_merge', 'page': '教程说明', 'removed': 3},
        ], ensure_ascii=False)
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), dedup_audit_json=audit)

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_dedup_audit'], 1)
        left = json.loads(proto.dedup_audit_json)
        self.assertEqual([x.get('page') for x in left], [None, '教程说明'])
        self.assertIn('dedup_audit_json', proto.saved_fields)

    # ---------- B 层：任务级聚合按「扣除该画布贡献」处理，不整份清空 ----------
    def test_delete_subtracts_task_level_cases_not_wipe(self):
        """testcases_json 是各画布 page_testcases_json 的拼接视图：只扣被删画布那几条。"""
        case_a = {'title': '识别器械', 'module': '器械模块'}
        case_b = {'title': '播放教程', 'module': '教程模块'}
        manual = {'title': '人工补的', 'module': '教程模块', '_manual': True}
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明',
                      page_testcases_json=json.dumps([case_b], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_testcases_json=json.dumps([case_a], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(), testcases_json=json.dumps(
            [case_b, case_a, manual], ensure_ascii=False))

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual([c['title'] for c in json.loads(proto.testcases_json)],
                         ['播放教程', '人工补的'])
        self.assertEqual(result['purged_aggregate']['testcases'], 1)
        self.assertIn('testcases_json', proto.saved_fields)

    def test_delete_subtracts_same_title_once(self):
        """两张画布产出同名同模块用例时，只扣掉被删画布那一份（多重集，不是全删同名）。"""
        case = {'title': '同名用例', 'module': 'M1'}
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明',
                      page_testcases_json=json.dumps([case], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_testcases_json=json.dumps([case], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(), testcases_json=json.dumps(
            [case, case], ensure_ascii=False))

        mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(len(json.loads(proto.testcases_json)), 1)

    def test_delete_subtracts_final_testpoints_by_id(self):
        tp_a = {'id': 'TP-1', 'title': 'A 点', 'module': 'M1'}
        tp_b = {'id': 'TP-2', 'title': 'B 点', 'module': 'M1'}
        tp_manual = {'id': 'TP-9', 'title': '人工加的', 'module': 'M1'}
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明',
                      page_testpoints_json=json.dumps([tp_b], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_testpoints_json=json.dumps([tp_a], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(), final_testpoints_json=json.dumps(
            [tp_a, tp_b, tp_manual], ensure_ascii=False))

        mw.delete_pages_for_proto(proto, [3])

        self.assertEqual([t['id'] for t in json.loads(proto.final_testpoints_json)],
                         ['TP-2', 'TP-9'])

    def test_delete_clears_smoke_and_stale_excel(self):
        smoke_a = {'id': 'S-1', 'title': 'A 冒烟', 'module': 'M1'}
        smoke_b = {'id': 'S-2', 'title': 'B 冒烟', 'module': 'M2'}
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明',
                      page_smoke_json=json.dumps({'smoke_testcases': [smoke_b]}, ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页', page_approved=True,
                      page_smoke_json=json.dumps({'smoke_testcases': [smoke_a]}, ensure_ascii=False)),
        ]
        proto = _FakeProto(
            pages, _extracted(),
            smoke_json=json.dumps({'smoke_overview': '总览',
                                   'smoke_testcases': [smoke_a, smoke_b]}, ensure_ascii=False),
            merged_smoke_json=json.dumps({'smoke_testcases': [smoke_a]}, ensure_ascii=False),
            excel_path='media/excel/x.xlsx',
            quality_report_json='{"overall_result": "PASS"}')

        mw.delete_pages_for_proto(proto, [3])

        smoke = json.loads(proto.smoke_json)
        self.assertEqual([s['id'] for s in smoke['smoke_testcases']], ['S-2'])
        self.assertEqual(smoke['smoke_overview'], '总览')
        # 已采纳汇总里只剩被删画布的冒烟 → 整份置空
        self.assertEqual(proto.merged_smoke_json, '')
        # Excel / 质量报告是旧用例算出来的，必须一起失效
        self.assertEqual(proto.excel_path, '')
        self.assertEqual(proto.quality_report_json, '')

    def test_delete_subtracts_only_approved_pages_from_merged(self):
        """merged_* 只由已采纳画布构成：删未采纳画布不动它，删已采纳画布只扣它那条。"""
        case_a = {'title': 'A 用例', 'module': 'M1'}
        case_b = {'title': 'B 用例', 'module': 'M2'}
        manual = {'title': '人工补充', 'module': 'M2', '_manual': True}

        def _build():
            pages = [
                _FakePage(id=1, page_no=9, page_name='教程说明', page_approved=True,
                          page_testcases_json=json.dumps([case_b], ensure_ascii=False)),
                _FakePage(id=3, page_no=13, page_name='器械识别页', page_approved=False,
                          page_testcases_json=json.dumps([case_a], ensure_ascii=False)),
            ]
            return _FakeProto(pages, _extracted(), merged_testcases_json=json.dumps(
                [case_b, manual], ensure_ascii=False))

        proto = _build()
        mw.delete_pages_for_proto(proto, [3])          # 未采纳画布 → merged 不变
        self.assertEqual(json.loads(proto.merged_testcases_json), [case_b, manual])

        proto = _build()
        mw.delete_pages_for_proto(proto, [1])          # 已采纳画布 → 只扣它那条
        self.assertEqual(json.loads(proto.merged_testcases_json), [manual])

    # ---------- 提示词输入清污：澄清 / PCI / 风险 ----------
    def test_delete_purges_clarifications_only_from_deleted_page(self):
        """clarification_log 是各画布澄清的去重并集：
        只由被删画布提出的删掉，同时被存活画布提出的必须留，人工新增的也留。
        """
        shared = {'location': '登录页/密码字段', 'issue': '密码规则是什么？'}
        only_deleted = {'location': '器械识别页/权限弹窗', 'issue': '未授权如何提示？'}
        human = {'location': '任务级人工补充', 'issue': '需要埋点吗？'}
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明',
                      page_clarification=json.dumps([shared], ensure_ascii=False)),
            _FakePage(id=3, page_no=13, page_name='器械识别页',
                      page_clarification=json.dumps([shared, only_deleted], ensure_ascii=False)),
        ]
        proto = _FakeProto(pages, _extracted(), clarification_log=json.dumps(
            [shared, only_deleted, human], ensure_ascii=False))

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_clarifications'], 1)
        self.assertEqual([x['issue'] for x in json.loads(proto.clarification_log)],
                         ['密码规则是什么？', '需要埋点吗？'])

    def test_delete_drops_pci_and_risk_of_emptied_module(self):
        """模块已无任何存活画布 → module_split 里删该模块，pci/risks 对应条目一并删，
        否则全局用例生成仍会把它的待确认问题/风险结论注入 prompt。
        """
        import yaml
        split = ('modules:\n'
                 '- name: 器械模块\n'
                 '  sub_pages:\n'
                 '  - 器械识别页\n'
                 '- name: 教程模块\n'
                 '  sub_pages:\n'
                 '  - 教程说明\n')
        pci = json.dumps([
            {'module': '器械模块', 'data': {'pci_list': [{'id': 'P1'}]}},
            {'module': '教程模块', 'data': {'pci_list': [{'id': 'P2'}]}},
        ], ensure_ascii=False)
        risks = json.dumps([
            {'module': '器械模块', 'data': {'risk_points': [{'id': 'R1'}]}},
            {'module': '教程模块', 'data': {'risk_points': [{'id': 'R2'}]}},
        ], ensure_ascii=False)
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), module_split=split,
                           pci_json=pci, risks_json=risks)

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_empty_modules'], ['器械模块'])
        modules = yaml.safe_load(proto.module_split)['modules']
        self.assertEqual([m['name'] for m in modules], ['教程模块'])
        self.assertEqual([x['module'] for x in json.loads(proto.pci_json)], ['教程模块'])
        self.assertEqual([x['module'] for x in json.loads(proto.risks_json)], ['教程模块'])
        self.assertEqual(result['purged_pci'], 1)
        self.assertEqual(result['purged_risks'], 1)

    def test_delete_keeps_module_when_page_survives_in_it(self):
        """同模块还有存活画布 → 模块、pci、风险都不能删（只摘掉被删画布名）。"""
        import yaml
        split = ('modules:\n'
                 '- name: 器械模块\n'
                 '  sub_pages:\n'
                 '  - 教程说明\n'
                 '  - 器械识别页\n')
        pci = json.dumps([{'module': '器械模块', 'data': {'pci_list': [{'id': 'P1'}]}}],
                         ensure_ascii=False)
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), module_split=split, pci_json=pci)

        result = mw.delete_pages_for_proto(proto, [3])

        self.assertEqual(result['purged_empty_modules'], [])
        modules = yaml.safe_load(proto.module_split)['modules']
        self.assertEqual(modules[0]['sub_pages'], ['教程说明'])
        self.assertEqual([x['module'] for x in json.loads(proto.pci_json)], ['器械模块'])

    def test_delete_never_touches_global_artifacts(self):
        proto, _ = _make_proto()
        before = (proto.requirement_summary, proto.clarification_log,
                  proto.testcases_json, proto.smoke_json,
                  proto.stage_confirmations, proto.status, proto.current_stage)
        mw.delete_pages_for_proto(proto, [2, 3])
        after = (proto.requirement_summary, proto.clarification_log,
                 proto.testcases_json, proto.smoke_json,
                 proto.stage_confirmations, proto.status, proto.current_stage)
        self.assertEqual(after, before)
        # 只写 extracted_json + work_log，绝不整行 save() 覆盖全局产物
        self.assertEqual(proto.saved_fields, ['extracted_json', 'work_log'])
        self.assertIn('同步清理', proto.work_log)

    def test_delete_rejects_empty_or_foreign_ids(self):
        proto, _ = _make_proto()
        with self.assertRaises(ValueError):
            mw.delete_pages_for_proto(proto, [])
        with self.assertRaises(ValueError):
            mw.delete_pages_for_proto(proto, [999])
        with self.assertRaises(ValueError):
            mw.delete_pages_for_proto(proto, ['not-an-int'])

    def test_delete_multiple_pages_and_labels(self):
        proto, _ = _make_proto()
        result = mw.delete_pages_for_proto(proto, [2, 3])
        self.assertEqual(result['deleted'], 2)
        self.assertEqual(result['purged_entries'], 2)
        self.assertEqual(result['labels'], ['P12 教程说明', 'P13 器械识别页'])
        self.assertEqual(json.loads(proto.extracted_json)['pages'][0]['page_name'], '教程说明')


# ---------------------------------------------------------------------------
# 第三类差异：原型新增画布（2026-12-03）
# 比对三类差异 = 内容变化（替换） / 原型中已不存在（删除） / 原型新增（新增）。
# 新增只在用户勾选后建行，且必须对**全部**库行判重（比对可只勾部分画布）。
# ---------------------------------------------------------------------------
def _add_payload():
    return {'new_pages': [
        {'page_no': 20, 'page_name': '新增页', 'text': '新文本', 'annotations': [],
         'screenshot': 'new20.png', 'screenshot_segments': [],
         'folder': '设置', 'parent_name': '设置'},
    ]}


class AddPageTests(SimpleTestCase):
    def test_compute_additions_skips_existing_name(self):
        rows = [_FakePage(id=1, page_no=9, page_name='教程说明')]
        new_pages = [
            {'page_no': 20, 'page_name': '教程说明', 'text': 'x'},    # 同名 → 不算新增
            {'page_no': 9, 'page_name': '教程说明', 'text': 'x'},     # 同号同名 → 不算
            {'page_no': 21, 'page_name': '全新页', 'text': 'abc'},    # 真新增
        ]
        adds = mw.compute_new_page_additions(rows, new_pages)
        self.assertEqual([a['page_no'] for a in adds], [21])
        self.assertEqual(adds[0]['text_len'], 3)

    def test_add_pages_creates_row_and_extracted_entry(self):
        proto = _FakeProto([_FakePage(id=1, page_no=9, page_name='教程说明')], _extracted())

        res = mw.add_pages_for_proto(proto, _add_payload(), [20])

        self.assertEqual([c['page_no'] for c in res['created']], [20])
        created = proto.pages.all()._pages[-1]
        self.assertEqual(created.page_name, '新增页')
        self.assertEqual(created.text, '新文本')
        self.assertTrue(created.selected)          # 用户主动勾选新增 → 默认纳入
        self.assertEqual(created.current_stage, 0)  # 还没有任何产物
        self.assertEqual(created.stage_status, 'done')
        data = json.loads(proto.extracted_json)
        self.assertEqual([p['page_no'] for p in data['pages']], [9, 12, 13, 20])
        self.assertEqual(data['generation_meta']['last_compare_add_pages'], ['P20 新增页'])
        self.assertEqual(proto.saved_fields, ['extracted_json', 'work_log'])

    def test_add_pages_skips_existing_name(self):
        proto = _FakeProto([_FakePage(id=1, page_no=9, page_name='新增页')], _extracted())

        res = mw.add_pages_for_proto(proto, _add_payload(), [20])

        self.assertEqual(res['created'], [])
        self.assertTrue(res['skipped'])
        self.assertEqual(proto.pages.count(), 1)


# ---------------------------------------------------------------------------
# 内容相似度匹配 → 疑似改名（2026-12-03）
# 只按名字/页码判把「改名」拆成「删除旧 + 新增新」，旧画布产物会全丢；
# 这里用「截图 sha 相同」或「文本 3-gram Jaccard ≥ 阈值」兜底。
# ---------------------------------------------------------------------------
class ContentMatchTests(SimpleTestCase):
    def test_text_similarity_basic(self):
        self.assertGreaterEqual(mw.text_similarity('登录页 用户名 密码 按钮',
                                                   '登录页用户名密码按钮'), 0.99)
        self.assertLess(mw.text_similarity('登录页 用户名', '器械识别 识别失败 重试'), 0.2)
        self.assertEqual(mw.text_similarity('', 'abc'), 0.0)

    def test_match_by_content_finds_renamed_page(self):
        old = {'page_no': 3, 'page_name': '旧名字', 'text': '用户中心 我的订单 我的钱包 设置入口'}
        new_pages = [
            {'page_no': 1, 'page_name': '首页', 'text': '首页 轮播 推荐 搜索'},
            {'page_no': 2, 'page_name': '新名字', 'text': '用户中心 我的订单 我的钱包 设置入口'},
        ]
        np_, matched_by, _cands, sim = mw.cmp_match_by_content(old, new_pages)
        self.assertEqual(matched_by, 'content')
        self.assertEqual(np_['page_name'], '新名字')
        self.assertGreaterEqual(sim, 0.99)

    def test_match_by_content_uses_screenshot_sha(self):
        old = {'page_no': 1, 'page_name': 'A', 'text': 'xxx', 'screenshot_sha256': 'a' * 64}
        new_pages = [{'page_no': 2, 'page_name': 'B', 'text': '完全不同的文字',
                      'screenshot_sha256': 'a' * 64}]
        np_, matched_by, _c, sim = mw.cmp_match_by_content(old, new_pages)
        self.assertEqual(matched_by, 'content')
        self.assertEqual(sim, 1.0)

    def test_match_by_content_none_when_low_similarity_or_used(self):
        old = {'page_no': 1, 'page_name': 'A', 'text': '完全不同 内容 完全'}
        new_pages = [{'page_no': 2, 'page_name': 'B', 'text': '另一些 文本 内容'}]
        self.assertEqual(mw.cmp_match_by_content(old, new_pages)[1], 'none')
        # 已被别的行认领的新页不能再被抢
        same = [{'page_no': 2, 'page_name': 'B', 'text': '同一份 文本 内容'}]
        old2 = {'page_no': 1, 'page_name': 'A', 'text': '同一份 文本 内容'}
        self.assertEqual(mw.cmp_match_by_content(old2, same, used_nos={2})[1], 'none')

    def test_match_by_content_ambiguous_returns_candidates(self):
        old = {'page_no': 1, 'page_name': 'A', 'text': '同一份 文本 内容 ABC'}
        new_pages = [
            {'page_no': 2, 'page_name': 'B', 'text': '同一份 文本 内容 ABC'},
            {'page_no': 3, 'page_name': 'C', 'text': '同一份 文本 内容 ABC'},
        ]
        np_, matched_by, cands, _sim = mw.cmp_match_by_content(old, new_pages)
        self.assertIsNone(np_)
        self.assertEqual(matched_by, 'ambiguous_content')
        self.assertEqual(len(cands), 2)

    def test_compute_additions_respects_content_claimed_pages(self):
        rows = [_FakePage(id=1, page_no=9, page_name='教程说明')]
        new_pages = [{'page_no': 20, 'page_name': '改名页', 'text': 'x'}]
        self.assertEqual(len(mw.compute_new_page_additions(rows, new_pages)), 1)
        # 已被「内容相似度」认领（疑似改名）的页不能同时算新增
        self.assertEqual(
            mw.compute_new_page_additions(rows, new_pages, exclude_page_nos={20}), [])


class RenamePropagationTests(SimpleTestCase):
    def _payload(self, pid=3, old_no=13, old_name='器械识别页',
                 new_no=16, new_name='器械识别改名'):
        return {
            'new_pages': [{'page_no': new_no, 'page_name': new_name, 'text': '新文本',
                           'annotations': [], 'screenshot': 'new16.png',
                           'screenshot_segments': []}],
            'items': [{'page_id': pid, 'page_no': old_no, 'page_name': old_name,
                       'new_page_no': new_no, 'new_page_name': new_name,
                       'changed': True, 'basis': 'name_changed', 'name_changed': True,
                       'matched_by': 'content', 'content_sim': 0.92,
                       'old_screenshot': '', 'new_screenshot': 'new16.png',
                       'old_sha': '', 'new_sha': '', 'old_text_len': 0,
                       'new_text_len': 0, 'candidates': [], 'reason': ''}],
        }

    def test_rename_propagates_to_all_name_keyed_structures(self):
        import yaml
        summary = ('# ===== 画布：教程说明 =====\nname: 教程说明\n\n'
                   '# ===== 画布：器械识别页 =====\nname: 器械识别页\n')
        split = 'modules:\n- name: 器械模块\n  sub_pages:\n  - 教程说明\n  - 器械识别页\n'
        dedup = json.dumps([{'page': '器械识别页', 'removed': 1}], ensure_ascii=False)
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=2, page_no=12, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        proto = _FakeProto(pages, _extracted(), requirement_summary=summary,
                           module_split=split, dedup_audit_json=dedup)

        result = mw.apply_replacements_for_proto(proto, self._payload(), [3])

        row = pages[2]
        self.assertEqual(row.page_name, '器械识别改名')
        self.assertEqual(row.page_no, 13)          # page_no 是读取序号，不跟着改
        self.assertIn('page_name', row.saved_fields)
        # extracted_json 条目身份跟着改，避免下次比对又判成「删除 + 新增」
        keys = [(e['page_no'], e['page_name'])
                for e in json.loads(proto.extracted_json)['pages']]
        self.assertIn((13, '器械识别改名'), keys)
        self.assertNotIn((13, '器械识别页'), keys)
        # module_split.sub_pages 跟着改（模块本身保留）
        modules = yaml.safe_load(proto.module_split)['modules']
        self.assertEqual(modules[0]['sub_pages'], ['教程说明', '器械识别改名'])
        # 改名后的旧摘要段按新名清理掉，其它画布原样
        self.assertEqual(proto.requirement_summary,
                         '# ===== 画布：教程说明 =====\nname: 教程说明')
        # 去重审计里该画布条目改名后一并清理；fused 里不含该画布，保持原样
        self.assertEqual(json.loads(proto.dedup_audit_json), [])
        self.assertEqual(json.loads(proto.extracted_json)['fused_requirements'],
                         [{'source_pages': ['教程说明'], 'requirement': '旧融合需求'}])
        self.assertEqual(result['renames'][0]['new_name'], '器械识别改名')

    def test_rename_skipped_when_old_name_still_used(self):
        """P9 与 P12 同名「教程说明」：改一张时不能把名字传播出去（会误伤另一张）。"""
        pages = [
            _FakePage(id=1, page_no=9, page_name='教程说明'),
            _FakePage(id=2, page_no=12, page_name='教程说明'),
            _FakePage(id=3, page_no=13, page_name='器械识别页'),
        ]
        summary = '# ===== 画布：教程说明 =====\nname: 教程说明\n'
        proto = _FakeProto(pages, _extracted(), requirement_summary=summary)

        result = mw.apply_replacements_for_proto(
            proto, self._payload(pid=2, old_no=12, old_name='教程说明',
                                 new_no=15, new_name='教程改名'), [2])

        # 行自身仍然改名（用户确认过），但名字类结构不动
        self.assertEqual(pages[1].page_name, '教程改名')
        self.assertTrue(result['rename_skipped'])
        self.assertNotIn('requirement_summary', proto.saved_fields)


# ---------------------------------------------------------------------------
# 宽画布截图修复（2026-12-02）
# 墨刀按视口懒渲染画板：视口偏小时只截到左侧几个画板，分段只剩 seg1。
# 这类「截图分段不完整」必须能触发比对护栏（unreliable → 前端默认不勾选），
# 否则一张被裁掉的图会被当成可信差异替换进库（#138 P11 实测踩过）。
# ---------------------------------------------------------------------------
class WideCanvasGuardTests(SimpleTestCase):
    def setUp(self):
        _FakeExtractor.init_kwargs = []
        _FakeExtractor.sync_kwargs = []
        _FakeExtractor.result = {'pages': _fake_new_pages(), 'warnings': []}

    def _run(self, pages, warnings):
        _FakeExtractor.result = {'pages': pages, 'warnings': warnings}
        proto, _ = _make_proto()
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(mw, 'MEDIA_ROOT', tmp), \
             patch('apps.requirement_analysis.modao_extractor.ModaoExtractor', _FakeExtractor):
            return mw.compare_pages_for_proto(proto, [2], 'c0ffee123456')

    def test_missing_segments_in_page_warning_marks_unreliable(self):
        """每页 extraction_warnings 里的缺段告警要被兜进顶层 warnings。"""
        pages = _fake_new_pages()
        pages[1]['extraction_warnings'] = [
            '截图分段不完整：预期 2 段、实际 1 段（画布 2978x993）；'
            '右侧/下方内容可能被裁掉，请人工核对']
        payload = self._run(pages, [])
        self.assertTrue(payload['unreliable'])
        self.assertTrue(any('截图分段不完整' in w for w in payload['warnings']))

    def test_missing_segments_in_top_warnings_marks_unreliable(self):
        payload = self._run(_fake_new_pages(), ['截图分段不完整：预期 2 段、实际 1 段'])
        self.assertTrue(payload['unreliable'])

    def test_wide_canvas_expand_failure_marks_unreliable(self):
        payload = self._run(_fake_new_pages(), ['宽画布预扩展失败，截图可能不完整'])
        self.assertTrue(payload['unreliable'])

    def test_normal_compare_stays_reliable(self):
        """正常读取不能被误标不可信，否则每次弹窗都默认不勾选、功能是废的。"""
        payload = self._run(_fake_new_pages(), [])
        self.assertFalse(payload['unreliable'])


class ScreenshotLinkTests(SimpleTestCase):
    """防止宽画布修复的关键接线被回退（CDP 参数、视口预扩展、告警汇总）。"""
    def _source(self):
        import inspect
        from apps.requirement_analysis import modao_extractor as me
        return inspect.getsource(me)

    def test_canvas_extent_probe_and_viewport_expansion_exist(self):
        s = self._source()
        self.assertIn('_MODAO_CANVAS_EXTENT_JS', s)
        self.assertIn('scrollWidth', s)
        self.assertIn('宽画布预扩展视口', s)

    def test_cdp_captures_beyond_viewport(self):
        s = self._source()
        self.assertIn("'captureBeyondViewport': True", s)
        self.assertNotIn("'captureBeyondViewport': False", s)

    def test_shot_warnings_are_consumed_into_top_warnings(self):
        s = self._source()
        self.assertIn('warnings.extend(_shot_warns)', s)
        self.assertIn('截图分段不完整', s)

    def test_extractor_starts_with_empty_shot_warnings(self):
        from apps.requirement_analysis.modao_extractor import ModaoExtractor
        with tempfile.TemporaryDirectory() as tmp:
            ex = ModaoExtractor(run_id='unit_probe', media_root=tmp)
            self.assertEqual(ex._shot_warnings, [])
