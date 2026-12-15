"""User and service-token administration (there is no HTTP endpoint for this).

Examples:
  PYTHONPATH=backend python scripts/manage_users.py create --username alice --role approver
  PYTHONPATH=backend python scripts/manage_users.py token --username gmail-intake --days 90
  PYTHONPATH=backend python scripts/manage_users.py disable --username alice
  PYTHONPATH=backend python scripts/manage_users.py bootstrap-demo     # development only
"""

from __future__ import annotations

import argparse
import getpass
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.config import get_settings  # noqa: E402
from app.database import build_engine, create_schema, session_factory  # noqa: E402
from app.security import AuthService, Role  # noqa: E402


def _service(database_url: str | None):
    settings = get_settings()
    engine = build_engine(database_url or settings.database_url)
    create_schema(engine)
    session = session_factory(engine)()
    return AuthService(session, password_min_length=settings.password_min_length), session, engine


def _password(prompt_user: str) -> str:
    supplied = os.getenv("BOTTLENECK_NEW_USER_PASSWORD")
    if supplied:
        return supplied
    first = getpass.getpass(f"Password for {prompt_user}: ")
    if first != getpass.getpass("Repeat password: "):
        raise SystemExit("passwords do not match")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database-url", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create")
    create.add_argument("--username", required=True)
    create.add_argument("--role", required=True, choices=[role.value for role in Role])
    create.add_argument("--display-name")
    token = sub.add_parser("token")
    token.add_argument("--username", required=True)
    token.add_argument("--days", type=int, default=90)
    disable = sub.add_parser("disable")
    disable.add_argument("--username", required=True)
    sub.add_parser("bootstrap-demo")
    args = parser.parse_args(argv)

    service, session, engine = _service(args.database_url)
    try:
        if args.command == "create":
            password = None if args.role == Role.INGEST.value else _password(args.username)
            user = service.create_user(username=args.username, role=args.role, password=password, display_name=args.display_name)
            print(f"created {user.username} ({user.role})")
        elif args.command == "token":
            print(service.issue_service_token(args.username, days=args.days))
        elif args.command == "disable":
            service.set_active(args.username, False)
            print(f"disabled {args.username} and revoked its tokens")
        elif args.command == "bootstrap-demo":
            if get_settings().environment.lower() == "production":
                raise SystemExit("bootstrap-demo is refused when BOTTLENECK_ENVIRONMENT=production")
            print("Demo accounts (passwords are shown once; store them now):")
            for username, role, name in (
                ("viewer", Role.VIEWER, "Demo Viewer"),
                ("analyst", Role.ANALYST, "Demo Analyst"),
                ("approver", Role.APPROVER, "Demo Approver"),
            ):
                password = secrets.token_urlsafe(12)
                try:
                    service.create_user(username=username, role=role, password=password, display_name=name)
                    print(f"  {username:<9} {role.value:<9} {password}")
                except ValueError as exc:
                    print(f"  {username:<9} skipped: {exc}")
            try:
                service.create_user(username="email-intake", role=Role.INGEST, password=None, display_name="Email intake")
                print(f"  email-intake ingest token: {service.issue_service_token('email-intake', days=30)}")
            except ValueError as exc:
                print(f"  email-intake skipped: {exc}")
        return 0
    finally:
        session.close()
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
