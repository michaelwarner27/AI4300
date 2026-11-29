"""
Raw LLM baseline: ask the cases in tests/test-queries.md to the LLM alone, with
no retrieved context and no tools, to compare against the RAG agent.

    python tests/raw_llm_baseline.py                  every case, once
    python tests/raw_llm_baseline.py --only Q,DX      IDs starting with Q or DX
    python tests/raw_llm_baseline.py --repeat 3       each case 3 times (pass rates)

The LLM endpoint, model and LLM_REASONING_EFFORT come from .env, the same as
the agent. Each request holds a short neutral system prompt, the case's fixed
history and earlier turns as chat messages, and the question.

Only the answer checks that apply without retrieval are graded: `facts` and
`not_facts`, with the same patterns as tests/test_queries.py. Checks on the
kind of reply, citations, retrieval, rewrites, options, diagrams and searches
are skipped. A case with no gradable checks is reported as N/A, but its
answers are still saved.

Each run writes a new report, tests/results/raw_llm_001.md, _002.md, ...
"""
import argparse
import re
import sys
from collections import Counter
from datetime import datetime
from logging import CRITICAL
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from src.config import load_config
from src.query.nodes import DEFAULT_MAX_TOKENS
from src.query.tools import LLMService
from src.utils.logging import setup_logging
from test_queries import (QUERIES_FILE, RESULTS_DIR, _as_list, _check, _matches, case_tags,
                          expected_to_fail, parse_cases, select_cases)

SYSTEM_PROMPT = ("You are an assistant for RV service technicians. "
                 "Answer the technician's question about RV equipment.")
RESULTS_FILE_PATTERN = re.compile(r"^raw_llm_(\d+)\.md$")
GRADED_KEYS = ("facts", "not_facts")


# --------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------
def grade_reply(expect: dict, text: str) -> list[dict]:
    """The facts / not_facts checks for one reply (markdown emphasis removed)."""
    text = text.replace("*", "")
    checks = []
    for pattern in _as_list(expect.get("facts")):
        checks.append(_check("answer", f"says {pattern!r}", _matches(pattern, text), "not in the reply"))
    for pattern in _as_list(expect.get("not_facts")):
        checks.append(_check("answer", f"does not say {pattern!r}", not _matches(pattern, text), "found in the reply"))
    return checks


def skipped_keys(expect: dict) -> list[str]:
    """Expectations that need retrieval or the agent's tools, so are not graded here."""
    return sorted(k for k in expect if k not in GRADED_KEYS)


def history_messages(entries: list[dict]) -> list[dict]:
    """A case's fixed history as user / assistant messages (options listed under the answer)."""
    messages = []
    for past in entries:
        answer = past["answer"]
        if past.get("options"):
            answer += "\n" + "\n".join(f"- {o}" for o in past["options"])
        messages += [{"role": "user", "content": past["ask"]}, {"role": "assistant", "content": answer}]
    return messages


def run_case(case: dict, llm: LLMService) -> list[dict]:
    """One conversation: each raw reply becomes history for the next turn."""
    messages = [{"role": "system", "content": SYSTEM_PROMPT}, *history_messages(case["history"])]
    records = []
    for turn in case["turns"]:
        expect = turn.get("expect") or {}
        messages.append({"role": "user", "content": turn["ask"]})
        reply, errors = "", []
        try:
            reply = llm.chat(messages)
        except (ConnectionError, ValueError) as e:
            errors.append(str(e))
        checks = grade_reply(expect, reply)
        if errors:
            checks.append(_check("error", "LLM replied", False, errors[0][:300]))
        records.append({"ask": turn["ask"], "reply": reply, "errors": errors,
                        "checks": checks, "skipped": skipped_keys(expect)})
        messages.append({"role": "assistant", "content": reply})
    return records


# --------------------------------------------------------------------------
# Report
# --------------------------------------------------------------------------
def gradable(records: list[dict]) -> bool:
    return any(c["stage"] == "answer" for r in records for c in r["checks"])


def run_passed(records: list[dict]) -> bool:
    return all(c["passed"] for r in records for c in r["checks"])


def case_status(case: dict, runs: list[list[dict]]) -> str:
    if not any(gradable(r) for r in runs) and all(run_passed(r) for r in runs):
        return "N/A"
    passes = sum(run_passed(r) for r in runs)
    status = "PASS" if passes == len(runs) else "FAIL" if passes == 0 else "FLAKY"
    return f"{status}*" if expected_to_fail(case) else status


