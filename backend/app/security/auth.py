"""Authentication and role-based authorization.

Identity always comes from a validated bearer token issued by this service.
Nothing in a request body is ever trusted as the caller's identity.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.database.tables import AuditLogRow, AuthTokenRow, UserRow


class Role(StrEnum):
    VIEWER = "viewer"
    ANALYST = "analyst"
    APPROVER = "approver"
    INGEST = "ingest"  # service account for alert ingestion only


class Permission(StrEnum):
    READ = "read"
    INGEST_EVENTS = "ingest_events"
    RUN_WORKFLOW = "run_workflow"
    MANAGE_ASSUMPTIONS = "manage_assumptions"
    RUN_ANALYSIS = "run_analysis"
    REVISE_STRATEGY = "revise_strategy"
    DECIDE_STRATEGY = "decide_strategy"


ROLE_PERMISSIONS: dict[Role, frozenset[Permission]] = {
    Role.VIEWER: frozenset({Permission.READ}),
    Role.ANALYST: frozenset({
        Permission.READ,
        Permission.INGEST_EVENTS,
        Permission.RUN_WORKFLOW,
        Permission.MANAGE_ASSUMPTIONS,
        Permission.RUN_ANALYSIS,
        Permission.REVISE_STRATEGY,
    }),
    # Approvers decide; they do not author strategies or change assumptions,
    # which keeps proposal and authorization as separate duties.
    Role.APPROVER: frozenset({Permission.READ, Permission.DECIDE_STRATEGY}),
    Role.INGEST: frozenset({Permission.INGEST_EVENTS}),
}

PBKDF2_ITERATIONS = 390_000
TOKEN_KIND_SESSION = "session"
TOKEN_KIND_SERVICE = "service"


class AuthenticationError(PermissionError):
    """Raised when credentials or tokens are missing, invalid, or expired."""


class AuthorizationError(PermissionError):
    """Raised when an authenticated principal lacks a permission."""


@dataclass(frozen=True)
class Principal:
    user_id: str
    username: str
    display_name: str
    role: Role
    token_id: str
    token_kind: str

    @property
    def permissions(self) -> frozenset[Permission]:
        return ROLE_PERMISSIONS[self.role]

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions

    def require(self, permission: Permission) -> None:
        if not self.can(permission):
            raise AuthorizationError(
                f"role '{self.role.value}' lacks permission '{permission.value}'"
            )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def hash_password(password: str, *, iterations: int | None = None) -> str:
    iterations = iterations or PBKDF2_ITERATIONS
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return "pbkdf2_sha256${}${}${}".format(
        iterations,
        base64.b64encode(salt).decode("ascii"),
        base64.b64encode(digest).decode("ascii"),
    )


def verify_password(password: str, encoded: str | None) -> bool:
    if not encoded:
        return False
    try:
        algorithm, iterations, salt_b64, digest_b64 = encoded.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        salt = base64.b64decode(salt_b64)
        expected = base64.b64decode(digest_b64)
        candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, expected)


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# A constant dummy hash keeps login timing similar for unknown usernames.
_DUMMY_HASH = hash_password(secrets.token_urlsafe(16))


class AuthService:
    def __init__(
        self,
        session: Session,
        *,
        session_ttl_minutes: int = 480,
        password_min_length: int = 12,
        max_failures: int = 5,
        lockout_minutes: int = 15,
    ) -> None:
        self.session = session
        self.session_ttl = timedelta(minutes=session_ttl_minutes)
        self.password_min_length = password_min_length
        self.max_failures = max_failures
        self.lockout = timedelta(minutes=lockout_minutes)

    # ----- user management (CLI / bootstrap only; no HTTP endpoint) -----
    def create_user(
        self,
        *,
        username: str,
        role: Role | str,
        password: str | None,
        display_name: str | None = None,
    ) -> UserRow:
        role = Role(role)
        username = username.strip().lower()
        if not username or len(username) > 64:
            raise ValueError("username must be 1-64 characters")
        if self.session.scalar(select(UserRow).where(UserRow.username == username)):
            raise ValueError(f"user already exists: {username}")
        if role != Role.INGEST:
            if password is None or len(password) < self.password_min_length:
                raise ValueError(
                    f"password must be at least {self.password_min_length} characters"
                )
        row = UserRow(
            user_id=str(uuid4()),
            username=username,
            display_name=(display_name or username).strip()[:100],
            role=role.value,
            password_hash=hash_password(password) if password else None,
            active=True,
            failed_logins=0,
            created_at=utc_now(),
        )
        self.session.add(row)
        self.session.commit()
        return row

    def set_active(self, username: str, active: bool) -> None:
        user = self._user_by_name(username)
        if user is None:
            raise LookupError(f"user not found: {username}")
        user.active = active
        if not active:
            for token in self.session.scalars(
                select(AuthTokenRow).where(
                    AuthTokenRow.user_id == user.user_id, AuthTokenRow.revoked_at.is_(None)
                )
            ):
                token.revoked_at = utc_now()
        self.session.commit()

    # ----- authentication -----
    def login(self, username: str, password: str) -> tuple[str, AuthTokenRow, UserRow]:
        user = self._user_by_name(username)
        now = utc_now()
        if user is None:
            verify_password(password, _DUMMY_HASH)
            self._audit(None, None, "auth.login", "DENIED", username, {"reason": "unknown user"})
            raise AuthenticationError("invalid username or password")
        locked_until = _aware(user.locked_until)
        if locked_until and locked_until > now:
            self._audit(user.user_id, user.role, "auth.login", "DENIED", username, {"reason": "locked"})
            raise AuthenticationError("account temporarily locked after repeated failures")
        if not user.active or user.role == Role.INGEST.value or not verify_password(password, user.password_hash):
            user.failed_logins = (user.failed_logins or 0) + 1
            if user.failed_logins >= self.max_failures:
                user.locked_until = now + self.lockout
                user.failed_logins = 0
            self.session.commit()
            self._audit(user.user_id, user.role, "auth.login", "DENIED", username, {"reason": "bad credentials or inactive"})
            raise AuthenticationError("invalid username or password")
        user.failed_logins = 0
        user.locked_until = None
        token, row = self._issue(user, TOKEN_KIND_SESSION, self.session_ttl)
        self._audit(user.user_id, user.role, "auth.login", "ALLOWED", username, None)
        return token, row, user

    def issue_service_token(self, username: str, *, days: int = 90) -> str:
        user = self._user_by_name(username)
        if user is None or not user.active:
            raise LookupError(f"active user not found: {username}")
        token, _ = self._issue(user, TOKEN_KIND_SERVICE, timedelta(days=days))
        return token

    def register_service_token(self, username: str, token: str, *, days: int = 365) -> None:
        """Register an externally generated secret (e.g. a platform secret) as a service token."""
        if len(token) < 32:
            raise ValueError("service tokens must be at least 32 characters")
        user = self._user_by_name(username)
        if user is None or not user.active:
            raise LookupError(f"active user not found: {username}")
        digest = token_digest(token)
        if self.session.scalar(select(AuthTokenRow).where(AuthTokenRow.token_digest == digest)):
            return
        now = utc_now()
        self.session.add(AuthTokenRow(
            token_id=str(uuid4()), token_digest=digest, user_id=user.user_id, kind=TOKEN_KIND_SERVICE,
            created_at=now, expires_at=now + timedelta(days=days),
        ))
        self.session.commit()

    def _issue(self, user: UserRow, kind: str, ttl: timedelta) -> tuple[str, AuthTokenRow]:
        token = secrets.token_urlsafe(32)
        now = utc_now()
        row = AuthTokenRow(
            token_id=str(uuid4()),
            token_digest=token_digest(token),
            user_id=user.user_id,
            kind=kind,
            created_at=now,
            expires_at=now + ttl,
        )
        self.session.add(row)
        self.session.commit()
        return token, row

    def resolve(self, token: str | None) -> Principal:
        if not token:
            raise AuthenticationError("missing bearer token")
        row = self.session.scalar(
            select(AuthTokenRow).where(AuthTokenRow.token_digest == token_digest(token))
        )
        now = utc_now()
        if row is None or row.revoked_at is not None:
            raise AuthenticationError("invalid or revoked token")
        if _aware(row.expires_at) <= now:
            raise AuthenticationError("session expired")
        user = self.session.get(UserRow, row.user_id)
        if user is None or not user.active:
            raise AuthenticationError("user is inactive")
        row.last_used_at = now
        self.session.commit()
        return Principal(
            user_id=user.user_id,
            username=user.username,
            display_name=user.display_name,
            role=Role(user.role),
            token_id=row.token_id,
            token_kind=row.kind,
        )

    def revoke(self, token_id: str) -> None:
        row = self.session.get(AuthTokenRow, token_id)
        if row is not None and row.revoked_at is None:
            row.revoked_at = utc_now()
            self.session.commit()

    def _user_by_name(self, username: str) -> UserRow | None:
        return self.session.scalar(
            select(UserRow).where(UserRow.username == username.strip().lower())
        )

    def _audit(self, user_id, role, action, outcome, target, detail) -> None:
        record_audit(self.session, user_id=user_id, role=role, action=action, outcome=outcome, target=target, detail=detail)


def record_audit(
    session: Session,
    *,
    user_id: str | None,
    role: str | None,
    action: str,
    outcome: str,
    target: str | None = None,
    detail: dict | None = None,
    request_id: str | None = None,
    commit: bool = True,
) -> None:
    session.add(
        AuditLogRow(
            occurred_at=utc_now(),
            actor_user_id=user_id,
            actor_role=role,
            action=action,
            outcome=outcome,
            target=target,
            detail=detail,
            request_id=request_id,
        )
    )
    if commit:
        session.commit()
