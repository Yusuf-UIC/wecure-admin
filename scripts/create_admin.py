"""Create (or reset) a staff account from the command line - the production way to get the first admin,
instead of seeded demo accounts.

    .venv\\Scripts\\python -m scripts.create_admin admin@wecureglobal.com "Jane Admin" [role]

The password is asked for interactively (never pass it on the command line, where it lands in shell history).
"""
import getpass
import sys

from sqlalchemy import func, select

from app import config
from app.db import SessionLocal
from app.hardening import password_problem
from app.migrate import upgrade_db
from app.models import User, utcnow
from app.security import hash_password
from app.services import audit
from app.workflow import ROLES


def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    email, name = sys.argv[1].strip().lower(), sys.argv[2].strip()
    role = sys.argv[3] if len(sys.argv) > 3 else "admin"
    if role not in ROLES or role == "hospital":
        print(f"Role must be one of: {', '.join(r for r in ROLES if r != 'hospital')}")
        return 2
    password = getpass.getpass("New password: ")
    problem = password_problem(password, config.STAFF_MIN_PASSWORD, email, name)
    if problem:
        print(problem)
        return 1
    if getpass.getpass("Repeat password: ") != password:
        print("The passwords do not match.")
        return 1
    upgrade_db()
    with SessionLocal() as db:
        user = db.scalar(select(User).where(func.lower(User.email) == email))
        if user:
            user.password_hash, user.role, user.active, user.name = hash_password(password), role, True, name
            user.failed_logins, user.locked_until = 0, None
        else:
            user = User(email=email, name=name, role=role, password_hash=hash_password(password))
            db.add(user)
        user.password_changed_at = utcnow()
        db.flush()
        audit(db, None, "user_saved", "user", user.id, None, f"{email} role={role} (command line)",
              actor="command line")
        db.commit()
    print(f"Saved {email} as {role}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
