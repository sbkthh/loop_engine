import os
import tempfile
import unittest

import spec_consistency


def _write(content):
    fd, path = tempfile.mkstemp(suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    return path


class TestSpecConsistency(unittest.TestCase):
    def setUp(self):
        self.paths = []

    def tearDown(self):
        for path in self.paths:
            if os.path.exists(path):
                os.unlink(path)

    def check(self, content):
        path = _write(content)
        self.paths.append(path)
        return spec_consistency.check(path)

    def test_clean_spec_has_no_findings(self):
        findings = self.check(
            "### Requirement: 正常\n"
            "- 本仓系统参数 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启且非绿通时，"
            "SHALL 放行。\n"
            "#### Scenario: 绿通放行\n"
            "- **WHEN** 本仓 `GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启且非绿通\n"
            "- **THEN** 系统允许收货\n"
            "#### Scenario: 质量拦截\n"
            "- **WHEN** 质量状态不良品或过期品\n"
            "- **THEN** 报错「不良品和过期品不可入自动化」\n"
            "关箱前校验：非自动化箱 SHALL 报错「非自动化箱」；"
            "空箱 SHALL 报错「是空箱」；\n"
            "预校验执行与关箱前校验相同的两项本地校验（非自动化箱、空箱）\n"
        )
        self.assertEqual(findings, [])

    def test_timing_conflict_flags_same_operation_before_and_after(self):
        findings = self.check(
            "### Requirement: 时序\n"
            "采集判定已在扫描跟踪号前完成。\n"
            "采集判定应在扫描跟踪号后执行。\n"
        )
        self.assertEqual([f["kind"] for f in findings], ["timing_conflict"])
        self.assertIn("扫描跟踪号", findings[0]["message"])
        self.assertEqual(len(findings[0]["refs"]), 1)

    def test_timing_range_wording_is_not_a_conflict(self):
        findings = self.check(
            "### Requirement: 时序\n"
            "采集判定在扫描跟踪号前/后均可。\n"
        )
        self.assertEqual(findings, [])

    def test_switch_precondition_requires_switch_in_allow_scenario(self):
        findings = self.check(
            "### Requirement: 绿通\n"
            "- 绿通：非绿通且本仓系统参数 "
            "`GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启时，SHALL 新增例外放行。\n"
            "#### Scenario: 自动化绿通箱放行\n"
            "- **WHEN** 扫描跟踪号为绿通用途且 `auto_box='Y'`，本次 SKU 非绿通\n"
            "- **THEN** 系统允许收货\n"
        )
        self.assertEqual([f["kind"] for f in findings],
                         ["switch_precondition"])
        self.assertIn("GREEN_CHANNEL_RCV_TRACEID_CTRL2",
                      findings[0]["message"])
        self.assertEqual(len(findings[0]["refs"]), 1)

    def test_switch_blocked_scenario_is_not_flagged(self):
        findings = self.check(
            "### Requirement: 绿通\n"
            "- 绿通：非绿通且本仓系统参数 "
            "`GREEN_CHANNEL_RCV_TRACEID_CTRL2` 开启时，SHALL 新增例外放行。\n"
            "#### Scenario: 非自动化箱仍拦截\n"
            "- **WHEN** 扫描跟踪号为绿通用途且非自动化箱\n"
            "- **THEN** 维持报错「普通商品不允许使用动销跟踪号」\n"
        )
        self.assertEqual(findings, [])

    def test_interface_direction_flags_inbound_under_outbound_header(self):
        findings = self.check(
            "### Requirement: 接口\n"
            "公共报文头（各接口必带，由 WMS 调用方填齐）："
            "`interfaceId` 由 WMS 生成。\n"
            "KLS-3205 移库回告（入站，KLS→kunhe-webservice）："
            "请求=公共头 + `mainOrder`。\n"
        )
        self.assertEqual([f["kind"] for f in findings],
                         ["interface_direction"])
        self.assertIn("KLS-3205", findings[0]["message"])
        self.assertEqual(len(findings[0]["refs"]), 1)

    def test_interface_direction_allows_explicit_inbound_exception(self):
        findings = self.check(
            "### Requirement: 接口\n"
            "公共报文头（各 WMS 出站接口必带，由 WMS 调用方填齐）："
            "`interfaceId` 由 WMS 生成；入站回告 KLS-3205 不适用。\n"
            "KLS-3205 移库回告（入站，KLS→kunhe-webservice）："
            "请求=公共头 + `mainOrder`。\n"
        )
        self.assertEqual(findings, [])

    def test_rule_message_coverage_flags_uncovered_compound_message(self):
        findings = self.check(
            "### Requirement: 效期\n"
            "质量状态为不良品或过期品时 SHALL 报错"
            "「不良品和过期品不可入自动化」。\n"
            "#### Scenario: 同 SKU 不同效期\n"
            "- **WHEN** 效期不同\n"
            "- **THEN** 报错「自动化箱禁止同 SKU 不同效期收货」\n"
        )
        self.assertEqual([f["kind"] for f in findings],
                         ["rule_message_coverage"])
        self.assertIn("不良品和过期品不可入自动化", findings[0]["message"])

    def test_rule_message_coverage_ignores_simple_uncovered_message(self):
        findings = self.check(
            "### Requirement: 效期\n"
            "设备信息缺失时 SHALL 报错「设备信息维护缺失」。\n"
            "#### Scenario: 其他\n"
            "- **WHEN** 其他\n"
            "- **THEN** 通过\n"
        )
        self.assertEqual(findings, [])

    def test_check_count_mismatch_compares_reference_definition(self):
        findings = self.check(
            "### Requirement: 关箱\n"
            "关箱前校验：非自动化箱 SHALL 报错「非自动化箱」；"
            "GZKLS 专用容器 SHALL 报错「专用容器」；"
            "解析失败 SHALL 报错「设备信息维护缺失」；"
            "空箱 SHALL 报错「是空箱」；"
            "已关箱 SHALL 报错「该箱已关闭」。\n"
            "预校验 SHALL 执行与关箱前校验相同的四项本地校验"
            "（非自动化箱、解析失败、空箱、已关箱）。\n"
        )
        self.assertEqual([f["kind"] for f in findings],
                         ["check_count_mismatch"])
        self.assertIn("4", findings[0]["message"])
        self.assertIn("5", findings[0]["message"])

    def test_check_count_mismatch_ignores_negative_clause(self):
        findings = self.check(
            "### Requirement: 关箱\n"
            "关箱前校验：非自动化箱 SHALL 报错「非自动化箱」；"
            "空箱 SHALL 报错「是空箱」；"
            "`close_flag='Y'` 但无任务 SHALL NOT 按已关箱拦截报错。\n"
            "预校验 SHALL 执行与关箱前校验相同的两项本地校验"
            "（非自动化箱、空箱）。\n"
        )
        self.assertEqual(findings, [])

    def test_missing_spec_path_returns_empty(self):
        self.assertEqual(spec_consistency.check(None), [])
        self.assertEqual(
            spec_consistency.check("/no/such/spec/file.md"), [])

    def test_format_findings_includes_kind_line_refs_and_message(self):
        text = spec_consistency.format_findings([{
            "kind": "timing_conflict",
            "line": 57,
            "refs": [61],
            "message": "时序口径冲突",
        }])
        self.assertEqual(
            text, "- [timing_conflict] spec.md:57（关联 :61）：时序口径冲突")
