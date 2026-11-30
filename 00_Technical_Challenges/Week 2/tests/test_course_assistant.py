"""Offline checks for course retrieval, graph routing, and the HTTP contract."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.retrievers import BaseRetriever
from langchain_core.runnables import RunnableLambda
from langgraph.errors import GraphRecursionError
from openai import OpenAIError
from pydantic import Field
from qdrant_client import QdrantClient, models

from agent_app import api, graph, index, service
from agent_app.schemas import AskRequest
from agent_app.tools import COURSE_SEARCH_TOOL_NAME, make_search_tool
from data_pipeline.config import COLLECTION_NAME, EMBED_DIMENSIONS, RAW_DATA_PATH


class FixedEmbeddings(Embeddings):
    def embed_documents(self, texts):
        raise AssertionError("Startup must reuse the stored document embeddings.")

    def embed_query(self, text):
        return [1.0] + [0.0] * (EMBED_DIMENSIONS - 1)


class StubRetriever(BaseRetriever):
    documents: list[Document] = Field(default_factory=list)
    calls: list = Field(default_factory=list)

    def _get_relevant_documents(self, query, *, run_manager, k=None):
        self.calls.append((query, k))
        return self.documents[:k] if k is not None else self.documents


def course_document(chunk_id=7, text="Set clear decision criteria.", score=0.875):
    return Document(page_content=text, metadata={"chunk_id": chunk_id, "score": score})


def tool_call(call_id="call-course"):
    return AIMessage(
        content="",
        tool_calls=[{"name": COURSE_SEARCH_TOOL_NAME, "args": {"query": "decision criteria"},
                     "id": call_id, "type": "tool_call"}],
    )


def fake_model_reply(messages, config):
    assert isinstance(messages[0], SystemMessage)
    assert "Think Like a CEO" in messages[0].content
    if isinstance(messages[-1], HumanMessage):
        if "125" in messages[-1].content:
            return AIMessage(content="1000")
        return tool_call()
    return AIMessage(content="Set clear decision criteria [chunk 7].")


def model_stub():
    model = Mock()
    model.bind_tools.return_value = RunnableLambda(fake_model_reply)
    model.invoke.side_effect = AssertionError("Normal completion must not use fallback synthesis.")
    return model


def exhausted_agent(messages, error=None):
    """Expose a completed snapshot before raising, like a compiled graph stream."""
    def stream(*args, **kwargs):
        yield {"messages": messages}
        raise error if error is not None else GraphRecursionError("Forced processing limit")

    agent = Mock(spec=["stream"])
    agent.stream.side_effect = stream
    return agent


class RetrievalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.storage = Path(self.temporary.name) / "qdrant"
        self.documents = [
            Document(page_content="Set criteria.", metadata={"chunk_id": 0, "source": str(RAW_DATA_PATH)}),
            Document(page_content="Ask for feedback.", metadata={"chunk_id": 1, "source": str(RAW_DATA_PATH)}),
        ]
        client = QdrantClient(path=str(self.storage))
        client.create_collection(
            COLLECTION_NAME,
            vectors_config=models.VectorParams(size=EMBED_DIMENSIONS, distance=models.Distance.COSINE),
        )
        client.upsert(
            COLLECTION_NAME,
            points=[
                models.PointStruct(
                    id=i, vector=[float(j == i) for j in range(EMBED_DIMENSIONS)],
                    payload={"page_content": doc.page_content, "metadata": doc.metadata},
                )
                for i, doc in enumerate(self.documents)
            ],
        )
        client.close()
        self.patches = [
            patch.object(index, "QDRANT_PATH", self.storage),
            patch.object(index, "prepare_documents", return_value=self.documents),
            patch.object(index, "OpenAIEmbeddings", return_value=FixedEmbeddings()),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)
        self.addCleanup(self.temporary.cleanup)

    def test_existing_vectors_and_per_request_limits(self):
        retriever = index.build_retriever(RAW_DATA_PATH)
        try:
            first = retriever.invoke("decision", k=1)
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0].metadata["chunk_id"], 0)
            self.assertAlmostEqual(first[0].metadata["score"], 1.0, places=5)
            self.assertEqual(len(retriever.invoke("decision", k=2)), 2)
            self.assertEqual(retriever.k, 3)
        finally:
            retriever.close()

    def test_different_corpus_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "course assistant uses"):
            index.build_retriever(RAW_DATA_PATH.with_name("HealthWellnessGuide.txt"))

    def test_incomplete_index_is_rejected_and_unlocked(self):
        with patch.object(index, "prepare_documents", return_value=[*self.documents, course_document()]):
            with self.assertRaisesRegex(RuntimeError, "incomplete"):
                index.build_retriever(RAW_DATA_PATH)
        client = QdrantClient(path=str(self.storage))
        self.assertEqual(client.count(COLLECTION_NAME).count, 2)
        client.close()

    def test_api_uses_saved_index_and_releases_it_between_lifespans(self):
        with patch.object(graph, "ChatOpenAI", return_value=model_stub()), patch.dict(
            os.environ, {"TAVILY_API_KEY": "", "LANGSMITH_TRACING": "false"}
        ):
            for _ in range(2):
                with TestClient(api.app) as client:
                    self.assertTrue(client.get("/health").json()["agent_ready"])
                    answer = client.post("/ask", json={"question": "How do I make decisions?", "k": 1})
                    self.assertEqual(answer.status_code, 200, answer.text)
                    self.assertTrue(answer.json()["used_retrieval"])
                    self.assertEqual(len(answer.json()["sources"]), 1)
                    self.assertEqual(answer.json()["sources"][0]["chunk_id"], 0)
                    self.assertEqual(client.post("/ask", json={"question": " ", "k": 1}).status_code, 400)
                    self.assertEqual(client.post("/ask", json={"question": "Hi", "k": 99}).status_code, 422)


class ToolAndGraphTests(unittest.TestCase):
    def setUp(self):
        self.retriever = StubRetriever(documents=[course_document()])
        self.tool = make_search_tool(self.retriever)

    def test_tool_schema_and_source_contract(self):
        self.assertEqual(set(self.tool.args), {"query"})
        result = self.tool.invoke({"query": "criteria"}, config={"configurable": {"retrieval_k": 2}})
        self.assertIn("[source chunk_id=7 score=0.875]", result)
        self.assertEqual(self.retriever.calls, [("criteria", 2)])

    def test_empty_retrieval(self):
        self.retriever.documents = []
        self.assertIn("No relevant passages", self.tool.invoke({"query": "missing"}))

    def test_invalid_score_is_rejected(self):
        self.retriever.documents[0].metadata["score"] = float("nan")
        with self.assertRaisesRegex(ValueError, "finite"):
            self.tool.invoke({"query": "criteria"})

    def test_router(self):
        self.assertEqual(graph.should_continue({"messages": []}), "end")
        self.assertEqual(graph.should_continue({"messages": [AIMessage(content="Hello")]}), "end")
        self.assertEqual(graph.should_continue({"messages": [tool_call()]}), "tools")

    def test_complete_graph_and_request_config(self):
        with patch.object(graph, "ChatOpenAI", return_value=model_stub()):
            agent = graph.build_agent_graph([self.tool])
            response = service.answer_question(AskRequest(question="Decision criteria?", k=1), agent)
        self.assertTrue(response.used_retrieval)
        self.assertEqual(response.sources[0].chunk_id, 7)
        self.assertEqual(self.retriever.calls, [("decision criteria", 1)])
        self.assertEqual([step.node for step in response.trace], ["agent", "tools", "agent"])

    def test_direct_arithmetic_skips_retrieval(self):
        with patch.object(graph, "ChatOpenAI", return_value=model_stub()):
            agent = graph.build_agent_graph([self.tool])
            response = service.answer_question(AskRequest(question="What is 125 * 8?"), agent)
        self.assertEqual(response.answer, "1000")
        self.assertFalse(response.used_retrieval)
        self.assertEqual(response.sources, [])
        self.assertEqual(self.retriever.calls, [])

    def test_repeated_tool_calls_hit_step_limit(self):
        counter = 0

        def always_call(messages, config):
            nonlocal counter
            counter += 1
            return tool_call(f"call-{counter}")

        model = Mock()
        model.bind_tools.return_value = RunnableLambda(always_call)
        with patch.object(graph, "ChatOpenAI", return_value=model):
            agent = graph.build_agent_graph([self.tool])
            with self.assertRaises(GraphRecursionError):
                agent.invoke({"messages": [HumanMessage(content="Loop")]}, config={"recursion_limit": 3})


class RecursionFallbackTests(unittest.TestCase):
    def test_exhaustion_retains_full_passages_and_makes_one_tool_free_call(self):
        passage = "Decision criteria. " * 20 + "A supporting detail beyond the preview."
        for limit in [2, 3, 4, None]:
            with self.subTest(limit=limit):
                retriever = StubRetriever(documents=[course_document(text=passage)])
                model = Mock()
                model.bind_tools.return_value = RunnableLambda(
                    lambda messages: tool_call(f"call-{len(messages)}")
                )
                model.invoke.return_value = AIMessage(content="Use clear criteria [chunk 7].")
                with patch.object(graph, "ChatOpenAI", return_value=model):
                    agent = graph.build_agent_graph([make_search_tool(retriever)])
                    if limit is not None:
                        agent = agent.with_config({"recursion_limit": limit})
                    response = service.answer_question(AskRequest(question="Decision criteria?", k=1), agent)

                self.assertTrue(response.answer.startswith(service.LIMITED_CONTEXT_NOTICE + "\n\n"))
                self.assertIn("Use clear criteria [chunk 7].", response.answer)
                self.assertTrue(response.used_retrieval)
                self.assertEqual([source.chunk_id for source in response.sources], [7])
                self.assertEqual(response.sources[0].preview, passage[:160])
                self.assertEqual(response.sources[0].score, 0.875)
                searches = (12 if limit is None else limit) // 2
                self.assertEqual(retriever.calls, [("decision criteria", 1)] * searches)
                self.assertEqual(sum(step.node == "tools" for step in response.trace), searches)
                self.assertEqual([step.node for step in response.trace[-2:]], ["fallback", "agent"])
                self.assertEqual(response.trace[-1].detail, response.answer)
                model.invoke.assert_called_once()
                model.bind_tools.assert_called_once()
                supplied_messages = model.invoke.call_args.args[0]
                self.assertEqual([message.type for message in supplied_messages], ["system", "human"])
                self.assertIn(passage, supplied_messages[1].content)
                self.assertIn("[chunk 7]", supplied_messages[1].content)
                self.assertEqual(model.invoke.call_args.kwargs, {"config": {"configurable": {"retrieval_k": 1}}})

    def test_exhaustion_before_retrieval_or_with_empty_results_skips_synthesis(self):
        for limit, documents in [(1, [course_document()]), (3, [])]:
            with self.subTest(limit=limit):
                retriever = StubRetriever(documents=documents)
                model = Mock()
                model.bind_tools.return_value = RunnableLambda(
                    lambda messages: tool_call(f"call-{len(messages)}")
                )
                with patch.object(graph, "ChatOpenAI", return_value=model):
                    agent = graph.build_agent_graph([make_search_tool(retriever)]).with_config(
                        {"recursion_limit": limit}
                    )
                    response = service.answer_question(AskRequest(question="Missing course concept?"), agent)
                self.assertTrue(response.answer.startswith(service.LIMITED_CONTEXT_NOTICE))
                self.assertIn("No relevant course passages", response.answer)
                self.assertTrue(response.used_retrieval)
                self.assertEqual(response.sources, [])
                self.assertNotIn("[chunk", response.answer)
                model.invoke.assert_not_called()

    def test_fallback_deduplicates_and_excludes_failed_and_web_passages(self):
        messages = [
            tool_call(),
            ToolMessage(content="[source chunk_id=7 score=0.800]\nOlder passage",
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="a"),
            ToolMessage(content="[source chunk_id=7 score=0.900]\nBest course passage",
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="b"),
            ToolMessage(content="[source chunk_id=3 score=0.990]\nFailed passage",
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="c", status="error"),
            ToolMessage(content="[source chunk_id=99 score=1.000]\nWeb passage",
                        name="tavily_search", tool_call_id="d"),
            tool_call("unfinished"),
        ]
        with patch.object(service, "synthesize_limited_context", return_value=AIMessage(content="Answer [chunk 7].")) as synthesize:
            response = service.answer_question(AskRequest(question="Course?"), exhausted_agent(messages))
        self.assertEqual(synthesize.call_args.args[1], "[chunk 7]\nBest course passage")
        self.assertEqual([source.chunk_id for source in response.sources], [7])
        self.assertEqual(response.sources[0].score, 0.9)
        self.assertEqual(sum(step.node == "tools" for step in response.trace), 4)

        with patch.object(service, "synthesize_limited_context") as synthesize:
            response = service.answer_question(AskRequest(question="Course?"), exhausted_agent(messages[3:]))
        synthesize.assert_not_called()
        self.assertEqual(response.sources, [])

    def test_concurrent_requests_do_not_share_passages(self):
        barrier = Barrier(2)
        expected = {"First": 7, "Second": 8}

        def stream(inputs, config, stream_mode):
            question = inputs["messages"][0].content
            chunk_id = expected[question]
            barrier.wait(timeout=5)
            yield {"messages": [
                *inputs["messages"],
                ToolMessage(content=f"[source chunk_id={chunk_id} score=0.900]\n{question} passage",
                            name=COURSE_SEARCH_TOOL_NAME, tool_call_id=question),
            ]}
            barrier.wait(timeout=5)
            raise GraphRecursionError("Forced processing limit")

        def synthesize(question, passages, config):
            self.assertEqual(passages, f"[chunk {expected[question]}]\n{question} passage")
            return AIMessage(content=f"{question} answer [chunk {expected[question]}].")

        agent = Mock(spec=["stream"])
        agent.stream.side_effect = stream
        with patch.object(service, "synthesize_limited_context", side_effect=synthesize):
            with ThreadPoolExecutor(max_workers=2) as executor:
                responses = list(executor.map(
                    lambda question: service.answer_question(AskRequest(question=question), agent),
                    expected,
                ))
        for question, response in zip(expected, responses):
            self.assertEqual([source.chunk_id for source in response.sources], [expected[question]])
            self.assertIn(f"{question} answer", response.answer)

    def test_unrelated_stream_errors_and_synthesis_errors_propagate(self):
        messages = [ToolMessage(content="[source chunk_id=7 score=0.900]\nCourse passage",
                                name=COURSE_SEARCH_TOOL_NAME, tool_call_id="a")]
        with patch.object(service, "synthesize_limited_context") as synthesize:
            with self.assertRaisesRegex(OpenAIError, "Graph provider failed"):
                service.answer_question(
                    AskRequest(question="Course?"), exhausted_agent(messages, OpenAIError("Graph provider failed"))
                )
        synthesize.assert_not_called()
        with patch.object(service, "synthesize_limited_context", side_effect=OpenAIError("Synthesis failed")) as synthesize:
            with self.assertRaisesRegex(OpenAIError, "Synthesis failed"):
                service.answer_question(AskRequest(question="Course?"), exhausted_agent(messages))
        synthesize.assert_called_once()

    def test_api_returns_limited_context_with_existing_response_fields(self):
        messages = [ToolMessage(content="[source chunk_id=7 score=0.900]\nCourse passage",
                                name=COURSE_SEARCH_TOOL_NAME, tool_call_id="a")]
        with patch.object(service, "build_agent", return_value=exhausted_agent(messages)), patch.object(
            service, "synthesize_limited_context", return_value=AIMessage(content="Answer [chunk 7].")
        ):
            with TestClient(api.app) as client:
                response = client.post("/ask", json={"question": "Course?"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(set(body), {"answer", "sources", "trace", "used_retrieval"})
        self.assertTrue(body["answer"].startswith(service.LIMITED_CONTEXT_NOTICE))
        self.assertEqual(body["sources"][0]["chunk_id"], 7)


class ResponseTests(unittest.TestCase):
    def test_deduplicates_course_sources_and_ignores_web_headers(self):
        messages = [
            tool_call(),
            ToolMessage(content="[source chunk_id=7 score=0.800]\n" + "x" * 200,
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="a"),
            ToolMessage(content="[source chunk_id=7 score=0.900]\nUpdated passage",
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="b"),
            ToolMessage(content="[source chunk_id=99 score=1.000]\nNot a course source",
                        name="tavily_search", tool_call_id="c"),
            AIMessage(content=[{"type": "text", "text": "Course answer"},
                               {"type": "reasoning", "reasoning": "Hidden"}]),
        ]
        response = service.answer_question(
            AskRequest(question="Course?"), RunnableLambda(lambda _, **kwargs: {"messages": messages})
        )
        self.assertEqual(response.answer, "Course answer")
        self.assertEqual(len(response.sources), 1)
        self.assertEqual(response.sources[0].score, 0.9)
        self.assertEqual(response.sources[0].preview, "Updated passage")
        self.assertNotIn("Hidden", str(response.trace))

    def test_failed_tool_result_does_not_create_sources(self):
        messages = [
            tool_call(),
            ToolMessage(content="[source chunk_id=3 score=0.900]\nFailed result",
                        name=COURSE_SEARCH_TOOL_NAME, tool_call_id="a", status="error"),
            AIMessage(content="I could not retrieve the course material."),
        ]
        response = service.answer_question(
            AskRequest(question="Course?"), RunnableLambda(lambda _, **kwargs: {"messages": messages})
        )
        self.assertTrue(response.used_retrieval)
        self.assertEqual(response.sources, [])

    def test_multiple_headers_and_preview_limit(self):
        sources = service._parse_sources(
            "[source chunk_id=0 score=-0.100]\n" + "x" * 200 +
            "\n\n[source chunk_id=1 score=0.200]\nSecond passage"
        )
        self.assertEqual([source.chunk_id for source in sources], [0, 1])
        self.assertEqual(len(sources[0].preview), 160)
        self.assertEqual(sources[1].preview, "Second passage")

    def test_missing_final_answer_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "final answer"):
            service.answer_question(
                AskRequest(question="Course?"), RunnableLambda(lambda _, **kwargs: {"messages": [tool_call()]})
            )

    def test_corpus_selection_ignores_wellness_file(self):
        self.assertEqual(api.find_corpus(), RAW_DATA_PATH)

    def test_api_startup_failure_remains_visible(self):
        with patch.object(service, "build_agent", side_effect=RuntimeError("Index missing")):
            with TestClient(api.app) as client:
                self.assertFalse(client.get("/health").json()["agent_ready"])
                response = client.post("/ask", json={"question": "Course?"})
                self.assertEqual(response.status_code, 503)
                self.assertIn("Index missing", response.json()["detail"])

    def test_api_provider_error(self):
        with patch.object(service, "build_agent", return_value=Mock()):
            with TestClient(api.app) as client:
                with patch.object(service, "answer_question", side_effect=OpenAIError("Provider failed")):
                    response = client.post("/ask", json={"question": "Course?"})
                    self.assertEqual(response.status_code, 502)


if __name__ == "__main__":
    unittest.main()
