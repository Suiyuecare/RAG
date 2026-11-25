"""RAG-Anything wired to Claude (text + vision) and a local bge-m3 embedding model.

ingest.py and query.py both build their RAGAnything instance through build_rag().
"""

import asyncio
import base64
import os
from dataclasses import dataclass, field
from pathlib import Path

import anthropic
import numpy as np
from dotenv import load_dotenv

RAG_DIR = Path(__file__).resolve().parent
ERP_ROOT = RAG_DIR.parent
load_dotenv(RAG_DIR / ".env", override=False)
# LightRAG reads this when the instance is created; entity descriptions follow it.
os.environ.setdefault("SUMMARY_LANGUAGE", "Traditional Chinese")

from lightrag.utils import EmbeddingFunc, logger  # noqa: E402
from raganything import RAGAnything, RAGAnythingConfig  # noqa: E402
from raganything.image_signature import image_mime_type  # noqa: E402

LLM_MODEL = os.getenv("LLM_MODEL") or "claude-opus-5-5"
EXTRACT_MODEL = os.getenv("EXTRACT_MODEL") or LLM_MODEL
VISION_MODEL = os.getenv("VISION_MODEL") or EXTRACT_MODEL
EXTRACT_EFFORT = os.getenv("EXTRACT_EFFORT") or "low"
QUERY_EFFORT = os.getenv("QUERY_EFFORT") or "medium"
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL") or "BAAI/bge-m3"
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM") or 1024)
WORKING_DIR = Path(os.getenv("WORKING_DIR") or RAG_DIR / "rag_storage")
OUTPUT_DIR = Path(os.getenv("OUTPUT_DIR") or RAG_DIR / "output")
MAX_TOKENS = 32000

