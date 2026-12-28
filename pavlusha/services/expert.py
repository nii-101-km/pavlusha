"""Stateless consultant with its own endpoint, credentials and session budget."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
from pathlib import Path
from urllib.parse import urlsplit

from pavcore import Module

EXPERT_SYSTEM = (
    "You are a technical consultant assisting an autonomous Worker. Analyze only "
    "the supplied question and context. Return useful technical analysis or "
    "recommendations as ordinary answer text. You do not control the task and "
    "cannot perform actions. Do not return hidden chain-of-thought."
)


class ExpertService(Module):
    name = "expert_service"

    def __init__(self, config, workdir):
        if not isinstance(config, dict):
            path = Path(config).expanduser().resolve(strict=True)
            if path.is_relative_to(workdir):
                raise ValueError("Keep the trusted expert configuration outside the workspace")
            config = json.loads(path.read_text(encoding="utf-8"))
        allowed = {
            "base_url",
            "model",
            "allow_network",
            "api_key_env",
            "max_tokens",
            "max_calls",
            "timeout",
            "transport",
            "reasoning_effort",
        }
        if not isinstance(config, dict) or set(config) - allowed:
            raise ValueError("Invalid expert configuration")
        base = config.get("base_url")
        if not isinstance(base, str) or any(c.isspace() or ord(c) < 32 for c in base):
            raise ValueError("Invalid expert base_url")
        self.url = urlsplit(base)
        if (
            self.url.scheme not in ("http", "https")
            or not self.url.hostname
            or self.url.port == 0
            or self.url.username is not None
            or self.url.query
            or self.url.fragment
            or "\\" in base
        ):
            raise ValueError("Expected HTTP(S) expert base_url without credentials, query or fragment")
        self.model = config.get("model")
        self.network = config.get("allow_network", False)
        self.transport = config.get("transport", "chat-completions")
        self.reasoning_effort = config.get("reasoning_effort")
        self.max_calls = config.get("max_calls", 5)
        self.max_tokens = config.get("max_tokens", 4096)
        self.timeout = config.get("timeout", 60)
        self.key_env = config.get("api_key_env")
        self.calls = 0
        if not isinstance(self.model, str) or not self.model.strip() or type(self.network) is not bool:
            raise ValueError("Expected expert model and boolean allow_network")
        if self.transport not in ("chat-completions", "perplexity-agent"):
            raise ValueError("Unknown expert transport")
        if self.reasoning_effort is not None and not isinstance(self.reasoning_effort, str):
            raise ValueError("Invalid expert reasoning_effort")
        if self.key_env is not None and (
            not isinstance(self.key_env, str) or not re.fullmatch(r"[a-zA-Z_]\w*", self.key_env)
        ):
            raise ValueError("Expected an environment variable name for api_key_env")
        if (
            type(self.max_tokens) is not int
            or self.max_tokens <= 0
            or type(self.max_calls) is not int
            or self.max_calls < 0
            or type(self.timeout) not in (int, float)
            or not math.isfinite(self.timeout)
            or self.timeout <= 0
        ):
            raise ValueError("Invalid expert limits")

    def committed(self, turn):
        # Journal replay and live commits use the same cumulative counter.
        if (turn.get("action") or {}).get("action") == "ask_expert":
            value = turn["result"]["value"]
            self.calls = max(self.calls, value.get("calls", 0))

    def _post(self, endpoint, payload, key):
        # Do not follow redirects or forward authorization to another endpoint.
        connection = (
            http.client.HTTPSConnection if self.url.scheme == "https" else http.client.HTTPConnection
        )
        conn = connection(self.url.hostname, self.url.port, timeout=self.timeout)
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = "Bearer " + key
        try:
            conn.request(
                "POST",
                self.url.path.rstrip("/") + endpoint,
                json.dumps(payload, ensure_ascii=False).encode(),
                headers,
            )
            response = conn.getresponse()
            if response.status != 200:
                return {"error": "expert_http_error", "http_status": response.status}
            raw = response.read(2_000_001)
            if len(raw) > 2_000_000:
                return {"error": "expert_response_too_large"}
            body = json.loads(raw)
            if self.transport == "perplexity-agent":
                return self._perplexity_answer(body)
            return self._chat_answer(body)
        finally:
            conn.close()

    def ask(self, question, context):
        if not isinstance(question, str) or not question.strip() or not isinstance(context, str):
            return {"error": "invalid_expert_input"}
        if not self.network:
            return {
                "error": "network_not_granted",
                "hint": "Set allow_network=true in the expert configuration",
            }
        if self.calls >= self.max_calls:
            return {"error": "expert_call_limit", "calls": self.calls, "max_calls": self.max_calls}
        key = os.environ.get(self.key_env, "") if self.key_env else ""
        if self.key_env and not key:
            return {"error": "expert_missing_api_key"}

        def safe(text):
            return text.replace(key, "[REDACTED]") if key else text

        self.calls += 1
        started = time.monotonic()
        try:
            if self.transport == "perplexity-agent":
                result = self._perplexity_completion(safe(question), safe(context), key)
            else:
                result = self._chat_completion(safe(question), safe(context), key)
            if "answer" in result:
                if len(result["answer"]) > 24000:
                    result = {"error": "expert_response_too_large"}
                else:
                    result["answer"] = safe(result["answer"])
                    result["answer"].encode("utf-8")
        except TimeoutError:
            result = {"error": "expert_timeout"}
        except (OSError, http.client.HTTPException):
            result = {"error": "expert_connection_error"}
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            AttributeError,
            RecursionError,
            OverflowError,
        ):
            result = {"error": "expert_malformed_response"}
        return dict(
            result,
            model=safe(self.model),
            calls=self.calls,
            max_calls=self.max_calls,
            duration_seconds=round(time.monotonic() - started, 3),
        )

    def _chat_completion(self, question, context, key):
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": EXPERT_SYSTEM},
                {"role": "user", "content": question},
                {"role": "user", "content": context},
            ],
            "temperature": 0.1,
            "max_tokens": self.max_tokens,
            "stream": False,
        }
        if self.reasoning_effort is not None:
            payload["reasoning_effort"] = self.reasoning_effort
        return self._post("/chat/completions", payload, key)

    @staticmethod
    def _chat_answer(body):
        answer = body["choices"][0]["message"].get("content")
        if not isinstance(answer, str) or not answer.strip():
            return {"error": "expert_malformed_response"}
        usage = body.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return {
            "answer": answer,
            **{
                name: value if type(value := usage.get(name)) is int and value >= 0 else None
                for name in ("prompt_tokens", "completion_tokens")
            },
        }

    def _perplexity_completion(self, question: str, context: str, key: str) -> dict:
        """Translate one explicit request using the documented POST /v1/agent contract.

        https://docs.perplexity.ai/api-reference/agent-post
        No preset, tools, previous response, background run or SDK retries.
        """
        payload = {
            "model": self.model,
            "instructions": EXPERT_SYSTEM,
            "input": [
                {"type": "message", "role": "user", "content": question},
            ],
            "max_output_tokens": self.max_tokens,
            "stream": False,
        }
        if context.strip():
            payload["input"].append({"type": "message", "role": "user", "content": context})
        if self.reasoning_effort is not None:
            payload["reasoning"] = {"effort": self.reasoning_effort}
        return self._post("/agent", payload, key)

    @staticmethod
    def _perplexity_answer(body):
        usage = body.get("usage")
        usage = usage if isinstance(usage, dict) else {}

        def tokens(name):
            value = usage.get(name)
            return value if type(value) is int and value >= 0 else None

        counts = {"prompt_tokens": tokens("input_tokens"), "completion_tokens": tokens("output_tokens")}
        status = body.get("status")
        if status not in {"completed", "failed", "incomplete", "in_progress", "queued", "cancelled"}:
            raise ValueError("missing or invalid response status")
        if status != "completed" or body.get("error") is not None:
            return {"error": "expert_provider_failed", "status": status, **counts}
        texts = []
        for item in body["output"]:
            if item.get("type") != "message" or item.get("role") != "assistant":
                continue
            if item.get("status") != "completed":
                continue
            for part in item["content"]:
                if part.get("type") == "output_text":
                    if not isinstance(part.get("text"), str):
                        raise ValueError("invalid output text")
                    texts.append(part["text"])
        answer = "\n".join(texts)
        if not answer.strip():
            return {"error": "expert_malformed_response", **counts}
        return {"answer": answer, **counts}
