# The same agent and run as agent.py, with a stand-in for the engine,
# so it runs with no `jamjet dev`. The stand-in holds the script the
# way the engine does, then approves it here, as you would in
# another terminal. It is not the engine: see stand_in_engine.py.
import asyncio

import jamjet.client
from jamjet.drive import RunWaiting

import agent
from stand_in_engine import StandInEngine

ENGINE = StandInEngine()
jamjet.client.JamjetClient = lambda *a, **k: ENGINE


def approve_here(waiting: RunWaiting) -> None:
    print(f"waiting for approval: {waiting.execution_id}")
    for tool in ENGINE.approve(waiting.execution_id):
        print(f"stand-in: alex approved {tool}")


if __name__ == "__main__":
    agent.report(asyncio.run(agent.run(on_wait=approve_here)))
