"""Blast radius: body edits count, test-file functions never resolve to src, no '#None' issue line.

Regression for demo PRs #151 (body-only edit, 'Changed: none') and #150 (test-local cancel_order wrapper
attributed to src.orders.cancel_order).
"""

from __future__ import annotations

from app.agent.composer_prompt import format_review_markdown, generate_composer_prompt
from app.services.blast_radius import trace
from app.services.diff_parser import extract_changed_identifiers
from app.services.graph_builder import build_graph

# The exact hunk shape of PR #151: git puts the previous def (create_order) in the @@ header and the
# edited function's own def line is unchanged context.
PR151 = '''diff --git a/src/orders.py b/src/orders.py
index ffeb8f7..73fddec 100644
--- a/src/orders.py
+++ b/src/orders.py
@@ -27,5 +27,8 @@ def create_order(user_id: str, token: str, items: list, quantity: int) -> dict:

 def cancel_order(order_id: str, token: str, reason: str = "") -> dict:
     """Cancel an existing order."""
+    if not isinstance(order_id, str) or order_id.strip() == "":
+        raise ValueError("Order id is required")
+    order_id = order_id.strip()
     validate_token(token)
     return {"id": order_id, "status": "cancelled", "reason": reason}
'''

# PR #150 at the analyzed head: a test module defines its own cancel_order wrapper.
PR150 = '''diff --git a/tests/test_orders.py b/tests/test_orders.py
--- a/tests/test_orders.py
+++ b/tests/test_orders.py
@@ -1,3 +1,12 @@
+import pytest
+from src.orders import cancel_order as _cancel_order, create_order
+
+
+def cancel_order(order_id, token, **kwargs):
+    if not order_id.strip():
+        raise ValueError("Order id is required")
+    return _cancel_order(order_id, token, **kwargs)
+
+
 def test_create_order():
     pass
'''

# Body edit where the hunk header names a different, earlier function and the edited def is far above.
FAR = '''diff --git a/src/orders.py b/src/orders.py
--- a/src/orders.py
+++ b/src/orders.py
@@ -40,4 +40,4 @@ def cancel_order(order_id, token):
     validate_token(token)
-    return {"id": order_id}
+    return {"id": order_id, "ok": True}

'''

BOM_SRC = {
    "src/auth.py": "﻿def validate_token(token):\n    return token\n",
    "src/orders.py": (
        "﻿from src.auth import validate_token\n\n\n"
        "def cancel_order(order_id, token):\n    validate_token(token)\n    return order_id\n"
    ),
    "src/billing.py": (
        "﻿from src.orders import cancel_order\n\n\n"
        "def refund(order_id, token):\n    return cancel_order(order_id, token)\n"
    ),
}


def test_body_only_edit_marks_the_function_changed():
    assert extract_changed_identifiers(PR151) == ["src.orders.cancel_order"]


def test_body_edit_found_through_the_hunk_header_alone():
    assert extract_changed_identifiers(FAR) == ["src.orders.cancel_order"]


def test_module_level_edit_after_a_function_marks_nothing():
    diff = (
        "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
        "@@ -5,4 +5,4 @@ def f(a):\n     return a\n \n-LIMIT = 1\n+LIMIT = 2\n \n"
    )
    assert extract_changed_identifiers(diff) == []


def test_added_def_is_still_reported_once():
    diff = (
        "diff --git a/src/x.py b/src/x.py\n--- a/src/x.py\n+++ b/src/x.py\n"
        "@@ -1,1 +1,4 @@\n+def g():\n+    return 1\n+\n x = 1\n"
    )
    assert extract_changed_identifiers(diff) == ["src.x.g"]


def test_bom_prefixed_sources_parse_and_the_body_edit_reaches_dependents():
    graph = build_graph(BOM_SRC)
    assert {n["id"] for n in graph["nodes"]} >= {"src.orders.cancel_order", "src.auth.validate_token"}
    blast = trace(extract_changed_identifiers(PR151), graph)
    assert blast["directly_changed"] == ["src.orders.cancel_order"]
    assert "src.billing.refund" in blast["depth_1_impacted"]


def test_test_file_function_never_resolves_to_the_same_named_src_function():
    graph = build_graph(BOM_SRC)
    ids = extract_changed_identifiers(PR150)
    assert "tests.test_orders.cancel_order" in ids
    blast = trace(ids, graph)
    assert blast["directly_changed"] == []
    assert blast["depth_1_impacted"] == [] and blast["risk_score"] == 0


def test_module_suffix_and_exact_ids_still_resolve():
    graph = build_graph(BOM_SRC)
    assert trace(["orders.cancel_order"], graph)["directly_changed"] == ["src.orders.cancel_order"]
    assert trace(["src.orders.cancel_order"], graph)["directly_changed"] == ["src.orders.cancel_order"]
    assert trace(["cancel_order"], graph)["directly_changed"] == ["src.orders.cancel_order"]


def _diag(linked):
    return {"linked_issue": linked, "intent_alignment": {}, "blast_radius": {}}


def test_pseudo_issue_without_a_number_never_prints_none():
    pseudo = {"number": None, "title": "Add email validation", "requirements": []}
    review = format_review_markdown(_diag(pseudo), {"severity": "LOW"})
    prompt = generate_composer_prompt(_diag(pseudo), {})
    assert "#None" not in review and "#None" not in prompt
    assert "PR description: Add email validation" in review
    assert "Requirements from the PR description" in prompt


def test_numbered_issue_and_no_issue_are_unchanged():
    assert "Linked issue: #12" in format_review_markdown(_diag({"number": 12, "title": "t"}), {})
    assert "Linked issue: No issue linked" in format_review_markdown(_diag(None), {})
    assert "issue #12" in generate_composer_prompt(_diag({"number": 12}), {})
