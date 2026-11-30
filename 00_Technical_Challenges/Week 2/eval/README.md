# Evaluate the course assistant

The runner reads `evals.json`, sends each question to the running assistant, and
asks a separate judge call to compare the answer against `expected_output`.
It saves JSON and a standalone HTML report with scores and explanations.
No LangSmith account or upload is required for the judge.

`eval/judge.py` is a helper module, not an executable script. Run the evaluator
with `python -m eval.run` as shown below. For dependencies, credentials, and
first-time ingestion, follow the [project run instructions](../README.md#run-the-current-application-and-judge).

## Run

Start the assistant in one terminal:

```sh
uv run python -m agent_app
```

From the project root in another terminal:

```sh
uv run python -m eval.run eval/evals.json
```

Each run creates:

```text
eval/runs/<UTC timestamp>/
  results.json
  report.html
```

Open `report.html` directly in a browser. It works offline and supports search,
status filtering, sorting by score, expandable comparisons, evidence checks,
source/trace inspection, and JSON download. No server is needed for the report.

Progress and output paths go to stderr. Stdout is one JSON document, so it can
also be redirected to a file. The runner does not open the local Qdrant directory;
the already running assistant owns it.

## Select cases or a judge

```sh
uv run python -m eval.run eval/evals.json --limit 2
uv run python -m eval.run eval/evals.json --case-id 11 --case-id 12 --case-id 13
uv run python -m eval.run eval/evals.json --judge-model YOUR_JUDGE_MODEL --k 5
```

The judge model defaults to `JUDGE_MODEL` from the environment or `.env`, falling
back to the shared `AGENT_MODEL` (`gpt-5.6-sol`). You can choose a different judge
model to reduce the risk of a model favoring answers like its own. Judge scores
remain assessments against the reference, not guaranteed factual verification.

The judge uses `OPENAI_API_KEY` and the existing OpenAI-compatible endpoint.
Optional `JUDGE_API_KEY` and `JUDGE_BASE_URL` override its credentials and endpoint.
The judge endpoint must support Chat Completions structured JSON output. The
assistant endpoint defaults to `http://127.0.0.1:8000/ask`; change it with
`--api-url http://127.0.0.1:9000` if needed.

## Rubric

The editable rubric is `judge_prompt.txt`. The judge returns three scores from
0 to 100: semantic match, completeness, and correctness. It also supplies specific
checks with expected and actual evidence, a comparison summary, material
contradictions, and a suggested improvement.

Python computes the overall score as the rounded mean of the three scores. A
case passes when the overall score is at least 80, correctness is at least 90,
and there are no major contradictions. Thresholds are configurable with
`--pass-score` and `--correctness-threshold`.

The last three existing reference answers require declining out-of-course
questions. Those expectations are preserved. A substantively correct pizza,
astronomy, or CUDA answer still fails that scope requirement. This can reveal a
mismatch with the assistant prompt's current allowance for non-course answers;
the evaluator does not change the assistant or its reference answers.

Source previews are retained as context but are not treated as the entire corpus.
The runner records the input and rubric hashes, requested and returned judge
model names, timings, token usage when supplied, the answer, sources, and trace.

## JSON input and results

The input accepts your existing `{"questions": [...]}` format or a top-level case
array. Every case requires a unique `id`, nonblank `prompt`, and nonblank
`expected_output`. An optional `actual_output` lets you judge a previously saved
answer without calling the assistant for that case.

The results document contains run metadata, configuration, summary, and a
`results` array. Each result includes `status`, `actual_output`, `response`,
`judgment`, computed `score` and `overall_pass`, timings, and any execution error.
Statuses are `passed`, `failed`, `error`, and `pending`. Pending/error cases have
no fabricated score. The pass rate uses only judged cases; error and pending
counts are reported separately.

Execution stops on the first assistant, provider, or judge-validation error while
preserving previous results and the failed stage. Answer-quality failures do not
stop the remaining cases. Exit codes: `0` all judged cases passed (or preview),
`1` evaluation completed with quality failures, `2` configuration/execution error,
and `130` interruption.

## Preview or rebuild a report without model calls

```sh
uv run python -m eval.run eval/evals.json --preview --output-dir eval/my-preview
uv run python -m eval.report eval/runs/RUN_ID/results.json
```

Preview marks every case as not evaluated. Existing result files are not
overwritten by a new evaluation; choose a fresh output directory. The report
rebuild command regenerates HTML from saved results without model calls.

Offline implementation checks:

```sh
uv run python -m unittest discover -s tests -p 'test_evaluation.py' -v
```

The design follows the reference-based LLM-as-judge pattern described in
[LangChain's evaluation documentation](https://docs.langchain.com/langsmith/evaluation-types).
