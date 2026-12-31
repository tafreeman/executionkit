---
tags:
  - pattern
  - json
---

# Structured Output

`structured()` requests JSON output from the model, optionally enforces a native OpenAI `response_format` schema, validates and hydrates the parsed result, and repairs invalid responses up to `max_retries` times.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| You need a typed `dataclass`, `TypedDict`, Pydantic v2 model, or validated JSON dict/list back from the model. | You only need free-form text. |
| Your provider supports native `response_format` (`json_schema` or `json_object`) and you want schema enforcement plus a repair fallback. | The task needs tools — use [ReAct](react-loop.md) instead. |
| You want custom post-schema validation or bounded repair retries on malformed output. | You cannot tolerate any fallback repair call on strict latency budgets (set `max_retries=0` to disable repair). |
| Your task fits in a single prompt-response cycle (or needs progressive partial snapshots via `stream_structured()` / `stream=True`). | You need multi-turn tool calling — use `react_loop(schema=...)` or `stream_react_loop(schema=...)` instead. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant structured
    participant Provider
    participant Validator
    App->>structured: structured(provider, prompt, schema=User, validator=v, max_retries=3)
    structured->>Provider: complete(json_prompt(prompt), response_format=..., temperature=0.0)
    Provider-->>structured: response.content
    loop up to max_retries + 1
        structured->>structured: extract_json(text)
        alt parse failed
            structured->>structured: last_error = "JSON parse failed: ..."
        else schema validation / hydration failed
            structured->>structured: last_error = schema_error
        else validator returns error
            structured->>Validator: validator(hydrated_value)
            Validator-->>structured: error string / False
            structured->>structured: last_error = error
        else accepted
            structured-->>App: PatternResult(hydrated_value, ...)
        end
        structured->>Provider: complete(repair_prompt, response_format=...)
        Provider-->>structured: corrected text
    end
    structured-->>App: raise PatternError(last_error)
```

## Typed dataclass example (native `response_format`)

Pass a stdlib `dataclass` or `TypedDict` as `schema`. `structured()` generates an OpenAI-strict JSON Schema, sends it in `response_format`, validates the response, and returns `PatternResult[User]`:

```python
import asyncio
import os
from dataclasses import dataclass
from executionkit import Provider, structured

@dataclass
class User:
    name: str
    email: str
    age: int

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await structured(
            provider,
            "Extract the user record from: 'Alice, alice@example.com, 32 years old'.",
            schema=User,
            max_retries=2,
        )

        user: User = result.value                        # User(name='Alice', email='...', age=32)
        print(user.name, user.age)
        print(result.metadata["response_format_sent"])   # True
        print(result.metadata["schema_name"])            # 'User'
        print(result.metadata["parse_attempts"])         # 1 = parsed cleanly first try
        print(result.metadata["repair_attempts"])        # 0 = no repair needed
        print(result.metadata["validated"])              # True

