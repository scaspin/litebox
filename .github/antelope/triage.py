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
import re
import urllib.parse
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


FN_START = re.compile(r"^\s*(pub(\([^)]*\))?\s+)?(default\s+)?(const\s+)?(async\s+)?(unsafe\s+)?"
                      r"(extern\s+\"[^\"]*\"\s+)?fn\s")
# The Copilot CLI hands a model only a limited amount of one command's output (a 20.8 KB batch
# was cut off), so each root's file stays near 8 KB: about 5.5 KB of it code.
CODE_BYTES_PER_ROOT = 5500
LONG_FUNCTION = 60  # longer functions show their signature and the lines around the lock
AROUND = 4
MAX_HELD = 8  # operations shown after a lock was taken, per function


def function_span(lines: list[str], line: int) -> tuple[int, int] | None:
    """1-based first and last line of the function containing (or starting at) `line`."""
    start = next((n for n in range(line, max(0, line - 300), -1)
                  if FN_START.match(lines[n - 1])), None)
    if start is None:
        return None
    depth, opened = 0, False
    for n in range(start, min(len(lines), start + 600) + 1):
        code = re.sub(r'"(\\.|[^"\\])*"|//.*$', "", lines[n - 1])
        depth += code.count("{") - code.count("}")
        opened = opened or "{" in code
        if opened and depth <= 0:
            return start, n
        if not opened and code.rstrip().endswith(";"):
            return start, n  # a declaration without a body
    return start, min(len(lines), start + 600)


class SourceTree:
    """The analyzed commit's Rust files, read once per plan."""

    def __init__(self, root: pathlib.Path):
        self.root = root.resolve()
        self._lines: dict[str, list[str]] = {}

    def lines(self, rel: str) -> list[str] | None:
        if rel not in self._lines:
            path = (self.root / rel).resolve()
            ok = path.is_relative_to(self.root) and path.is_file()
            self._lines[rel] = path.read_text(errors="replace").splitlines() if ok else None
        return self._lines[rel]

    def rust_files(self) -> list[str]:
        if not hasattr(self, "_files"):
            self._files = sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*.rs")
                                 if "target" not in p.relative_to(self.root).parts)
        return self._files


# Operations that matter while a lock is held: another lock, blocking or I/O, callbacks.
HELD_OPS = re.compile(r"\.(lock|read|write|try_\w+)\s*\(|\b(read|write|pread|pwrite|sleep|"
                      r"wait\w*|recv\w*|send\w*|join|block_on|on_\w+|notify\w*)\s*\(|"
                      r"\b\w*(mmap|mprotect|munmap)\w*\s*\(")


# Families about one atomic: what counts is every access to it, not what runs under a lock.
ATOMIC_FAMILIES = ("ordering", "seqcst", "handshake")
ATOMIC_OPS = r"load|store|swap|fetch_\w+|compare_exchange\w*|get_mut"


def excerpt(lines: list[str], span: tuple[int, int], marked: set[int],
            held: set[int] = frozenset()) -> list[str]:
    """Numbered lines of a function; long ones cut to the signature and the marked regions.
    `>>` marks lines touching the lock, `->` operations after it was taken."""
    first, last = span
    keep = set(range(first, last + 1))
    if last - first + 1 > LONG_FUNCTION:
        around = {k for m in marked for k in range(m - AROUND, m + AROUND + 1)}
        around |= set(held)
        keep = {n for n in keep if n in around} | set(range(first, min(last, first + 14) + 1)
                                                         if not marked else [first])
    text, prev = [], None
    for n in sorted(keep):
        if prev is not None and n != prev + 1:
            text.append("     …")
        tag = ">>" if n in marked else "->" if n in held else "  "
        text.append(f"{tag}{n:4}| {lines[n - 1].rstrip()[:160]}")
        prev = n
    return text


