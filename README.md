# WhatsApp Setter Engine

Demo implementation of a policy-guarded outreach engine for WhatsApp-style conversations.

The project focuses on deterministic safety rules around outbound messaging:

- no proactive follow-up after an unanswered opener
- immediate stop handling for opt-out signals
- no invented booking times
- no bot messages in handed-off manual conversations
- account-level sending limits
- CRM and calendar integrations behind configurable adapters

## Status

This is a sanitized public copy. It contains demo data and placeholder configuration only.

## Quick Start

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
pytest
```

Run the API locally:

```bash
uvicorn whatsapp_setter_engine.main:app --reload
```

Open `http://127.0.0.1:8000/dashboard`.

## Configuration

Use `.env.example` as the template. Real deployments need values for the CRM, messaging, calendar, and model providers.

Do not commit real `.env` files, database files, browser profiles, or generated backups.

## Notes

The repository intentionally ships with generic demo accounts such as `primary@example.com` and `setter-1@example.com`. Replace those values through environment variables or seed data before using this in a real environment.
