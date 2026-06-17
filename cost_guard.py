#!/usr/bin/env python
"""DeepSeek API cost tracker stub — reads token usage from Hermes agent logs."""
import sys
import json
import re
from pathlib import Path
from datetime import datetime, timedelta

LOG_DIR = Path.home() / "AppData" / "Local" / "hermes" / "logs"
AGENT_LOG = LOG_DIR / "agent.log"

PRICING = {
    "deepseek-v4-pro":  {"input": 0.55, "output": 2.19},   # per 1M tokens
    "deepseek-v4-flash": {"input": 0.27, "output": 1.10},
}


def status():
    """Print cost summary for the last 24 hours."""
    if not AGENT_LOG.exists():
        print("cost_guard: agent.log not found")
        return

    cutoff = datetime.now() - timedelta(hours=24)
    total_input = 0
    total_output = 0
    model_costs = {}

    pattern = re.compile(
        r"API call.*?model=(\S+).*?cache=(\d+)/(\d+).*?out=(\d+)"
    )

    with open(AGENT_LOG, encoding="utf-8", errors="replace") as f:
        for line in f:
            m = pattern.search(line)
            if not m:
                continue
            model = m.group(1)
            input_tokens = int(m.group(3)) - int(m.group(2))  # non-cached
            output_tokens = int(m.group(4))
            total_input += input_tokens
            total_output += output_tokens

            if model in PRICING:
                cost = (input_tokens / 1e6) * PRICING[model]["input"] + \
                       (output_tokens / 1e6) * PRICING[model]["output"]
                model_costs[model] = model_costs.get(model, 0) + cost

    total_cost = sum(model_costs.values())
    print(f"DeepSeek 昨日成本: ¥{total_cost:.4f}")
    for model, cost in model_costs.items():
        print(f"  {model}: ¥{cost:.4f}")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "status":
        status()
    else:
        print(f"cost_guard: unknown command '{cmd}'")
        sys.exit(1)