asyncio.run(main())
```

## Supported `schema` and `response_format` modes

| Input | Native `response_format` sent | Local validation & return type |
|---|---|---|
| `schema=MyDataclass` | `{"type": "json_schema", "json_schema": {"name": "MyDataclass", "strict": strict, "schema": ...}}` | Stdlib recursive validation; returns `PatternResult[MyDataclass]`. |
| `schema=MyTypedDict` | `{"type": "json_schema", "json_schema": {"name": "MyTypedDict", "strict": strict, "schema": ...}}` | Stdlib recursive validation; returns `PatternResult[MyTypedDict]`. |
| `schema=MyPydanticModel` | Uses `.model_json_schema()` by duck typing (no Pydantic dependency). | Calls `.model_validate()`; returns `PatternResult[MyPydanticModel]`. |
| `schema=raw_schema_dict` | Sends `raw_schema_dict` in `json_schema.schema`. | Tier A stdlib checks, or full Tier B checks when `executionkit[jsonschema]` is installed; returns `PatternResult[dict \| list]`. |
| `response_format={"type": "json_object"}` | Forwarded verbatim to the provider on initial and repair calls. | Parses JSON with `extract_json()` and runs optional `validator`. |
| `schema=MyDataclass, response_format=False` | None (`response_format` omitted for endpoints that do not support it). | Validates and hydrates `MyDataclass` locally with repair fallback. |

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `schema` | `None` | Optional `dataclass`, `TypedDict`, duck-typed Pydantic v2 model class, or raw JSON Schema `dict`. |
| `schema_name` | `None` | Override the schema name sent in `response_format["json_schema"]["name"]` and recorded in `metadata["schema_name"]`. Defaults to the class name, raw schema `title`, or `"structured_output"`. |
| `strict` | `True` | Sets `response_format["json_schema"]["strict"]` and controls whether stdlib schemas mark all properties required (OpenAI strict mode). |
| `response_format` | `None` | Explicit `response_format` dict forwarded verbatim (e.g. `{"type": "json_object"}`), `False` to disable native forwarding even when `schema` is set, or `None` to auto-build from `schema`. |
| `validator` | `None` | `(value) -> None / True / "" → accept; False / "..." → repair`. Runs after schema validation and receives the hydrated value when `schema` is set. `None` accepts any schema-valid JSON. |
| `max_retries` | `3` | Number of repair attempts after the initial parse. `0` = parse-once-no-repair. |
| `temperature` | `0.0` | Sampling temperature sent to the provider. |
| `max_tokens` | `4096` | Per-completion token cap. Must be `>= 1`. |
| `max_cost` | `None` | Optional `TokenUsage` budget across the initial call + all repairs. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config for transient transport errors (separate from repair retries). |
| `trace` | `None` | Optional callback for `llm_call_*` events. |
| `stream` | `False` | `True` is rejected because parsing requires a complete response. |

## Validator contract

Without `schema`, a validator is `Callable[[StructuredValue], str | None | bool]` where `StructuredValue = dict | list`. With a typed `schema=T`, it is `Callable[[T], str | None | bool]` and runs after schema validation and hydration:

| Return value | Treated as |
|--------------|-----------|
| `None` | ✓ Accept |
| `True` | ✓ Accept |
| `""` (empty string) | ✓ Accept |
| `False` | ✗ Reject with generic message |
| any other string | ✗ Reject; the string becomes the repair prompt's error description |

The validator runs only when JSON parsing and schema validation succeed; parse and schema errors trigger repair automatically.

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `parse_attempts` | `int` | Total parse attempts made (initial + repairs). |
| `repair_attempts` | `int` | Number of repair calls issued. `parse_attempts - 1` when no early success. |
| `validated` | `bool` | `True` if schema and validator checks accepted, or `True` when neither was supplied. |
| `response_format_sent` | `bool` | `True` if a `response_format` payload was forwarded to the provider. |
| `schema_name` | `str \| None` | Resolved schema name sent in `response_format`, or `None` when no schema name applies. |

## Cost characteristics

- **Best case: 1 LLM call**, when the first response parses and validates
  successfully.
- **Worst case: `1 + max_retries` LLM calls.** Each failed attempt costs one
  repair call, and repair calls are sequential because each depends on the
  prior response.
- **`temperature=0.0` is the default**, although endpoint behavior can still
  vary between calls.

## Errors

| Exception | Cause |
|-----------|-------|
| `TypeError` / `ValueError` | Invalid `max_retries < 0`, `max_tokens < 1`, invalid `response_format` / `schema_name`, or unsupported Python type annotations in `schema` (raised before any provider call). |
| `PatternError` (after exhaustion) | All `max_retries + 1` attempts failed parse or validation. The message carries the last error. |
| `BudgetExhaustedError` | `max_cost` exceeded mid-loop. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |

## Tips

- **Pydantic v2 without boilerplate.** If your application already uses Pydantic v2, pass the model class directly as `schema=User` — `structured()` detects `.model_json_schema()` and `.model_validate()` by duck typing, sends `response_format`, and returns `PatternResult[User]`:

  ```python
  from pydantic import BaseModel
  from executionkit import structured

  class User(BaseModel):
      name: str
      email: str
      age: int

  result = await structured(provider, prompt, schema=User)
  user: User = result.value
  ```

  Pydantic is not an ExecutionKit dependency.

- **Combine `schema` with `validator` for domain rules.** Use `schema` for structural types and native `response_format` enforcement, and add `validator` for business invariants (for example `age >= 18`).
- **Disable native forwarding on incompatible endpoints.** Pass `response_format=False` alongside `schema=User` to keep local validation, hydration, and repair without sending `response_format` in the request payload.
- Keep the repair count low, because repeated failures can indicate an ambiguous
  prompt, an unsupported schema, or a model that ignores the requested format.

## Source

[`executionkit/patterns/structured.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/structured.py)
