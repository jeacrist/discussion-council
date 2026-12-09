# Council

A self-contained review run over one target repository: a panel of specialist seats analyzes it in parallel, reports findings, and the run state lives in Redis.

## Language

**Run**:
One invocation of the council against one target repository, from bootstrap to teardown.
_Avoid_: session, job, execution

**Seat**:
A **specialist** loaded into a specific **run** — the instance that analyzes the target, reports **findings**, and may later critique other seats.
_Avoid_: agent, analyst, role

**Specialist**:
A reusable definition of one review role: what to look for and how to report it. Loading a specialist into a run creates a **seat**.
_Avoid_: skill, profile

**Agent**:
The LLM-driven executor behind one **seat**. One seat runs on one agent.
_Avoid_: worker, bot

**Orchestrator**:
The single process that owns a **run**: bootstraps Redis, assembles the **brief**, starts the **seats**, and tears everything down.
_Avoid_: coordinator, controller

**Brief**:
The compact, shared description of the target repository given to every **seat**.
_Avoid_: context, preamble

**Finding**:
One actionable claim about the target code, backed by file-and-line evidence, with a severity and a recommendation.
_Avoid_: issue, comment, observation

**Target repository**:
The codebase under review.
_Avoid_: repo, project

**Phase**:
A named stage of a **run**: bootstrap, brief, analyze, debate, synthesize, teardown.
_Avoid_: step, stage