def summarize(results: list[dict]) -> list[str]:
    """One table row per case, then totals over the gradable cases."""
    lines = ["| Status | Case | Runs passed | Title | Failed checks |", "|---|---|---|---|---|"]
    statuses: Counter = Counter()
    passed_runs = total_runs = 0
    for item in results:
        case, runs = item["case"], item["runs"]
        status = case_status(case, runs)
        statuses[status] += 1
        passes = sum(run_passed(r) for r in runs)
        if status != "N/A" and not expected_to_fail(case):
            passed_runs += passes
            total_runs += len(runs)
        failed = Counter(c["name"] for r in runs for t in r for c in t["checks"] if not c["passed"])
        failed_text = "; ".join(f"{name} (x{n})" if n > 1 else name for name, n in failed.most_common())
        lines.append(f"| {status} | {case['id']} | {passes}/{len(runs)} | {case['title']}{case_tags(case)} "
                     f"| {failed_text.replace('|', '¦')} |")
    lines += ["",
              f"**Runs passed (gradable cases, excluding expected failures):** {passed_runs}/{total_runs}",
              "",
              "**Cases by status:** " + ", ".join(f"{s} {n}" for s, n in sorted(statuses.items())),
              "",
              "`*` = case is marked xfail or baseline_fail for the agent. "
              "N/A = no `facts` / `not_facts` to grade."]
    return lines


def format_report(results: list[dict], settings: list[str]) -> str:
    out = ["# Raw LLM Baseline Results", "",
           f"Generated: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}", "",
           *[f"- {s}" for s in settings], "",
           f"System prompt: `{SYSTEM_PROMPT}`", "",
           "No retrieved context and no tools. Only `facts` / `not_facts` are graded.", "",
           "## Summary", "", *summarize(results), ""]
    for item in results:
        case = item["case"]
        out += ["", f"## {case['id']}: {case['title']}{case_tags(case)}", ""]
        if case["history"]:
            out.append(f"_Fixed history: {len(case['history'])} turn(s)_")
            out.append("")
        for run, records in enumerate(item["runs"], 1):
            if len(item["runs"]) > 1:
                out += [f"### Run {run}: {'PASS' if run_passed(records) else 'FAIL'}", ""]
            for number, record in enumerate(records, 1):
                out += [f"**Turn {number}:** {record['ask']}", ""]
                for check in record["checks"]:
                    line = f"- [{'PASS' if check['passed'] else 'FAIL'}] {check['name']}"
                    out.append(line + (f" -- {check['detail']}" if check["detail"] else ""))
                if record["skipped"]:
                    out.append(f"- Not graded (needs the agent): {', '.join(record['skipped'])}")
                out.append("")
                if record["reply"]:
                    out += ["<details><summary>Reply</summary>", "", record["reply"], "", "</details>", ""]
                out += [f"Error: {e}" for e in record["errors"]]
    return "\n".join(out) + "\n"


def next_results_file(results_dir: Path) -> Path:
    """raw_llm_NNN.md, one higher than the highest existing run number."""
    numbers = [int(m.group(1)) for p in results_dir.glob("raw_llm_*.md")
               if (m := RESULTS_FILE_PATTERN.match(p.name))]
    return results_dir / f"raw_llm_{max(numbers, default=0) + 1:03d}.md"


def main() -> int:
    parser = argparse.ArgumentParser(description="Ask the test queries to the LLM with no context or tools.")
    parser.add_argument("--only", help="comma-separated IDs or ID prefixes, e.g. Q,DX01")
    parser.add_argument("--repeat", type=int, default=1, help="runs per case (default 1)")
    args = parser.parse_args()
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")

    setup_logging(level=CRITICAL)
    try:
        cases = select_cases(parse_cases(QUERIES_FILE.read_text()), args.only)
    except ValueError as e:
        print(f"Error in {QUERIES_FILE.name}: {e}")
        return 1
    if not cases:
        print("No matching cases.")
        return 1

    config = load_config()
    llm = LLMService(base_url=config.llm_base_url, model=config.llm_model,
                     api_key=config.llm_api_key, max_tokens=DEFAULT_MAX_TOKENS)

    results = []
    for case in cases:
        runs = []
        for _ in range(args.repeat):
            records = run_case(case, llm)
            runs.append(records)
            print(f"{case['id']}: {'pass' if run_passed(records) else 'FAIL'}"
                  + ("" if gradable(records) else " (nothing to grade)"), flush=True)
        results.append({"case": case, "runs": runs})

    settings = [f"Model: {config.llm_model}", f"Endpoint: {config.llm_base_url}",
                f"Reasoning effort: {llm.reasoning}", f"Max tokens: {DEFAULT_MAX_TOKENS}",
                f"Repeat: {args.repeat}"]
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    output = next_results_file(RESULTS_DIR)
    output.write_text(format_report(results, settings))
    print(f"\nReport: {output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
