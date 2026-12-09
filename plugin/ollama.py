import logging
import os
import re
from json import JSONDecodeError
from datetime import datetime, timedelta
from httpx import ConnectTimeout, HTTPError, NetworkError, ProxyError, Timeout, TimeoutException
from pydantic import ValidationError
from ollama import Client as OllamaClient, RequestError as OllamaRequestError, ResponseError as OllamaResponseError


class OllamaError(Exception):
    """Base class for expected Ollama failures."""


class OllamaConnectionError(OllamaError):
    """Raised when a connection to the configured Ollama host fails."""

    def __init__(self, host: str):
        self.host = host
        super().__init__("Cannot connect to the Ollama service.")


class OllamaModelNotFoundError(OllamaError):
    def __init__(self, host: str, model: str):
        self.host = host
        self.model = model
        super().__init__(f"Model '{model}' is not installed.")


class OllamaRequestFailedError(OllamaError):
    def __init__(self, message: str, status_code=None):
        self.status_code = status_code
        super().__init__(message)


class OllamaDownloadError(OllamaRequestFailedError):
    def __init__(self, model: str, message: str, status_code=None):
        self.model = model
        super().__init__(message, status_code)


class OllamaEmptyResponseError(OllamaError):
    def __init__(self):
        super().__init__("Ollama returned an empty response.")


class OllamaFileSaveError(OllamaError):
    """Raised when a chat file cannot be read or written."""

    def __init__(self, path: str):
        self.path = path
        super().__init__(f"Could not save chat to '{path}'.")


CONNECTION_ERRORS = (ConnectionError, ConnectTimeout, NetworkError, ProxyError)


def request_error_message(error):
    if isinstance(error, TimeoutException):
        return "The Ollama request timed out."
    if isinstance(error, (JSONDecodeError, ValidationError)):
        return "Ollama returned an invalid response."
    return str(error) or "The Ollama request failed."


