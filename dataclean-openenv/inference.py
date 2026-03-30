"""
Inference Script — DataClean Environment
=========================================
MANDATORY:
- Before submitting, ensure the following variables are defined:
    API_BASE_URL   The API endpoint for the LLM.
    MODEL_NAME     The model identifier to use for inference.
    HF_TOKEN       Your Hugging Face / API key.
- This script must be named `inference.py` and placed in the root directory.
- Uses OpenAI Client for all LLM calls.
"""

import json
import os
import re
import sys
import textwrap
import time

import requests
from openai import OpenAI


class _StepResult:
    def __init__(self, observation: dict, reward: float, done: bool):
        self.observation = observation
        self.reward = reward
        self.done = done


class _SimpleClient:
    """Minimal sync HTTP client for the DataClean environment."""

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")
        self.s = requests.Session()

    def _post(self, path: str, payload: dict) -> dict:
        """POST with retry on transient errors."""
        for attempt in range(3):
            try:
                r = self.s.post(f"{self.base_url}{path}", json=payload, timeout=60)
                r.raise_for_status()
                return r.json()
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise

    def reset(self, task_name: str = "easy") -> _StepResult:
        d = self._post("/reset", {"task_name": task_name})
        return _StepResult(d.get("observation", {}), float(d.get("reward", 0)), bool(d.get("done", False)))

    def step(self, action: dict) -> _StepResult:
        d = self._post("/step", action)
        return _StepResult(d.get("observation", {}), float(d.get("reward", 0)), bool(d.get("done", False)))

    def close(self):
        self.s.close()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
API_BASE_URL = os.getenv("API_BASE_URL", "https://api.groq.com/openai/v1")
API_KEY = os.getenv("HF_TOKEN") or os.getenv("API_KEY")
MODEL_NAME = os.getenv("MODEL_NAME", "llama-3.3-70b-versatile")

ENV_BASE_URL = os.getenv("ENV_BASE_URL", "https://glitchghost-dataclean-openenv.hf.space")

MAX_STEPS_PER_TASK = {"easy": 12, "medium": 20, "hard": 30}
TEMPERATURE = 0.1
MAX_TOKENS = 400

SYSTEM_PROMPT = textwrap.dedent("""\
You are an expert data-quality analyst. You are interacting with a data-cleaning
environment. Your goal is to identify and fix all data-quality issues.

After reviewing the data and quality report, respond with EXACTLY ONE action in
valid JSON format. Available actions:

1. Fix a cell value:
   {"action_type": "fix_value", "row_index": <int>, "column_name": "<col>", "new_value": "<corrected>"}

2. Delete a duplicate/invalid row:
   {"action_type": "delete_row", "row_index": <int>}

3. Fill a missing value:
   {"action_type": "fill_missing", "row_index": <int>, "column_name": "<col>", "new_value": "<value>"}

4. Flag a suspicious cell (partial credit):
   {"action_type": "flag_anomaly", "row_index": <int>, "column_name": "<col>"}

5. Submit your work (ends the episode):
   {"action_type": "submit"}

6. Do nothing this step:
   {"action_type": "noop"}

RULES:
- row_index is 0-based and refers to the ORIGINAL row number shown in the table.
- Respond ONLY with the JSON action. No explanations, no markdown, no extra text.
- Fix the most obvious/critical issues first.
- When all issues appear resolved, use submit.
- Dates should be in YYYY-MM-DD format.
- Prices should be plain numbers without $ or commas.
- Product codes should NOT have dashes (e.g., P102 not P-102).
- Emails should be lowercase.
""").strip()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
ACTION_JSON_RE = re.compile(r"\{[^{}]*\}", re.DOTALL)
# Also match JSON that may span multiple lines or have nested content
ACTION_JSON_GREEDY_RE = re.compile(r"\{.*?\}", re.DOTALL)


def parse_action(text: str) -> dict:
    """Extract the first JSON object from the model response."""
    if not text:
        return {"action_type": "noop"}
    # Strip markdown code fences if present
    cleaned = re.sub(r"```(?:json)?\s*", "", text)
    cleaned = re.sub(r"```", "", cleaned).strip()
    # Try parsing the whole cleaned text as JSON first
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict) and "action_type" in obj:
            return obj
    except (json.JSONDecodeError, ValueError):
        pass
    # Try regex extraction
    for pattern in [ACTION_JSON_RE, ACTION_JSON_GREEDY_RE]:
        for m in pattern.finditer(cleaned):
            try:
                obj = json.loads(m.group(0))
                if isinstance(obj, dict) and "action_type" in obj:
                    return obj
            except (json.JSONDecodeError, ValueError):
                continue
    return {"action_type": "noop"}


