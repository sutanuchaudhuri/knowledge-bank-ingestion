"""Canonical sources of a Socratic draft read from ``mb-content`` (requirement 70 C5: never from ``core.*``, ``pedagogy.*`` or
``activity.definition``). The DynamoDB counterpart of ``socratic_service.dependency_snapshot``, ``socratic_preview.bind_activity``
and ``socratic_service.resources``: same snapshot shape and hash recipes (so drafts migrated from PostgreSQL stay fresh), plus the
``ConditionCheck`` ops that pin what was read to the transaction that saves it.

Known divergence: an mb-content ACT item carries no ``source_problem_id``, so the "activity belongs to a different source problem"
check cannot run here. Resource search is by exact problem code or a catalogue listing; free text goes through S3 Vectors (not wired).
"""
from __future__ import annotations

from mathbank_rest.models.ddb.content import (
    ContentAct,
    ContentProblem,
    ContentRouteptr,
    ContentRouterel,
    ContentSolution,
)
from mathbank_rest.socratic_auth import fail
from mathbank_rest.socratic_contracts import Node, Program, content_digest
from mathbank_rest.socratic_preview import BindingError, activity_snapshot
from mathbank_rest.stores import ddb, typed
from mathbank_rest.stores.socratic.errors import SocraticConflict

MAX_SCAN_PAGES = 5


def _problem_pk(code: str) -> str:
    return f"PROBLEM#{code}"


def _stale(code: str, message: str, status: int = 409) -> SocraticConflict:
    return SocraticConflict(status, code, message)


def _solutions(code: str) -> list[ContentSolution]:
    out, token = [], None
    for _ in range(MAX_SCAN_PAGES):
        page = typed.query(ContentSolution, _problem_pk(code), sk_begins="KEY#SOLUTION#", limit=50, next_token=token)
        out += page.items
        token = page.next_token
        if not token:
            break
    return out


def dependency_snapshot(program: Program, domain: str, strategy: dict) -> tuple[dict, list[ddb.TxOp]]:
    """``(dependencies, guards)``: the PostgreSQL snapshot shape, and the checks that keep it true until the write commits."""
    if not strategy or strategy["domain"] != domain:
        raise fail(422, "SOCRATIC_STRATEGY_MISMATCH", "Choose a strategy in this workflow's domain.")
    result: dict = {"strategy": strategy, "source": {}}
    guards: list[ddb.TxOp] = []
    source = program.source
    if not source.problem_code:
        return result, guards
    problem = typed.get(ContentProblem, _problem_pk(source.problem_code), "META", consistent=True)
    if problem is None or problem.visibility != "ACTIVE":
        raise fail(422, "SOCRATIC_SOURCE_INVALID", "The selected source problem is unavailable.")
    statement = problem.resolve("statement_text")
    result["source"] = {"problem_id": str(problem.problem_id), "problem_code": source.problem_code,
                        "statement_hash": content_digest(statement)}
    guards.append(ddb.Check("content", problem.PK, "META", ddb.Cond("content_sha256 = :h", values={":h": problem.content_sha256}),
                            _stale("SOCRATIC_SOURCE_STALE", "Source content changed; explicitly reselect its revision.")))
    if not source.solution_id:
        return result, guards
    solution = next((s for s in _solutions(source.problem_code) if str(s.solution_id) == str(source.solution_id)), None)
    if solution is None or solution.revision != source.solution_revision:
        raise fail(409, "SOCRATIC_SOURCE_STALE", "Solution revision changed or does not belong to this problem.")
    markdown, latex = solution.resolve("body_markdown"), solution.resolve("body_latex")
    row = {"solution_id": str(solution.solution_id), "revision": solution.revision, "body_markdown": markdown, "body_latex": latex,
           "verification_status": solution.verification_status,
           "source": (markdown or "").strip(" ") or latex}   # coalesce(nullif(trim(body_markdown), ''), body_latex)
    result["source"].update({"solution_id": str(source.solution_id), "solution_revision": solution.revision,
                             "solution_hash": content_digest(row)})
    guards.append(ddb.Check("content", solution.PK, solution.SK, ddb.Cond("content_sha256 = :h", values={":h": solution.content_sha256}),
                            _stale("SOCRATIC_SOURCE_STALE", "Source content changed; explicitly reselect its revision.")))
    if not source.route_release_id:
        return result, guards
    route = typed.get(ContentRouterel, f"ROUTEREL#{source.route_release_id}", "META", consistent=True)
    if (route is None or route.status != "PUBLISHED" or str(route.solution_id) != str(source.solution_id)
            or str(route.problem_id) != str(problem.problem_id)):
        raise fail(409, "SOCRATIC_ROUTE_INVALID", "The route must be published and match the exact problem/solution.")
    from mathbank_rest.route_compiler import source_hash

    current = source_hash({"solution_id": str(source.solution_id), "statement_text": statement, "source": row["source"],
                           "verification_status": row["verification_status"]})
    if route.source_hash != current:
        raise fail(409, "SOCRATIC_ROUTE_STALE", "The published route predates the current source; choose a current release.")
    result["source"]["route"] = {"route_release_id": str(source.route_release_id), "content_hash": route.source_content_hash,
                                 "source_hash": route.source_hash, "status": route.status}
    guards.append(ddb.Check("content", route.PK, "META", ddb.Cond("#st = :p AND source_hash = :sh", {"#st": "status"},
                                                                 {":p": "PUBLISHED", ":sh": route.source_hash}),
                            _stale("SOCRATIC_ROUTE_STALE", "The published route changed; choose a current release.")))
    return result, guards


