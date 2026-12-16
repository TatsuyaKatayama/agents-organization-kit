"""validate(source, roles) の契約試験。

対象: src/agokit/route_definition.py
要求ID: ROUTE-04
"""

import unittest

from agokit.route_definition import DefinitionError, validate

ROLES = {"clerk", "manager"}

VALID = """name: sample
version: "1"
start: draft
steps:
  draft:
    role: clerk
    kind: work
    choices:
      done: review
  review:
    role: manager
    kind: approval
    choices:
      ok: $end
      ng: draft
"""

EXITLESS_CYCLE = """name: sample
version: "1"
start: a
steps:
  a:
    role: clerk
    kind: work
    choices:
      next: b
  b:
    role: manager
    kind: work
    choices:
      back: a
"""

EXITLESS_SELF_LOOP = """name: sample
version: "1"
start: a
steps:
  a:
    role: clerk
    kind: work
    choices:
      again: a
"""

DUPLICATE_STEP = "  draft:\n    role: clerk\n    kind: work\n    choices:\n      done: $end\n"
ORPHAN_STEP = "  orphan:\n    role: clerk\n    kind: work\n    choices:\n      done: $end\n"


def mutate(old, new, text=VALID):
    """VALID などの基準文書から1箇所だけ書き換える。置換対象が無ければ試験前提の誤りとして失敗させる。"""
    if old not in text:
        raise AssertionError(f"テスト前提の不一致: {old!r}")
    return text.replace(old, new, 1)


def draft_with(field_line):
    """draft 工程に任意項目の行を1つ追加する。"""
    return mutate("    kind: work\n", f"    kind: work\n{field_line}\n")


def single_step(kind):
    return (
        "name: sample\n"
        'version: "1"\n'
        "start: draft\n"
        "steps:\n"
        "  draft:\n"
        "    role: clerk\n"
        f"    kind: {kind}\n"
        "    choices:\n"
        "      done: $end\n"
    )


class ValidDefinitionTest(unittest.TestCase):
    """正常系: 正しい定義は dict を返し、例外を出さない。"""

    def test_valid_definition_returns_dict(self):
        result = validate(VALID, ROLES)
        self.assertIsInstance(result, dict)

    def test_loop_with_exit_is_accepted(self):
        # draft -> review -> draft の循環には review から $end への出口がある。
        result = validate(VALID, ROLES)
        self.assertIsInstance(result, dict)

    def test_single_step_ending_immediately_is_accepted(self):
        result = validate(single_step("work"), ROLES)
        self.assertIsInstance(result, dict)

    def test_every_kind_is_accepted(self):
        for kind in ["work", "consult", "order", "meeting", "approval", "change"]:
            with self.subTest(kind=kind):
                result = validate(single_step(kind), ROLES)
                self.assertIsInstance(result, dict)

    def test_optional_fields_are_accepted(self):
        text = VALID
        text = mutate(
            "    kind: work\n",
            "    kind: work\n"
            '    inputs: ["request form"]\n'
            '    handoff: ["minutes"]\n'
            '    contacts: ["manager"]\n'
            "    limit: 1\n",
            text,
        )
        result = validate(text, ROLES)
        self.assertIsInstance(result, dict)

    def test_roles_set_may_contain_unused_roles(self):
        result = validate(VALID, ROLES | {"auditor"})
        self.assertIsInstance(result, dict)

    def test_repeated_validation_is_stable(self):
        first = validate(VALID, ROLES)
        second = validate(VALID, ROLES)
        self.assertEqual(first, second)
        self.assertEqual(first["start"], "draft")


class BoundaryTest(unittest.TestCase):
    """境界: limit は正整数、version は文字列、契約上の list 項目は文字列リスト。"""

    def test_limit_one_is_accepted(self):
        result = validate(draft_with("    limit: 1"), ROLES)
        self.assertIsInstance(result, dict)

    def test_limit_zero_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    limit: 0"), ROLES)

    def test_limit_negative_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    limit: -1"), ROLES)

    def test_limit_string_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with('    limit: "3"'), ROLES)

    def test_limit_fraction_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    limit: 1.5"), ROLES)

    def test_limit_bool_is_rejected(self):
        # 解釈: bool は int の部分型だが、正整数の契約では不可とする。
        with self.assertRaises(DefinitionError):
            validate(draft_with("    limit: true"), ROLES)

    def test_version_integer_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate('version: "1"', "version: 1"), ROLES)

    def test_version_float_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate('version: "1"', "version: 1.0"), ROLES)

    def test_contacts_as_plain_string_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    contacts: abc"), ROLES)

    def test_contacts_with_non_string_item_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    contacts: [1]"), ROLES)

    def test_inputs_with_non_string_item_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    inputs: [null]"), ROLES)

    def test_handoff_with_non_string_item_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    handoff: [1]"), ROLES)


