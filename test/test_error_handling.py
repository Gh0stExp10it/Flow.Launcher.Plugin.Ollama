import asyncio
import errno
import json
import sys
import tempfile
import unittest
from datetime import datetime
from itertools import product
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

project_dir = Path(__file__).resolve().parent.parent
sys.path.append(str(project_dir))
sys.path.append(str(project_dir / "lib"))

import httpx
from ollama import Client
from plugin.ollama import Ollama, OllamaFileSaveError
from plugin.query import Query, DownloadModel


class ErrorHandlingTests(unittest.TestCase):
    host = "http://localhost:11434"

    def make_plugin(self, pull_model=False):
        return SimpleNamespace(
            settings={
                "log_level": "ERROR",
                "ollama_host": self.host,
                "ollama_model": "test-model",
                "prompt_stop": "||",
                "pull_model": pull_model,
                "save_response": False,
                "enable_cot": True,
                "response_preview_length": "100",
                "preserve_newline": False,
            },
            manifest=SimpleNamespace(ico_path="Images/app.png", website="https://example.com",
                                     action_keyword="ol"),
            logger=Mock(),
            launcher=SimpleNamespace(api=SimpleNamespace(invoke=AsyncMock())),
        )

    def test_connection_failure_shows_settings_action_at_each_request_stage(self):
        stages = ("model_check", "chat", "model_download")
        errors = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.ProxyError)
        for stage, error_type in product(stages, errors):
            with self.subTest(stage=stage, error_type=error_type):
                requests = []

                def handle(request):
                    requests.append(request)
                    if stage == "model_check" or len(requests) == 2:
                        raise error_type("Connection failed", request=request)
                    if stage == "model_download":
                        return httpx.Response(404, json={"error": "model not found"})
                    return httpx.Response(200, json={"message": {"role": "assistant", "content": ""}})

                plugin = self.make_plugin(pull_model=stage == "model_download")
                with Client(host=self.host, transport=httpx.MockTransport(handle)) as client:
                    with patch("plugin.ollama.OllamaClient", return_value=client):
                        response = asyncio.run(Query(plugin)("Explain Docker ||"))

                self.assertEqual(len(response["Result"]), 1)
                result = response["Result"][0]
                self.assertEqual(result["Title"], f"Ollama is unreachable ({self.host})")
                self.assertEqual(result["SubTitle"],
                                 "Check that the Ollama service is running. Enter: open settings.")
                self.assertEqual(result["JsonRPCAction"],
                                 {"Method": "Flow.Launcher.OpenSettingDialog", "Parameters": []})
                self.assertEqual(result["IcoPath"], "Images/app.png")
                self.assertEqual(requests[-1].url.path,
                                 "/api/pull" if stage == "model_download" else "/api/chat")


    def test_successful_chat_still_returns_copy_action(self):
        requests = []
        plugin = self.make_plugin()

        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "message": {"role": "assistant", "content": "Docker runs containers."},
                "total_duration": 1000000,
            })

        with Client(host=self.host, transport=httpx.MockTransport(handle)) as client:
            with patch("plugin.ollama.OllamaClient", return_value=client):
                response = asyncio.run(Query(plugin)("Explain Docker ||"))
        result = response["Result"][0]
        self.assertEqual(result["Title"], "Copy Response to Clipboard")
        self.assertEqual(result["SubTitle"], "Docker runs containers.")
        self.assertEqual(requests[-1]["messages"], [{"role": "user", "content": "Explain Docker "}])
        plugin.launcher.api.invoke.assert_not_awaited()

    def run_query(self, handle, plugin=None):
        with Client(host=self.host, transport=httpx.MockTransport(handle)) as client:
            with patch("plugin.ollama.OllamaClient", return_value=client):
                return asyncio.run(Query(plugin or self.make_plugin())("Explain Docker ||"))["Result"]

    def test_missing_model_offers_explicit_download_without_pulling(self):
        requests = []

        def handle(request):
            requests.append(request)
            return httpx.Response(404, json={"error": "model not found"})

        plugin = self.make_plugin()
        results = self.run_query(handle, plugin)
        plugin.launcher.api.invoke.assert_not_awaited()
        self.assertEqual(len(requests), 1)
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0]["Title"], "Model is not installed (test-model)")
        self.assertEqual(results[0]["JsonRPCAction"], {
            "Method": "download_model",
            "Parameters": [self.host, "test-model", "Explain Docker ||"],
            "DontHideAfterAction": True,
        })
        self.assertEqual(results[1]["JsonRPCAction"]["Method"], "Flow.Launcher.OpenSettingDialog")


    def test_explicit_download_failure_returns_a_flow_notification(self):
        for status in (404, 500):
            with self.subTest(status=status):
                transport = httpx.MockTransport(
                    lambda request: httpx.Response(status, json={"error": "download failed"}))
                plugin = self.make_plugin()
                with Client(host=self.host, transport=transport) as client:
                    with patch("plugin.ollama.OllamaClient", return_value=client):
                        action = asyncio.run(DownloadModel(plugin)(self.host, "test-model", "Explain Docker ||"))
                self.assertEqual(action["Method"], "Flow.Launcher.ShowMsg")
                self.assertEqual(action["Parameters"][0], "Model download failed (test-model)")
                self.assertIn("download failed", action["Parameters"][1])
                self.assertFalse(plugin.settings["pull_model"])


    def test_auto_download_failure_is_distinct_from_missing_model(self):
        requests = []

        def handle(request):
            requests.append(request)
            status = 404 if len(requests) == 1 else 500
            return httpx.Response(status, json={"error": "download failed"})

        results = self.run_query(handle, self.make_plugin(pull_model=True))
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["Title"], "Model download failed (test-model)")
        self.assertEqual(results[0]["JsonRPCAction"], {
            "Method": "Flow.Launcher.ChangeQuery", "Parameters": ["ol Explain Docker ||", True],
            "DontHideAfterAction": True})

    def test_server_failure_is_visible_during_model_check_and_chat(self):
        for failing_request in (1, 2):
            with self.subTest(failing_request=failing_request):
                requests = []

                def handle(request):
                    requests.append(request)
                    if len(requests) == failing_request:
                        return httpx.Response(500, json={"error": "server failed"})
                    return httpx.Response(200, json={"message": {"role": "assistant", "content": ""}})

                results = self.run_query(handle)
                self.assertEqual(len(results), 1)
                self.assertEqual(results[0]["Title"], "Ollama request failed (HTTP 500)")
                self.assertIn("server failed", results[0]["SubTitle"])

    def test_empty_or_filtered_answers_are_visible(self):
        for content in (None, "", "   ", "<think>reasoning</think>"):
            with self.subTest(content=content):
                transport = lambda request: httpx.Response(200, json={
                    "message": {"role": "assistant", "content": content}})
                plugin = self.make_plugin()
                plugin.settings["enable_cot"] = False
                results = self.run_query(transport, plugin)
                self.assertEqual(results[0]["Title"], "Ollama returned an empty response")
                self.assertEqual(results[0]["JsonRPCAction"]["Method"], "Flow.Launcher.ChangeQuery")

    def test_invalid_response_and_read_timeout_have_visible_request_errors(self):
        def timeout(request):
            raise httpx.ReadTimeout("read timeout", request=request)

        for handle in (timeout, lambda request: httpx.Response(200, text="not JSON")):
            with self.subTest(handle=handle):
                results = self.run_query(handle)
                self.assertEqual(results[0]["Title"], "Ollama request failed")

    def test_unexpected_errors_are_visible_and_logged(self):
        plugin = self.make_plugin()
        with patch("plugin.query.Ollama", side_effect=RuntimeError("internal failure")):
            results = asyncio.run(Query(plugin)("Explain Docker ||"))["Result"]
        self.assertEqual(results[0]["Title"], "An unexpected error occurred")
        self.assertEqual(results[0]["JsonRPCAction"]["Method"], "Flow.Launcher.OpenSettingDialog")
        self.assertNotIn("internal failure", results[0]["SubTitle"])
        plugin.logger.exception.assert_called_once()

    def test_unfinished_prompts_do_not_connect_and_results_do_not_accumulate(self):
        query = Query(self.make_plugin())
        with patch("plugin.query.Ollama") as factory:
            for prompt in ("Explain", "Explain Docker"):
                self.assertEqual(len(asyncio.run(query(prompt))["Result"]), 1)
            factory.assert_not_called()

    def test_start_notification_precedes_manual_and_automatic_downloads(self):
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                plugin = self.make_plugin(pull_model=automatic)
                events = []
                calls = []

                async def notify(command):
                    events.append("notification")
                    self.assertEqual(command["Method"], "Flow.Launcher.ShowMsg")
                    self.assertEqual(command["Parameters"][0], "Model download started (test-model)")
                    self.assertIn("may take a while", command["Parameters"][1])

                plugin.launcher.api.invoke.side_effect = notify

                def handle(request):
                    calls.append(request)
                    if request.url.path == "/api/pull":
                        events.append("download")
                        return httpx.Response(200, json={"status": "success"})
                    if len(calls) == 1:
                        return httpx.Response(404, json={"error": "model not found"})
                    return httpx.Response(200, json={"message": {"role": "assistant", "content": "Answer"}})

                with Client(host=self.host, transport=httpx.MockTransport(handle)) as client:
                    with patch("plugin.ollama.OllamaClient", return_value=client):
                        if automatic:
                            response = asyncio.run(Query(plugin)("Explain Docker ||"))
                            self.assertEqual(response["Result"][0]["Title"], "Copy Response to Clipboard")
                        else:
                            action = asyncio.run(DownloadModel(plugin)(self.host, "test-model", "Explain Docker ||"))
                            self.assertEqual(action, {"Method": "Flow.Launcher.ChangeQuery",
                                                      "Parameters": ["ol Explain Docker ||", True]})
                            self.assertFalse(plugin.settings["pull_model"])
                self.assertEqual(events, ["notification", "download"])


    def test_notification_failure_does_not_prevent_the_download(self):
        plugin = self.make_plugin()
        plugin.launcher.api.invoke.side_effect = RuntimeError("notification failed")
        with patch("plugin.query.Ollama") as client:
            action = asyncio.run(DownloadModel(plugin)(self.host, "test-model", "Explain Docker ||"))
        client.return_value.download_model.assert_called_once()
        self.assertEqual(action["Method"], "Flow.Launcher.ChangeQuery")

    def test_file_save_failures_preserve_copy_action_and_show_settings(self):
        cases = [(True, PermissionError("Cannot read chat")),
                 (False, PermissionError("Cannot write chat")),
                 (False, OSError(errno.ENOSPC, "Disk is full"))]
        for existing_file, error in cases:
            with self.subTest(existing_file=existing_file, error=error):
                plugin = self.make_plugin()
                plugin.settings["save_response"] = True
                transport = httpx.MockTransport(lambda request: httpx.Response(200, json={
                    "message": {"role": "assistant", "content": "Answer"}, "total_duration": 0}))
                with Client(host=self.host, transport=transport) as client:
                    with patch("plugin.ollama.OllamaClient", return_value=client), \
                         patch("plugin.ollama.os.path.exists", return_value=existing_file), \
                         patch("plugin.ollama.open", side_effect=error, create=True):
                        results = asyncio.run(Query(plugin)("Test ||"))["Result"]
                self.assertEqual([result["Title"] for result in results],
                                 ["Copy Response to Clipboard", "Chat could not be saved"])
                self.assertEqual(results[0]["JsonRPCAction"]["Parameters"][0], "Answer")
                self.assertEqual(results[1]["JsonRPCAction"]["Method"], "Flow.Launcher.OpenSettingDialog")
                logged_error = plugin.logger.error.call_args.args[1]
                self.assertIsInstance(logged_error, OllamaFileSaveError)
                self.assertIs(logged_error.__cause__, error)

    def test_successful_file_save_preserves_existing_content(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "chat.txt"
            destination.write_text("Previous conversation", encoding="utf-8")
            with patch("plugin.ollama.os.path.abspath", return_value=str(destination)):
                filename = Ollama(self.host, "test-model").save_file(
                    "Question", "Answer", datetime(2026, 12, 9, 12), 1_999_000)
            self.assertEqual(filename, str(destination))
            content = destination.read_text(encoding="utf-8")
            self.assertIn("User: Question", content)
            self.assertIn("[2026-12-09 12:00:00] Ollama: Answer", content)
            self.assertTrue(content.endswith("Previous conversation"))


if __name__ == "__main__":
    unittest.main()
