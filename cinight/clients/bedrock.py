from __future__ import annotations

import asyncio
import json
import threading
from typing import Any, Awaitable, Callable

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    NoRegionError,
    ParamValidationError,
    PartialCredentialsError,
    ReadTimeoutError,
)

from cinight.clients.gemini import (
    ALLOWED_TOOL_NAMES,
    TOOL_DECLARATIONS,
    FakeGeminiResult,
    LLMProviderConfigError,
    LLMRateLimitError,
    LLMTemporaryError,
)


_RATE_LIMIT_CODES = {
    "ThrottlingException",
    "TooManyRequestsException",
    "LimitExceededException",
}

_TRANSIENT_CODES = {
    "ServiceUnavailableException",
    "ModelTimeoutException",
    "InternalServerException",
    "ModelNotReadyException",
}

_CONFIG_CODES = {
    "AccessDeniedException",
    "ValidationException",
    "ResourceNotFoundException",
    "UnrecognizedClientException",
    "InvalidSignatureException",
    "ExpiredTokenException",
}


def _lowercase_json_schema(schema: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in schema.items():
        if key == "type" and isinstance(val, str):
            out[key] = val.lower()
        elif isinstance(val, dict):
            out[key] = _lowercase_json_schema(val)
        elif isinstance(val, list):
            out[key] = [_lowercase_json_schema(item) if isinstance(item, dict) else item for item in val]
        else:
            out[key] = val
    return out


def build_bedrock_tool_config(declarations: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    decls = declarations if declarations is not None else TOOL_DECLARATIONS
    tools: list[dict[str, Any]] = []
    for decl in decls:
        tools.append(
            {
                "toolSpec": {
                    "name": decl["name"],
                    "description": decl["description"],
                    "inputSchema": {
                        "json": _lowercase_json_schema(decl["parameters"]),
                    },
                }
            }
        )
    return {"tools": tools}


def _normalize_converse_messages(messages: list[dict[str, str]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for msg in messages:
        text = str(msg.get("content") or "").strip()
        if not text:
            continue
        role = "assistant" if msg.get("role") == "assistant" else "user"
        if not normalized and role == "assistant":
            continue
        if normalized and normalized[-1]["role"] == role:
            prev_text = normalized[-1]["content"][0]["text"]
            normalized[-1]["content"][0]["text"] = f"{prev_text}\n\n{text}"
        else:
            normalized.append({"role": role, "content": [{"text": text}]})
    if not normalized:
        normalized.append({"role": "user", "content": [{"text": "Hello"}]})
    return normalized


class BedrockConverseClient:
    def __init__(
        self,
        region: str,
        model_id: str,
        max_tokens: int = 1536,
        aws_access_key_id: str = "",
        aws_secret_access_key: str = "",
        aws_session_token: str = "",
        use_default_credentials: bool = False,
        runtime_client: Any | None = None,
        session_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.region = (region or "").strip()
        self.model_id = (model_id or "").strip()
        self.max_tokens = max(128, min(8192, int(max_tokens)))
        self._aws_access_key_id = (aws_access_key_id or "").strip()
        self._aws_secret_access_key = (aws_secret_access_key or "").strip()
        self._aws_session_token = (aws_session_token or "").strip()
        self._use_default_credentials = bool(use_default_credentials)
        self._runtime_client = runtime_client
        self._session_factory = session_factory or boto3.Session
        self._client_lock = threading.Lock()
        self._supports_temperature = True
        self._tool_config = build_bedrock_tool_config(TOOL_DECLARATIONS)

    @property
    def is_configured(self) -> bool:
        if self._runtime_client is not None:
            return bool(self.model_id)
        if not (self.region and self.model_id):
            return False
        has_explicit_keys = bool(self._aws_access_key_id and self._aws_secret_access_key)
        return has_explicit_keys or self._use_default_credentials

    def _get_runtime_client(self) -> Any:
        if self._runtime_client is not None:
            return self._runtime_client
        with self._client_lock:
            if self._runtime_client is not None:
                return self._runtime_client
            session_kwargs: dict[str, Any] = {"region_name": self.region}
            if self._aws_access_key_id and self._aws_secret_access_key:
                session_kwargs["aws_access_key_id"] = self._aws_access_key_id
                session_kwargs["aws_secret_access_key"] = self._aws_secret_access_key
                if self._aws_session_token:
                    session_kwargs["aws_session_token"] = self._aws_session_token
            session = self._session_factory(**session_kwargs)
            boto_config = Config(
                retries={"max_attempts": 5, "mode": "adaptive"},
                connect_timeout=10,
                read_timeout=45,
            )
            self._runtime_client = session.client("bedrock-runtime", config=boto_config)
            return self._runtime_client

    async def _invoke_converse(self, payload: dict[str, Any]) -> dict[str, Any]:
        runtime = self._get_runtime_client()
        try:
            return await asyncio.to_thread(runtime.converse, **payload)
        except ClientError as exc:
            err = exc.response.get("Error", {})
            code = str(err.get("Code") or "ClientError")
            message = str(err.get("Message") or "")
            status_code = int(exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") or 0)
            if (
                code == "ValidationException"
                and "temperature" in message.lower()
                and "temperature" in (payload.get("inferenceConfig") or {})
            ):
                self._supports_temperature = False
                retry_payload = dict(payload)
                retry_inf = dict(payload["inferenceConfig"])
                retry_inf.pop("temperature", None)
                retry_payload["inferenceConfig"] = retry_inf
                return await self._invoke_converse(retry_payload)
            if code in _RATE_LIMIT_CODES or status_code == 429:
                raise LLMRateLimitError(f"Bedrock throttled ({code})") from exc
            if code in _TRANSIENT_CODES or status_code >= 500:
                raise LLMTemporaryError(f"Bedrock temporarily unavailable ({code})") from exc
            if code in _CONFIG_CODES or 400 <= status_code < 500:
                raise LLMProviderConfigError(f"Bedrock config or access error ({code})") from exc
            raise LLMTemporaryError(f"Bedrock error ({code})") from exc
        except (NoCredentialsError, PartialCredentialsError, NoRegionError, ParamValidationError) as exc:
            raise LLMProviderConfigError(f"Bedrock credential or parameter error ({exc.__class__.__name__})") from exc
        except (ConnectTimeoutError, ReadTimeoutError, EndpointConnectionError, BotoCoreError) as exc:
            raise LLMTemporaryError(f"Bedrock transport error ({exc.__class__.__name__})") from exc

    async def run_turn(
        self,
        system_prompt: str,
        messages: list[dict[str, str]],
        tool_executor: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]],
    ) -> FakeGeminiResult:
        if not self.is_configured:
            raise LLMProviderConfigError("Amazon Bedrock is not configured")

        converse_messages = _normalize_converse_messages(messages)
        receipts: list[dict[str, Any]] = []
        total_tool_calls = 0

        for _round in range(3):
            inf_config: dict[str, Any] = {"maxTokens": self.max_tokens}
            if self._supports_temperature:
                inf_config["temperature"] = 0.6
            payload: dict[str, Any] = {
                "modelId": self.model_id,
                "messages": converse_messages,
                "system": [{"text": system_prompt}],
                "inferenceConfig": inf_config,
                "toolConfig": self._tool_config,
            }
            response = await self._invoke_converse(payload)
            assistant_msg = response.get("output", {}).get("message") or {}
            content_blocks = assistant_msg.get("content") or []

            tool_uses = [block["toolUse"] for block in content_blocks if isinstance(block, dict) and "toolUse" in block]
            text_parts = [
                str(block["text"])
                for block in content_blocks
                if isinstance(block, dict) and "text" in block and block["text"]
            ]

            if not tool_uses or total_tool_calls >= 6:
                final_text = "\n".join(text_parts).strip() or "Done!"
                return FakeGeminiResult(
                    text=final_text,
                    receipts=receipts,
                    provider="bedrock",
                    model=self.model_id,
                )

            converse_messages.append(assistant_msg)
            tool_result_blocks: list[dict[str, Any]] = []
            for tu in tool_uses:
                if total_tool_calls >= 6:
                    break
                total_tool_calls += 1
                tool_use_id = str(tu.get("toolUseId") or f"tu-{total_tool_calls}")
                name = str(tu.get("name") or "")
                raw_input = tu.get("input")
                args = dict(raw_input) if isinstance(raw_input, dict) else {}

                if name not in ALLOWED_TOOL_NAMES:
                    result: dict[str, Any] = {"outcome": "rejected", "error": "Unsupported command"}
                    status_str = "error"
                else:
                    result = await tool_executor(name, args)
                    status_str = "error" if result.get("outcome") == "rejected" else "success"

                receipts.append({"tool": name, **result})
                tool_result_blocks.append(
                    {
                        "toolResult": {
                            "toolUseId": tool_use_id,
                            "content": [{"text": json.dumps(result, default=str)}],
                            "status": status_str,
                        }
                    }
                )

            converse_messages.append({"role": "user", "content": tool_result_blocks})

        return FakeGeminiResult(
            text="Finished processing your request.",
            receipts=receipts,
            provider="bedrock",
            model=self.model_id,
        )
