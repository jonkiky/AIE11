"""FastAPI routes and startup for Think Like a CEO — Course Assistant.

Start locally with uv run python -m agent_app. The course index must first be
populated by uv run python -m data_pipeline.ingest.
"""

import sys
from contextlib import ExitStack, asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from langgraph.errors import GraphRecursionError
from openai import OpenAIError

from data_pipeline.config import RAW_DATA_PATH

from . import service
from .schemas import AskRequest, AskResponse

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR.parent / "data"
FRONTEND_DIR = APP_DIR.parent / "frontend"


def find_corpus() -> Path | None:
    """Select the course material explicitly, even when other text files exist."""
    return RAW_DATA_PATH if RAW_DATA_PATH.is_file() else None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Open the course index once and release its directory lock on shutdown."""
    app.state.agent = None
    app.state.startup_error = None
    with ExitStack() as resources:
        corpus = find_corpus()
        if corpus is None:
            app.state.startup_error = f"Course material not found: {RAW_DATA_PATH}"
        else:
            try:
                app.state.agent = service.build_agent(corpus, resources=resources)
                print(f"[agent_app] course assistant ready — {corpus.name}", file=sys.stderr)
            except (OSError, ValueError, RuntimeError, OpenAIError) as exc:
                app.state.startup_error = str(exc)
                print(f"[agent_app] not ready: {exc}", file=sys.stderr)
        try:
            yield
        finally:
            app.state.agent = None


app = FastAPI(title="Think Like a CEO — Course Assistant", version="0.1.0", lifespan=lifespan)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "agent_ready": app.state.agent is not None}


@app.post("/ask", response_model=AskResponse)
def ask(request: AskRequest) -> AskResponse:
    """Answer one question with the agentic-RAG graph."""
    if app.state.agent is None:
        # 501 Not Implemented: the agent could not be built. The message names the stub.
        raise HTTPException(status_code=501, detail=app.state.startup_error or "Agent not ready.")
    try:
        return service.answer_question(request, app.state.agent)
    except NotImplementedError as exc:
        raise HTTPException(status_code=501, detail=str(exc))


@app.get("/")
def frontend() -> FileResponse:
    """Serve the course assistant's frontend."""
    return FileResponse(FRONTEND_DIR / "index.html")