# Models that take the server-side refusal fallback (`fallbacks: "default"`).
FALLBACK_MODELS = {"claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}

# USD per 1M tokens: (input, output, cache read). Cache writes bill at 1.25x input.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}


@dataclass
class Usage:
    """Token totals per model across every Claude call in this process."""

    by_model: dict = field(default_factory=dict)

    def add(self, model: str, usage) -> None:
        t = self.by_model.setdefault(
            model, {"calls": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0}
        )
        t["calls"] += 1
        t["input"] += usage.input_tokens
        t["output"] += usage.output_tokens
        t["cache_write"] += usage.cache_creation_input_tokens or 0
        t["cache_read"] += usage.cache_read_input_tokens or 0

    def cost(self) -> float | None:
        total = 0.0
        for model, t in self.by_model.items():
            if model not in PRICES:
                return None
            inp, out, read = PRICES[model]
            total += (
                t["input"] * inp + t["cache_write"] * inp * 1.25 + t["cache_read"] * read + t["output"] * out
            ) / 1e6
        return total

    def report(self) -> str:
        if not self.by_model:
            return "Claude usage: no calls"
        lines = ["Claude usage:"]
        for model, t in self.by_model.items():
            lines.append(
                f"  {model}: {t['calls']} calls, input {t['input']:,} "
                f"(+{t['cache_write']:,} cache write, {t['cache_read']:,} cache read), output {t['output']:,}"
            )
        cost = self.cost()
        lines.append(f"  estimated cost: ${cost:.2f}" if cost is not None else "  estimated cost: unknown model price")
        return "\n".join(lines)


USAGE = Usage()
_client: anthropic.AsyncAnthropic | None = None


def has_credentials() -> bool:
    return bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic(max_retries=6)
    return _client


def _request(model: str, messages: list, system: str | None, effort: str | None, cache_system: bool) -> dict:
    params = {"model": model, "max_tokens": MAX_TOKENS, "messages": messages}
    if system:
        block = {"type": "text", "text": system}
        if cache_system:
            # LightRAG sends the same extraction prompt with every chunk; cache it.
            block["cache_control"] = {"type": "ephemeral"}
        params["system"] = [block]
    if effort:
        params["output_config"] = {"effort": effort}
    if model in FALLBACK_MODELS:
        params["betas"] = ["server-side-fallback-2026-07-01"]
        params["fallbacks"] = "default"
    return params


def _finish(msg) -> str:
    USAGE.add(msg.model, msg.usage)
    if msg.stop_reason == "refusal":
        category = msg.stop_details.category if msg.stop_details else None
        raise RuntimeError(f"Claude declined the request (category: {category})")
    if msg.stop_reason == "max_tokens":
        logger.warning(f"Claude output hit max_tokens ({MAX_TOKENS}) and was truncated")
    return "".join(block.text for block in msg.content if block.type == "text")


async def _complete(params: dict) -> str:
    async with _get_client().beta.messages.stream(**params) as stream:
        return _finish(await stream.get_final_message())


async def _stream(params: dict):
    async with _get_client().beta.messages.stream(**params) as stream:
        async for text in stream.text_stream:
            yield text
        _finish(await stream.get_final_message())


async def call_claude(
    model: str,
    messages: list,
    system: str | None = None,
    effort: str | None = None,
    cache_system: bool = False,
    stream: bool = False,
):
    params = _request(model, messages, system, effort, cache_system)
    return _stream(params) if stream else await _complete(params)


def _history(prompt, history_messages) -> list:
    messages = [
        {"role": m["role"], "content": m["content"]}
        for m in history_messages or []
        if m.get("role") in ("user", "assistant")
    ]
    messages.append({"role": "user", "content": prompt})
    return messages


def make_llm_func(model: str, effort: str, cache_system: bool):
    """LightRAG-style completion function. Extra LightRAG kwargs (hashing_kv,
    keyword_extraction, enable_cot, ...) have no Claude equivalent and are dropped."""

    async def llm_func(prompt, system_prompt=None, history_messages=None, **kwargs):
        return await call_claude(
            model,
            _history(prompt, history_messages),
            system_prompt,
            effort,
            cache_system=cache_system,
            stream=bool(kwargs.get("stream")),
        )

    return llm_func


extract_llm_func = make_llm_func(EXTRACT_MODEL, EXTRACT_EFFORT, cache_system=True)
answer_llm_func = make_llm_func(LLM_MODEL, QUERY_EFFORT, cache_system=False)


def _image_block(media_type: str, data: str) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _from_openai(messages: list) -> tuple[list, str | None]:
    """Convert RAG-Anything's OpenAI-style VLM messages to Claude's shape."""
    system_parts, converted = [], []
    for m in messages:
        if not m:
            continue
        if m["role"] == "system":
            system_parts.append(m["content"])
            continue
        content = m["content"]
        if isinstance(content, list):
            parts = []
            for part in content:
                if part.get("type") == "image_url":
                    header, data = part["image_url"]["url"].split(",", 1)
                    parts.append(_image_block(header.removeprefix("data:").split(";")[0], data))
                else:
                    parts.append(part)
            content = parts
        converted.append({"role": m["role"], "content": content})
    return converted, "\n\n".join(system_parts) or None


async def vision_model_func(
    prompt, system_prompt=None, history_messages=None, image_data=None, messages=None, **kwargs
):
    stream = bool(kwargs.get("stream"))
    if messages:
        # Query time: retrieved context with images, answered by the query model.
        claude_messages, system = _from_openai(messages)
        return await call_claude(LLM_MODEL, claude_messages, system, QUERY_EFFORT, stream=stream)
    if image_data:
        # Ingest time: describe one image from a parsed PDF/Office file.
        media_type = image_mime_type(base64.b64decode(image_data[:24])) or "image/jpeg"
        content = [_image_block(media_type, image_data), {"type": "text", "text": prompt}]
        return await call_claude(
            VISION_MODEL, [{"role": "user", "content": content}], system_prompt, EXTRACT_EFFORT, stream=stream
        )
    return await extract_llm_func(prompt, system_prompt, history_messages, **kwargs)


_embedder = None
_embed_lock = asyncio.Lock()


def _get_embedder():
    global _embedder
    if _embedder is None:
        from sentence_transformers import SentenceTransformer

        _embedder = SentenceTransformer(EMBEDDING_MODEL)
    return _embedder


async def _embed(texts: list[str], **kwargs) -> np.ndarray:
    # One encode at a time: the model is shared and runs on the Mac's GPU.
    async with _embed_lock:
        model = await asyncio.to_thread(_get_embedder)
        return await asyncio.to_thread(
            model.encode,
            texts,
            batch_size=16,
            normalize_embeddings=True,
            convert_to_numpy=True,
            show_progress_bar=False,
        )


embedding_func = EmbeddingFunc(
    embedding_dim=EMBEDDING_DIM,
    max_token_size=8192,
    func=_embed,
    model_name=EMBEDDING_MODEL.split("/")[-1],
)


def build_rag() -> RAGAnything:
    config = RAGAnythingConfig(
        working_dir=str(WORKING_DIR),
        parser=os.getenv("PARSER") or "docling",
        parse_method="auto",
        parser_output_dir=str(OUTPUT_DIR),
        enable_image_processing=True,
        enable_table_processing=True,
        enable_equation_processing=True,
    )
    return RAGAnything(
        config=config,
        llm_model_func=extract_llm_func,
        vision_model_func=vision_model_func,
        embedding_func=embedding_func,
        lightrag_kwargs={"llm_model_name": EXTRACT_MODEL},
    )
