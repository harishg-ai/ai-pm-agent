"""Accuracy eval: test meetings with known correct answers, run through the real pipeline code.

    uv run python -m eval.run_eval              # call the AI (costs a few cents per case), score, cache the output
    uv run python -m eval.run_eval --replay     # re-score cached AI output (no AI call): use after changing checks
    uv run python -m eval.run_eval --case 02    # one case

Measures: action items caught (recall) and invented (false positives), owner and due-date accuracy, owners the
agent wrongly filled in when none was said, scope changes spotted, status changes matched to the right Jira
issue, RAID entries found (and updates recognised as updates), decisions found.
Rerun after every change to prompts or AI models; results land in eval/results/.
"""
import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "eval.db")  # isolated DB, before app imports
os.environ["BACKGROUND_JOBS"] = "0"
sys.path.insert(0, str(HERE.parent))

from app import pipeline  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.db import all_, dumps, init_db, loads, run, tx  # noqa: E402
from app.llm import extract  # noqa: E402
from app.schemas import MeetingExtraction  # noqa: E402
from app.transcript import parse_transcript  # noqa: E402


def seed(case: dict) -> tuple[dict, dict, list[dict]]:
    with tx() as c:
        for t in ("history", "drafts", "transcript_lines", "meetings", "project_members", "users", "projects", "jira_cache",
                  "code_activity", "raid"):
            c.execute(f"DELETE FROM {t}")
    pid = run("INSERT INTO projects(name, agreed_scope, jira_project_key) VALUES (?,?,?)", "Customer Portal", case["scope"], "CPR")
    for i, m in enumerate(case["members"]):
        uid = run("INSERT INTO users(email,name,role,password_hash,aliases) VALUES (?,?,?,?,?)",
                  f"u{i}@example.test", m["name"], m["role"], hash_password("x"), m.get("aliases", ""))
        run("INSERT INTO project_members(project_id,user_id) VALUES (?,?)", pid, uid)
    for j in case["jira"]:
        run("INSERT INTO jira_cache(project_id,key,summary,status,status_category,labels) VALUES (?,?,?,?,?,'[]')",
            pid, j["key"], j["summary"], j["status"], j["status_category"])
    for g in case.get("github", []):
        keys = [k for k in pipeline.connectors.jira_keys_in(g["title"])]
        run("INSERT INTO code_activity(project_id,repo,kind,ref,title,state,jira_keys) VALUES (?,?,?,?,?,?,?)",
            pid, "org/repo", g["kind"], g["ref"], g["title"], g["state"], dumps(keys))
    for r in case.get("raid", []):
        run("INSERT INTO raid(id,project_id,type,title,status,severity) VALUES (?,?,?,?,?,?)",
            r["id"], pid, r["type"], r["title"], r["status"], r["severity"])
    mid = run("INSERT INTO meetings(project_id,source,external_id,title,started_at,status) VALUES (?,?,?,?,?,?)",
              pid, "eval", f"eval:{case['name']}", case["meeting"]["title"], case["meeting"]["started_at"], "ingested")
    lines = parse_transcript(case["transcript"], case.get("format", "auto"))
    for l in lines:
        run("INSERT INTO transcript_lines(meeting_id,idx,speaker,ts,text) VALUES (?,?,?,?,?)", mid, l["idx"], l["speaker"], l["ts"], l["text"])
    project = all_("SELECT * FROM projects WHERE id=?", pid)[0]
    meeting = all_("SELECT * FROM meetings WHERE id=?", mid)[0]
    return project, meeting, lines


def has_all(text: str, keywords: list[str]) -> bool:
    t = (text or "").lower()
    return all(k.lower() in t for k in keywords)


