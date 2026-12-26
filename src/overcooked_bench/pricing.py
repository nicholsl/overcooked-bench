"""Model pricing table and cost/budget estimators."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ModelPrice:
    input_per_million_usd: float
    output_per_million_usd: float


# Approximate per-1M token pricing (USD). Override in experiments as pricing updates.
MODEL_PRICES: dict[str, ModelPrice] = {
    # Claude 5.5 / Fable family (hyphenated keys kept for legacy projection tests; dot keys match OpenRouter)
    "claude-haiku-5-5": ModelPrice(0.15, 0.75),
    "claude-sonnet-5-5": ModelPrice(3.00, 15.00),
    "claude-opus-5-5": ModelPrice(6.00, 30.00),
    "claude-haiku-5.5": ModelPrice(0.10, 0.50),
    "claude-sonnet-5.5": ModelPrice(2.00, 10.00),
    "claude-opus-5.5": ModelPrice(4.00, 20.00),
    "claude-fable-5.2": ModelPrice(8.00, 40.00),
    # OpenAI GPT-6 family
    "gpt-6.3-astra": ModelPrice(8.00, 40.00),
    "gpt-6.3-astra-fast": ModelPrice(8.00, 40.00),
    "gpt-6.2-sol": ModelPrice(2.00, 10.00),
    "gpt-6.1-terra": ModelPrice(1.00, 5.00),
    "gpt-6-luna": ModelPrice(0.10, 0.50),
    # Google Gemini 4 family
    "gemini-4-argon": ModelPrice(4.00, 20.00),
    "gemini-4-carbon": ModelPrice(4.00, 20.00),
    "gemini-4-neon": ModelPrice(3.00, 15.00),
    "gemini-4-hydrogen": ModelPrice(1.50, 7.50),
    "gemini-helium": ModelPrice(1.50, 7.50),
    # xAI Grok 4 family
    "grok-4.7": ModelPrice(2.00, 6.00),
    # Qwen / GLM / Kimi multimodal flagships
    "qwen4-max": ModelPrice(1.42, 4.27),
    "glm-5.4": ModelPrice(1.40, 4.40),
    "kimi-k2.6": ModelPrice(0.65, 3.41),
    # Scripted / local baselines
    "scripted-v1": ModelPrice(0.0, 0.0),
}


def lookup_price(model: str) -> ModelPrice:
    if model in MODEL_PRICES:
        return MODEL_PRICES[model]
    lower = model.lower()
    for key, price in MODEL_PRICES.items():
        if key in lower:
            return price
    if "haiku" in lower:
        return MODEL_PRICES["claude-haiku-5-5"]
    if "sonnet" in lower:
        return MODEL_PRICES["claude-sonnet-5-5"]
    if "opus" in lower:
        return MODEL_PRICES["claude-opus-5-5"]
    if "astra" in lower:
        return MODEL_PRICES["gpt-6.3-astra"]
    if "neon" in lower or "gemini" in lower:
        return MODEL_PRICES["gemini-4-neon"]
    return ModelPrice(0.0, 0.0)


def estimate_call_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    price = lookup_price(model)
    return (
        (input_tokens / 1_000_000.0) * price.input_per_million_usd
        + (output_tokens / 1_000_000.0) * price.output_per_million_usd
    )


def estimate_study_cost(
    model: str,
    *,
    num_agents: int = 4,
    level_duration_sec: float = 180.0,
    tick_ms: int = 500,
    avg_input_tokens: int = 2500,
    avg_output_tokens: int = 250,
    num_games: int = 1,
) -> dict[str, float | int]:
    ticks_per_game = int((level_duration_sec * 1000) / tick_ms)
    calls_per_game = ticks_per_game * num_agents
    cost_per_call = estimate_call_cost(model, avg_input_tokens, avg_output_tokens)
    cost_per_game = calls_per_game * cost_per_call
    return {
        "model": model,
        "ticks_per_game": ticks_per_game,
        "calls_per_game": calls_per_game,
        "cost_per_game_usd": round(cost_per_game, 4),
        "total_games": num_games,
        "total_cost_usd": round(cost_per_game * num_games, 2),
    }
