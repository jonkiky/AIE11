"""Evaluate JSON cases against the running assistant and save JSON plus HTML.

    uv run python -m eval.run eval/evals.json
    uv run python -m eval.run eval/evals.json --preview --output-dir eval/preview

Progress goes to stderr; stdout contains one JSON result document.
"""

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from openai import OpenAIError

from data_pipeline.config import AGENT_MODEL, PROJECT_ROOT

from .judge import PROMPT_PATH, fetch_answer, judge_answer, make_client
from .models import CaseResult, EvalCase, EvalError, RunConfig, RunReport
from .report import save_artifacts


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_cases(path: Path) -> tuple[list[EvalCase], str]:
    raw = path.read_bytes()
    data = json.loads(raw.decode("utf-8-sig"))
    if isinstance(data, dict):
        if set(data) != {"questions"}:
            raise ValueError('Input must contain a "questions" array, or be an array of cases.')
        data = data["questions"]
    if not isinstance(data, list) or not data:
        raise ValueError("The evaluation input must contain at least one case.")
    cases = [EvalCase.model_validate(item) for item in data]
    identifiers = [str(case.id).strip() for case in cases]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("Case IDs must be unique, including numeric/string equivalents.")
    return cases, hashlib.sha256(raw).hexdigest()


def safe_error(exc: Exception) -> str:
    """Keep provider authentication details and configured secret values out of reports."""
    if isinstance(exc, OpenAIError):
        status = getattr(exc, "status_code", None)
        code = getattr(exc, "code", None)
        return (
            f"Judge provider request failed: {type(exc).__name__}; HTTP {status}; code {code}. "
            "Check judge model access, endpoint, credentials, and credits."
        )
    message = str(exc)
    for name in ("OPENAI_API_KEY", "JUDGE_API_KEY", "LANGSMITH_API_KEY", "LANGCHAIN_API_KEY"):
        secret = os.environ.get(name)
        if secret:
            message = message.replace(secret, "[redacted]")
    return message[:2000]


