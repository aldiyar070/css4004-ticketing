# AI-Use Statement

As permitted by the course AI-use policy, generative AI tools were used for learning,
scaffolding, boilerplate and documentation polish. Every line of code was reviewed,
run and tested by the team member who owns that module, and each member can explain
their module's design decisions.

| Member | Tool(s) | Used for |
|---|---|---|
| Aldiyar | Claude Code (Anthropic) | Project skeleton (docker-compose, nginx, Dockerfile), auth module scaffolding, CI workflow, README and CONTRACT.md drafts |
| Zhalaladin | Claude Code (Anthropic) | Orders module written with Claude Code under my direction and step-by-step explanations: models, migration `0002_orders`, seed, endpoints #1–12, `SELECT ... FOR UPDATE` and Idempotency-Key logic, `tests/test_orders.py`, ERD and LLD docs. I ran every check myself (docker compose, migration downgrade/upgrade, pytest, concurrency runs through nginx). The parallel-reservation deadlock was found by Aldiyar in code review; we reproduced it with a failing test first, then fixed it |
| Aiday | _fill in_ | _fill in_ |

All test results and benchmark numbers in this repository come from commands we actually ran;
none were generated or edited by AI.
