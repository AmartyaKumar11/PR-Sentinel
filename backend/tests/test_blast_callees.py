"""Callees count as impacted only for a function added in the diff."""

from app.services.blast_radius import trace
from app.services.diff_parser import extract_added_identifiers, extract_changed_identifiers


def _graph(edges, files=None):
    ids = {i for e in edges for i in e}
    files = files or {}
    return {
        "nodes": [{"id": i, "file": files.get(i, f"src/{i.split('.')[1]}.py"), "type": "function", "line": 1} for i in sorted(ids)],
        "edges": [{"from": a, "to": b, "type": "calls"} for a, b in edges],
    }


def test_existing_function_with_callers_excludes_callees():
    g = _graph([("src.a.caller", "src.b.edited"), ("src.b.edited", "src.c.callee")])
    r = trace(["src.b.edited"], g)
    assert r["depth_1_impacted"] == ["src.a.caller"]


def test_existing_function_without_callers_still_excludes_callees():
    g = _graph([("src.b.edited", "src.c.callee")])
    r = trace(["src.b.edited"], g)
    assert r["depth_1_impacted"] == []
    assert r["untested_impacted"] == []


def test_added_function_callees_are_first_hop():
    g = _graph([("src.b.fresh", "src.c.callee")])
    r = trace(["src.b.fresh"], g, added=["src.b.fresh"])
    assert r["depth_1_impacted"] == ["src.c.callee"]


def test_added_marker_for_another_function_does_not_leak():
    g = _graph([("src.b.edited", "src.c.callee"), ("src.b.fresh", "src.c.other")])
    r = trace(["src.b.edited", "src.b.fresh"], g, added=["src.b.fresh"])
    assert r["depth_1_impacted"] == ["src.c.other"]


def test_transitive_callers_still_impacted():
    g = _graph([("src.a.top", "src.b.mid"), ("src.b.mid", "src.c.edited"), ("src.c.edited", "src.d.callee")])
    r = trace(["src.c.edited"], g)
    assert r["depth_1_impacted"] == ["src.b.mid"]
    assert r["depth_2_impacted"] == ["src.a.top"]


def test_issue_159_shape_send_email_not_impacted():
    g = _graph(
        [
            ("client.apiClient.createOrder", "src.orders.create_order"),
            ("src.orders.create_order", "src.auth.validate_token"),
            ("src.orders.create_order", "src.users.get_user"),
            ("src.orders.create_order", "src.notifications.send_email"),
        ]
    )
    r = trace(["src.orders.create_order"], g)
    assert r["depth_1_impacted"] == ["client.apiClient.createOrder"]
    assert "src.notifications.send_email" not in {i["name"] for i in r["impacted"]}
    assert r["highest_risk_path"] == "src.orders.create_order → client.apiClient.createOrder"


DIFF_EDIT = """diff --git a/src/orders.py b/src/orders.py
--- a/src/orders.py
+++ b/src/orders.py
@@ -8,3 +8,6 @@ from src.notifications import send_email
-def create_order(user_id, token):
+def create_order(user_id, token, items):
     validate_token(token)
"""

DIFF_NEW = """diff --git a/src/orders.py b/src/orders.py
--- a/src/orders.py
+++ b/src/orders.py
@@ -30,0 +31,3 @@
+def fresh(x):
+    return x
"""


def test_signature_edit_is_not_added():
    assert extract_changed_identifiers(DIFF_EDIT) == ["src.orders.create_order"]
    assert extract_added_identifiers(DIFF_EDIT) == []


def test_new_def_is_added():
    assert extract_added_identifiers(DIFF_NEW) == ["src.orders.fresh"]
