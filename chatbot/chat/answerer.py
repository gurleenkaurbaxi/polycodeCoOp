"""
Single Groq LLM call per user message.

The system prompt is rebuilt every turn from the conversation's CodeIndex so
it carries the code relevant to *this* question. Older turns are trimmed to
keep the request inside Groq's free-tier token-per-minute limit.
"""

import re
import time

from groq import Groq, RateLimitError

from conversation.store import Conversation
from chat.context import build_system_prompt

MODEL          = "qwen/qwen3.8-27b"
MAX_TOKENS     = 1024
HISTORY_TURNS  = 6        # last N messages (user + assistant) sent back
HISTORY_CHARS  = 700      # per message
MAX_RETRIES    = 3

_THINK = re.compile(r"<think>.*?</think>\s*", re.DOTALL)


def _history(conversation: Conversation) -> list[dict]:
    out = []
    for m in conversation.messages[-HISTORY_TURNS:]:
        text = m["content"]
        if len(text) > HISTORY_CHARS:
            text = text[:HISTORY_CHARS] + " …"
        out.append({"role": m["role"], "content": text})
    return out


def get_answer(client: Groq, conversation: Conversation, user_message: str) -> str:
    # Use the previous question too, so follow-ups like "who calls it?"
    # still retrieve the code the conversation is about.
    prev_user = [m["content"] for m in conversation.messages if m["role"] == "user"][-1:]
    retrieval_query = " ".join(prev_user + [user_message])
    system_prompt = build_system_prompt(conversation.context_json, retrieval_query)

    messages = (
        [{"role": "system", "content": system_prompt}]
        + _history(conversation)
        + [{"role": "user", "content": user_message}]
    )

    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                messages=messages,
            )
            reply = response.choices[0].message.content or ""
            return _THINK.sub("", reply).strip()
        except RateLimitError as e:
            if attempt == MAX_RETRIES:
                raise
            wait = _retry_after(e)
            print(f"[Groq] rate limited, retrying in {wait:.1f}s")
            time.sleep(wait)
    raise RuntimeError("unreachable")


def _retry_after(e: RateLimitError) -> float:
    try:
        value = float(e.response.headers.get("retry-after", "5"))
    except (AttributeError, ValueError):
        value = 5.0
    return min(max(value, 1.0), 20.0)
