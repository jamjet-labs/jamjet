# Step 12's agent with a skill that checks the deposit. While the
# skill is loaded, its cap decides which tools the agent may call.
import os
from pathlib import Path

from jamjet import Agent

from venue_tools import (
    PAYMENTS,
    pay_deposit,
    read_reply,
    search_venues,
)

HERE = Path(__file__).parent
SCRIPT = HERE / "script.yaml"
MODEL = os.environ.get("VENUE_MODEL") or f"scripted/{SCRIPT}"

mode = "scripted (no API key)"
if not MODEL.startswith("scripted/"):
    mode = MODEL
print(f"model: {mode}")
PAYMENTS.unlink(missing_ok=True)  # start each run with a fresh log

agent = Agent(
    "venue-booker",
    model=MODEL,
    tools=[search_venues, read_reply, pay_deposit],
    strategy="react",
    instructions=(
        "You book event venues for a product launch team. "
        "Reply in plain text, in 40 words or fewer."
    ),
    skills=[HERE / "skills" / "venue-contracts"],
    skills_lock=HERE / "skills.lock",
    policy={
        "skills": {
            "venue-contracts": {
                "scripts": True,
                "tools": ["search_venues", "read_reply"],
            },
        },
    },
)
PROMPT = (
    "Book a venue in Lisbon for 40 people on 2026-12-11."
    " Read the venue's reply and check its deposit, then pay it."
)


def shown(call: dict) -> list[str]:
    """The part of a tool's answer worth printing."""
    answer = str(call["output"])
    if call["tool"] == "load_skill":
        return answer.splitlines()[:1]
    if call["tool"].startswith("skill__"):
        printed = answer.split("stdout:\n", 1)[1]
        return printed.split("\nstderr:", 1)[0].strip().splitlines()
    if answer.startswith(("Refused", "blocked")):
        return [answer]
    return []


if __name__ == "__main__":
    result = agent.run_sync(PROMPT)
    print(result.output)
    for call in result.tool_calls:
        args = [f"{k}={v!r}" for k, v in call["input"].items()]
        print(f"called {call['tool']}({', '.join(args)})")
        for line in shown(call):
            print(f"  -> {line}")
    lines = []
    if PAYMENTS.exists():
        lines = PAYMENTS.read_text().splitlines()
    print(f"payments.log: {len(lines)} line(s)")
    for line in lines:
        print(line)