def code_context(findings: list[dict], tree: SourceTree, occurrences: int) -> list[dict]:
    """The source an agent needs to judge a root, so it need not search: each cited site's
    enclosing function, then the functions that acquire the reported lock field, or for an
    atomic, that access it. Lines that touch the field are marked `>>`; long functions are cut
    to the parts around them."""
    atomic = findings[0].get("family") in ATOMIC_FAMILIES
    split = findings[0].get("kind") == "compound-atomicity"
    field = re.split(r"\.|::", (findings[0].get("detail") or "").split(" ")[0])[-1]
    if not re.fullmatch(r"[A-Za-z_]\w*", field):
        field = ""
    uses = re.compile(rf"\b{field}\b") if field else None
    ops = ATOMIC_OPS if atomic else r"lock|read|write|try_\w+"
    acquires = re.compile(rf"\b{field}\s*\.\s*({ops})\s*\(") if field else None
    cited = [(loc["at"]["file"], loc["at"]["line"], loc.get("resolution"))
             for f in findings[:occurrences] for loc in f.get("locations", [])[:MAX_SITES]
             if (loc.get("at") or {}).get("file") and loc["at"].get("line")]
    if split:
        # The two critical sections meet in the splitting function, often as calls.
        cited = [(v["file"], v["line"], "exact") for f in findings[:occurrences]
                 for loc in f.get("locations", []) for v in loc.get("via", [])[:1]
                 if loc.get("step") == f["location"].split(" ∥ ")[0]] + cited
    sites = [(file, line, res != "function") for file, line, res in cited]
    if acquires:
        files = sorted(tree.rust_files(), key=lambda p: p not in {c[0] for c in cited})
        for rel in files:
            lines = tree.lines(rel) or []
            for n, text in enumerate(lines, 1):
                if atomic and n < len(lines):
                    # `self.ready` and its `.store(...)` are often on separate lines.
                    text += lines[n].strip() if lines[n].lstrip().startswith(".") else ""
                if acquires.search(text):
                    sites.append((rel, n, True))
    spans, budget, out, candidates = set(), CODE_BYTES_PER_ROOT, [], []
    for rel, line, exact in sites:
        lines = tree.lines(rel)
        span = function_span(lines, line) if lines and line <= len(lines) else None
        if not span or (rel, span) in spans:
            continue
        spans.add((rel, span))
        if any("#[test]" in lines[n - 1] for n in range(max(1, span[0] - 3), span[0])):
            continue  # a unit test exercises the lock; it does not decide the verdict
        marked = {n for n in range(span[0], span[1] + 1) if uses and uses.search(lines[n - 1])}
        marked |= {line} if exact else set()
        if split:
            marked |= {n for file, n, _ in cited if file == rel and span[0] <= n <= span[1]}
        taken = [n for n in marked if acquires and acquires.search(lines[n - 1])]
        if atomic:
            taken = []  # an atomic access holds nothing
        held = sorted(n for n in range(min(taken) + 1, span[1] + 1)
                      if n not in marked and HELD_OPS.search(lines[n - 1]))[:MAX_HELD] if taken else []
        name = re.search(r"\bfn\s+(\w+)", lines[span[0] - 1])
        # What decides most verdicts first: the lock taken with work done under it, then
        # the lock taken or touched, then the cited functions.
        rank = 0 if held else 1 if taken else 2 if marked else 3
        if split and any(file == rel and span[0] <= n <= span[1] for file, n, _ in cited):
            rank = -1  # the split itself decides, not other users of the lock
        candidates.append((rank, len(candidates), {
            "file": rel, "function": name.group(1) if name else "",
            "lines": f"{span[0]}-{span[1]}",
            "code": "\n".join(excerpt(lines, span, marked, set(held)))}))
    for _, _, c in sorted(candidates, key=lambda c: c[:2]):
        size = len(c["code"].encode())
        if size <= budget:
            out.append(c)
            budget -= size
    return out


def guide_markdown(guide: dict) -> str:
    out = ["# Guide", "", "What each kind claims:", ""]
    out += [f"- `{k}`: {text}" for k, text in guide["kinds"].items()]
    out += ["", "Verdicts and their allowed reasons (`reason`: when it applies):", ""]
    for v, reasons in guide["verdicts"].items():
        out.append(f"{v}:")
        out += [f"- `{r}`: {text}" for r, text in reasons.items()]
    return "\n".join(out) + "\n"


def root_markdown(r: dict, n: int, total: int) -> str:
    """One root as the agent reads it. All of it is untrusted data from the analysis."""
    out = [f"# Root {n}: {r['root_id']}", "",
           f"{r['kind']} on `{r['detail']}`: {r['n_findings']} finding(s)"
           + (", new in this change" if r.get("new_in_this_change") else ""), ""]
    for i, o in enumerate(r["occurrences"], 1):
        out.append(f"Occurrence {i}: {o['location']}")
        out += [f"- operation: {s}" for s in o["operations"]]
        out += [f"- witness: {w}" for w in o["witness"][:6]]
        out.append("")
    if r.get("more_occurrences"):
        out += [f"({r['more_occurrences']} more occurrences not shown.)", ""]
    for s in r.get("source", []):
        out += [f"## {s['file']}: fn {s['function']} (lines {s['lines']})", "", "```rust",
                s["code"], "```", ""]
    if not r.get("source"):
        out += ["(No source excerpt: judge from the findings above, or answer UNKNOWN.)", ""]
    return "\n".join(out)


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


def kind_lines() -> dict[str, str]:
    """The kind guide's one line per finding kind, by kind."""
    return {m.group(1): m.group(2) for m in re.finditer(r"^- `([a-z-]+)`: (.+)$",
                                                       KINDS.read_text(), re.M)}


