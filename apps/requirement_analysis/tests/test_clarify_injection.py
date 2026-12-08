# -*- coding: utf-8 -*-
"""澄清结论必须进入测试点/用例生成的回归测试（2026-12-08）。

背景（线上真实问题）：
  用户在阶段2 填了澄清结论并保存，再生成测试点，测试点仍写
  「具体形态待 PCI-001 确认后细化」。根因是澄清结论从未进入 P2/P3 的模型输入，
  只在「无结构化摘要兜底」与「P6 抑制重复提问」里出现 —— 结论被用来「压掉问题」，
  却没被用来「回答问题」，结果问题永远悬空。

本测试守护三个连接点，防止再次「以为改过」：
  1) 澄清清单解析 + 「已确认结论」提示段生成（会拼进 P2/P3 prompt）；
  2) 多画布并集场景下，人工结论能按 (location, issue) 回填到画布级条目；
  3) 已有 resolution 不被覆盖（人工结论优先于 AI 刷新）。
"""
import json

from django.test import SimpleTestCase

from apps.requirement_analysis.modao_views import _apply_clarify_resolutions
from apps.requirement_analysis.modao_workflow import ModaoWorkflow


class ClarifyResolutionParseTests(SimpleTestCase):
    def test_parse_plain_json(self):
        raw = json.dumps([{'location': '第1页', 'issue': 'Q1', 'resolution': 'A1'}], ensure_ascii=False)
        self.assertEqual(len(ModaoWorkflow._clarify_items_from_text(raw)), 1)

    def test_parse_fenced_json(self):
        raw = '```json\n[{"location": "第1页", "issue": "Q1", "resolution": "A1"}]\n```'
        items = ModaoWorkflow._clarify_items_from_text(raw)
        self.assertEqual(items[0]['resolution'], 'A1')

    def test_parse_free_text_returns_empty(self):
        self.assertEqual(ModaoWorkflow._clarify_items_from_text('这不是 JSON'), [])

    def test_resolutions_text_only_keeps_answered(self):
        raw = json.dumps([
            {'location': '第1页/批注1', 'issue': 'Q1', 'resolution': '弹出匹配弹窗'},
            {'location': '第2页/批注3', 'issue': 'Q2', 'resolution': ''},
        ], ensure_ascii=False)
        text = ModaoWorkflow._clarify_resolutions_text(raw)
        self.assertIn('弹出匹配弹窗', text)
        self.assertNotIn('Q2', text)


class ClarifyConfirmedHintTests(SimpleTestCase):
    def test_hint_contains_conclusion_and_ban_placeholder(self):
        raw = json.dumps([{
            'location': '第1页/批注1',
            'issue': '未匹配情侣关系时点击锁屏涂鸦，Jinx 占位以什么形式展示？',
            'resolution': '未匹配情侣关系时点击锁屏涂鸦 弹出匹配弹窗',
        }], ensure_ascii=False)

        hint = ModaoWorkflow._clarify_confirmed_hint(raw)

        self.assertIn('弹出匹配弹窗', hint)
        self.assertIn('已确认澄清结论', hint)
        # 必须明确禁止「待 PCI 细化」这类占位表述，否则模型会照旧输出
        self.assertIn('待 PCI 细化', hint)

    def test_hint_empty_when_nothing_answered(self):
        raw = json.dumps([{'location': '第1页', 'issue': 'Q1', 'resolution': ''}], ensure_ascii=False)
        self.assertEqual(ModaoWorkflow._clarify_confirmed_hint(raw), '')

    def test_hint_empty_for_legacy_free_text(self):
        self.assertEqual(ModaoWorkflow._clarify_confirmed_hint('旧的自由文本澄清'), '')


