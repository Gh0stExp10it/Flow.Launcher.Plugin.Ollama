import asyncio
import logging
from datetime import datetime

from pyflowlauncher import Plugin, Result, Method, api as API
from pyflowlauncher.models.json_rpc import JsonRPCResponse
from pyflowlauncher.api import NotSupportedError

from .ollama import (
    Ollama, OllamaError, OllamaConnectionError, OllamaModelNotFoundError,
    OllamaDownloadError, OllamaRequestFailedError, OllamaEmptyResponseError, OllamaFileSaveError,
)


class ErrorHandlingMethod(Method):
    def __init__(self, plugin: Plugin) -> None:
        super().__init__()
        self.plugin = plugin

    def _result(self, title, subtitle, action):
        if action and action.get("Method") in ("download_model", "Flow.Launcher.ChangeQuery"):
            action = {**action, "DontHideAfterAction": True}
        return Result(title=title, subtitle=subtitle, json_rpc_action=action,
                      icon=self.plugin.manifest.ico_path)

    def _retry_action(self, query):
        return API.change_query(f"{self.plugin.manifest.action_keyword} {query}", requery=True)

    async def _notify_download_started(self, model):
        try:
            await self.plugin.launcher.api.invoke(API.show_msg(
                f"Model download started ({model})",
                "Depending on the model size and your connection, this may take a while."))
        except NotSupportedError:
            self.plugin.logger.warning("Immediate download notifications require Python V2.")
        except Exception:
            # A notification failure must not prevent an explicitly requested download.
            self.plugin.logger.exception("Could not display the download-start notification")

    @staticmethod
    def _error_description(error):
        # Keep server responses readable without filling the result list with raw JSON or HTML.
        description = " ".join(str(error).split())
        return description if len(description) <= 160 else description[:157] + "..."

    def _error_results(self, error, query):
        if isinstance(error, OllamaConnectionError):
            return [self._result(
                f"Ollama is unreachable ({error.host})",
                "Check that the Ollama service is running. Enter: open settings.",
                API.open_setting_dialog())]
        if isinstance(error, OllamaModelNotFoundError):
            return [self._result(
                f"Model is not installed ({error.model})",
                "Enter: download this model.",
                {"Method": "download_model", "Parameters": [error.host, error.model, query]}),
                self._result("Open settings", "Choose another model or check its name.",
                             API.open_setting_dialog())]
        if isinstance(error, OllamaDownloadError):
            return [self._result(
                f"Model download failed ({error.model})",
                f"{self._error_description(error)} Enter: try again.", self._retry_action(query))]
        if isinstance(error, OllamaRequestFailedError):
            status = f" (HTTP {error.status_code})" if error.status_code and error.status_code > 0 else ""
            return [self._result(
                f"Ollama request failed{status}",
                f"{self._error_description(error)} Enter: try again.", self._retry_action(query))]
        if isinstance(error, OllamaEmptyResponseError):
            return [self._result("Ollama returned an empty response", "Enter: try again.",
                                 self._retry_action(query))]
        if isinstance(error, OllamaFileSaveError):
            return [self._result(
                "Chat could not be saved",
                "Check the destination folder and write permissions. Enter: open settings.",
                API.open_setting_dialog())]
        return [self._result("An unexpected error occurred",
                             "See plugin.log for details. Enter: open settings.",
                             API.open_setting_dialog())]


class Query(ErrorHandlingMethod):
    __name__ = "query"

    def __getattr__(self, name: str):
        try:
            return self.plugin.settings[name]
        except KeyError:
            raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")

    async def __call__(self, query: str) -> JsonRPCResponse:
        # Keep the RPC loop available to receive notification responses while Ollama blocks.
        # Each request owns its result list, including overlapping V2 requests.
        worker = Query(self.plugin)
        return await asyncio.to_thread(worker._execute, query, asyncio.get_running_loop())

    def _execute(self, query: str, loop) -> JsonRPCResponse:
        self._results = []
        client = None
        try:
            if self.log_level:
                log_level = getattr(logging, str(self.log_level).upper(), None)
                if isinstance(log_level, int):
                    self.plugin.logger.setLevel(log_level)

            if not self.prompt_stop:
                raise ValueError("Prompt Stop must not be empty.")
            if not query.endswith(self.prompt_stop):
                self.add_result(self._result(
                    f"To start Ollama, enter your prompt and end it with {self.prompt_stop}",
                    f"Current model: {self.ollama_model}", None))
            elif not self.ollama_host:
                self.add_result(self._result("Ollama host is not configured",
                                             "Enter: open settings.", API.open_setting_dialog()))
            else:
                client = Ollama(self.ollama_host, self.ollama_model)
                timestamp = datetime.now()
                def notify_download():
                    notification = self._notify_download_started(self.ollama_model)
                    asyncio.run_coroutine_threadsafe(notification, loop).result()

                client.check_model(pull_model=self.pull_model, on_download=notify_download)
                response, duration = client.chat(query=query[:-len(self.prompt_stop)])
                if not self.enable_cot:
                    response = client.remove_cot(response)
                    if not response.strip():
                        raise OllamaEmptyResponseError()

                self.add_result(self._result(
                    "Copy Response to Clipboard",
                    client.shorten(response, int(self.response_preview_length), self.preserve_newline),
                    API.copy_to_clipboard(text=response)))

                if self.save_response:
                    filename = client.save_file(query, response, timestamp, duration)
                    self.add_result(self._result(
                        "Open Chat in Editor", "Enter: open the saved chat.",
                        API.shell_run(command=f'start "" "{filename}"', filename="cmd.exe")))
                else:
                    self.add_result(self._result(
                        "Open Chat in Editor [DISABLED]", "Save Chat to File is disabled.",
                        API.open_setting_dialog()))
        except OllamaError as error:
            self.plugin.logger.error("Ollama query failed: %s", error, exc_info=True)
            for result in self._error_results(error, query):
                self.add_result(result)
        except Exception as error:
            self.plugin.logger.exception("Unexpected error executing query")
            for result in self._error_results(error, query):
                self.add_result(result)
        finally:
            if client is not None:
                client.close()
        return self.return_results()


class DownloadModel(ErrorHandlingMethod):
    __name__ = "download_model"

    async def __call__(self, host: str, model: str, query: str):
        """An explicit download action; it never changes the automatic-download setting.

        Notify Flow before pulling, report failures through the same message API,
        and requery the original prompt after a successful pull.
        """
        def download():
            client = Ollama(host, model)
            try:
                client.download_model()
            finally:
                client.close()

        try:
            await self._notify_download_started(model)
            await asyncio.to_thread(download)
        except Exception as error:
            self.plugin.logger.exception("Model download action failed")
            result = self._error_results(error, query)[0]
            description = ("Check that the Ollama service is running."
                           if isinstance(error, OllamaConnectionError)
                           else self._error_description(error) if isinstance(error, OllamaError)
                           else "See plugin.log for details.")
            return API.show_msg(result.title, f"{description} Select the download action to try again.")
        return self._retry_action(query)