def taxonomy_markdown(tax: dict) -> str:
    out = []
    for v, d in tax["verdict"].items():
        out.append(f"### `{v}` — {d['description']}\n")
        out += [f"- `{r}`: {text}" for r, text in d["reasons"].items()]
        out.append("")
    return "\n".join(out)


# ---------------------------------------------------------------- plan


def merged_cache(paths: list[str], pv: str) -> dict[str, dict]:
    """Verdicts from every given cache written under this prompt version. Keys name the root
    and the code it was judged at, so verdicts from any branch or run are safe to reuse;
    earlier paths win (pass the newest first)."""
    verdicts: dict[str, dict] = {}
    for path in reversed(paths or []):
        try:
            cache = load_json(path)
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(cache, dict) and cache.get("prompt_version") == pv:
            verdicts.update(cache.get("verdicts", {}))
    return verdicts


def plan(args) -> int:
    report = load_json(args.report)
    roots = group_roots(findings_of(report))
    pv = prompt_version()
    known = merged_cache(args.cache, pv)

    exclude = {k.strip() for k in (args.exclude_kinds or "").split(",") if k.strip()}
    families = {f.strip() for f in (args.families or "").split(",") if f.strip()}
    cached, pending, excluded = {}, [], []
    for rid, fs in sorted(roots.items()):
        hit = known.get(cache_key(rid, fs, pv))
        if hit:
            cached[rid] = hit
        elif fs[0]["kind"] in exclude or (families and fs[0]["family"] not in families):
            excluded.append(rid)
        else:
            pending.append(slim_root(rid, fs))
    # A capped run spends its agents where a PR changed something, then on the kinds listed in
    # --kind-order (e.g. those Antelope reports more precisely), then on the most severe kinds.
    order = [k.strip() for k in (args.kind_order or "").split(",") if k.strip()]
    kind_rank = {k: i for i, k in enumerate(order)}
    pending.sort(key=lambda r: (not r["new_in_this_change"], kind_rank.get(r["kind"], len(order)),
                                -FAMILY.get(r["family"], 0), -r["n_findings"], r["root_id"]))
    skipped = []
    if args.max_roots is not None and len(pending) > args.max_roots:
        skipped = [r["root_id"] for r in pending[args.max_roots:]]
        pending = pending[: args.max_roots]

    out = pathlib.Path(args.out)
    (out / "batches").mkdir(parents=True, exist_ok=True)
    tax = taxonomy()
    kinds = kind_lines()
    tree = SourceTree(pathlib.Path(args.source)) if args.source else None
    # Everything an agent reads is resent on each of its turns, so each batch carries only
    # its own kinds' guide and a compact taxonomy, in one file.
    verdicts = {v: {r: clip(text, 140) for r, text in d["reasons"].items()}
                for v, d in tax["verdict"].items()}
    batches = []
    for i in range(0, len(pending), args.batch_size):
        name = f"b{len(batches) + 1:03d}"
        roots_in = [{**r, "occurrences": r["occurrences"][: args.occurrences]}
                    for r in pending[i : i + args.batch_size]]
        if tree:
            for r in roots_in:
                r["source"] = code_context(roots[r["root_id"]], tree, args.occurrences)
        guide = {"kinds": {k: kinds[k] for k in sorted({r["kind"] for r in roots_in}) if k in kinds},
                 "verdicts": verdicts}
        (out / "batches" / f"{name}.json").write_text(json.dumps(
            {"batch": name, "guide": guide, "roots": roots_in}, ensure_ascii=False,
            separators=(",", ":")))
        # What the agent reads: Markdown with code as code, one file per root, each small
        # enough for the agent's command output.
        md_dir = out / "batches" / name
        md_dir.mkdir(exist_ok=True)
        (md_dir / "guide.md").write_text(guide_markdown(guide))
        for n, r in enumerate(roots_in, 1):
            (md_dir / f"root-{n}.md").write_text(root_markdown(r, n, len(roots_in)))
        batches.append({"batch": name, "lane": len(batches) % args.lanes,
                        "roots": [r["root_id"] for r in roots_in]})

    (out / "taxonomy.md").write_text(taxonomy_markdown(tax))
    (out / "kinds.md").write_text(KINDS.read_text())
    (out / "plan.json").write_text(json.dumps({
        "prompt_version": pv,
        "batches": batches,
        # What each planned root is cached under, so `recover` can file late verdicts.
        "keys": {r["root_id"]: cache_key(r["root_id"], roots[r["root_id"]], pv) for r in pending},
        "cached": cached,
        "skipped": skipped,
        "excluded": excluded,
        "excluded_kinds": sorted(exclude),
        "families": sorted(families),
        "context": args.context,
    }, indent=1))
    print(f"{len(roots)} root causes: {len(cached)} cached, {len(pending)} to triage in "
          f"{len(batches)} batches, {len(skipped)} over the cap, {len(excluded)} excluded by kind")
    if args.github_output:
        with open(args.github_output, "a") as gh:
            gh.write(f"batches={json.dumps([b['batch'] for b in batches])}\n")
            gh.write(f"lanes={json.dumps([b['lane'] for b in batches])}\n")
            gh.write(f"count={len(batches)}\n")
    return 0


