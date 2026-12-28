"""Methods appended to a unittest file go into its class, not its main guard."""

import pytest

from app.services.orchestration.planning.normalization import (
    normalize_appends_after_main_guard,
)

PATH = "tests/test_m.py"
GUARD = '\n\nif __name__ == "__main__":\n    unittest.main()\n'
HEAD = "import unittest\n\n\nclass T(unittest.TestCase):\n"
ONE = "    def test_1(self):\n        self.assertEqual(1, 1)\n"
TWO = ONE.replace("test_1", "test_2")
THREE = ONE.replace("test_1", "test_3")


def _place(root, source, *contents, path=PATH):
    (root / "tests").mkdir(exist_ok=True)
    (root / path).write_text(source)
    plan = [
        {"step_number": 1, "ops": [{"op": "append_file", "path": path, "content": c}]}
        for c in contents
    ]
    placed, report = normalize_appends_after_main_guard(plan, project_dir=root)
    text = source
    for step in placed:
        for op in step["ops"]:
            if op["op"] == "append_file":
                text += op["content"]
            else:
                assert text.count(op["old"]) == 1
                text = text.replace(op["old"], op["new"])
    return report["changed"], text


def test_appended_methods_join_the_class(tmp_path):
    changed, text = _place(tmp_path, HEAD + ONE + GUARD, "\n" + TWO, "\n" + THREE)
    assert changed
    assert text == HEAD + ONE + "\n" + TWO + "\n" + THREE + GUARD


@pytest.mark.parametrize(
    ("source", "content"),
    [
        (HEAD + ONE, "\n" + TWO),
        (HEAD + ONE + GUARD, "\n\ndef test_2():\n    assert 1\n"),
        (HEAD + ONE + GUARD, "    unittest.main(verbosity=2)\n"),
        (HEAD + ONE + GUARD, "\n" + TWO + "\n\ndef test_3():\n    assert 1\n"),
        ("import unittest\n\n\ndef f():\n    pass\n" + GUARD, "\n" + TWO),
        (HEAD + ONE + GUARD, "\n  def test_2(self):\n    pass\n"),
        ("class T(:\n", "\n" + TWO),
    ],
    ids=[
        "no_guard",
        "function",
        "call",
        "mixed",
        "no_class",
        "other_indent",
        "unreadable",
    ],
)
def test_anything_else_stays_where_it_was(tmp_path, source, content):
    assert _place(tmp_path, source, content) == (False, source + content)


def test_other_files_are_left_alone(tmp_path):
    source = HEAD + ONE + GUARD
    assert not _place(tmp_path, source, "\n" + TWO, path="tests/helper.py")[0]