class Ollama:
    def __init__(self, ollama_host, ollama_model):
        """
        Initializes an Ollama client object.

        Args:
            * self (object): Reference to the current object instance.
            * ollama_host (str): The hostname or IP address of the Ollama server.
            * ollama_model (str): The name of the Ollama model to use for communication.
        """
        self.ollama_host = ollama_host
        self.ollama_model = ollama_model
        self.initialized = False
            
    def initialize(self):
        """
        Establishes a connection to the Ollama server.

        Args:
            * self (object): Reference to the current object instance.
        """
        if not self.initialized:
            # Initialize
            self.ollama_client = OllamaClient(
                host=self.ollama_host,
                timeout=Timeout(None, connect=5.0)
            )
            self.initialized = True
            logging.info("Ollama-Client initialized.")

    def close(self):
        """Release the connection after a request in the persistent V2 process."""
        if self.initialized:
            self.ollama_client.close()
            self.initialized = False

    def check_model(self, pull_model: bool, on_download=None) -> bool:
        """
        Checks if the specified Ollama model exists and attempts to download it if not.
        
        Args:
            * self (object): Reference to the current object instance.
            * pull_model (bool, optional): A flag indicating whether to automatically download the model if it's not found. Defaults to False.

        Returns:
            * bool: True if the model exists or was downloaded successfully.

        Raises:
            OllamaError: If the model is missing or the request fails.
        """
        self.initialize()
        
        try:
            self.ollama_client.chat(self.ollama_model)
            logging.info(f"LLM/Model '{self.ollama_model}' exists, no download required!")
            return True
        except CONNECTION_ERRORS as e:
            raise OllamaConnectionError(self.ollama_host) from e
        except OllamaResponseError as e:
            if e.status_code == 404:
                if pull_model:
                    if on_download is not None:
                        on_download()
                    self.download_model()
                    return True
                raise OllamaModelNotFoundError(self.ollama_host, self.ollama_model) from e
            raise OllamaRequestFailedError(e.error, e.status_code) from e
        except (HTTPError, OllamaRequestError, JSONDecodeError, ValidationError) as e:
            raise OllamaRequestFailedError(request_error_message(e)) from e

    def download_model(self):
        """Download the configured model after automatic or explicit approval."""
        self.initialize()
        try:
            response = self.ollama_client.pull(self.ollama_model)
        except CONNECTION_ERRORS as e:
            raise OllamaConnectionError(self.ollama_host) from e
        except OllamaResponseError as e:
            raise OllamaDownloadError(self.ollama_model, e.error, e.status_code) from e
        except (HTTPError, OllamaRequestError, JSONDecodeError, ValidationError) as e:
            raise OllamaDownloadError(self.ollama_model, request_error_message(e)) from e
        if not response or response.status != "success":
            raise OllamaDownloadError(self.ollama_model, "Ollama did not confirm a successful download.")
    
    def chat(self, query: str) -> tuple[str, int]:
        """
        Sends the requested chat message to the Ollama model and retrieves the response.

        Args:
            * self (object): Reference to the current object instance.
            * query (str, optional): The message to send to the model.

        Returns:
            * tuple[str, int]: The response content and duration in nanoseconds.

        Raises:
            OllamaError: If the request fails or returns no answer.
        """
        try:
            response = self.ollama_client.chat(
                model=self.ollama_model,
                messages=[{"role": "user", "content": query}]
            )

            if not response or not response.message or not (response.message.content or "").strip():
                raise OllamaEmptyResponseError()
            return response.message.content, response.total_duration or 0
        except CONNECTION_ERRORS as e:
            raise OllamaConnectionError(self.ollama_host) from e
        except OllamaResponseError as e:
            if e.status_code == 404:
                raise OllamaModelNotFoundError(self.ollama_host, self.ollama_model) from e
            raise OllamaRequestFailedError(e.error, e.status_code) from e
        except (HTTPError, OllamaRequestError, JSONDecodeError, ValidationError) as e:
            raise OllamaRequestFailedError(request_error_message(e)) from e

    def shorten(self, string: str, length: int, preserve_newline: bool = False) -> str:
        """
        Shortens a string and appends "..." if it exceeds a specified length.
        Provides an option to preserve or replace newlines with spaces.

        Args:
            * self (object): Reference to the current object instance.
            * string (str): The string to be shortened.
            * length (int): The maximum desired length of the output string.
            * preserve_newlines (bool): If True, preserves newlines. If False, replaces them with spaces.

        Returns:
            str: The shortened string with "...".
        """

        if not preserve_newline:
            string = string.replace("\n", " ")

        if len(string) > length:
            return string[:length - 3] + "..."
        else:
            return string

    def save_file(self, query: str, response: str, timestamp: datetime, duration: int) -> str:
        """
        Saves a chat conversation with timestamps to a text file.
        Appends the new conversation to an existing file with the same name if it exists.
        Raises `OllamaFileSaveError` if reading or writing the chat file fails.

        Args:
            * self (object): Reference to the current object instance.
            * query (str): The user's query sent to the Ollama model.
            * response (str): The response received from the Ollama model.
            * timestamp (datetime): The timestamp of when the conversation occurred.
            * duration (int): The total processing time of the request on the Ollama server in milliseconds.

        Returns:
            * str: The absolute path of the successfully saved file.
        """
        formatted_query_timestamp = timestamp.strftime("%Y-%m-%d %H:%M:%S")
        formatted_filename_timestamp = timestamp.strftime("%Y-%m-%d_%H-%M-%S")
        
        # Create a timedelta object with milliseconds and remaining microseconds
        milliseconds = duration // 1000000
        microseconds = duration % 1000000
        delta = timedelta(milliseconds=milliseconds, microseconds=microseconds)
        response_timestamp = timestamp + delta
        formatted_response_timestamp = response_timestamp.strftime("%Y-%m-%d %H:%M:%S")
        
        new_content = f"[{formatted_query_timestamp}] User: {query}\n[{formatted_response_timestamp}] Ollama: {response}\n\n"
        
        filename = f"Ollama_Chat_{formatted_filename_timestamp}.txt"
        try:
            filename = os.path.abspath(filename)
            if os.path.exists(filename):
                with open(filename, "r", encoding="utf-8") as file:
                    existing_content = file.read()
            else:
                existing_content = ""

            with open(filename, "w", encoding="utf-8") as file:
                file.write(new_content + existing_content)
        except (OSError, UnicodeError) as error:
            raise OllamaFileSaveError(filename) from error

        return filename
    
    def remove_cot(self, string: str) -> str:
        """
        Removes the CoT (Chain-of-Thought) reasoning for supported models in post-processing.
        This option will remove the <think> tag and suppress intermediate reasoning steps.

        Args:
            * self (object): Reference to the current object instance.
            * string (str): The string/response with CoT to be cleaned.

        Returns:
            str: The cleaned string/response withouth CoT.
        """

        # Regex pattern: Match <think> and </think> including content and ensures that '.' matches newlines as well
        if "<think>" in string and "</think>" in string:
            string = re.sub(pattern=r"<think>.*?</think>",
                            repl="",
                            string=string,
                            flags=re.DOTALL
                        ).strip()
        
        return string
