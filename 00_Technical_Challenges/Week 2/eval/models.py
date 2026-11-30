"""Validated evaluation inputs, judge responses, and saved results."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agent_app.schemas import AskResponse


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, strict=True)


class EvalCase(StrictModel):
    id: int | str
    prompt: str = Field(min_length=1)
    expected_output: str = Field(min_length=1)
    actual_output: str | None = None

    @field_validator("prompt", "expected_output")
    @classmethod
    def require_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Text cannot consist only of whitespace.")
        return value

    @field_validator("id")
    @classmethod
    def require_id(cls, value: int | str) -> int | str:
        if isinstance(value, str) and not value.strip():
            raise ValueError("Case IDs cannot be blank.")
        return value


class JudgeCheck(StrictModel):
    id: str
    passed: bool = Field(alias="pass")
    expected_evidence: str
    actual_evidence: str
    notes: str


class Judgment(StrictModel):
    """The judge returns evidence and scores; Python computes the pass decision."""

    semantic_match_score: int = Field(ge=0, le=100)
    completeness_score: int = Field(ge=0, le=100)
    correctness_score: int = Field(ge=0, le=100)
    comparison_summary: str = Field(min_length=1)
    checks: list[JudgeCheck] = Field(min_length=1)
    major_contradictions: list[str]
    suggested_improvement: str

    def overall_score(self) -> int:
        return round(
            (self.semantic_match_score + self.completeness_score + self.correctness_score) / 3
        )


class EvalError(StrictModel):
    stage: Literal["assistant", "judge"]
    type: str
    message: str


class CaseResult(EvalCase):
    status: Literal["pending", "passed", "failed", "error"] = "pending"
    answer_source: Literal["api", "provided"] = "api"
    response: AskResponse | None = None
    judgment: Judgment | None = None
    score: int | None = None
    overall_pass: bool | None = None
    assistant_ms: float | None = None
    judge_ms: float | None = None
    judge_model_returned: str | None = None
    judge_usage: dict[str, Any] | None = None
    error: EvalError | None = None


class RunConfig(StrictModel):
    api_url: str
    judge_model: str
    k: int = Field(ge=1, le=10)
    pass_score: int = Field(ge=0, le=100)
    correctness_threshold: int = Field(ge=0, le=100)
    timeout_seconds: float = Field(gt=0, allow_inf_nan=False)


class RunReport(StrictModel):
    schema_version: str = "1.0"
    run_id: str
    state: Literal["preview", "running", "completed", "error", "interrupted"]
    started_at: str
    finished_at: str | None = None
    run_error: str | None = None
    input_file: str
    input_sha256: str
    judge_prompt_sha256: str
    config: RunConfig
    results: list[CaseResult]

    def summary(self) -> dict[str, Any]:
        counts = {status: sum(case.status == status for case in self.results)
                  for status in ("passed", "failed", "error", "pending")}
        scored = [case.score for case in self.results if case.score is not None]
        judged = counts["passed"] + counts["failed"]
        return {
            "total_cases": len(self.results),
            "judged_cases": judged,
            **counts,
            "pass_rate": round(counts["passed"] / judged, 4) if judged else None,
            "average_score": round(sum(scored) / len(scored), 2) if scored else None,
        }

    def as_json_data(self) -> dict[str, Any]:
        return {**self.model_dump(mode="json", by_alias=True), "summary": self.summary()}
