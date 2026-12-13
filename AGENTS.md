# Development safeguards

Production test runs must never copy `.venv`, `source_cache`, `.git`, or
`data/research` into a temporary checkout. Create clean worktrees or use explicit
copy exclusions so test directories cannot duplicate large runtime data.