def build_user_prompt(obs: dict, step_num: int) -> str:
    """Build the user prompt from the observation."""
    parts = [
        f"TASK: {obs.get('task_description', '')}",
        f"DIFFICULTY: {obs.get('difficulty', '')}",
        f"STEP: {step_num}/{obs.get('max_steps', '?')}",
        f"CURRENT SCORE: {obs.get('current_score', 0.0)}",
        "",
        "CURRENT DATA:",
        obs.get("data_preview", "(no data)"),
        "",
        obs.get("quality_report", ""),
    ]
    history = obs.get("action_history", [])
    if history:
        parts.append("")
        parts.append("RECENT ACTIONS:")
        for h in history[-5:]:
            parts.append(f"  {h}")

    parts.append("")
    parts.append("Respond with exactly one JSON action.")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Run one task
# ---------------------------------------------------------------------------
def run_task(
    llm_client: OpenAI,
    env_client: _SimpleClient,
    task_name: str,
    max_steps: int,
) -> float:
    """Run a single task and return the final score."""
    print(f"\n{'='*60}")
    print(f"  TASK: {task_name.upper()}")
    print(f"{'='*60}")

    result = env_client.reset(task_name)
    obs = result.observation
    print(f"  Task: {obs.get('task_description', '')[:80]}...")
    print(f"  Max steps: {max_steps}")

    for step in range(1, max_steps + 1):
        if result.done:
            print(f"  Episode done at step {step - 1}")
            break

        user_prompt = build_user_prompt(obs, step)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ]

        for _attempt in range(3):
            try:
                completion = llm_client.chat.completions.create(
                    model=MODEL_NAME,
                    messages=messages,
                    temperature=TEMPERATURE,
                    max_tokens=MAX_TOKENS,
                    stream=False,
                )
                response_text = completion.choices[0].message.content or ""
                break
            except Exception as exc:
                if "429" in str(exc) and _attempt < 2:
                    wait = 5 * (2 ** _attempt)
                    print(f"  Step {step}: Rate limited, waiting {wait}s...")
                    time.sleep(wait)
                    continue
                print(f"  Step {step}: LLM error ({exc}), using noop")
                response_text = '{"action_type": "noop"}'
                break

        action = parse_action(response_text)
        print(f"  Step {step}: {action.get('action_type', '?')}", end="")
        if action.get("row_index") is not None:
            print(f" row={action['row_index']}", end="")
        if action.get("column_name"):
            print(f" col={action['column_name']}", end="")
        if action.get("new_value"):
            print(f" val={action['new_value']}", end="")

        result = env_client.step(action)
        obs = result.observation
        print(f"  -> reward={result.reward:.4f} done={result.done}")

        if result.done:
            break

    # If agent never submitted, force submit
    if not result.done:
        result = env_client.step({"action_type": "submit"})

    final_score = result.reward
    print(f"\n  FINAL SCORE ({task_name}): {final_score:.4f}")
    return final_score


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    if not API_KEY:
        print("ERROR: HF_TOKEN or API_KEY environment variable not set")
        sys.exit(1)
    if not MODEL_NAME:
        print("ERROR: MODEL_NAME environment variable not set")
        sys.exit(1)

    print("DataClean Environment — Baseline Inference")
    print(f"  API: {API_BASE_URL}")
    print(f"  Model: {MODEL_NAME}")
    print(f"  Env: {ENV_BASE_URL}")

    llm_client = OpenAI(base_url=API_BASE_URL, api_key=API_KEY)
    env_client = _SimpleClient(ENV_BASE_URL)

    scores = {}
    try:
        for task_name in ["easy", "medium", "hard"]:
            max_steps = MAX_STEPS_PER_TASK[task_name]
            score = run_task(llm_client, env_client, task_name, max_steps)
            scores[task_name] = score
    finally:
        env_client.close()

    print(f"\n{'='*60}")
    print("  FINAL RESULTS")
    print(f"{'='*60}")
    for name, score in scores.items():
        bar = "#" * int(score * 40)
        print(f"  {name:8s}: {score:.4f}  [{bar:<40s}]")
    avg = sum(scores.values()) / len(scores) if scores else 0.0
    print(f"  {'AVERAGE':8s}: {avg:.4f}")
    print(f"{'='*60}")


if __name__ == "__main__":
    main()
