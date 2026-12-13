"""P3 第二轮回归：README / PR 模板与仓库真实状态的一致性。

修复前的三处不一致（都会被新人与 CI 直接踩到）：

1. ``README.md`` 的「项目结构」树漏掉 ``scripts/``、``tools/``、``findings/``、
   ``.github/``，``tests/`` 只列了 2 个文件（当时实有 4 个源文件；第二轮新增 2 个
   回归用例后共 6 个）——照着树找文件找不到。
2. ``README.md``「提交前跑」的命令块缺 ``ruff format --check .``，而 CI 已把它
   设为全仓门禁：本地绿灯、CI 红灯。
3. ``.github/PULL_REQUEST_TEMPLATE.md`` 里有两处会误导贡献者：注释提到本项目
   不存在的「SSE 流式响应」；检查清单写着「仓库内还有未格式化的历史文件，
   整库重排请单独开 PR」，与 ``ruff format --check .`` 全仓门禁直接冲突。
   同时根目录另存一份内容不同的 ``PULL_REQUEST_TEMPLATE.md``，GitHub 只读
   ``.github`` 版，两份漂移等于给贡献者两套规则。

第 2 轮收尾补上反向断言：``test_structure_tree_lists_every_test_file`` 与
``test_structure_tree_lists_every_top_level_entry`` 要求「磁盘上存在的必须写进树」。
只查「写了的都存在」永远抓不到漏列，而漏列（``README.md``、``.gitignore``、
``.dockerignore`` 与两个新增用例文件都曾缺席）才是真实发生过的缺陷。

这些用例只读文件，不 import app，也不联网。
"""

import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
README = REPO_ROOT / "README.md"
PR_TEMPLATE = REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md"


def _readme_text():
    return README.read_text(encoding="utf-8")


def _tree_block():
    """取出 README 里「项目结构」那个 ```text 代码块。"""
    for block in re.findall(r"```text\n([\s\S]*?)```", _readme_text()):
        if "├── app.py" in block:
            return block
    raise AssertionError("README 里找不到含 app.py 的项目结构树")


def _tree_paths():
    """把 ASCII 结构树还原成相对路径列表。"""
    paths = []
    stack = {}
    for line in _tree_block().splitlines():
        index = max(line.find("├── "), line.find("└── "))
        if index < 0:
            continue
        depth = index // 4
        name = line[index + 4 :].split("#")[0].strip().rstrip("/")
        if not name:
            continue
        stack[depth] = name
        paths.append("/".join(stack[level] for level in range(depth + 1)))
    return paths


def _markdown_relative_links(path):
    """取出本地相对链接目标（跳过 http(s)、mailto 与纯锚点）。"""
    targets = []
    for raw in re.findall(r"\]\(([^)\s]+)\)", path.read_text(encoding="utf-8")):
        if raw.startswith(("http://", "https://", "mailto:", "#")):
            continue
        targets.append(raw.split("#", 1)[0])
    return [t for t in targets if t]


class ReadmeStructureTests(unittest.TestCase):
    def test_every_path_in_structure_tree_exists(self):
        """结构树里写出的每个路径都必须真实存在（修复前漏 4 个目录、2 个文件）。"""
        missing = [p for p in _tree_paths() if not (REPO_ROOT / p).exists()]
        self.assertEqual(missing, [], f"README 结构树列出了不存在的路径: {missing}")

    def test_structure_tree_covers_audit_dirs(self):
        """审查证据、观测脚本、CI 配置都要在树里，避免新人以为仓库只有 4 个文件。"""
        tree_paths = set(_tree_paths())
        for expected in (
            "scripts/browser_walkthrough.py",
            "tools/browser_walkthrough.py",
            "tests/test_rate_limit.py",
            "tests/test_cross_site_guard.py",
            ".github/workflows/ci.yml",
            ".github/PULL_REQUEST_TEMPLATE.md",
        ):
            self.assertIn(expected, tree_paths)

    def test_structure_tree_lists_every_test_file(self):
        """反向：``tests/`` 下真实存在的文件必须全在树里（漏列即红）。"""
        listed = set(_tree_paths())
        actual = sorted(
            f"tests/{path.name}"
            for path in (REPO_ROOT / "tests").iterdir()
            if path.is_file() and path.name != "__init__.py"
        )
        self.assertTrue(actual, "tests/ 下一个文件都没找到，路径基准已失效")
        missing = [rel for rel in actual if rel not in listed]
        self.assertEqual(missing, [], f"tests/ 下有文件没进 README 结构树: {missing}")

    def test_structure_tree_lists_every_top_level_entry(self):
        """反向：仓库顶层条目必须全在树里（漏 README.md / .gitignore 即红）。"""
        ignored = {".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache"}
        listed = {rel.split("/", 1)[0] for rel in _tree_paths()}
        actual = sorted(p.name for p in REPO_ROOT.iterdir() if p.name not in ignored)
        missing = [name for name in actual if name not in listed]
        self.assertEqual(missing, [], f"顶层有条目没进 README 结构树: {missing}")


class ReadmeCommandBlockTests(unittest.TestCase):
    def _contrib_block(self):
        match = re.search(r"提交前跑：\s*```bash\n([\s\S]*?)```", _readme_text())
        self.assertIsNotNone(match, "README「提交前跑」代码块不见了")
        return match.group(1)

    def test_contrib_block_runs_format_gate(self):
        """提交前命令必须与 CI lint job 同源，含 ruff format --check。"""
        self.assertIn("ruff check .", self._contrib_block())
        self.assertIn("ruff format --check .", self._contrib_block())


class PullRequestTemplateTests(unittest.TestCase):
    def setUp(self):
        self.text = PR_TEMPLATE.read_text(encoding="utf-8")

    def test_template_has_format_gate(self):
        self.assertIn("ruff format --check .", self.text)

    def test_template_has_no_cross_project_sse_wording(self):
        self.assertNotIn("SSE", self.text, "模板里又出现本项目不存在的 SSE 流式响应")

    def test_template_has_no_stale_unformatted_history_advice(self):
        self.assertNotIn(
            "未格式化的历史文件",
            self.text,
            "该说法与 ruff format --check . 全仓门禁冲突，会诱导贡献者跳过格式化",
        )

    def test_no_duplicate_root_template(self):
        """仓库只保留 .github 版模板，GitHub 也只读它。"""
        self.assertFalse(
            (REPO_ROOT / "PULL_REQUEST_TEMPLATE.md").exists(),
            "根目录又出现第二份 PR 模板，两份必然漂移",
        )

    def test_template_links_resolve(self):
        missing = [
            target
            for target in _markdown_relative_links(PR_TEMPLATE)
            if not (PR_TEMPLATE.parent / target).resolve().exists()
        ]
        self.assertEqual(missing, [], f"PR 模板内有失效相对链接: {missing}")


class ReadmeLinkTests(unittest.TestCase):
    def test_relative_links_resolve(self):
        missing = [
            target
            for target in _markdown_relative_links(README)
            if not (REPO_ROOT / target).exists()
        ]
        self.assertEqual(missing, [], f"README 内有失效相对链接: {missing}")


if __name__ == "__main__":
    unittest.main()
