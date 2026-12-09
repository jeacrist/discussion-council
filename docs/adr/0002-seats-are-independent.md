# Seats are independent; deliberation is deferred

The original idea put three specialist agents in a "council" that analyzes in
parallel, then debates and synthesizes. The MVP instead treats **parallel
independent reports** as the product: each **seat** reads the same **brief** and
the target repository with the same three tools, emits **findings** through its
own `report_finding` calls, and ends with `finish_analysis`. No seat reads
another's findings, no critique phase, no synthesis, no consensus.

Considered: a debate-first MVP (makes cross-examination the centerpiece, but
produces nothing until the multi-agent loop and Redis state are stable, and
would change the phase order and the Redis schema before either has run once),
and a single agent with a checklist (cheaper, but abandons the multi-seat
premise and the queue/list exercise that motivates the project).

Consequences: the MVP cannot de-duplicate or reconcile conflicting findings, and
"Council" reads as a panel rather than a deliberation; three contradictory
findings in one run is a valid success. A later debate phase is additive — a
critique list and a new phase — because seats already emit one finding schema
and never depend on one another. Success is measured per seat, not by agreement.