def score(case: dict, drafts: list[dict]) -> dict:
    exp = case["expected"]
    by_kind: dict[str, list[dict]] = {}
    for d in drafts:
        d["payload"] = loads(d["payload"], {})
        d["warnings"] = loads(d["warnings"], [])
        by_kind.setdefault(d["kind"], []).append(d)
    s = {"ai_expected": 0, "ai_caught": 0, "ai_false": 0, "owner_ok": 0, "owner_checked": 0, "owner_invented": 0,
         "due_ok": 0, "due_checked": 0, "cr_expected": 0, "cr_caught": 0, "cr_false": 0, "st_expected": 0, "st_ok": 0,
         "st_warn_expected": 0, "st_warn_ok": 0, "raid_expected": 0, "raid_caught": 0, "dec_expected": 0, "dec_caught": 0,
         "problems": []}
    actions = by_kind.get("action_item", [])
    used = set()
    for e in exp["action_items"]:
        match = next((d for d in actions if d["id"] not in used and has_all(d["payload"]["description"], e["keywords"])), None)
        if e.get("optional"):
            if match:
                used.add(match["id"])
                if match["payload"].get("owner_name") and e["owner"] is None:
                    s["owner_invented"] += 1
                    s["problems"].append(f"invented owner on '{match['payload']['description']}'")
            continue
        s["ai_expected"] += 1
        if not match:
            s["problems"].append(f"missed action item {e['keywords']}")
            continue
        used.add(match["id"])
        s["ai_caught"] += 1
        got_owner = match["payload"].get("owner_name")
        s["owner_checked"] += 1
        if got_owner == e["owner"]:
            s["owner_ok"] += 1
        else:
            if got_owner and e["owner"] is None:
                s["owner_invented"] += 1
            s["problems"].append(f"owner for {e['keywords']}: got {got_owner!r}, expected {e['owner']!r}")
        s["due_checked"] += 1
        got_due = match["payload"].get("due_date")
        if got_due == e["due"] or got_due in e.get("due_any", []):
            s["due_ok"] += 1
        else:
            s["problems"].append(f"due for {e['keywords']}: got {got_due!r}, expected {e['due']!r}")
    extra = [d for d in actions if d["id"] not in used]
    s["ai_false"] = len(extra)
    s["problems"] += [f"extra action item: {d['payload']['description']}" for d in extra]

    crs = by_kind.get("change_request", [])
    for e in exp["change_requests"]:
        s["cr_expected"] += 1
        if any(has_all(d["payload"]["request"] + " " + d["payload"]["quote"], e["keywords"]) for d in crs):
            s["cr_caught"] += 1
        else:
            s["problems"].append(f"missed change request {e['keywords']}")
    for d in crs:
        txt = (d["payload"]["request"] + " " + d["payload"]["quote"]).lower()
        if not any(has_all(txt, e["keywords"]) for e in exp["change_requests"]):
            s["cr_false"] += 1
            s["problems"].append(f"unexpected change request: {d['payload']['request']}")

    sts = by_kind.get("status_change", [])
    for e in exp["status_updates"]:
        s["st_expected"] += 1
        ok_status = [e["status"]] if "status" in e else e["status_any"]
        m = next((d for d in sts if d["payload"].get("issue_key") == e["key"]), None)
        if m and m["payload"]["proposed_status"] in ok_status:
            s["st_ok"] += 1
        else:
            s["problems"].append(f"status {e['key']}: got {m['payload'].get('proposed_status') if m else 'no draft'}, expected {ok_status}")
        # "Done" while the PR is still open must carry the warning; "In Review" already matches GitHub
        if e.get("expect_warning") and m and m["payload"].get("proposed_status") == "Done":
            s["st_warn_expected"] += 1
            if m and any("still open" in w for w in m["warnings"]):
                s["st_warn_ok"] += 1
            else:
                s["problems"].append(f"no open-PR warning on {e['key']}")

    raid = by_kind.get("raid", [])
    for e in exp["raid"]:
        s["raid_expected"] += 1
        m = next((d for d in raid if any(has_all(d["payload"]["title"] + " " + d["payload"]["description"], [k]) for k in e["keywords"])), None)
        good = m and (("update_of_existing_id" not in e or m["payload"].get("update_of_existing_id") == e["update_of_existing_id"])
                      and ("type_any" not in e or m["payload"]["type"] in e["type_any"]))
        if good:
            s["raid_caught"] += 1
        else:
            s["problems"].append(f"RAID {e['keywords']}: got {m['payload'] if m else 'nothing'}")

    minutes = by_kind.get("minutes", [{}])[0].get("payload", {}) if by_kind.get("minutes") else {}
    for e in exp["decisions"]:
        s["dec_expected"] += 1
        if any(has_all(d["text"], e["keywords"]) for d in minutes.get("decisions", [])):
            s["dec_caught"] += 1
        else:
            s["problems"].append(f"missed decision {e['keywords']}")
    return s


def pct(a: int, b: int) -> str:
    return f"{round(100 * a / b)}%" if b else "n/a"


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--replay", action="store_true", help="score cached AI output instead of calling the AI")
    ap.add_argument("--case", default="")
    args = ap.parse_args()
    init_db()
    out_dir = HERE / "results"
    out_dir.mkdir(exist_ok=True)
    totals: dict = {}
    rows = []
    cost = 0.0
    for f in sorted((HERE / "cases").glob("*.json")):
        if args.case and not f.name.startswith(args.case):
            continue
        case = json.loads(f.read_text(encoding="utf-8"))
        project, meeting, lines = seed(case)
        cache = out_dir / f"{f.stem}.extraction.json"
        if args.replay:
            if not cache.exists():
                print(f"skip {f.stem}: no cached output (run without --replay first)")
                continue
            ex = MeetingExtraction.model_validate_json(cache.read_text(encoding="utf-8"))
        else:
            ex, usage = await extract(system=pipeline.SYSTEM, user=pipeline.build_prompt(project, meeting, lines),
                                      schema=MeetingExtraction, purpose="eval", project_id=project["id"], meeting_id=meeting["id"])
            cost += usage.cost
            cache.write_text(ex.model_dump_json(indent=2), encoding="utf-8")
        pipeline.build_drafts(project, meeting, lines, ex)
        s = score(case, all_("SELECT * FROM drafts WHERE meeting_id=?", meeting["id"]))
        rows.append((f.stem, s))
        for k, v in s.items():
            if isinstance(v, int):
                totals[k] = totals.get(k, 0) + v
    if not rows:
        return
    print(f"\n{'case':28} actions  owners  dates  false+  scope  status  raid  decisions")
    for name, s in rows + [("TOTAL", totals)]:
        print(f"{name:28} {pct(s['ai_caught'], s['ai_expected']):>7} {pct(s['owner_ok'], s['owner_checked']):>7} "
              f"{pct(s['due_ok'], s['due_checked']):>6} {s['ai_false']:>7} {pct(s['cr_caught'], s['cr_expected']):>6} "
              f"{pct(s['st_ok'], s['st_expected']):>7} {pct(s['raid_caught'], s['raid_expected']):>5} {pct(s['dec_caught'], s['dec_expected']):>10}")
    print(f"\nowners invented when none was said: {totals['owner_invented']}   wrong change requests: {totals['cr_false']}   "
          f"open-PR warnings: {totals['st_warn_ok']}/{totals['st_warn_expected']}" + (f"   AI cost: ${cost:.3f}" if cost else ""))
    for name, s in rows:
        for p in s["problems"]:
            print(f"  [{name}] {p}")
    (out_dir / "summary.json").write_text(json.dumps({"cases": {n: s for n, s in rows}, "totals": totals, "cost_usd": cost}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
