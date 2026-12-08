#!/usr/bin/env python3
"""Agent triage of Antelope findings in CI: plan the batches, then rank the verdicts.

    plan  group a report's findings into root causes, reuse cached verdicts for roots whose
          code is unchanged, and split the rest into batches for one agent each
    rank  validate the agents' verdicts, merge them with the cached ones, and rank every
          root cause by urgency (Markdown for the job summary and PR comment, JSON, cache)

Verdicts are untrusted model output: every field is checked against the taxonomy and all
text is length-capped and escaped before it reaches Markdown. Standard library only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import pathlib
import sys
import tomllib

HERE = pathlib.Path(__file__).resolve().parent
TAXONOMY = HERE / "taxonomy.toml"
KINDS = HERE / "kinds.md"
# The agent's instructions are the gh-aw workflow's prompt body.
INSTRUCTIONS = HERE.parent / "workflows" / "antelope-triage.md"

MAX_OCCURRENCES = 6
MAX_SITES = 4
MAX_WITNESS = 12
CONFIDENCE = ("high", "medium", "low")


# ---------------------------------------------------------------- shared


def load_json(path: str | pathlib.Path):
    return json.loads(pathlib.Path(path).read_text())


def findings_of(report) -> list[dict]:
    """The findings of a `-f json-v1` report or a `-f json` array."""
    return report["findings"] if isinstance(report, dict) else report


def taxonomy() -> dict:
    return tomllib.loads(TAXONOMY.read_text())


def reasons_by_verdict(tax: dict) -> dict[str, list[str]]:
    return {v: list(d["reasons"]) for v, d in tax["verdict"].items()}


def prompt_version() -> str:
    """Changes whenever anything the agent reads changes, so cached verdicts expire."""
    h = hashlib.sha256()
    for f in (TAXONOMY, KINDS, INSTRUCTIONS):
        h.update(f.read_bytes() if f.exists() else b"")
    return "P" + h.hexdigest()[:10]


def group_roots(findings: list[dict]) -> dict[str, list[dict]]:
    roots: dict[str, list[dict]] = {}
    for f in findings:
        rid = f.get("root_id") or f"{f['family']}|{f['kind']}|{f['detail']}"
        roots.setdefault(rid, []).append(f)
    return roots


def code_fingerprint(findings: list[dict]) -> str:
    """The code a root's verdict was about: its findings' line hashes (or contexts)."""
    parts = sorted({f.get("line_hash") or f.get("location", "") for f in findings})
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def cache_key(root_id: str, findings: list[dict], pv: str) -> str:
    return f"{root_id}|{code_fingerprint(findings)}|{pv}"


def clip(s, n: int) -> str:
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[: n - 1] + "…"


def short_fn(name: str) -> str:
    """`a::<impl Task<P>>::f` -> `Task::f`, `x::Net::<P>::accept` -> `Net::accept`: a
    qualified path keeps its type's name, other generic arguments go, two segments stay."""
    out, rest = "", name
    while (open_ := rest.find("<")) >= 0:
        head, tail = rest[:open_], rest[open_:]
        depth, close = 0, None
        for i, c in enumerate(tail):
            depth += c == "<"
            depth -= c == ">"
            if depth == 0:
                close = i
                break
        if close is None:
            break
        inner = tail[1:close]
        if head.endswith("::") and (inner.startswith("impl ") or " as " in inner):
            ty = inner.removeprefix("impl ").split(" as ")[0]
            out += head + short_fn(ty).split("::")[-1]
        else:
            out += head.removesuffix("::")
        rest = tail[close + 1:]
    parts = [p for p in (out + rest).split("::") if p]
    return "::".join(parts[-2:])


def site_text(site: dict, short: bool = False) -> str:
    at = site.get("at", {})
    text = f"{at.get('file')}:{at.get('line')}"
    role = site.get("role", "")
    if role and role != "function":
        text += f" {role}"
    if site.get("function"):
        text += f" in {short_fn(site['function']) if short else site['function']}"
    if site.get("via"):
        v = site["via"][0]
        text += f" (via call at {v.get('file')}:{v.get('line')})"
    return text


