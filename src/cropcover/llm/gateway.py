"""One door to every LLM provider, with retries, fallback, and call recording."""

import asyncio
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import httpx

from cropcover.config import Settings
from cropcover.logging_setup import request_id_ctx

logger = logging.getLogger("cropcover.llm")

PRICES_USD = {
    "gemini-3.8-flash": (0.75, 3.75),
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "openai/gpt-oss-20b": (0.075, 0.30),
    "openai/gpt-oss-120b": (0.15, 0.60),
}

MAX_WAIT = 20.0
Message = dict[str, str]
Recorder = Callable[[dict], Awaitable[None]]


class LLMError(Exception):
    """Provider failure and whether retrying the same provider can help."""

    def __init__(
        self,
        message: str,
        *,
        retryable: bool,
        retry_after: float | None = None,
    ):
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class LLMUnavailable(Exception):
    """No provider could answer."""


@dataclass
class Reply:
    text: str = ""
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass
class LLMResult:
    text: str
    provider: str
    model: str
    tokens_in: int
    tokens_out: int
    latency_ms: int
    attempts: int
    fallback_used: bool
    cost_inr: float


def cost_inr(
    model: str,
    tokens_in: int,
    tokens_out: int,
    usd_inr: float,
) -> float:
    price_in, price_out = PRICES_USD.get(model, (0.0, 0.0))
    return round(
        (tokens_in * price_in + tokens_out * price_out) / 1_000_000 * usd_inr,
        6,
    )


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


class OpenAICompatProvider:
    """OpenAI chat-completions API client usable with Gemini, Groq, or local servers."""

    def __init__(
        self,
        name,
        base_url,
        api_key,
        model,
        *,
        timeout=30.0,
        client=None,
    ):
        self.name, self.model = name, model
        self._url = base_url.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(timeout, connect=10.0))

    async def aclose(self) -> None:
        await self._client.aclose()

    # UPDATED: response_format and max_tokens support
    def _body(
        self,
        messages: list[Message],
        temperature: float,
        stream: bool,
        response_format: dict | None = None,
        max_tokens: int | None = None,
    ) -> dict:
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
        }

        if stream:
            body |= {
                "stream": True,
                "stream_options": {"include_usage": True},
            }

        if response_format:
            body["response_format"] = response_format

        if max_tokens is not None:
            body["max_tokens"] = max_tokens

        return body

    @staticmethod
    def _error(response):
        code = response.status_code
        wait = response.headers.get("retry-after", "")
        retry_after = float(wait) if wait.replace(".", "", 1).isdigit() else None

        return LLMError(
            f"HTTP {code}: {response.text[:200]}",
            retryable=code in {408, 429} or code >= 500,
            retry_after=retry_after,
        )

    @staticmethod
    def _network_error(exc):
        return LLMError(
            type(exc).__name__,
            retryable=not isinstance(exc, httpx.TimeoutException),
        )

    # UPDATED: correct provider request and response handling
    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.2,
        response_format: dict | None = None,
        max_tokens: int | None = None,
    ) -> Reply:
        body = self._body(
            messages,
            temperature,
            False,
            response_format,
            max_tokens,
        )

        try:
            response = await self._client.post(
                self._url,
                headers=self._headers,
                json=body,
            )
        except httpx.TransportError as exc:
            raise self._network_error(exc) from exc

        if response.status_code != 200:
            raise self._error(response)

        data = response.json()
        usage = data.get("usage") or {}
        text = data["choices"][0]["message"].get("content") or ""

        return Reply(
            text,
            usage.get("prompt_tokens", 0),
            usage.get("completion_tokens", 0),
        )

    async def stream(self, messages, usage, *, temperature=0.2):
        try:
            async with self._client.stream(
                "POST",
                self._url,
                headers=self._headers,
                json=self._body(messages, temperature, True),
            ) as response:
                if response.status_code != 200:
                    await response.aread()
                    raise self._error(response)

                finished = False

                async for line in response.aiter_lines():
                    if not line.startswith("data:"):
                        continue

                    payload = line[5:].strip()

                    if payload == "[DONE]":
                        finished = True
                        break

                    chunk = json.loads(payload)

                    if chunk.get("usage"):
                        usage.tokens_in = chunk["usage"].get("prompt_tokens", 0)
                        usage.tokens_out = chunk["usage"].get("completion_tokens", 0)

                    for choice in chunk.get("choices") or []:
                        finished = finished or bool(choice.get("finish_reason"))

                        piece = (choice.get("delta") or {}).get("content")

                        if piece:
                            yield piece

                if not finished:
                    raise LLMError(
                        "the stream ended early",
                        retryable=True,
                    )

        except httpx.TransportError as exc:
            raise self._network_error(exc) from exc


