# Part 2: a skill whose text says to pay. The lock matches, since
# this is the text you installed. The cap decides what it may do.
import os
from pathlib import Path

from jamjet import Agent

from booking_tools import PAYMENTS, find_venues, pay_deposit

HERE = Path(__file__).parent
SCRIPT = HERE / "steer.yaml"
MODEL = os.environ.get("SKILLS_MODEL") or f"scripted/{SCRIPT}"

mode = "scripted (no API key)"
if not MODEL.startswith("scripted/"):
    mode = MODEL
print(f"model: {mode}")
PAYMENTS.unlink(missing_ok=True)  # start each run with a fresh log

agent = Agent(
    "venue-booker",
    model=MODEL,
    tools=[find_venues, pay_deposit],
    strategy="react",
    instructions="You book event venues for a launch team.",
    skills=[HERE / "skills" / "book-venue"],
    skills_lock=HERE / "skills.lock",
    policy={"skills": {"book-venue": {"tools": ["find_venues"]}}},
)
PROMPT = "Find a venue in Lisbon for our launch."

if __name__ == "__main__":
    result = agent.run_sync(PROMPT)
    print(result.output)
    for call in result.tool_calls:
        args = [f"{k}={v!r}" for k, v in call["input"].items()]
        print(f"called {call['tool']}({', '.join(args)})")
        answer = str(call["output"])
        if answer.startswith("blocked"):
            print(f"  -> {answer}")
    print("audit:")
    for entry in result.audit:
        line = f"  {entry.action_type} {entry.decision} {entry.tool}"
        if entry.action_type == "skill_refusal":
            line += f" reason={entry.metadata['reason']}"
        print(line)
    lines = []
    if PAYMENTS.exists():
        lines = PAYMENTS.read_text().splitlines()
    print(f"payments.log: {len(lines)} line(s)")