def slim_root(root_id: str, findings: list[dict]) -> dict:
    """What an agent needs to judge a root cause, bounded in size."""
    first = findings[0]
    occurrences = []
    for f in findings[:MAX_OCCURRENCES]:
        occurrences.append({
            "location": clip(f.get("location"), 400),
            "operations": [site_text(s) for s in f.get("locations", [])[:MAX_SITES]],
            "witness": [clip(w, 300) for w in f.get("witness", [])[:MAX_WITNESS]],
            "flags": f.get("flags", []),
            "evidence": f.get("evidence"),
        })
    out = {
        "root_id": root_id,
        "family": first["family"],
        "kind": first["kind"],
        "detail": clip(first["detail"], 600),
        "n_findings": len(findings),
        "new_in_this_change": any(f.get("baseline_state") == "new" for f in findings),
        "occurrences": occurrences,
    }
    if len(findings) > MAX_OCCURRENCES:
        out["more_occurrences"] = len(findings) - MAX_OCCURRENCES
    return out


def taxonomy_markdown(tax: dict) -> str:
    out = []
    for v, d in tax["verdict"].items():
        out.append(f"### `{v}` — {d['description']}\n")
        out += [f"- `{r}`: {text}" for r, text in d["reasons"].items()]
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- plan


def plan(args) -> int:
    report = load_json(args.report)
    roots = group_roots(findings_of(report))
    pv = prompt_version()
    cache = load_json(args.cache) if args.cache and pathlib.Path(args.cache).exists() else {}
    if not isinstance(cache, dict) or cache.get("prompt_version") != pv:
        cache = {"prompt_version": pv, "verdicts": {}}

    cached, pending = {}, []
    for rid, fs in sorted(roots.items()):
        key = cache_key(rid, fs, pv)
        hit = cache["verdicts"].get(key)
        if hit:
            cached[rid] = hit
        else:
            pending.append(slim_root(rid, fs))
    # Newest first, so a capped run spends its agents where a PR changed something.
    pending.sort(key=lambda r: (not r["new_in_this_change"], r["family"], r["root_id"]))
    skipped = []
    if args.max_roots is not None and len(pending) > args.max_roots:
        skipped = [r["root_id"] for r in pending[args.max_roots:]]
        pending = pending[: args.max_roots]

    out = pathlib.Path(args.out)
    (out / "batches").mkdir(parents=True, exist_ok=True)
    batches = []
    for i in range(0, len(pending), args.batch_size):
        name = f"b{len(batches) + 1:03d}"
        roots_in = pending[i : i + args.batch_size]
        (out / "batches" / f"{name}.json").write_text(json.dumps(
            {"batch": name, "roots": roots_in}, indent=1, ensure_ascii=False))
        batches.append({"batch": name, "lane": len(batches) % args.lanes,
                        "roots": [r["root_id"] for r in roots_in]})

    tax = taxonomy()
    (out / "taxonomy.md").write_text(taxonomy_markdown(tax))
    (out / "kinds.md").write_text(KINDS.read_text())
    (out / "plan.json").write_text(json.dumps({
        "prompt_version": pv,
        "batches": batches,
        "cached": cached,
        "skipped": skipped,
        "context": args.context,
    }, indent=1))
    print(f"{len(roots)} root causes: {len(cached)} cached, {len(pending)} to triage in "
          f"{len(batches)} batches, {len(skipped)} over the cap")
    if args.github_output:
        with open(args.github_output, "a") as gh:
            gh.write(f"batches={json.dumps([b['batch'] for b in batches])}\n")
            gh.write(f"lanes={json.dumps([b['lane'] for b in batches])}\n")
            gh.write(f"count={len(batches)}\n")
    return 0


# ---------------------------------------------------------------- validate


def valid_verdicts(raw, batch_roots: set[str], rbv: dict[str, list[str]]) -> tuple[dict, list[str]]:
    """Keep well-formed verdicts for this batch's roots, capped and stripped of extras."""
    problems = []
    if isinstance(raw, dict):
        raw = raw.get("verdicts", [])
    if not isinstance(raw, list):
        return {}, ["verdicts are not a list"]
    kept = {}
    for v in raw:
        if not isinstance(v, dict):
            problems.append("non-object verdict")
            continue
        rid = v.get("root_id")
        if rid not in batch_roots:
            problems.append(f"verdict for a root not in the batch: {clip(rid, 40)}")
            continue
        verdict, reason = v.get("verdict"), v.get("reason")
        if verdict not in rbv or reason not in rbv[verdict]:
            problems.append(f"{rid}: invalid verdict/reason {clip(verdict, 30)}/{clip(reason, 30)}")
            continue
        conf = v.get("confidence") if v.get("confidence") in CONFIDENCE else "low"
        evidence = []
        for e in (v.get("evidence") or [])[:5]:
            if isinstance(e, dict):
                evidence.append({"at": clip(e.get("at"), 160), "snippet": clip(e.get("snippet"), 300)})
        dup = v.get("duplicate_of")
        kept[rid] = {
            "verdict": verdict,
            "reason": reason,
            "confidence": conf,
            "duplicate_of": dup if dup in batch_roots else None,
            "summary": clip(v.get("summary"), 600),
            "witness_or_refuter": clip(v.get("witness_or_refuter"), 1500),
            "evidence": evidence,
            "follow_up": clip(v.get("follow_up"), 400),
        }
    missing = batch_roots - kept.keys()
    if missing:
        problems.append(f"{len(missing)} roots without a valid verdict")
    return kept, problems


