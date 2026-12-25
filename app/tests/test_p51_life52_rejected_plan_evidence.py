"""The Repair of a rejected Plan sees every place that Plan edits."""

from __future__ import annotations

from app.services.orchestration.phases.plan_target_refinement import (
    _mentions_pick,
    _old_text_picks,
)


def _function(name: str, size: int) -> str:
    body = "".join(f"    {name}_{i} = {i}\n" for i in range(size))
    return f"def {name}(options):\n{body}    return options\n\n\n"


SOURCE = _function("first", 30) + _function("second", 30) + _function("huge", 400)


def _shown(old_texts, room=2000, source=SOURCE):
    picks = _old_text_picks("tool.py", source.encode(), tuple(old_texts), room)
    table = source.splitlines()
    return [
        (pick.origin, pick.label, [table[number - 1] for number in pick.lines])
        for pick in picks
    ]


def test_each_located_edit_keeps_its_function():
    shown = _shown(["    first_3 = 3\n", "    second_9 = 9\n", "    first_5 = 5\n"])

    assert [label for _, label, _ in shown] == ["first", "second"]
    assert all(origin == "plan_operation_old_text" for origin, _, _ in shown)


def test_a_misremembered_edit_is_shown_where_its_unique_line_is():
    [(origin, label, lines)] = _shown(["    second_7 = 7\n    second_8 = 80\n"])

    assert (origin, label) == ("plan_target_selection", "second")
    assert lines[0] == "def second(options):"


def test_a_function_over_its_share_is_shown_around_the_edit():
    [(_, label, lines)] = _shown(["    huge_200 = 200\n"])

    assert label.startswith("lines around ")
    assert "    huge_200 = 200" in lines and len(lines) == 41


def test_text_that_is_nowhere_or_a_small_file_decides_nothing():
    assert _shown(["    invented = 1\n"]) == []
    # The complete file is shown instead.
    assert _shown(["    first_3 = 3 \n"], source=_function("first", 5)) == []


def test_an_edit_guessed_in_an_unseen_file_shows_what_the_file_really_says():
    """The Plan assumed ``def irange`` where the file only assigns it."""

    source = (
        "class Sorted:\n"
        '    """Offers irange like the list does."""\n\n'
        "    def __init__(self, values):\n"
        + "".join(f"        self.a{i} = {i}\n" for i in range(300))
        + "        self.irange = values.irange\n"
        + "".join(f"        self.b{i} = {i}\n" for i in range(300))
        + "\n    def add(self, value):\n        return value\n"
    )
    old = "    def irange(self, minimum=None):"
    assert _shown([old], source=source) == []

    pick = _mentions_pick("tool.py", source.encode(), (old,), 600)
    shown = [source.splitlines()[number - 1] for number in pick.lines]
    assert "        self.irange = values.irange" in shown
    assert "    def add(self, value):" in shown
    assert not any("Offers irange" in line for line in shown)
    assert sum(map(len, shown)) <= 600