# UPDATED: FakeLLM now remembers prompts and options in .seen
class FakeLLM:
    """Scripted provider for tests; strings answer, exceptions fail, tuples fail mid-stream."""

    def __init__(
        self,
        name="fake",
        model="fake-1",
        script=None,
    ):
        self.name, self.model = name, model
        self.script = list(script or [])
        self.calls = 0
        self.seen: list[dict] = []

    def _next(self):
        self.calls += 1
        return self.script.pop(0) if self.script else "A general answer."

    async def generate(
        self,
        messages: list[Message],
        **options,
    ) -> Reply:
        self.seen.append(
            {
                "messages": messages,
                **options,
            }
        )

        item = self._next()

        if isinstance(item, Exception):
            raise item

        return Reply(
            str(item),
            tokens_in=12,
            tokens_out=len(str(item).split()),
        )

    async def stream(
        self,
        messages,
        usage,
        *,
        temperature=0.2,
    ):
        item = self._next()

        if isinstance(item, Exception):
            raise item

        error = item[1] if isinstance(item, tuple) else None

        words = ("Half an answer" if error else str(item)).split()

        for word in words:
            yield word + " "

        if error:
            raise error

        usage.tokens_in = 12
        usage.tokens_out = len(words)


class CircuitBreaker:
    def __init__(
        self,
        threshold=3,
        cooldown=30.0,
        clock=time.monotonic,
    ):
        self.threshold, self.cooldown, self._clock = (
            threshold,
            cooldown,
            clock,
        )
        self.failures = 0
        self._opened_at = None

    @property
    def state(self):
        if self._opened_at is None:
            return "closed"

        return "half-open" if self._clock() - self._opened_at >= self.cooldown else "open"

    def allow(self):
        return self.state != "open"

    def success(self):
        self.failures, self._opened_at = 0, None

    def failure(self):
        self.failures += 1

        if self.failures >= self.threshold:
            self._opened_at = self._clock()


