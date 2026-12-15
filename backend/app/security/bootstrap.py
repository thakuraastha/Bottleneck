"""Create accounts from deployment secrets.

Hosted demos often run on an ephemeral database, so accounts are (re)created at
startup from environment variables supplied by the platform's secret store:

  BOTTLENECK_BOOTSTRAP_USERS=alice:analyst,bob:approver,carol:viewer
  BOTTLENECK_BOOTSTRAP_PASSWORD_ALICE=...   (one per user, at least 12 characters)
  BOTTLENECK_INGEST_TOKEN=...               (optional, >= 32 chars; for the email bridge)

Users whose password variable is missing are skipped with a warning. Existing
users are left unchanged. Nothing here ever logs a secret.
"""

from __future__ import annotations

import logging
import os
import re

from sqlalchemy.orm import Session

from app.security.auth import AuthService, Role

logger = logging.getLogger(__name__)


def bootstrap_from_environment(session: Session, *, password_min_length: int = 12) -> list[str]:
    created: list[str] = []
    service = AuthService(session, password_min_length=password_min_length)
    spec = os.getenv("BOTTLENECK_BOOTSTRAP_USERS", "")
    for item in filter(None, (part.strip() for part in spec.split(","))):
        username, _, role = item.partition(":")
        if role not in {r.value for r in Role if r != Role.INGEST}:
            logger.warning("bootstrap: skipping %s (unknown role %r)", username, role)
            continue
        env_name = "BOTTLENECK_BOOTSTRAP_PASSWORD_" + re.sub(r"[^A-Z0-9]", "_", username.upper())
        password = os.getenv(env_name)
        if not password:
            logger.warning("bootstrap: skipping %s (%s not set)", username, env_name)
            continue
        try:
            service.create_user(username=username, role=role, password=password)
            created.append(username)
        except ValueError as exc:
            logger.info("bootstrap: %s not created: %s", username, exc)
    token = os.getenv("BOTTLENECK_INGEST_TOKEN")
    if token:
        try:
            service.create_user(username="email-intake", role=Role.INGEST, password=None, display_name="Email intake")
        except ValueError:
            pass
        service.register_service_token("email-intake", token)
        created.append("email-intake")
    return created