# ---------------------------------------------------------------- recover


def recover(args) -> int:
    """Verdicts an earlier run paid for but never ranked. Without --out, print its batches that
    still lack one in the given caches; with it, write those found in --verdicts as a cache."""
    plan_ = load_json(args.plan)
    pv, keys = plan_["prompt_version"], plan_.get("keys", {})
    # Verdicts reached under other instructions are not reused.
    known = merged_cache(args.cache, pv)
    missing = [b for b in plan_["batches"] if pv == prompt_version()
               and any(r in keys and keys[r] not in known for r in b["roots"])]
    if not args.out:
        print(" ".join(b["batch"] for b in missing))
        return 0
    rbv, found = reasons_by_verdict(taxonomy()), {}
    for b in missing:
        try:
            raw = load_json(pathlib.Path(args.verdicts) / b["batch"] / "verdicts.json")
        except (OSError, json.JSONDecodeError):
            continue
        kept, _ = valid_verdicts(raw, set(b["roots"]), rbv)
        found.update({keys[r]: v for r, v in kept.items() if r in keys and keys[r] not in known})
    pathlib.Path(args.out).write_text(
        json.dumps({"prompt_version": pv, "verdicts": found}, indent=1, ensure_ascii=False))
    print(f"recovered {len(found)} verdicts an earlier run did not rank")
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

# How much a verdict moves a root up or down, by the agent's confidence: a confident dismissal
# sinks, a doubtful one barely moves, so agent mistakes stay visible in the ranking.
VERDICT_ADJUST = {
    "TRUE_POSITIVE": {"high": 40, "medium": 35, "low": 25},
    "UNKNOWN": {"high": 20, "medium": 20, "low": 20},
    "BENIGN": {"high": -10, "medium": -5, "low": 0},
    "FP_CONTEXT": {"high": -15, "medium": -8, "low": 0},
    "FP_ANTELOPE": {"high": -20, "medium": -10, "low": 0},
}
FAMILY = {"deadlock": 10, "wakeup": 8, "atomicity": 6, "barrier": 6, "seqcst": 4,
          "handshake": 4, "ordering": 2}
TIERS = [
    ("act", "Act on these", "Real defects the agents could construct a witness for."),
    ("review", "Needs a human", "The agent could not decide, or found a defect with low confidence."),
    ("low", "Probably fine", "Benign, or needs a spec/annotation rather than a code fix."),
    ("noise", "Analyzer noise", "Antelope mis-models the code; feeds analyzer work, not LiteBox's."),
    ("pending", "Not triaged yet",
     "No verdict yet: over this run's cap, or its agent failed. Later runs pick these up."),
    ("excluded", "Excluded from triage",
     "Families and kinds this repository does not triage yet (families and exclude_kinds in "
     ".github/antelope/config.toml)."),
]
# Roots without a verdict have nothing to rank by; they are listed apart, collapsed.
UNRANKED = ("pending", "excluded")


def urgency(verdict: dict | None, family: str, new: bool, n: int) -> float:
    """One scale for every root: kind severity, novelty, and size, adjusted by the verdict."""
    score = 30 + 2 * FAMILY.get(family, 0) + (15 if new else 0) + min(10.0, 2 * math.log2(n + 1))
    if verdict:
        score += VERDICT_ADJUST[verdict["verdict"]][verdict["confidence"]]
    return round(score, 1)


