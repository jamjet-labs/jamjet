# A first skill: the agent loads title-check and runs its script.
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
    "video-helper",
    model=MODEL,
    tools=[],
    strategy="react",
    instructions=(
        "You help a creator get videos ready to publish. "
        "Reply in plain text, in 40 words or fewer."
    ),
    skills=[HERE / "skills" / "title-check"],
    skills_lock=HERE / "skills.lock",
    policy={"skills": {"title-check": {"scripts": True}}},
)
PROMPT = (
    "Check this title before I publish it:"
    " Teach your AI agent a new skill in 10 MINUTES"
)

if __name__ == "__main__":
    result = agent.run_sync(PROMPT)
    print(result.output)
    for call in result.tool_calls:
        print(f"called {call['tool']}")
        for line in str(call["output"]).splitlines():
            print(f"  {line}".rstrip())
