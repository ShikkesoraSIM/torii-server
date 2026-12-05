# Contributing to torii-server

Thank you for your interest in contributing to `torii-server`.

## Local Development

1. Clone this repository and copy `.env.example` to `.env`.
2. Start the local stack with `docker compose up -d`.
3. Keep formatting and linting clean (`ruff check` / `ruff format`) and include focused tests where applicable.

## Pull Requests

- Target the `master` branch with small, reviewable commits.
- Do not commit secrets, API keys, or production `.env` files.
- Preserve all AGPL-3.0 license headers and notices in `LICENSE`.