def tier_of(verdict: dict | None) -> str:
    v = verdict["verdict"] if verdict else None
    if v is None:
        return "pending"
    if v == "TRUE_POSITIVE":
        return "act" if verdict["confidence"] != "low" else "review"
    if v == "UNKNOWN":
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

    fresh, problems, agent_errors = {}, [], []
    verdict_dir = pathlib.Path(args.verdicts)
    ok_batches = 0
    for b in plan_["batches"]:
        path = verdict_dir / b["batch"] / "verdicts.json"
        if not path.exists():
            problems.append(f"{b['batch']}: not run (dispatch stopped, or no result by the deadline)")
            continue
        try:
            raw = json.loads(path.read_text())
        except json.JSONDecodeError as e:
            problems.append(f"{b['batch']}: not JSON ({e})")
            continue
        if isinstance(raw, dict) and raw.get("error"):
            agent_errors.append(clip(raw["error"], 300))
            problems.append(f"{b['batch']}: agent failed: {clip(raw['error'], 200)}")
        kept, issues = valid_verdicts(raw, set(b["roots"]), rbv)
        fresh.update(kept)
        ok_batches += bool(kept)
        problems += [f"{b['batch']}: {i}" for i in issues]
    if args.not_dispatched:
        agent_errors.insert(0, clip(args.not_dispatched, 300))
    status = {
        "batches": len(plan_["batches"]),
        "batches_with_verdicts": ok_batches,
        "failed": bool(plan_["batches"]) and ok_batches == 0,
        "first_error": agent_errors[0] if agent_errors else None,
    }

    ranked = []
    excluded = set(plan_.get("excluded", []))
    for rid, fs in roots.items():
        first = fs[0]
        verdict = fresh.get(rid) or plan_["cached"].get(rid)
        source = "this run" if rid in fresh else ("cache" if rid in plan_["cached"] else "none")
        new = any(f.get("baseline_state") == "new" for f in fs)
        # The most telling site: an acquisition's own line before a function's definition.
        sites = [loc for f in fs for loc in f.get("locations", [])]
        primary = next((loc for loc in sites if loc.get("role") == "acquire"),
                       sites[0] if sites else None)
        ranked.append({
            "root_id": rid,
            "urgency": urgency(verdict, first["family"], new, len(fs)),
            "tier": "excluded" if verdict is None and rid in excluded else tier_of(verdict),
            "family": first["family"],
            "kind": first["kind"],
            "detail": first["detail"],
            "findings": len(fs),
            "new": new,
            "where": site_text(primary, short=True) if primary else first.get("location", ""),
            "at": (primary or {}).get("at"),
            "verdict": verdict,
            "verdict_source": source,
        })
    ranked.sort(key=lambda r: (-r["urgency"], r["root_id"]))
    # A pull request is done with triage when every root it introduced, of the kinds this
    # repository triages, has a verdict; excluded kinds are counted apart.
    status["untriaged_new"] = sum(r["new"] and r["tier"] == "pending" for r in ranked)
    status["excluded_new"] = sum(r["new"] and r["tier"] == "excluded" for r in ranked)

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
    (out / "status.json").write_text(json.dumps(status, indent=1))
    sha = (plan_.get("context") or {}).get("sha")
    blob = f"https://github.com/{args.repo}/blob/{sha}" if args.repo and sha else ""
    (out / "summary.md").write_text(render(ranked, problems, plan_, status, None, blob))
    (out / "comment.md").write_text(render(ranked, problems, plan_, status, args.comment_rows, blob))
    if args.github_output:
        with open(args.github_output, "a") as gh:
            gh.write(f"failed={'true' if status['failed'] else 'false'}\n")
            gh.write(f"untriaged_new={status['untriaged_new']}\n")
    counts = {t: sum(r["tier"] == t for r in ranked) for t, *_ in TIERS}
    print(f"ranked {len(ranked)} root causes: {counts}; {len(fresh)} judged this run; "
          f"{ok_batches}/{len(plan_['batches'])} batches returned verdicts; {len(problems)} problems")
    return 0


