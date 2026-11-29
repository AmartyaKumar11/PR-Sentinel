"""Calls inside anonymous callbacks of a test file are attributed to one per-file test node."""

from app.agent.tools.setup import build_tool_registry
from app.services.blast_radius import trace
from app.services.coverage import compute_coverage
from app.services.graph_builder import build_graph

API = """
const create_order = ((i: number) => i) as (i: number) => number;
export function createOrder(i: number): number { return create_order(i); }
export function charge(i: number): number { return i; }
export function login(i: number): number { return i; }
"""

FLAT = """
import { createOrder } from "../src/client/apiClient";
it("posts", async () => {
  createOrder(1);
});
"""

NESTED = """
import { createOrder, charge } from "../src/client/apiClient";
describe("api client", () => {
  describe("orders", () => {
    it("posts", async () => {
      createOrder(1);
    });
  });
  test("charges", () => { charge(2); });
});
"""

NAMED = """
import { login } from "../src/client/apiClient";
function mockFetch() { login(3); }
describe("x", () => { it("y", () => { mockFetch(); }); });
"""

SRC_CALLBACK = """
import { charge } from "./apiClient";
export const handlers = [1, 2].map((n) => charge(n));
setTimeout(() => { charge(1); }, 0);
"""


def test_it_callback_marks_the_function_tested():
    cov = compute_coverage({"src/client/apiClient.ts": API, "tests/client.test.ts": FLAT})
    assert cov["complete"]
    assert "client.apiClient.createOrder" in cov["covered"]
    assert "client.apiClient.charge" not in cov["covered"]


def test_node_is_named_after_the_test_module():
    g = build_graph({"src/client/apiClient.ts": API, "tests/client.test.ts": FLAT})
    node = next(n for n in g["nodes"] if n["file"] == "tests/client.test.ts")
    assert node["id"] == "tests.client.test"
    assert {"from": "tests.client.test", "to": "client.apiClient.createOrder", "type": "calls"} in g["edges"]


def test_nested_describe_it_and_test_are_attributed():
    cov = compute_coverage({"src/client/apiClient.ts": API, "tests/client.test.ts": NESTED})
    assert {"client.apiClient.createOrder", "client.apiClient.charge"} <= set(cov["covered"])


def test_named_function_behaviour_is_unchanged():
    g = build_graph({"src/client/apiClient.ts": API, "tests/client.test.ts": NAMED})
    edges = {(e["from"], e["to"]) for e in g["edges"]}
    assert ("tests.client.test.mockFetch", "client.apiClient.login") in edges  # still its own caller
    assert ("tests.client.test", "client.apiClient.login") not in edges
    assert ("tests.client.test", "tests.client.test.mockFetch") in edges  # the callback calls the helper


def test_anonymous_callback_in_src_creates_no_test_node():
    g = build_graph({"src/client/apiClient.ts": API, "src/client/handlers.ts": SRC_CALLBACK})
    ids = {n["id"] for n in g["nodes"]}
    assert "client.handlers" not in ids
    assert not any(e["from"] == "client.handlers" for e in g["edges"])


def test_test_nodes_never_reach_impacted_lists_risk_or_depgraph():
    files = {"src/client/apiClient.ts": API, "tests/client.test.ts": FLAT}
    with_tests = build_graph(files)
    src_only = build_graph({"src/client/apiClient.ts": API})
    # blast radius reads the src-only graph, so the tracer sees no test node and the result is the same
    plain = trace(["client.apiClient.createOrder"], src_only)
    assert not any(n.startswith("tests.") for n in plain["depth_1_impacted"] + plain["depth_2_impacted"])
    assert plain["depth_1_impacted"] == []
    # even if a test graph were handed to the tracer, coverage never alters impacted names or risk inputs
    cov = compute_coverage(files)
    a = trace(["client.apiClient.createOrder"], src_only, coverage=cov)
    b = trace(["client.apiClient.createOrder"], src_only, coverage=None)
    assert a["impacted"] == b["impacted"] == []
    assert a["risk_score"] == b["risk_score"]
    assert "tests.client.test" in {n["id"] for n in with_tests["nodes"]}  # present only in the coverage graph


async def test_depgraph_tool_drops_test_files_even_with_empty_filter(monkeypatch):
    class GH:
        owner = repo = None

        async def get_file_tree(self, o, r, ref, pf=""):
            return ["src/client/apiClient.ts", "tests/client.test.ts"]

        async def fetch_source(self, o, r, p, ref, mb):
            return {"src/client/apiClient.ts": API, "tests/client.test.ts": FLAT}[p]

    from app.services import cache

    async def noop_get(k):
        return None

    async def noop_set(k, v, expires_at=None):
        return None

    monkeypatch.setattr(cache, "cache_get", noop_get)
    monkeypatch.setattr(cache, "cache_set", noop_set)
    reg = build_tool_registry("o", "r", gh=GH())
    graph = await reg.execute("build_dependency_graph", ref="sha", path_filter="")
    assert {n["file"] for n in graph["nodes"]} == {"src/client/apiClient.ts"}
