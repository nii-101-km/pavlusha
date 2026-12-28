"""Bounded code references from Pavlusha's reasoning_code module."""

import re
import uuid
from collections import OrderedDict

from pavcore.types import AgentError


def extract_code_blocks(reasoning, *, allow_unclosed_tail=False):
    """Recognize line-based Markdown fences without changing payload whitespace."""
    blocks = []
    fence = None
    payload = []
    for line in reasoning.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence is None:
            match = re.fullmatch(r" {0,3}(`{3,}|~{3,})([^`\r\n]*)", stripped)
            if match:
                fence = match.group(1)
                payload = []
        elif re.fullmatch(
            r" {0,3}" + re.escape(fence[0]) + "{" + str(len(fence)) + r",}[ \t]*", stripped
        ):
            blocks.append("".join(payload))
            fence = None
        else:
            payload.append(line)
    if fence is not None and not allow_unclosed_tail:
        raise AgentError(
            "unclosed Markdown fence in current reasoning; emit complete blocks before writing"
        )
    return blocks


def extract_code_block(reasoning, block_index=None):
    blocks = extract_code_blocks(reasoning)
    if not blocks:
        raise AgentError(
            "No complete block. Include the file in a closed Markdown fence in this response "
            "before calling with destination and mode only."
        )
    if block_index is None:
        if len(blocks) != 1:
            raise AgentError(
                "current reasoning contains "
                + str(len(blocks))
                + " complete fenced blocks; provide block_index (1-based) when multiple, "
                "or emit one complete block in this response"
            )
        return blocks[0]
    if type(block_index) is not int or block_index < 1 or block_index > len(blocks):
        raise AgentError(
            "block_index must select an existing block in current reasoning (1.."
            + str(len(blocks))
            + ")"
        )
    return blocks[block_index - 1]


class ReasoningCodeStore:
    """Bounded, immutable references scoped to one runtime, never global history."""

    def __init__(self, max_bytes=1024 * 1024, max_blocks=64):
        self.blocks = OrderedDict()
        self.max_bytes = max_bytes
        self.max_blocks = max_blocks
        self.prefix = uuid.uuid4().hex[:12]
        self.serial = 0
        self.bytes = 0

    def capture(self, reasoning, turn):
        # Retain only closed blocks; a trailing partial block never gets an ID.
        blocks = extract_code_blocks(reasoning, allow_unclosed_tail=True)
        for code in blocks:
            size = len(code.encode("utf-8"))
            if size > self.max_bytes:
                continue
            self.serial += 1
            ref = self.prefix + ":" + str(self.serial)
            self.blocks[ref] = (turn, code)
            self.bytes += size
            while self.bytes > self.max_bytes or len(self.blocks) > self.max_blocks:
                _, old = self.blocks.popitem(last=False)
                self.bytes -= len(old[1].encode("utf-8"))

    def clear(self):
        self.blocks.clear()
        self.bytes = 0
        # Keep the monotonic serial so forgotten IDs are never reused.

    def get(self, ref):
        if ref not in self.blocks:
            raise AgentError("unknown or expired block_ref in this controller run; no file written")
        return self.blocks[ref][1]
