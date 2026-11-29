from app.agent.composer_prompt import format_review_markdown
from app.services.blast_radius import impacted_callers, trace


def _graph():
    edges = [
        ("src.z.zeta", "src.a.target"),
        ("src.b.beta", "src.a.target"),
        ("src.c.gamma", "src.b.beta"),
        ("src.a.target", "src.d.callee"),
    ]
    ids = sorted({i for e in edges for i in e})
    return {
        "nodes": [{"id": i, "file": f"src/{i.split('.')[1]}.py", "type": "function", "line": 1} for i in ids],
        "edges": [{"from": a, "to": b, "type": "calls"} for a, b in edges],
    }


def _md(blast):
    return format_review_markdown({"blast_radius": blast, "intent_alignment": {}}, {"severity": "LOW"})


def test_count_and_names_come_from_the_same_list():
    blast = trace(["src.a.target"], _graph())
    names = [c["name"] for c in impacted_callers(blast)]
    assert names == ["src.b.beta", "src.z.zeta", "src.c.gamma"]  # depth, then name
    md = _md(blast)
    assert "- Impacted: 3 downstream dependents (callers)" in md
    assert "- Top impacted: src.b.beta, src.z.zeta, src.c.gamma" in md
    assert "src.d.callee" not in md


def test_top_names_capped_at_five_with_more_marker():
    edges = [(f"src.m.f{i}", "src.a.target") for i in range(8)]
    ids = sorted({i for e in edges for i in e})
    graph = {
        "nodes": [{"id": i, "file": "src/m.py", "type": "function", "line": 1} for i in ids],
        "edges": [{"from": a, "to": b, "type": "calls"} for a, b in edges],
    }
    md = _md(trace(["src.a.target"], graph))
    assert "- Impacted: 8 downstream dependents" in md
    assert "src.m.f4 (+3 more)" in md


def test_untested_is_labelled_as_a_subset_of_impacted():
    blast = trace(["src.a.target"], _graph())
    md = _md(blast)
    assert "Untested impacted" not in md
    assert "- Untested, of those impacted: " in md
    line = [l for l in md.splitlines() if l.startswith("- Untested, of those impacted")][0]
    assert "src.d.callee" not in line


def test_added_function_callees_are_not_counted_as_dependents():
    blast = trace(["src.a.target"], _graph(), added=["src.a.target"])
    assert any(i["via"] == "callee" for i in blast["impacted_details"])
    assert "- Impacted: 3 downstream dependents" in _md(blast)


def test_no_impacted_omits_top_line():
    md = _md({"directly_changed": ["x"], "risk_score": 0})
    assert "Impacted: 0 downstream" in md
    assert "Top impacted" not in md