def render(ranked: list[dict], problems: list[str], plan_: dict, status: dict,
           limit: int | None, blob: str = "") -> str:
    titles = {t: title for t, title, _ in TIERS}
    judged_rows = [r for r in ranked if r["tier"] not in UNRANKED]
    counts = {t: sum(r["tier"] == t for r in ranked) for t in titles}
    judged = sum(r["verdict_source"] == "this run" for r in ranked)
    cached = sum(r["verdict_source"] == "cache" for r in ranked)
    out = ["## Antelope triage, ranked by urgency\n"]
    if status["failed"]:
        out.append(
            f"> [!CAUTION]\n> **Agent triage failed**: none of the {status['batches']} batches "
            "returned verdicts, so this ranking only reflects cached verdicts."
            + (f"\n> First agent error: `{md(status['first_error'], 300)}`" if status["first_error"] else "")
            + "\n")
    elif status["batches_with_verdicts"] < status["batches"]:
        out.append(
            f"> [!WARNING]\n> **Partial triage**: {status['batches_with_verdicts']} of "
            f"{status['batches']} agents returned a verdict. Those are ranked below and kept; the "
            "rest are tried again in the next run."
            + (f"\n> First agent error: `{md(status['first_error'], 300)}`" if status["first_error"] else "")
            + "\n")
    out.append(
        f"{len(ranked)} root causes ({sum(r['findings'] for r in ranked)} findings), "
        f"{len(judged_rows)} triaged: "
        + ", ".join((f"**{counts[t]} {titles[t].lower()}**" if t == "act" else
                     f"{counts[t]} {titles[t].lower()}") for t in titles if t not in UNRANKED)
        + "; " + ", ".join(f"{counts[t]} {titles[t].lower()}" for t in UNRANKED)
        + f". Verdicts: {judged} from agents this run, {cached} cached"
        + (f", {len(plan_['skipped'])} over the per-run cap" if plan_.get("skipped") else "")
        + ".\n")
    if status.get("untriaged_new"):
        out.append(
            f"> [!IMPORTANT]\n> **{status['untriaged_new']} root causes new in this change are not "
            "triaged yet.** The check passes once every one has a verdict; each push or rerun "
            "triages more.\n")

    def link(text: str, at: dict | None, n: int) -> str:
        """`text` linked to its line at the analyzed commit, when both are known."""
        if not (blob and at and at.get("file") and at.get("line")):
            return md(text, n)
        return f"[{md(text, n)}]({blob_url(blob, str(at['file']), int(at['line']))})"

    def evidence_links(v: dict) -> str:
        """Where the verdict's evidence is, linked; says so when the agent cited no code."""
        out = []
        for e in (v.get("evidence") or []):
            c = cited(e.get("at") if isinstance(e, dict) else None)
            if not c:
                continue
            path, line, end = c
            text = f"{path.rsplit('/', 1)[-1]}:{line}" + (f"-{end}" if end else "")
            out.append(f"[{md(text, 60)}]({blob_url(blob, path, line, end)})" if blob
                       else md(text, 60))
            if len(out) == 2:
                break
        return (" Code: " + ", ".join(out)) if out else " _No code cited._"

    def table(rows):
        shown = rows if limit is None else rows[:limit]
        lines = ["| # | Urgency | Root | Kind | Subject | Where | Verdict | Why |",
                 "| --- | --- | --- | --- | --- | --- | --- | --- |"]
        for i, r in enumerate(shown, 1):
            v = r["verdict"]
            verdict = (f"{titles[r['tier']]}: {v['verdict']} ({v['confidence']}, {v['reason']})"
                       if v else "not triaged")
            new = " 🆕" if r["new"] else ""
            why = (md(v["summary"], 220) + evidence_links(v)) if v else ""
            lines.append(
                f"| {i} | {r['urgency']} | `{r['root_id']}`{new} | {r['kind']} | "
                f"{md(r['detail'], 60)} | {link(r['where'], r.get('at'), 90)} | "
                f"{md(verdict, 80)} | {why} |")
        if limit is not None and len(rows) > limit:
            lines.append(f"\n…and {len(rows) - limit} more in the run's job summary.")
        return lines

    if judged_rows:
        out.append(f"### Triaged root causes ({len(judged_rows)})\n")
        out.append("Every verdict, ranked on one scale: kind severity, novelty and size, moved up "
                   "or down by the verdict and the agent's confidence. Dismissals stay in the "
                   "list, so a wrong one can still be spotted.\n")
        out += table(judged_rows)
        out.append("")
    for t, title, blurb in TIERS:
        rows = [r for r in ranked if r["tier"] == t] if t in UNRANKED else []
        if rows:
            out.append(f"<details><summary><b>{title} ({len(rows)})</b></summary>\n")
            out.append(f"{blurb}\n")
            out += table(rows)
            out.append("\n</details>\n")
    if problems:
        out.append("<details><summary>Triage problems</summary>\n")
        out += [f"- {md(p, 200)}" for p in problems[:30]]
        out.append("\n</details>\n")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- review

MARKER = "<!-- antelope:{} -->"
NEAR = 8  # how far a cited line may be from the code it quotes


def parse_diff(text: str) -> dict[str, dict[int, str]]:
    """The new-side lines a pull request review can comment on, by file: added and context.

    Hunk line counts decide where a hunk ends, so content such as "+++" is never a header."""
    files: dict[str, dict[int, str]] = {}
    cur, line, old_left, new_left = None, 0, 0, 0
    for raw in text.splitlines():
        if old_left > 0 or new_left > 0:
            tag = raw[:1]
            if tag == "\\":
                continue
            if cur is not None and tag in (" ", "+"):
                cur[line] = raw[1:]
            if tag in (" ", "+", ""):
                line, new_left = line + 1, new_left - 1
            if tag in (" ", "-", ""):
                old_left -= 1
            continue
        if raw.startswith("+++ "):
            path = raw[4:].split("\t")[0]
            cur = files.setdefault(path[2:], {}) if path.startswith("b/") else None
        elif m := re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw):
            old_left = int(m.group(1)) if m.group(1) is not None else 1
            line = int(m.group(2))
            new_left = int(m.group(3)) if m.group(3) is not None else 1
    return files


