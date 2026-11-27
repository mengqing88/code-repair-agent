"""Summarize provider cache usage from completed conversation or task traces."""

import argparse
import json
from pathlib import Path


def summarize_trace(path):
    responses = reported = input_tokens = covered_input_tokens = cached_tokens = 0
    uncached_estimate = estimate = 0.0
    pricing_complete = True
    models = set()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            event = json.loads(line)
            if (event.get("operation"), event.get("event")) != ("model.response", "observed"):
                continue
            responses += 1
            details = event.get("details") or {}
            if details.get("model"):
                models.add(details["model"])
            count = details.get("input_tokens")
            cached = details.get("cached_input_tokens")
            input_reported = type(count) is int and count >= 0
            cache_reported = input_reported and type(cached) is int and 0 <= cached <= count
            if input_reported:
                input_tokens += count
            if cache_reported:
                reported += 1
                covered_input_tokens += count
                cached_tokens += cached
            full = details.get("uncached_estimated_cost_yuan")
            adjusted = details.get("estimated_cost_yuan")
            if (full is None or adjusted is None or not cache_reported
                    or (cached > 0 and not details.get("cache_price_configured"))):
                pricing_complete = False
            else:
                uncached_estimate += full
                estimate += adjusted

    return {
        "models": sorted(models),
        "observed_responses": responses,
        "responses_with_cache_usage": reported,
        "reported_input_tokens": input_tokens,
        "input_tokens_with_cache_usage": covered_input_tokens,
        "reported_cached_input_tokens": cached_tokens,
        "cache_hit_rate": cached_tokens / input_tokens if reported == responses and input_tokens else None,
        "cache_hit_rate_for_reported_usage": cached_tokens / covered_input_tokens if covered_input_tokens else None,
        "estimated_model_cost_yuan": estimate if responses and pricing_complete else None,
        "estimated_cost_without_cache_yuan": uncached_estimate if responses and pricing_complete else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trace", type=Path)
    parser.add_argument("--baseline", type=Path, help="同一模型、同类任务及同一价目表的对照 Trace")
    args = parser.parse_args()
    current = summarize_trace(args.trace)
    report = {"current": current}
    if args.baseline:
        baseline = summarize_trace(args.baseline)
        report["baseline"] = baseline
        before = baseline["estimated_model_cost_yuan"]
        after = current["estimated_model_cost_yuan"]
        same_model = len(current["models"]) == 1 and current["models"] == baseline["models"]
        report["estimated_model_cost_delta_yuan"] = (
            after - before if same_model and before is not None and after is not None else None
        )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