class ClarifyBackfillToPagesTests(SimpleTestCase):
    """多画布时任务级 clarification_log 是各画布的去重并集，按 key 逐条回填才生效。"""

    def test_backfill_by_key(self):
        page_items = [{
            'location': '第1页/批注1',
            'issue': '未匹配情侣关系时点击锁屏涂鸦，Jinx 占位以什么形式展示？',
            'resolution': '',
        }]
        resolutions = {(
            '第1页/批注1',
            '未匹配情侣关系时点击锁屏涂鸦，Jinx 占位以什么形式展示？',
        ): '弹出匹配弹窗'}

        changed = _apply_clarify_resolutions(page_items, resolutions)

        self.assertTrue(changed)
        self.assertEqual(page_items[0]['resolution'], '弹出匹配弹窗')

    def test_existing_resolution_not_overwritten(self):
        page_items = [{'location': '第1页', 'issue': 'Q1', 'resolution': '人工已填'}]
        resolutions = {('第1页', 'Q1'): '任务级新值'}
        self.assertFalse(_apply_clarify_resolutions(page_items, resolutions))
        self.assertEqual(page_items[0]['resolution'], '人工已填')

    def test_unmatched_item_untouched(self):
        page_items = [{'location': '第9页', 'issue': '另一个问题', 'resolution': ''}]
        resolutions = {('第1页', 'Q1'): 'A1'}
        self.assertFalse(_apply_clarify_resolutions(page_items, resolutions))
        self.assertEqual(page_items[0]['resolution'], '')


class StaleBlockedReleaseTests(SimpleTestCase):
    """澄清已答后 P6 不再产出 PCI，测试点上的 blocked_by 会变成悬空引用。

    若不解除，P3 会静默跳过这些内容已按结论写好的测试点 → 用例比测试点少（线上现象：
    4 条测试点只出 3 条用例，TP_首页_002 被 blocked_by=PCI-001 卡住而 pci_json 为空）。
    """

    def test_release_when_blocked_by_pci_missing(self):
        tps = [{'id': 'TP_首页_002', 'status': 'blocked', 'blocked_by': 'PCI-001'}]
        released = ModaoWorkflow._release_stale_blocked(tps, set(), set())
        self.assertEqual(len(released), 1)
        self.assertEqual(tps[0]['status'], 'active')
        self.assertEqual(tps[0]['blocked_by'], '')

    def test_release_when_blocked_by_pci_answered(self):
        tps = [{'id': 'TP_X', 'status': 'blocked', 'blocked_by': 'PCI-010'}]
        released = ModaoWorkflow._release_stale_blocked(tps, {'PCI-010'}, {'PCI-010'})
        self.assertEqual(len(released), 1)
        self.assertEqual(tps[0]['status'], 'active')

    def test_keep_blocked_when_pci_still_open(self):
        tps = [{'id': 'TP_Y', 'status': 'blocked', 'blocked_by': 'PCI-010'}]
        released = ModaoWorkflow._release_stale_blocked(tps, {'PCI-010'}, set())
        self.assertEqual(released, [])
        self.assertEqual(tps[0]['status'], 'blocked')
        self.assertEqual(tps[0]['blocked_by'], 'PCI-010')

    def test_active_points_untouched(self):
        tps = [{'id': 'TP_Z', 'status': 'active', 'blocked_by': ''}]
        self.assertEqual(ModaoWorkflow._release_stale_blocked(tps, set(), set()), [])
        self.assertEqual(tps[0]['status'], 'active')

    def test_pci_ids_from_json_shapes(self):
        flat = json.dumps([{'id': 'PCI-1', 'resolution': '已答'}], ensure_ascii=False)
        nested = json.dumps({'pci_list': [{'id': 'PCI-2', 'answer': '已答'}]}, ensure_ascii=False)
        wrapped = json.dumps({'data': {'pci_list': [{'id': 'PCI-3'}]}}, ensure_ascii=False)

        known, answered = ModaoWorkflow._pci_ids_from_json('', flat, nested, wrapped)

        self.assertEqual(known, {'PCI-1', 'PCI-2', 'PCI-3'})
        self.assertEqual(answered, {'PCI-1', 'PCI-2'})

    def test_empty_pci_json_yields_empty_sets(self):
        self.assertEqual(ModaoWorkflow._pci_ids_from_json('', ''), (set(), set()))
