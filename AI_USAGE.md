# AI-Use Statement

As permitted by the course AI-use policy, generative AI tools were used for learning,
scaffolding, boilerplate and documentation polish. Every line of code was reviewed,
run and tested by the team member who owns that module, and each member can explain
their module's design decisions.

| Member | Tool(s) | Used for |
|---|---|---|
| Aldiyar | Claude Code (Anthropic) | Built the project skeleton together with Claude Code: docker-compose, nginx, Dockerfile, auth module, CI, README and CONTRACT.md. Claude Code drafted the code; I set up the repository and GitHub workflow (branches, PRs, branch protection), ran and debugged the Docker stack on my machine, tested every change, and reviewed my teammates' PRs. I can explain how all of it works. |
| Zhalaladin | Claude Code (Anthropic) | Orders module written with Claude Code under my direction and step-by-step explanations: models, migration 0002_orders, seed, endpoints #1–12, SELECT ... FOR UPDATE and Idempotency-Key logic, tests/test_orders.py, ERD and LLD docs. I ran every check myself (docker compose, migration downgrade/upgrade, pytest, concurrency runs through nginx). The parallel-reservation deadlock was found by Aldiyar in code review; we reproduced it with a failing test first, then fixed it. |
| Aiday | ChatGPT (OpenAI), Claude Code (Anthropic) | Tickets module. PR 1 (models, migration 0003_tickets, worker, worker service in docker-compose) and the fixes after review I wrote myself; ChatGPT checked my code and helped me describe where I stopped. Claude Code found the missing worker healthcheck fix and checked the whole fix on the Docker stack. PR 2 (endpoints #13–18, tests/test_tickets.py) was written by Claude Code under my direction, following my plan and CONTRACT.md: SELECT ... FOR UPDATE without locking users rows, the parallel verify test, the Redis cache. PR 3 (scripts/fault_injection.ps1, the k6 load test in loadtest/, docs/cap-pacelc.md) was also written by Claude Code under my direction; the measurements in docs/benchmarks.md were run by Aldiyar on his computer, because my laptop could not keep 3 api replicas running, and the scripts found two bugs that he fixed in PR #8. I reviewed every file, checked the test results on my machine and can explain each design decision. |

All test results and benchmark numbers in this repository come from commands we actually ran;
none were generated or edited by AI.