def squash(s: str) -> str:
    return re.sub(r"\s+", "", s or "")


def cited(at) -> tuple[str, int, int | None] | None:
    """An agent's evidence `at` as (path, line, end line): `path:N`, `path:N-M` or
    `path:N:col`, with any leading `./`. None when it names no file and line."""
    m = re.fullmatch(r"\s*(?:\./)?([\w./-]+):(\d+)(?:-(\d+)|:\d+)?\s*", str(at or ""))
    if not m or ".." in m.group(1).split("/"):
        return None
    start, end = int(m.group(2)), int(m.group(3)) if m.group(3) else None
    return m.group(1), start, (end if end and end > start else None)


def blob_url(blob: str, path: str, line: int, end: int | None = None) -> str:
    """The line (or lines) at the analyzed commit."""
    return (f"{blob}/{urllib.parse.quote(path, safe='/')}#L{line}"
            + (f"-L{end}" if end else ""))


def locate(at: str, snippet: str, source: pathlib.Path | None) -> tuple[str, int] | None:
    """A cited `path:line`, moved to the nearby line that holds its quoted code when the
    source is at hand (agents' line numbers drift by a few lines)."""
    c = cited(at)
    if not c:
        return None
    path, line, _ = c
    want = squash((snippet or "").strip().splitlines()[0] if (snippet or "").strip() else "")[:80]
    f = source / path if source else None
    if want and f and f.is_file():
        text = f.read_text(errors="replace").splitlines()
        for ln in sorted(range(max(1, line - NEAR), min(len(text), line + NEAR) + 1),
                         key=lambda ln: abs(ln - line)):
            if want in squash(text[ln - 1]):
                return path, ln
    return path, line


def place(sites: list[tuple[str, int]], diff: dict[str, dict[int, str]]):
    """Where a review can carry a comment about these sites, best first: on a site's own line,
    on the closest diff line near the first site, or on the file. None outside the PR."""
    for path, ln in sites:
        if ln in diff.get(path, {}):
            return {"path": path, "line": ln}
    path, ln = sites[0]
    near = [d for d in diff.get(path, {}) if abs(d - ln) <= NEAR]
    if near:
        return {"path": path, "line": min(near, key=lambda d: abs(d - ln)), "moved_from": ln}
    for path, _ in sites:
        if path in diff:
            return {"path": path, "subject_type": "file"}
    return None


def code(s, n: int) -> str:
    """Untrusted text for an inline code span, where Markdown and HTML are not interpreted."""
    return clip(s, n).replace("`", "'").replace("\n", " ").replace("\r", " ")


def comment_body(r: dict, run_url: str, blob: str = "") -> str:
    v = r["verdict"]
    lines = [
        MARKER.format(r["root_id"]),
        f"**Antelope: likely concurrency defect** (`{r['root_id']}`, {md(r['kind'], 60)} on "
        f"`{md(r['detail'], 80)}`; agent verdict TRUE_POSITIVE, {md(v['reason'], 40)}, "
        f"{md(v['confidence'], 10)} confidence)",
        "",
        md(v.get("summary"), 600),
        "",
        f"**Witness:** {md(v.get('witness_or_refuter'), 900)}",
    ]
    ev = [e for e in v.get("evidence", []) if isinstance(e, dict)][:5]
    if ev:
        def at(e):
            c = cited(e.get("at"))
            label = f"`{code(e.get('at'), 100)}`"
            return f"[{label}]({blob_url(blob, *c)})" if blob and c else label
        lines += ["", "**Evidence:**"] + [
            f"- {at(e)}: `{code(e.get('snippet'), 140)}`" for e in ev]
    if v.get("follow_up"):
        lines += ["", f"**Fix area:** {md(v['follow_up'], 400)}"]
    lines += ["", "_Triaged by an AI agent from Antelope's report; verify before acting."
              + (f" [Ranked triage]({run_url})._" if run_url else "_")]
    return "\n".join(lines)