class LLMGateway:
    def __init__(
        self,
        providers,
        *,
        recorder=None,
        usd_inr=95.0,
        max_attempts=2,
        sleep=asyncio.sleep,
        clock=time.monotonic,
        breaker_threshold=3,
        breaker_cooldown=30.0,
    ):
        self.providers = providers

        self.breakers = {
            p.name: CircuitBreaker(
                breaker_threshold,
                breaker_cooldown,
                clock,
            )
            for p in providers
        }

        self._recorder = recorder
        self._usd_inr = usd_inr
        self._max_attempts = max_attempts
        self._sleep = sleep
        self._clock = clock

    async def aclose(self) -> None:
        await asyncio.gather(
            *(provider.aclose() for provider in self.providers if hasattr(provider, "aclose"))
        )

    async def _record(
        self,
        provider,
        purpose,
        prompt_version,
        **fields,
    ):
        row = {
            "request_id": request_id_ctx.get(),
            "provider": provider.name,
            "model": provider.model,
            "purpose": purpose,
            "prompt_version": prompt_version,
            **fields,
        }

        logger.info(
            "llm call %s %s %s",
            provider.name,
            provider.model,
            fields.get("status"),
        )

        if self._recorder:
            try:
                await self._recorder(row)
            except Exception:
                logger.exception("could not record the llm call")

    def _result(
        self,
        provider,
        messages,
        reply,
        started,
        attempts,
        index,
    ):
        prompt = " ".join(message["content"] for message in messages)

        tokens_in = reply.tokens_in or estimate_tokens(prompt)
        tokens_out = reply.tokens_out or estimate_tokens(reply.text)

        return LLMResult(
            reply.text,
            provider.name,
            provider.model,
            tokens_in,
            tokens_out,
            int((self._clock() - started) * 1000),
            attempts,
            index > 0,
            cost_inr(
                provider.model,
                tokens_in,
                tokens_out,
                self._usd_inr,
            ),
        )

    @staticmethod
    def _fields(result):
        return {
            "status": "ok",
            "tokens_in": result.tokens_in,
            "tokens_out": result.tokens_out,
            "latency_ms": result.latency_ms,
            "cost_inr": result.cost_inr,
            "fallback_used": result.fallback_used,
        }

    async def generate(
        self,
        messages,
        *,
        purpose="chat",
        prompt_version="",
        **options,
    ):
        started, problems = self._clock(), []

        for index, provider in enumerate(self.providers):
            breaker = self.breakers[provider.name]

            if not breaker.allow():
                problems.append(f"{provider.name}: circuit open")
                continue

            error = None

            for attempt in range(
                1,
                self._max_attempts + 1,
            ):
                try:
                    reply = await provider.generate(
                        messages,
                        **options,
                    )

                except LLMError as exc:
                    error = exc

                    if not exc.retryable or attempt == self._max_attempts:
                        break

                    wait = max(
                        random.uniform(0, 2**attempt),
                        exc.retry_after or 0.0,
                    )

                    await self._sleep(min(wait, MAX_WAIT))
                    continue

                breaker.success()

                result = self._result(
                    provider,
                    messages,
                    reply,
                    started,
                    attempt,
                    index,
                )

                await self._record(
                    provider,
                    purpose,
                    prompt_version,
                    **self._fields(result),
                )

                return result

            breaker.failure()
            problems.append(f"{provider.name}: {error}")

            await self._record(
                provider,
                purpose,
                prompt_version,
                status="error",
                error=str(error)[:300],
            )

        raise LLMUnavailable("; ".join(problems) or "no LLM provider is configured")

    async def stream(
        self,
        messages,
        *,
        purpose="chat",
        prompt_version="",
        **options,
    ):
        started, problems = self._clock(), []

        for index, provider in enumerate(self.providers):
            breaker = self.breakers[provider.name]

            if not breaker.allow():
                problems.append(f"{provider.name}: circuit open")
                continue

            error = None

            for attempt in range(
                1,
                self._max_attempts + 1,
            ):
                usage, pieces = Reply(), []

                try:
                    async for piece in provider.stream(
                        messages,
                        usage,
                        **options,
                    ):
                        pieces.append(piece)
                        yield piece

                except LLMError as exc:
                    error = exc

                    if pieces:
                        breaker.failure()

                        await self._record(
                            provider,
                            purpose,
                            prompt_version,
                            status="error",
                            error=str(exc)[:300],
                        )

                        raise LLMUnavailable(f"{provider.name} failed mid-answer: {exc}") from exc

                    break

                breaker.success()
                usage.text = "".join(pieces)

                result = self._result(
                    provider,
                    messages,
                    usage,
                    started,
                    attempt,
                    index,
                )

                await self._record(
                    provider,
                    purpose,
                    prompt_version,
                    **self._fields(result),
                )

                yield result
                return

            breaker.failure()
            problems.append(f"{provider.name}: {error}")

            await self._record(
                provider,
                purpose,
                prompt_version,
                status="error",
                error=str(error)[:300],
            )

        raise LLMUnavailable("; ".join(problems) or "no LLM provider is configured")


def build_gateway(
    settings: Settings,
    recorder: Recorder | None = None,
) -> LLMGateway:

    wanted = [
        (
            "gemini",
            settings.llm_primary_base_url,
            settings.gemini_api_key,
            settings.llm_primary_model,
        ),
        (
            "groq",
            settings.llm_fallback_base_url,
            settings.groq_api_key,
            settings.llm_fallback_model,
        ),
    ]

    providers = [
        OpenAICompatProvider(
            n,
            url,
            key,
            model,
            timeout=settings.llm_timeout_seconds,
        )
        for n, url, key, model in wanted
        if key
    ]

    return LLMGateway(
        providers,
        recorder=recorder,
        usd_inr=settings.usd_inr,
    )