def bind_activity(node: Node, problem_id: str | None) -> tuple[dict, ddb.TxOp]:
    """The private scoring snapshot of a node's activity and the check that the activity is unchanged at commit time."""
    from mathbank_rest.socratic_preview import _activity_uuid
    from mathbank_rest.stores.content.learning import LearningDynamoDB

    activity_id = _activity_uuid(node.activity_ref or "")
    act = typed.get(ContentAct, f"ACT#{activity_id}", "META", consistent=True)
    key = LearningDynamoDB().get_activity_key(None, str(activity_id)) if act is not None else None
    if act is None or key is None:
        raise BindingError("activity is missing or inactive")
    snapshot = activity_snapshot({"activity_id": str(act.activity_id), "activity_type": act.activity_type,
                                  "prompt": act.resolve("prompt"), "options": act.resolve("options") or [],
                                  "correctness_policy": key["correctness_policy"], "status": act.status,
                                  "source_problem_id": None}, problem_id)
    guard = ddb.Check("content", act.PK, "META", ddb.Cond("#st = :a AND content_sha256 = :h", {"#st": "status"},
                                                           {":a": "ACTIVE", ":h": act.content_sha256}),
                      SocraticConflict(422, "SOCRATIC_ACTIVITY_UNSUPPORTED", f"Node {node.key}: activity changed; restart the preview."))
    return snapshot, guard


def activity_findings(program: Program, problem_id: str | None) -> list[str]:
    findings = []
    for node in program.nodes:
        if node.activity_ref:
            try:
                bind_activity(node, problem_id)
            except BindingError as exc:
                findings.append(f"Node {node.key}: {exc}.")
    return findings


def snapshot_all(program: Program, problem_id: str | None) -> tuple[dict, list[ddb.TxOp]]:
    snapshot, guards = {}, []
    for node in program.nodes:
        if node.activity_ref:
            try:
                snapshot[node.key], guard = bind_activity(node, problem_id)
            except BindingError as exc:
                raise fail(422, "SOCRATIC_ACTIVITY_UNSUPPORTED", f"Node {node.key}: {exc}.") from None
            guards.append(guard)
    return snapshot, guards


def resources(q: str, limit: int, offset: int) -> dict:
    """Source catalogue for the Studio picker: statements and solution/route references only, never solution bodies."""
    from mathbank_rest.stores.content.catalog import CatalogDynamoDB

    if q:
        codes = [c for c in dict.fromkeys((q.strip(), q.strip().upper())) if c][:2]
        problems = typed.batch_get(ContentProblem, [(_problem_pk(c), "META") for c in codes], consistent=False)
        has_more, window = False, problems[:1]
    else:
        rows = CatalogDynamoDB().list_problems(limit=limit + 1, offset=offset)
        has_more = len(rows) > limit
        found = {p.canonical_code: p for p in typed.batch_get(
            ContentProblem, [(_problem_pk(r["canonical_code"]), "META") for r in rows[:limit]], consistent=False)}
        window = [found[r["canonical_code"]] for r in rows[:limit] if r["canonical_code"] in found]
    out = []
    for problem in window:
        if problem.visibility != "ACTIVE":
            continue
        code = problem.canonical_code
        solutions = sorted(_solutions(code), key=lambda s: str(s.solution_id))
        pointers = typed.query(ContentRouteptr, _problem_pk(code), sk_begins="ROUTE#", limit=100).items
        releases = typed.batch_get(ContentRouterel, [(f"ROUTEREL#{p.route_release_id}", "META") for p in pointers], consistent=False)
        out.append({"problem_id": str(problem.problem_id), "canonical_code": code, "statement_text": problem.resolve("statement_text"),
                    "solutions": [{"solution_id": str(s.solution_id), "revision": s.revision, "verification_status": s.verification_status}
                                  for s in solutions],
                    "routes": [{"route_release_id": str(r.route_release_id), "solution_id": str(r.solution_id), "status": r.status,
                                "approach_name": r.approach_name}
                               for r in sorted(releases, key=lambda r: str(r.route_release_id)) if r.status == "PUBLISHED"]})
    return {"resources": out, "has_more": has_more}