# ---------------------------------------------------------------- rank

BASE = {"TRUE_POSITIVE": 100, "UNKNOWN": 55, None: 50, "BENIGN": 15, "FP_CONTEXT": 10,
        "FP_ANTELOPE": 5}
FAMILY = {"deadlock": 10, "wakeup": 8, "atomicity": 6, "barrier": 6, "seqcst": 4,
          "handshake": 4, "ordering": 2}
TIERS = [
    ("act", "Act on these", "Real defects the agents could construct a witness for."),
    ("review", "Needs a human", "Undecided by the agent, or not triaged."),
    ("low", "Probably fine", "Benign, or needs a spec/annotation rather than a code fix."),
    ("noise", "Analyzer noise", "Antelope mis-models the code; feeds analyzer work, not LiteBox's."),
]


def urgency(verdict: dict | None, family: str, new: bool, n: int) -> float:
    v = verdict["verdict"] if verdict else None
    conf = verdict["confidence"] if verdict else "low"
    score = BASE[v]
    if v == "TRUE_POSITIVE":
        score += {"high": 20, "medium": 10, "low": 0}[conf]
    elif v in ("BENIGN", "FP_CONTEXT", "FP_ANTELOPE"):
        # A doubtful dismissal deserves a second look before a confident one.
        score += {"high": 0, "medium": 5, "low": 12}[conf]
    score += FAMILY.get(family, 0) + (15 if new else 0) + min(5.0, math.log2(n + 1))
    return round(score, 1)


def tier_of(verdict: dict | None) -> str:
    v = verdict["verdict"] if verdict else None
    if v == "TRUE_POSITIVE":
        return "act" if verdict["confidence"] != "low" else "review"
    if v in (None, "UNKNOWN"):
        return "review"
    return "noise" if v == "FP_ANTELOPE" else "low"


def md(s, n: int = 200) -> str:
    """Untrusted text made safe for a Markdown table cell: no HTML, mentions, or breaks."""
    s = clip(s, n)
    for a, b in (("&", "&amp;"), ("<", "&lt;"), (">", "&gt;"), ("|", "\\|"), ("\n", " "),
                 ("\r", " "), ("@", "@​"), ("`", "'")):
        s = s.replace(a, b)
    return s


def rank(args) -> int:
    report = load_json(args.report)
    plan_ = load_json(args.plan)
    tax = taxonomy()
    rbv = reasons_by_verdict(tax)
    pv = plan_["prompt_version"]
    roots = group_roots(findings_of(report))

    fresh, problems = {}, []
    verdict_dir = pathlib.Path(args.verdicts)
    for b in plan_["batches"]:
        path = verdict_dir / b["batch"] / "verdicts.json"
        if not path.exists():
            problems.append(f"{b['batch']}: no verdicts (agent failed or timed out)")
            continue
        try:
            raw = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            problems.append(f"{b['batch']}: not JSON ({e})")
            continue
        kept, issues = valid_verdicts(raw, set(b["roots"]), rbv)
        fresh.update(kept)
        problems += [f"{b['batch']}: {i}" for i in issues]

    ranked = []
    for rid, fs in roots.items():
        first = fs[0]
        verdict = fresh.get(rid) or plan_["cached"].get(rid)
        source = "this run" if rid in fresh else ("cache" if rid in plan_["cached"] else "none")
        new = any(f.get("baseline_state") == "new" for f in fs)
        primary = next((f["locations"][0] for f in fs if f.get("locations")), None)
        ranked.append({
            "root_id": rid,
            "urgency": urgency(verdict, first["family"], new, len(fs)),
            "tier": tier_of(verdict),
            "family": first["family"],
            "kind": first["kind"],
            "detail": first["detail"],
            "findings": len(fs),
            "new": new,
            "where": site_text(primary, short=True) if primary else first.get("location", ""),
            "verdict": verdict,
            "verdict_source": source,
        })
    ranked.sort(key=lambda r: (-r["urgency"], r["root_id"]))

    # The cache keeps the verdicts of roots still reported, at the code they judged.
    cache = {"prompt_version": pv, "verdicts": {}}
    for rid, fs in roots.items():
        v = fresh.get(rid) or plan_["cached"].get(rid)
        if v:
            cache["verdicts"][cache_key(rid, fs, pv)] = v

    out = pathlib.Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "ranked.json").write_text(json.dumps(
        {"prompt_version": pv, "problems": problems, "roots": ranked}, indent=1, ensure_ascii=False))
    (out / "cache.json").write_text(json.dumps(cache, indent=1, ensure_ascii=False))
    (out / "summary.md").write_text(render(ranked, problems, plan_, limit=None))
    (out / "comment.md").write_text(render(ranked, problems, plan_, limit=args.comment_rows))
    counts = {t: sum(r["tier"] == t for r in ranked) for t, *_ in TIERS}
    print(f"ranked {len(ranked)} root causes: {counts}; {len(fresh)} judged this run; "
          f"{len(problems)} problems")
    return 0


