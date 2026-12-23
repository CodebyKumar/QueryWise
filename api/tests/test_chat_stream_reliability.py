import asyncio
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from controller.rag_controller import RAGController
from schema.rag_schema import QueryRequest
from service.features.chat_session_service import (
    ChatSessionService,
    chat_session_service,
)
from service.features.user_documents_service import user_documents_service
from service.rag.embedding_service import (
    EmbeddingService,
    EmbeddingUnavailableError,
)
from service.rag.rag_service import RAGService, rag_service


class GenerationPromptTests(unittest.TestCase):
    def test_selected_response_styles_have_distinct_guidance(self):
        prompts = {
            style: RAGService._build_generation_prompt(
                "Explain this", [], [], [], style
            )
            for style in ("auto", "detailed", "concise", "balanced")
        }

        self.assertIn("few direct sentences", prompts["concise"])
        self.assertIn("thorough, well-organized explanation", prompts["detailed"])
        self.assertIn("Choose the response length based on the question", prompts["auto"])
        self.assertIn("moderately concise", prompts["balanced"])
        self.assertNotIn("You MUST use Markdown table", prompts["detailed"])
        self.assertIn("Do not repeat previous answers", prompts["auto"])


class EmbeddingServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_model_load_runs_off_event_loop(self):
        service = EmbeddingService()
        event_loop_thread = threading.get_ident()

        with patch.object(
            service, "_get_fastembed_model", side_effect=threading.get_ident
        ):
            model_thread = await service._load_fastembed_model()

        self.assertNotEqual(model_thread, event_loop_thread)

    async def test_local_model_load_timeout_is_reported(self):
        service = EmbeddingService()

        def slow_model_load():
            time.sleep(0.03)
            return object()

        with (
            patch("service.rag.embedding_service.FASTEMBED_LOAD_TIMEOUT_SECONDS", 0.001),
            patch.object(service, "_get_fastembed_model", side_effect=slow_model_load),
        ):
            with self.assertRaises(EmbeddingUnavailableError):
                await service._load_fastembed_model()

        await asyncio.sleep(0.04)

    async def test_missing_local_model_is_an_explicit_failure(self):
        service = EmbeddingService()
        with patch.object(service, "_get_fastembed_model", return_value=None):
            with self.assertRaises(EmbeddingUnavailableError):
                await service._load_fastembed_model()


class RetrievalProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_retrieval_uses_the_configured_user_embedding_key(self):
        with (
            patch(
                "service.rag.rag_service.embedding_service.get_embedding",
                new=AsyncMock(return_value=[0.1, 0.2]),
            ) as get_embedding,
            patch(
                "service.rag.rag_service.pinecone_service.query_vectors",
                new=AsyncMock(return_value=[]),
            ),
        ):
            await rag_service.retrieval_module(
                "question", username="tester", embedding_api_key="user-google-key"
            )

        get_embedding.assert_awaited_once_with(
            "question", api_key="user-google-key"
        )


class ChatStreamPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_session_creation_failure_is_not_returned_as_an_empty_success(self):
        service = ChatSessionService()
        with patch.object(
            service, "get_collection", new=AsyncMock(side_effect=RuntimeError("db down"))
        ):
            with self.assertRaisesRegex(RuntimeError, "db down"):
                await service.create_session("tester")

    async def test_regeneration_replaces_only_the_latest_assistant_message(self):
        service = ChatSessionService()
        collection = SimpleNamespace(
            find_one=AsyncMock(
                return_value={
                    "messages": [
                        {"role": "user", "content": "Question"},
                        {"role": "assistant", "content": "Old answer"},
                    ]
                }
            ),
            update_one=AsyncMock(return_value=SimpleNamespace(modified_count=1)),
        )
        with patch.object(service, "get_collection", new=AsyncMock(return_value=collection)):
            replaced = await service.replace_last_assistant_message(
                "test-session", "tester", "New answer"
            )

        self.assertTrue(replaced)
        update = collection.update_one.await_args.args[1]["$set"]
        self.assertEqual(update["messages.1"]["content"], "New answer")
        self.assertEqual(update["messages.1"]["role"], "assistant")

    async def test_retrieval_failure_persists_user_and_error_and_emits_error_event(self):
        controller = RAGController()
        request = QueryRequest(query="Summarize this document")
        session_id = "test-session"

        with (
            patch.object(controller, "_resolve_and_log_key", return_value=None),
            patch.object(
                chat_session_service,
                "get_session",
                new=AsyncMock(return_value={"messages": []}),
            ),
            patch.object(
                chat_session_service, "add_message", new=AsyncMock(return_value=True)
            ) as add_message,
            patch.object(
                user_documents_service,
                "get_user_documents",
                new=AsyncMock(
                    return_value=[{"title": "Doc", "description": "A document"}]
                ),
            ),
            patch.object(
                rag_service,
                "pre_retrieval_module",
                new=AsyncMock(return_value="Summarize this document"),
            ),
            patch.object(
                rag_service,
                "retrieval_module",
                new=AsyncMock(
                    side_effect=EmbeddingUnavailableError("Embedding provider unavailable")
                ),
            ),
        ):
            events = [
                event
                async for event in controller.orchestrate_rag_flow_stream(
                    request, {"username": "tester", "api_keys": {}}, session_id
                )
            ]

        self.assertEqual(add_message.await_args_list[0].args[2:4], ("user", request.query))
        self.assertEqual(add_message.await_args_list[1].args[2], "assistant")
        self.assertTrue(add_message.await_args_list[1].args[5]["is_error"])
        self.assertTrue(any('"type": "error"' in event for event in events))

    async def test_regeneration_does_not_append_another_user_turn(self):
        controller = RAGController()
        request = QueryRequest(query="Question", selected_documents=[], regenerate=True)

        with (
            patch.object(controller, "_resolve_and_log_key", return_value=None),
            patch.object(
                chat_session_service,
                "get_session",
                new=AsyncMock(
                    return_value={
                        "messages": [
                            {"role": "user", "content": "Question"},
                            {"role": "assistant", "content": "Old answer"},
                        ]
                    }
                ),
            ),
            patch.object(
                chat_session_service, "add_message", new=AsyncMock(return_value=True)
            ) as add_message,
            patch.object(
                chat_session_service,
                "replace_last_assistant_message",
                new=AsyncMock(return_value=True),
            ) as replace_assistant,
        ):
            events = [
                event
                async for event in controller.orchestrate_rag_flow_stream(
                    request, {"username": "tester", "api_keys": {}}, "test-session"
                )
            ]

        add_message.assert_not_awaited()
        replace_assistant.assert_awaited_once()
        self.assertTrue(any('"type": "done"' in event for event in events))


if __name__ == "__main__":
    unittest.main()
