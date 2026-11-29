# Part 1: an agent that uses the meeting-notes skill. If any file
# of the skill changes after it was locked, Agent(...) raises.
import os
from pathlib import Path

from jamjet import Agent

HERE = Path(__file__).parent
SCRIPT = HERE / "script.yaml"
MODEL = os.environ.get("SKILLS_MODEL") or f"scripted/{SCRIPT}"

mode = "scripted (no API key)"
if not MODEL.startswith("scripted/"):
    mode = MODEL
print(f"model: {mode}")

agent = Agent(
    "notes-helper",
    model=MODEL,
    tools=[],
    strategy="react",
    instructions="You help a team after its meetings.",
    skills=[HERE / "skills" / "meeting-notes"],
    skills_lock=HERE / "skills.lock",
    policy={"skills": {"meeting-notes": {"scripts": True}}},
)
PROMPT = (
    "What do we need to do after this meeting?\n"
    "Launch sync, 27 November.\n"
    "We picked Lisbon for the launch.\n"
    "Action: Sam books the venue by Friday"
)

if __name__ == "__main__":
    result = agent.run_sync(PROMPT)
    print(result.output)
    for call in result.tool_calls:
        print(f"called {call['tool']}")
        answer = str(call["output"])
        if call["tool"] == "load_skill":
            print(f"  -> {answer.splitlines()[0]}")
        else:
            printed = answer.split("stdout:\n", 1)[1]
            printed = printed.split("\nstderr:", 1)[0].strip()
            for line in printed.splitlines():
                print(f"  -> {line}")
