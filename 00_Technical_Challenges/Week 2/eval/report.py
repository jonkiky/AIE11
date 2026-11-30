"""Render a standalone HTML report, including from saved JSON without API calls."""

import argparse
import json
from pathlib import Path

from .models import RunReport

TEMPLATE_PATH = Path(__file__).with_name("report_template.html")


def render_report(data: dict) -> str:
    """Embed JSON safely; the browser renders model text through textContent."""
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False)
    for character, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"),
                               ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        payload = payload.replace(character, escaped)
    return TEMPLATE_PATH.read_text(encoding="utf-8").replace("__EVAL_DATA__", payload)


def save_artifacts(report: RunReport, output_dir: Path) -> dict:
    """Replace each artifact atomically; the JSON is the source of truth."""
    data = report.as_json_data()
    for name, text in (
        ("results.json", json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"),
        ("report.html", render_report(data)),
    ):
        target = output_dir / name
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(target)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path, help="A saved results.json file")
    parser.add_argument("--output", type=Path, help="Defaults to report.html beside the JSON")
    args = parser.parse_args(argv)
    data = json.loads(args.results.read_text(encoding="utf-8"))
    data.pop("summary", None)  # Recompute summary from the validated individual results.
    report = RunReport.model_validate(data)
    output = args.output or args.results.with_name("report.html")
    if output.resolve() == args.results.resolve():
        parser.error("The HTML output must not replace the input JSON.")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_report(report.as_json_data()), encoding="utf-8")
    print(json.dumps({"report_html": str(output.resolve())}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