def review(args) -> int:
    ranked = load_json(args.ranked)["roots"]
    roots = group_roots(findings_of(load_json(args.report)))
    diff = parse_diff(pathlib.Path(args.diff).read_text(errors="replace"))
    source = pathlib.Path(args.source) if args.source else None
    done = set()
    if args.existing:
        for body in load_json(args.existing):
            done |= set(re.findall(r"<!-- antelope:(ANT-R-[0-9A-Z]+) -->", body or ""))
    comments, unplaced = [], []
    for r in ranked:
        v = r["verdict"]
        if not v or v["verdict"] != "TRUE_POSITIVE" or r["root_id"] in done:
            continue
        evidence, sites = [], []
        for e in v.get("evidence", []):
            if isinstance(e, dict) and (site := locate(e.get("at", ""), e.get("snippet", ""), source)):
                sites.append(site)
                _, line, end = cited(e.get("at"))  # a cited range keeps its length when moved
                span = f"-{end + site[1] - line}" if end else ""
                evidence.append({**e, "at": f"{site[0]}:{site[1]}{span}"})
        v = {**v, "evidence": evidence}
        if not sites:  # the agent cited nothing: fall back to Antelope's own sites
            sites = [(loc["at"]["file"], loc["at"]["line"])
                     for f in roots.get(r["root_id"], []) for loc in f.get("locations", [])
                     if loc.get("at") and loc["at"].get("file")]
        spot = place(sites, diff) if sites else None
        if spot:
            moved = spot.pop("moved_from", None)
            note = (f"_The defect is at line {moved} of this file, just outside the diff._\n\n"
                    if moved else "")
            blob = f"https://github.com/{args.repo}/blob/{args.sha}" if args.repo else ""
            body = comment_body({**r, "verdict": v}, args.run_url, blob)
            body = body.replace("\n", "\n" + note, 1) if note else body
            comments.append({**spot, **({"side": "RIGHT"} if "line" in spot else {}),
                             "body": body, "root_id": r["root_id"]})
        else:
            unplaced.append(r["root_id"])
    pathlib.Path(args.out).write_text(json.dumps(
        {"commit_id": args.sha, "comments": comments, "unplaced": unplaced}, indent=1,
        ensure_ascii=False))
    print(f"{len(comments)} review comments "
          f"({sum('line' in c for c in comments)} on lines, "
          f"{sum('subject_type' in c for c in comments)} on files); "
          f"{len(unplaced)} true positives outside this pull request; {len(done)} already commented")
    return 0


# ---------------------------------------------------------------- main


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("--report", required=True)
    pl.add_argument("--cache", action="append", default=[],
                    help="a previous run's cache.json; repeatable, newest first")
    pl.add_argument("--out", required=True)
    pl.add_argument("--batch-size", type=int, default=5)
    pl.add_argument("--lanes", type=int, default=4)
    pl.add_argument("--max-roots", type=int)
    pl.add_argument("--exclude-kinds", default="",
                    help="comma-separated finding kinds not to triage (e.g. compound-atomicity)")
    pl.add_argument("--source", help="checkout of the analyzed commit, to put each root's code "
                                     "in its batch so agents need not search")
    pl.add_argument("--occurrences", type=int, default=MAX_OCCURRENCES,
                    help="findings shown per root cause (each adds to every agent turn)")
    pl.add_argument("--families", default="",
                    help="comma-separated finding families to triage (e.g. deadlock); empty: all")
    pl.add_argument("--kind-order", default="",
                    help="comma-separated kinds to triage first, in this order")
    pl.add_argument("--context", type=json.loads, default={},
                    help="JSON passed through to the ranker (run id, sha, PR number)")
    pl.add_argument("--github-output")
    rc = sub.add_parser("recover", help="verdicts an earlier run never ranked")
    rc.add_argument("--plan", required=True, help="that run's plan.json")
    rc.add_argument("--cache", action="append", default=[])
    rc.add_argument("--verdicts", help="directory of <batch>/verdicts.json")
    rc.add_argument("--out", help="cache to write; without it, print the batches to look for")

    rk = sub.add_parser("rank")
    rk.add_argument("--report", required=True)
    rk.add_argument("--plan", required=True)
    rk.add_argument("--verdicts", required=True, help="directory of <batch>/verdicts.json")
    rk.add_argument("--out", required=True)
    rk.add_argument("--comment-rows", type=int, default=15)
    rk.add_argument("--repo", help="owner/name, to link each root to its code at the analyzed commit")
    rk.add_argument("--github-output")
    rv = sub.add_parser("review", help="pull request review comments for true positives")
    rv.add_argument("--ranked", required=True, help="ranked.json from rank")
    rv.add_argument("--report", required=True)
    rv.add_argument("--diff", required=True, help="the pull request's unified diff")
    rv.add_argument("--sha", required=True, help="the pull request's head commit")
    rv.add_argument("--existing", help="JSON array of existing review comment bodies")
    rv.add_argument("--source", help="checkout of the head commit, to correct cited lines")
    rv.add_argument("--run-url", default="")
    rv.add_argument("--repo", help="owner/name, to link evidence to the commit")
    rv.add_argument("--out", required=True)
    rk.add_argument("--not-dispatched", metavar="REASON",
                    help="why no agents were dispatched, shown as the triage error")
    args = p.parse_args(argv)
    return {"plan": plan, "recover": recover, "rank": rank, "review": review}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
