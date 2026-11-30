"""Get an assistant answer, then request a structured LLM judgment."""

import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from openai import OpenAI

from agent_app.schemas import AskResponse

from .models import CaseResult, Judgment

PROMPT_PATH = Path(__file__).with_name("judge_prompt.txt")


def fetch_answer(prompt: str, api_url: str, k: int, timeout: float) -> AskResponse:
    """Use the running app so evaluation does not open a second Qdrant client."""
    request = Request(
        api_url,
        data=json.dumps({"question": prompt, "k": k}).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            return AskResponse.model_validate_json(response.read())
    except HTTPError as exc:
        exc.close()
        raise RuntimeError(f"Assistant returned HTTP {exc.code}. Check its server log.") from exc
    except URLError as exc:
        raise RuntimeError("Cannot reach the assistant. Start: uv run python -m agent_app") from exc


def make_client(timeout: float) -> OpenAI:
    """Reuse the existing provider configuration, with optional judge overrides."""
    return OpenAI(
        api_key=os.environ.get("JUDGE_API_KEY") or os.environ.get("OPENAI_API_KEY"),
        base_url=(os.environ.get("JUDGE_BASE_URL") or os.environ.get("OPENAI_API_BASE")
                  or os.environ.get("OPENAI_BASE_URL")),
        timeout=timeout,
        max_retries=2,
    )


def judge_answer(
    client: OpenAI, model: str, case: CaseResult, system_prompt: str
) -> tuple[Judgment, dict | None, str]:
    """Validate the model's JSON before accepting any score or explanation."""
    data = {
        "question": case.prompt,
        "reference_answer": case.expected_output,
        "candidate_answer": case.actual_output,
        "retrieved_previews": (
            [source.model_dump() for source in case.response.sources] if case.response else []
        ),
    }
    completion = client.chat.completions.parse(
        model=model,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(data, ensure_ascii=False)},
        ],
        response_format=Judgment,
    )
    message = completion.choices[0].message
    if message.refusal or message.parsed is None:
        raise ValueError("The judge did not return a structured evaluation.")
    judgment = Judgment.model_validate(message.parsed)
    usage = completion.usage.model_dump(mode="json") if completion.usage else None
    return judgment, usage, completion.model
