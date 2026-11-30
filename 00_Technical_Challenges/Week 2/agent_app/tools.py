"""Course retrieval and optional web search tools for the agent."""

import math
import os
import re

from langchain_core.retrievers import BaseRetriever
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool, tool

# Shared contract: the tool emits these headers and the service parses them.
SOURCE_LINE = "[source chunk_id={chunk_id} score={score:.3f}]"
SOURCE_HEADER = re.compile(
    r"^\[source chunk_id=(?P<chunk_id>\d+) score=(?P<score>-?\d+\.\d+)\][ \t]*$",
    re.MULTILINE,
)
COURSE_SEARCH_TOOL_NAME = "search_course_knowledge"


def build_web_search_tool() -> BaseTool | None:
    """Return optional Tavily search for current information outside the course.

    Web results remain visible in the trace; only local course passages populate
    the response's sources list.
    """
    if not os.environ.get("TAVILY_API_KEY"):
        return None
    from langchain_tavily import TavilySearch

    return TavilySearch(max_results=3)


def make_search_tool(retriever: BaseRetriever) -> BaseTool:
    """Wrap course retrieval while preserving chunk IDs and similarity scores."""

    @tool(COURSE_SEARCH_TOOL_NAME)
    def search_course_knowledge(query: str, config: RunnableConfig) -> str:
        """Search Think Like a CEO course material before answering course questions.

        Use for leadership, CEO mindset, decision-making, communication,
        self-awareness, and other questions about what this course teaches.
        Returns course passages with chunk IDs for citations and similarity scores.
        """
        limit = config.get("configurable", {}).get("retrieval_k")
        kwargs = {} if limit is None else {"k": limit}
        documents = retriever.invoke(query, config=config, **kwargs)
        if not documents:
            return "No relevant passages were found in the Think Like a CEO course material."

        blocks: list[str] = []
        for document in documents:
            chunk_id = document.metadata["chunk_id"]
            score = float(document.metadata.get("score", 0.0))
            if isinstance(chunk_id, bool) or not isinstance(chunk_id, int) or chunk_id < 0:
                raise ValueError("Retrieved course passages require a nonnegative integer chunk_id.")
            if not math.isfinite(score):
                raise ValueError("Retrieved course passages require a finite similarity score.")
            header = SOURCE_LINE.format(chunk_id=chunk_id, score=score)
            blocks.append(f"{header}\n{document.page_content}")
        return "\n\n".join(blocks)

    return search_course_knowledge
