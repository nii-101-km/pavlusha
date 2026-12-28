"""Optional policies for carrying journal messages across planned resets."""

import json
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from pavcore import Module
from pavcore.types import AgentError


class RecentMessages(Module):
    name = "recent_messages"

    def retained(self, available):
        return min(3, available)


class TokenWindow(Module):
    name = "token_window"

    def __init__(self, base_url, capacity, settings, api_key=""):
        if not isinstance(settings, dict) or settings.keys() - {
            "tokenizer_url",
            "context_tokens",
            "retain_fraction",
            "single_fraction",
        }:
            raise ValueError("Invalid token_window settings")
        size = settings.get("context_tokens", capacity)
        if type(size) is not int or size != capacity or size <= 0:
            raise ValueError("token_window context_tokens must match runtime context_tokens")
        retain = settings.get("retain_fraction", 0.25)
        single = settings.get("single_fraction", 0.4)
        if any(type(n) not in (int, float) for n in (retain, single)) or not 0 < retain <= single <= 1:
            raise ValueError("token_window requires 0 < retain_fraction <= single_fraction <= 1")
        self.retain_limit = int(size * retain)
        self.single_limit = int(size * single)
        default = base_url.rstrip("/").removesuffix("/v1")
        endpoint = settings.get("tokenizer_url", default)
        if not isinstance(endpoint, str):
            raise ValueError("Invalid tokenizer_url")
        parsed = urlsplit(endpoint)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("token_window requires an HTTP(S) tokenizer_url or model URL")
        self.endpoint = endpoint.rstrip("/")
        self.api_key = api_key if self.endpoint == default else ""

    def count(self, message):
        content = message.get("content")
        if not isinstance(content, str):
            raise AgentError("token_window: expected text messages")
        request = Request(
            self.endpoint + "/tokenize",
            data=json.dumps(dict(content=content, add_special=False)).encode(),
            headers={"Content-Type": "application/json"},
        )
        if self.api_key:
            request.add_unredirected_header("Authorization", "Bearer " + self.api_key)
        try:
            with urlopen(request, timeout=30) as response:
                tokens = json.load(response)["tokens"]
            if not isinstance(tokens, list):
                raise ValueError("tokens must be a list")
            return len(tokens)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise AgentError(f"token_window: tokenizer failed: {exc}") from exc

    def choose(self, history, boundary):
        """Return the turn cursor, skipped messages in the first turn and token usage."""
        latest = after = history[-1]["turn_id"]
        skip = total = 0
        for turn in reversed(history):
            number = turn["turn_id"]
            if number <= boundary:
                break
            messages = turn["messages"]
            for index in reversed(range(len(messages))):
                count = self.count(messages[index])
                if count > self.single_limit:
                    return latest, 0, 0
                if after != latest and total + count > self.retain_limit:
                    return after, skip, total
                after, skip = number - 1, index
                total += count
                if total > self.retain_limit:
                    return after, skip, total
        return after, skip, total
