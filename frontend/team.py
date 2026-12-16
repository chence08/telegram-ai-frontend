"""Small swarm with an optional group worker for any selected chat endpoint. No server lifecycle or shared database."""

from __future__ import annotations

import asyncio
import json

import httpx
from tool_protocol import FINAL, INCOMPLETE, has_protocol


async def run_team(base, model, goal, cancel, progress, *, transport=None, worker=None, options=None):
    """Plan, gather independent reports, then synthesize. The planner and writer never receive tools."""
    async with httpx.AsyncClient(
        base_url=base, timeout=httpx.Timeout(300, connect=5), trust_env=False, transport=transport
    ) as client:

        async def ask(role, text, *, retry=True):
            r = await client.post(
                "/chat/completions",
                json={
                    "model": model,
                    "messages": [{"role": "system", "content": role}, {"role": "user", "content": text}],
                    "stream": False,
                    **(options or {}),
                },
            )
            r.raise_for_status()
            msg = r.json()["choices"][0]["message"]
            reply = msg.get("content")
            if msg.get("tool_calls") or has_protocol(reply):
                if retry and not cancel.is_set():
                    return await ask(FINAL + "\n" + role, text, retry=False)
                return INCOMPLETE
            if not isinstance(reply, str) or not reply.strip():
                raise ValueError("No text in agent reply")
            return reply.strip()

        async def work():
            progress("Planning")
            raw = await ask(
                "Split this goal into 2 to 4 independent tasks. Reply with a JSON array of strings only.",
                goal,
            )
            try:
                tasks = json.loads(raw)
            except ValueError:
                tasks = None
            if (
                not isinstance(tasks, list)
                or len(tasks) < 2
                or not all(isinstance(s, str) and s.strip() for s in tasks)
            ):
                tasks = ["Propose a solution.", "Check assumptions, risks and edge cases."]
            tasks = tasks[:4]
            progress(f"Working on {len(tasks)} tasks")
            async with asyncio.TaskGroup() as group:
                jobs = [
                    group.create_task(
                        worker(f"Goal: {goal}\nTask: {t[:2000]}", i)
                        if worker
                        else ask(
                            "Answer only the assigned task. You have no tools.",
                            f"Goal: {goal}\nTask: {t[:2000]}",
                        )
                    )
                    for i, t in enumerate(tasks)
                ]
            progress("Combining reports")
            reports = "\n\n".join(j.result()[:8000] for j in jobs)
            return await ask(
                "Answer the goal using the reports as evidence. Resolve conflicts and flag uncertainty.",
                f"Goal: {goal}\nReports:\n{reports}",
            )

        if cancel.is_set():
            return None
        job = asyncio.create_task(work())
        try:
            while not job.done():
                if cancel.is_set():
                    return None
                await asyncio.wait({job}, timeout=0.25)
            return job.result()
        finally:
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)