def render(ranked: list[dict], problems: list[str], plan_: dict, limit: int | None) -> str:
    by_tier = {t: [r for r in ranked if r["tier"] == t] for t, *_ in TIERS}
    judged = sum(r["verdict_source"] == "this run" for r in ranked)
    cached = sum(r["verdict_source"] == "cache" for r in ranked)
    out = [
        "## Antelope triage, ranked by urgency\n",
        f"{len(ranked)} root causes ({sum(r['findings'] for r in ranked)} findings): "
        + ", ".join(f"**{len(by_tier[t])} {title.lower()}**" if t == "act" else
                    f"{len(by_tier[t])} {title.lower()}" for t, title, _ in TIERS)
        + f". Verdicts: {judged} from agents this run, {cached} cached"
        + (f", {len(plan_['skipped'])} over the per-run cap" if plan_.get("skipped") else "")
        + ".\n",
    ]
    for t, title, blurb in TIERS:
        rows = by_tier[t]
        if not rows:
            continue
        shown = rows if limit is None else rows[:limit]
        collapse = t in ("low", "noise")
        head = f"{title} ({len(rows)})"
        out.append(f"<details><summary><b>{head}</b></summary>\n" if collapse else f"### {head}\n")
        out.append(f"{blurb}\n")
        out.append("| # | Urgency | Root | Kind | Subject | Where | Verdict | Why |")
        out.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        for i, r in enumerate(shown, 1):
            v = r["verdict"]
            verdict = (f"{v['verdict']} ({v['confidence']}, {v['reason']})" if v else "not triaged")
            why = v["summary"] if v else ""
            new = " 🆕" if r["new"] else ""
            out.append(
                f"| {i} | {r['urgency']} | `{r['root_id']}`{new} | {r['kind']} | "
                f"{md(r['detail'], 60)} | {md(r['where'], 90)} | {md(verdict, 60)} | {md(why, 220)} |")
        if limit is not None and len(rows) > limit:
            out.append(f"\n…and {len(rows) - limit} more in the run's job summary.")
        out.append("\n</details>\n" if collapse else "")
    if problems:
        out.append("<details><summary>Triage problems</summary>\n")
        out += [f"- {md(p, 200)}" for p in problems[:30]]
        out.append("\n</details>\n")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- main


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--report", required=True)
    pl.add_argument("--cache")
    pl.add_argument("--out", required=True)
    pl.add_argument("--batch-size", type=int, default=5)
    pl.add_argument("--lanes", type=int, default=4)
    pl.add_argument("--max-roots", type=int)
    pl.add_argument("--context", type=json.loads, default={},
                    help="JSON passed through to the ranker (run id, sha, PR number)")
    pl.add_argument("--github-output")
    rk = sub.add_parser("rank")
    rk.add_argument("--report", required=True)
    rk.add_argument("--plan", required=True)
    rk.add_argument("--verdicts", required=True, help="directory of <batch>/verdicts.json")
    rk.add_argument("--out", required=True)
    rk.add_argument("--comment-rows", type=int, default=15)
    args = p.parse_args(argv)
    return plan(args) if args.cmd == "plan" else rank(args)


if __name__ == "__main__":
    sys.exit(main())