def evaluate(
    report: RunReport, output_dir: Path, client, system_prompt: str,
    *, answer_fn=fetch_answer, judge_fn=judge_answer,
) -> None:
    """Stop on an execution error, retaining successful cases and the failed stage."""
    save_artifacts(report, output_dir)
    try:
        for position, case in enumerate(report.results, 1):
            stage = "assistant"
            started = time.perf_counter()
            try:
                print(f"[{position}/{len(report.results)}] Case {case.id}: answering", file=sys.stderr)
                if case.actual_output is None:
                    case.response = answer_fn(
                        case.prompt, report.config.api_url, report.config.k,
                        report.config.timeout_seconds,
                    )
                    case.actual_output = case.response.answer
                    case.assistant_ms = round((time.perf_counter() - started) * 1000, 2)
                stage = "judge"
                started = time.perf_counter()
                print(f"[{position}/{len(report.results)}] Case {case.id}: judging", file=sys.stderr)
                judgment, usage, actual_model = judge_fn(
                    client, report.config.judge_model, case, system_prompt
                )
                case.judge_ms = round((time.perf_counter() - started) * 1000, 2)
                case.judgment = judgment
                case.judge_usage = usage
                case.judge_model_returned = actual_model
                case.score = judgment.overall_score()
                case.overall_pass = (
                    case.score >= report.config.pass_score
                    and judgment.correctness_score >= report.config.correctness_threshold
                    and not judgment.major_contradictions
                )
                case.status = "passed" if case.overall_pass else "failed"
            except Exception as exc:
                elapsed = round((time.perf_counter() - started) * 1000, 2)
                if stage == "assistant":
                    case.assistant_ms = elapsed
                else:
                    case.judge_ms = elapsed
                case.status = "error"
                case.error = EvalError(stage=stage, type=type(exc).__name__, message=safe_error(exc))
                report.state = "error"
                print(f"Case {case.id}: {stage} error; saved partial results.", file=sys.stderr)
            save_artifacts(report, output_dir)
            if report.state == "error":
                break
    except KeyboardInterrupt:
        report.state = "interrupted"
    report.finished_at = utc_now()
    if report.state == "running":
        report.state = "completed"
    save_artifacts(report, output_dir)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", nargs="?", type=Path, default=PROJECT_ROOT / "eval" / "evals.json")
    parser.add_argument("--api-url", default="http://127.0.0.1:8000", help="App base URL or its /ask URL")
    parser.add_argument("--judge-model", help="Defaults to JUDGE_MODEL or the shared AGENT_MODEL")
    parser.add_argument("--k", type=int, default=3)
    parser.add_argument("--pass-score", type=int, default=80)
    parser.add_argument("--correctness-threshold", type=int, default=90)
    parser.add_argument("--timeout", type=float, default=180.0, help="Seconds per HTTP request")
    parser.add_argument("--limit", type=int, help="Evaluate only the first N selected cases")
    parser.add_argument("--case-id", action="append", help="Select an ID; repeat to select several")
    parser.add_argument("--output-dir", type=Path, help="Defaults to a new timestamped eval/runs directory")
    parser.add_argument("--preview", action="store_true", help="Generate pending-case artifacts without API calls")
    args = parser.parse_args(argv)
    report = None
    output_dir = None
    try:
        load_dotenv(PROJECT_ROOT / ".env")
        cases, input_hash = load_cases(args.input)
        if args.case_id:
            selected = {value.strip() for value in args.case_id}
            unknown = selected - {str(case.id).strip() for case in cases}
            if unknown:
                raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if str(case.id).strip() in selected]
        if args.limit is not None:
            if args.limit <= 0:
                raise ValueError("--limit must be positive.")
            cases = cases[:args.limit]
        endpoint = args.api_url.rstrip("/")
        if urlsplit(endpoint).scheme not in ("http", "https") or not urlsplit(endpoint).hostname:
            raise ValueError("--api-url must be an HTTP or HTTPS URL.")
        if not endpoint.endswith("/ask"):
            endpoint += "/ask"
        config = RunConfig(
            api_url=endpoint, judge_model=args.judge_model or os.environ.get("JUDGE_MODEL") or AGENT_MODEL,
            k=args.k, pass_score=args.pass_score, correctness_threshold=args.correctness_threshold,
            timeout_seconds=args.timeout,
        )
        run_id = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%fZ")
        system_prompt = PROMPT_PATH.read_text(encoding="utf-8")
        output_dir = args.output_dir or PROJECT_ROOT / "eval" / "runs" / run_id
        for name in ("results.json", "report.html"):
            target = output_dir / name
            if target.resolve() == args.input.resolve() or target.exists():
                raise ValueError(f"Refusing to overwrite {target}. Choose a fresh --output-dir.")
        output_dir.mkdir(parents=True, exist_ok=True)
        report = RunReport(
            run_id=run_id, state="preview" if args.preview else "running", started_at=utc_now(),
            input_file=str(args.input.resolve()), input_sha256=input_hash,
            judge_prompt_sha256=hashlib.sha256(system_prompt.encode("utf-8")).hexdigest(),
            config=config,
            results=[CaseResult(**case.model_dump(), answer_source=(
                "provided" if case.actual_output is not None else "api"
            )) for case in cases],
        )
        if args.preview:
            save_artifacts(report, output_dir)
        else:
            with make_client(config.timeout_seconds) as client:
                evaluate(report, output_dir, client, system_prompt)
        print(f"JSON: {output_dir / 'results.json'}\nHTML: {output_dir / 'report.html'}", file=sys.stderr)
        print(json.dumps(report.as_json_data(), ensure_ascii=False, indent=2, allow_nan=False))
        if report.state == "interrupted":
            return 130
        if report.state == "error":
            return 2
        return 1 if report.summary()["failed"] else 0
    except Exception as exc:
        message = safe_error(exc)
        if report is not None and output_dir is not None:
            report.state = "error"
            report.finished_at = utc_now()
            report.run_error = message
            try:
                save_artifacts(report, output_dir)
            except OSError as write_error:
                report.run_error += f" Artifacts could not be written: {safe_error(write_error)}"
            data = report.as_json_data()
        else:
            data = {"error": {"type": type(exc).__name__, "message": message}}
        print(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
