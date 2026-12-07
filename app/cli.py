import argparse
from urllib.parse import urlsplit

import httpx
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.bale import BaleClient, BaleError
from app.config import Settings
from app.models import RoleAssignment, SystemState, User
from app.services import audit


def provision(db, bale_id, name):
    state = db.scalar(select(SystemState).where(SystemState.id == 1).with_for_update())
    if state.bootstrapped:
        raise ValueError("Owner provisioning has already been consumed")
    if not 0 < bale_id < 2**63 or not 0 < len(name.strip()) <= 120:
        raise ValueError("Provide a valid Bale ID and name")
    user = db.scalar(select(User).where(User.bale_id == bale_id))
    if user is None:
        user = User(bale_id=bale_id, name=name.strip())
        db.add(user)
    user.status = "ACTIVE"
    db.flush()
    db.add(RoleAssignment(user_id=user.id, role="OWNER"))
    state.bootstrapped = True
    audit(db, user, "owner_initialized", method="administrative_cli")


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    owner = commands.add_parser("provision-owner")
    owner.add_argument("bale_id", type=int)
    owner.add_argument("--name", default="مالک")
    webhook = commands.add_parser("set-webhook")
    webhook.add_argument("origin")
    commands.add_parser("delete-webhook")
    commands.add_parser("register-commands")
    args = parser.parse_args()
    settings = Settings()
    try:
        if args.action == "provision-owner":
            engine = create_engine(settings.database_url)
            with Session(engine) as db, db.begin():
                provision(db, args.bale_id, args.name)
        else:
            with httpx.Client(timeout=15) as http:
                client = BaleClient(settings.bale_token.get_secret_value(), http)
                if args.action == "set-webhook":
                    origin = urlsplit(args.origin)
                    secret = settings.webhook_secret.get_secret_value()
                    if (origin.scheme != "https" or not origin.hostname or origin.port not in {None, 443, 88}
                            or origin.username or origin.password or origin.path not in {"", "/"}
                            or origin.query or origin.fragment):
                        raise ValueError("Use an HTTPS origin on port 443 or 88")
                    client.call("setWebhook", {"url": f"{args.origin.rstrip('/')}/webhook/{secret}"})
                elif args.action == "register-commands":
                    commands = {entry["command"]: entry for entry in client.call("getMyCommands")}
                    commands.setdefault("start", {"command": "start", "description": "شروع مجدد"})
                    commands["menu"] = {"command": "menu", "description": "منوی اصلی"}
                    client.call("setMyCommands", {"commands": list(commands.values())})
                    if commands["menu"] not in client.call("getMyCommands"):
                        raise ValueError("Bale did not return the registered menu command")
                    print("Verified: /menu is registered")
                else:
                    client.call("deleteWebhook")
    except (ValueError, BaleError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
