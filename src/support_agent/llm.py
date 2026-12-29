"""Thin wrapper over the OpenAI Responses API: structured outputs, tool loops, embeddings."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from openai import AsyncOpenAI
from openai.types.responses import FunctionToolParam, ParsedResponseFunctionToolCall
from pydantic import BaseModel

from support_agent import tracing
from support_agent.config import Models, Secrets, require
from support_agent.logging import get_logger

log = get_logger(__name__)

ToolHandler = Callable[[dict[str, Any]], Awaitable[str]]


class Tool(BaseModel):
    name: str
    description: str
    parameters: dict[str, Any]

    def spec(self) -> FunctionToolParam:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "strict": True,
        }


class LLM:
    def __init__(self, secrets: Secrets, models: Models, client: AsyncOpenAI | None = None) -> None:
        self.models = models
        self._client = client or tracing.openai_client(
            require(secrets.openai_api_key, "OPENAI_API_KEY")
        )

    async def parse[T: BaseModel](
        self, *, model: str, instructions: str, user: str, schema: type[T]
    ) -> T:
        """One call that must return an instance of `schema`."""
        response = await self._client.responses.parse(
            model=model, instructions=instructions, input=user, text_format=schema
        )
        parsed = response.output_parsed
        if parsed is None:
            raise ValueError(f"{model} returned no parsable output for {schema.__name__}")
        return parsed

    async def parse_with_tools[T: BaseModel](
        self,
        *,
        model: str,
        instructions: str,
        user: str,
        schema: type[T],
        tools: list[Tool],
        handlers: dict[str, ToolHandler],
        max_rounds: int,
    ) -> tuple[T, list[dict[str, Any]]]:
        """Let the model call tools, then return its final structured answer and the calls made."""
        items: list[Any] = [{"role": "user", "content": user}]
        calls: list[dict[str, Any]] = []
        specs = [t.spec() for t in tools]
        for round_no in range(max_rounds + 1):
            allow_tools = round_no < max_rounds
            response = await self._client.responses.parse(
                model=model,
                instructions=instructions,
                input=items,
                text_format=schema,
                tools=specs if allow_tools else [],
            )
            pending = [o for o in response.output if isinstance(o, ParsedResponseFunctionToolCall)]
            if not pending:
                parsed = response.output_parsed
                if parsed is None:
                    raise ValueError(f"{model} returned no parsable output for {schema.__name__}")
                return parsed, calls
            for item in response.output:
                if isinstance(item, ParsedResponseFunctionToolCall):
                    items.append(
                        {
                            "type": "function_call",
                            "call_id": item.call_id,
                            "name": item.name,
                            "arguments": item.arguments,
                        }
                    )
                elif getattr(item, "type", None) == "reasoning":
                    # Reasoning models need their reasoning items echoed back with the call.
                    items.append(item.model_dump(exclude_none=True))
            for call in pending:
                args = json.loads(call.arguments or "{}")
                handler = handlers[call.name]
                output = await handler(args)
                calls.append({"tool": call.name, "args": args, "result_chars": len(output)})
                log.debug("llm.tool_call", tool=call.name, args=args)
                items.append(
                    {"type": "function_call_output", "call_id": call.call_id, "output": output}
                )
        raise RuntimeError("tool loop ended without a final answer")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        response = await self._client.embeddings.create(
            model=self.models.embedding,
            input=texts,
            dimensions=self.models.embedding_dimensions,
        )
        return [d.embedding for d in response.data]