class AbnormalDefinitionTest(unittest.TestCase):
    """異常: 必須欠落・重複・未定義・未知役割・到達不能・出口なし循環・任意式は拒否する。"""

    # 必須欠落
    def test_missing_name_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("name: sample\n", ""), ROLES)

    def test_missing_version_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate('version: "1"\n', ""), ROLES)

    def test_missing_start_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("start: draft\n", ""), ROLES)

    def test_missing_steps_is_rejected(self):
        text = 'name: sample\nversion: "1"\nstart: draft\n'
        with self.assertRaises(DefinitionError):
            validate(text, ROLES)

    def test_missing_step_role_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("    role: clerk\n", ""), ROLES)

    def test_missing_step_kind_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("    kind: work\n", ""), ROLES)

    def test_missing_step_choices_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("    choices:\n      done: review\n", ""), ROLES)

    # 重複キー
    def test_duplicate_top_level_key_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(VALID + "name: other\n", ROLES)

    def test_duplicate_step_key_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(VALID + DUPLICATE_STEP, ROLES)

    def test_duplicate_choice_key_is_rejected(self):
        text = mutate("      ok: $end\n", "      ok: $end\n      ok: draft\n")
        with self.assertRaises(DefinitionError):
            validate(text, ROLES)

    # 未定義項目
    def test_undefined_start_step_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("start: draft", "start: nowhere"), ROLES)

    def test_undefined_choice_target_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("done: review", "done: nowhere"), ROLES)

    def test_unknown_step_field_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    extra: 1"), ROLES)

    def test_unknown_kind_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("kind: approval", "kind: magic"), ROLES)

    def test_empty_steps_is_rejected(self):
        text = 'name: sample\nversion: "1"\nstart: draft\nsteps: {}\n'
        with self.assertRaises(DefinitionError):
            validate(text, ROLES)

    # 未知の役割
    def test_unknown_role_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("role: clerk", "role: ghost"), ROLES)

    def test_unknown_role_in_later_step_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("role: manager", "role: ghost"), ROLES)

    # 到達不能
    def test_unreachable_step_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(VALID + ORPHAN_STEP, ROLES)

    # 出口なし循環
    def test_exitless_cycle_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(EXITLESS_CYCLE, ROLES)

    def test_exitless_self_loop_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(EXITLESS_SELF_LOOP, ROLES)

    # 任意式
    def test_expression_as_choice_target_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("done: review", "done: review or draft"), ROLES)

    def test_when_condition_field_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(draft_with("    when: clerk.count > 0"), ROLES)

    def test_python_call_in_choice_target_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate(mutate("done: review", "done: __import__('os')"), ROLES)

    # 形式不正
    def test_malformed_yaml_is_rejected(self):
        # 解釈: 構文不正は ValueError で拒否されればよい。DefinitionError でも可。
        with self.assertRaises(ValueError):
            validate("name: [", ROLES)

    def test_non_mapping_document_is_rejected(self):
        with self.assertRaises(DefinitionError):
            validate("- a\n- b\n", ROLES)


class ContractTest(unittest.TestCase):
    """契約: DefinitionError は ValueError の派生であり、validate は位置引数 (source, roles) を受ける。"""

    def test_definition_error_is_value_error_subclass(self):
        self.assertTrue(issubclass(DefinitionError, ValueError))

    def test_rejection_raises_definition_error_instance(self):
        with self.assertRaises(DefinitionError) as ctx:
            validate(EXITLESS_CYCLE, ROLES)
        self.assertIsInstance(ctx.exception, ValueError)

    def test_positional_arguments_are_accepted(self):
        result = validate(VALID, ROLES)
        self.assertIsInstance(result, dict)


if __name__ == "__main__":
    unittest.main()
