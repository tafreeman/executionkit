---
tags:
  - pattern
  - json
---

# Structured Output

`structured()` requests a JSON object or array from the model, parses the response, and optionally validates it with your function. When parsing or validation fails, it sends a **repair prompt** containing the previous response and the error, and it repeats this process up to `max_retries` times.

## When to use / when not to use

| Use it when… | Avoid it when… |
|--------------|----------------|
| You need a JSON dict or list back from the model. | You only need free-form text. |
| You can write a validator (or trust well-formed JSON). | Your provider already supports native JSON-mode and gives you better guarantees. |
| Occasional repair retries are acceptable. | Strict latency budget — repair adds an extra LLM call per failed attempt. |
| Your task fits in a single prompt-response cycle. | The task needs tools — use [ReAct](react-loop.md) instead. |

## Call flow

```mermaid
sequenceDiagram
    participant App
    participant structured
    participant Provider
    participant Validator
    App->>structured: structured(provider, prompt, validator=v, max_retries=3)
    structured->>Provider: complete(json_prompt(prompt), temperature=0.0)
    Provider-->>structured: response.content
    loop up to max_retries + 1
        structured->>structured: extract_json(text)
        alt parse failed
            structured->>structured: last_error = "JSON parse failed: ..."
        else validator returns error
            structured->>Validator: validator(value)
            Validator-->>structured: error string / False
            structured->>structured: last_error = error
        else accepted
            structured-->>App: PatternResult(value, ...)
        end
        structured->>Provider: complete(repair_prompt with previous + error)
        Provider-->>structured: corrected text
    end
    structured-->>App: raise PatternError(last_error)
```

## Minimal example

```python
import asyncio
import os
from executionkit import Provider, structured

def is_valid_user(value: object) -> str | None:
    """Return None for valid, error string for invalid."""
    if not isinstance(value, dict):
        return "Top-level value must be a JSON object."
    missing = {"name", "email", "age"} - value.keys()
    if missing:
        return f"Missing required fields: {sorted(missing)}"
    if not isinstance(value["age"], int) or value["age"] < 0:
        return "'age' must be a non-negative integer."
    return None  # ✓

async def main() -> None:
    async with Provider(
        base_url=os.environ["LLM_BASE_URL"],
        api_key=os.environ.get("LLM_API_KEY", ""),
        model=os.environ["LLM_MODEL"],
    ) as provider:
        result = await structured(
            provider,
            "Extract the user record from: 'Alice, alice@example.com, 32 years old'.",
            validator=is_valid_user,
            max_retries=2,
        )

        print(result.value)                              # {'name': 'Alice', 'email': '...', 'age': 32}
        print(result.metadata["parse_attempts"])         # 1 = parsed cleanly first try
        print(result.metadata["repair_attempts"])        # 0 = no repair needed
        print(result.metadata["validated"])              # True

asyncio.run(main())
```

## Parameters

| Parameter | Default | Description |
|-----------|---------|-------------|
| `validator` | `None` | `(value) -> None / True / "" → accept; False / "..." → repair`. `None` accepts any parsed JSON. |
| `max_retries` | `3` | Number of repair attempts after the initial parse. `0` = parse-once-no-repair. |
| `temperature` | `0.0` | Sampling temperature sent to the provider. |
| `max_tokens` | `4096` | Per-completion token cap. Must be `>= 1`. |
| `max_cost` | `None` | Optional `TokenUsage` budget across the initial call + all repairs. |
| `retry` | `DEFAULT_RETRY` | Per-call retry config for transient transport errors (separate from repair retries). |
| `trace` | `None` | Optional callback for `llm_call_*` events. |
| `stream` | `False` | `True` is rejected because parsing requires a complete response. |

## Validator contract

A validator is `Callable[[StructuredValue], str | None | bool]` where `StructuredValue = dict | list`:

| Return value | Treated as |
|--------------|-----------|
| `None` | ✓ Accept |
| `True` | ✓ Accept |
| `""` (empty string) | ✓ Accept |
| `False` | ✗ Reject with generic message |
| any other string | ✗ Reject; the string becomes the repair prompt's error description |

The validator runs only when the JSON parses successfully, whereas a parsing error triggers a repair regardless of the validator.

## Metadata keys

| Key | Type | Meaning |
|-----|------|---------|
| `parse_attempts` | `int` | Total parse attempts made (initial + repairs). |
| `repair_attempts` | `int` | Number of repair calls issued. `parse_attempts - 1` when no early success. |
| `validated` | `bool` | `True` if the validator accepted, or `True` when no validator was supplied. |

## Cost characteristics

- **Best case: 1 LLM call**, when the first response parses and validates
  successfully.
- **Worst case: `1 + max_retries` LLM calls.** Each failed attempt costs one
  repair call, and the repair calls execute sequentially because each one
  depends on the previous response.
- **`temperature=0.0` is the default**, although endpoint behavior can still
  vary between calls.

## Errors

| Exception | Cause |
|-----------|-------|
| `ValueError` | `max_retries < 0` or `max_tokens < 1`. |
| `PatternError` (after exhaustion) | All `max_retries + 1` attempts failed parse or validation. The message carries the last error. |
| `BudgetExhaustedError` | `max_cost` exceeded mid-loop. |
| `RateLimitError` / `ProviderError` | Bubbled from `Provider.complete` after retry exhaustion. |

## Tips

- **Use a strict validator.** Check data types, bounds, and required fields in the validator, and return clear error messages so that the model can repair its output.
- **Schema-as-validator.** If your application already uses Pydantic 2, its
  model validation can supply the descriptive error text:

  ```python
  from pydantic import BaseModel, ValidationError

  class User(BaseModel):
      name: str
      email: str
      age: int

  def validate(value):
      try:
          User.model_validate(value)
          return None
      except ValidationError as exc:
          return str(exc)

  result = await structured(provider, prompt, validator=validate)
  ```

  Pydantic is not an ExecutionKit dependency.

- Keep the repair count low, because repeated failures can indicate an ambiguous
  prompt, an unsupported schema, or a model that ignores the requested format.

## Source

[`executionkit/patterns/structured.py`](https://github.com/tafreeman/executionkit/blob/main/executionkit/patterns/structured.py)
