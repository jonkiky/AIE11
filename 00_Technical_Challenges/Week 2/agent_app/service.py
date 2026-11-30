"""Assemble the course assistant and shape its messages into the HTTP contract."""

import json
from contextlib import ExitStack
from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.runnables import Runnable
from langgraph.errors import GraphRecursionError

from .graph import build_agent_graph, synthesize_limited_context
from .index import build_retriever
from .schemas import AskRequest, AskResponse, Source, TraceStep
from .tools import COURSE_SEARCH_TOOL_NAME, SOURCE_HEADER, build_web_search_tool, make_search_tool

LIMITED_CONTEXT_NOTICE = (
    "Limited context: I reached the processing limit, so I could only use "
    "information retrieved so far."
)


def build_agent(
    corpus_path: Path, k: int = 3, *, resources: ExitStack | None = None
) -> Runnable:
    """Compose course retrieval and optional web search once at startup.

    The API supplies an ExitStack to release Qdrant's lock on shutdown. A failed
    graph construction closes the retriever immediately.
    """
    retriever = build_retriever(corpus_path, k=k)
    try:
        tools = [make_search_tool(retriever)]
        web_search = build_web_search_tool()
        if web_search is not None:
            tools.append(web_search)
        agent = build_agent_graph(tools)
    except Exception:
        retriever.close()
        raise
    if resources is not None:
        resources.callback(retriever.close)
    return agent


def _message_text(message: BaseMessage) -> str:
    """Read visible text from either string content or provider text blocks."""
    if isinstance(message.content, str):
        return message.content
    parts: list[str] = []
    for block in message.content:
        if isinstance(block, str):
            parts.append(block)
        elif block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
    return "\n".join(parts)


def _parse_passages(text: str) -> list[tuple[Source, str]]:
    """Keep full course passages alongside their public source previews."""
    headers = list(SOURCE_HEADER.finditer(text))
    passages: list[tuple[Source, str]] = []
    for index, header in enumerate(headers):
        end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
        passage = text[header.end() : end].strip()
        if passage:
            passages.append(
                (
                    Source(
                        chunk_id=int(header["chunk_id"]),
                        score=float(header["score"]),
                        preview=passage[:160],
                    ),
                    passage,
                )
            )
    return passages


def _parse_sources(text: str) -> list[Source]:
    """Parse only the local search tool's source-block contract."""
    return [source for source, _ in _parse_passages(text)]


def _final_answer_text(messages: list[BaseMessage]) -> str:
    """Require visible final text rather than an unfinished tool request."""
    if (
        not messages
        or not isinstance(messages[-1], AIMessage)
        or messages[-1].tool_calls
        or not _message_text(messages[-1]).strip()
    ):
        raise RuntimeError("The course assistant did not return a final answer.")
    return _message_text(messages[-1]).strip()


def answer_question(request: AskRequest, agent: Runnable) -> AskResponse:
    """Retain this request's completed state, including when its graph hits the cap."""
    question = request.question.strip()
    if not question:
        raise ValueError("Please enter a question about Think Like a CEO.")
    config = {"configurable": {"retrieval_k": request.k}}
    messages: list[BaseMessage] = [HumanMessage(content=question)]
    limited_context = False
    try:
        for state in agent.stream({"messages": messages}, config=config, stream_mode="values"):
            messages = state["messages"]
    except GraphRecursionError:
        limited_context = True

    if not limited_context:
        answer = _final_answer_text(messages)

    used_retrieval = False
    passages: dict[int, tuple[Source, str]] = {}
    trace: list[TraceStep] = []
    for message in messages:
        if isinstance(message, AIMessage):
            if message.tool_calls:
                used_retrieval |= any(
                    call["name"] == COURSE_SEARCH_TOOL_NAME for call in message.tool_calls
                )
                detail = "Tool calls: " + json.dumps(message.tool_calls, ensure_ascii=False)
            else:
                detail = _message_text(message)
            trace.append(TraceStep(node="agent", detail=detail))
        elif isinstance(message, ToolMessage):
            text = _message_text(message)
            trace.append(TraceStep(node="tools", detail=f"{message.name}: {text}"))
            if message.name == COURSE_SEARCH_TOOL_NAME:
                used_retrieval = True
                if message.status != "error":
                    for source, passage in _parse_passages(text):
                        previous = passages.get(source.chunk_id)
                        if previous is None or source.score > previous[0].score:
                            passages[source.chunk_id] = (source, passage)

    if limited_context:
        trace.append(
            TraceStep(node="fallback", detail="Processing limit reached; using retained course passages.")
        )
        if passages:
            context = "\n\n".join(
                f"[chunk {source.chunk_id}]\n{passage}" for source, passage in passages.values()
            )
            response = synthesize_limited_context(question, context, config)
            answer = _final_answer_text([response])
        else:
            answer = (
                "No relevant course passages were retrieved before the limit was reached, "
                "so I don't have enough course information to answer this question."
            )
        answer = f"{LIMITED_CONTEXT_NOTICE}\n\n{answer}"
        trace.append(TraceStep(node="agent", detail=answer))

    return AskResponse(
        answer=answer,
        used_retrieval=used_retrieval,
        sources=[source for source, _ in passages.values()],
        trace=trace,
    )
