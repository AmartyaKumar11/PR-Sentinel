from app.agent.composer_prompt import format_review_markdown, truncate_words

TITLE = (
    "Add empty-items validation for create_order with tests, add notification tests, "
    "and add blank user-id validation for get_user with tests."
)


def _md(linked):
    return format_review_markdown({"linked_issue": linked, "intent_alignment": {}}, {"severity": "LOW"})


def _first(md, prefix):
    return [l for l in md.splitlines() if l.startswith(prefix)]


def test_pseudo_issue_uses_pr_goal_and_word_boundary():
    md = _md({"number": None, "title": TITLE})
    assert "Linked issue:" not in md.split("### Blast radius")[0]
    (line,) = _first(md, "PR goal: ")
    assert line.endswith("…") and len(line) <= len("PR goal: ") + 120
    body = line[len("PR goal: "):-1]
    assert TITLE.startswith(body) and TITLE[len(body)] in " ,"  # never mid-word


def test_short_title_has_no_ellipsis():
    assert _first(_md({"number": None, "title": "Fix login"}), "PR goal: ") == ["PR goal: Fix login"]


def test_real_issue_keeps_linked_issue_number():
    assert _first(_md({"number": 42, "title": "x"}), "Linked issue:") == ["Linked issue: #42"]


def test_no_issue():
    assert _first(_md(None), "Linked issue:") == ["Linked issue: No issue linked"]


def test_truncate_words_edges():
    assert truncate_words("a" * 200, 120) == "a" * 119 + "…"
    assert truncate_words("word " * 40, 120).endswith("word…")
