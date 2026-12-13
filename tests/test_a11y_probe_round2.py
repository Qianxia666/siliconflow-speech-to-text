"""P3 第二轮回归：``tools/browser_walkthrough.py`` 的无障碍名称分组口径。

修复前的问题（``tools/browser_walkthrough.py``）：无障碍名称探测把「无名称」的
控件集合再过滤成 ``invisible_unnamed``（不可见的那一半），却以键
``controls_unnamed_visible`` 写进报告——

* 键名与内容相反，读报告的人会以为「可见却无名称」的缺陷数是 0；
* 「可见却没有无障碍名称」的真缺陷（键盘 / 读屏用户完全无法识别该控件）
  被整组丢弃，从报告里彻底消失，等于把最严重的一类问题静默掉。

修复后：``split_unnamed()`` 把无名称控件按可见性拆成 (可见, 隐藏) 两组，
``controls_unnamed_visible`` 装可见组，另加 ``controls_unnamed_hidden`` 装隐藏组。

本用例不 import 该模块（``playwright`` 只是本地可选依赖，CI 未安装），
改为按 AST 取出 ``split_unnamed`` 单独执行，并直接检查报告键的绑定方向。
"""

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOL = REPO_ROOT / "tools" / "browser_walkthrough.py"


def _load_split_unnamed():
    """从工具脚本里按 AST 取出 ``split_unnamed`` 并执行，避免引入 playwright。"""
    tree = ast.parse(TOOL.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "split_unnamed":
            module = ast.Module(body=[node], type_ignores=[])
            namespace: dict = {}
            exec(compile(module, str(TOOL), "exec"), namespace)  # noqa: S102
            return namespace["split_unnamed"]
    raise AssertionError(f"{TOOL} 缺少 split_unnamed()：报告口径已回退")


class UnnamedControlsSplitTests(unittest.TestCase):
    def setUp(self):
        self.split_unnamed = _load_split_unnamed()
        self.rows = [
            {
                "selector": "#record",
                "tag": "button",
                "has_name": False,
                "visible": True,
            },
            {"selector": "#close", "tag": "div", "has_name": False, "visible": False},
            {"selector": "#save", "tag": "button", "has_name": False, "visible": True},
        ]

    def test_visible_unnamed_controls_are_reported(self):
        """可见却无名称的控件必须出现在第一组（修复前被整组丢弃）。"""
        visible, _hidden = self.split_unnamed(self.rows)
        self.assertEqual(
            [r["selector"] for r in visible], ["#record", "#save"], "可见组丢失控件"
        )

    def test_hidden_unnamed_controls_are_kept_separate(self):
        """隐藏控件单独成组，不再混进「可见」键里。"""
        _visible, hidden = self.split_unnamed(self.rows)
        self.assertEqual([r["selector"] for r in hidden], ["#close"])

    def test_groups_only_keep_report_fields(self):
        """报告只暴露 selector / tag，不把 box 等调试字段带进 findings。"""
        visible, hidden = self.split_unnamed(self.rows)
        for row in visible + hidden:
            self.assertEqual(set(row), {"selector", "tag"})

    def test_report_binds_visible_list_to_visible_key(self):
        """报告键必须绑可见组：键名与内容方向一旦反了就重新引入本缺陷。"""
        source = TOOL.read_text(encoding="utf-8")
        self.assertIn('"controls_unnamed_visible": unnamed_visible', source)
        self.assertIn('"controls_unnamed_hidden": unnamed_hidden', source)
        self.assertNotIn("invisible_unnamed", source, "反向命名的旧变量又回来了")


if __name__ == "__main__":
    unittest.main()
