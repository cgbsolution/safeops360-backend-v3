"""Create (or repair) the organisation's Super Admin.

The Super Admin owns the organisation: everything an Administrator can do, plus
Organisation -> Modules, where any module or screen can be hidden for everyone
(every plant, every role) or shown again.

What this sets up, all idempotent:
  1. permission ORGANISATION.MODULES            (the Super Admin capability)
  2. role SUPER_ADMIN, granted that permission  (ALL_PLANTS)
  3. the account, base role ADMIN               (so every existing admin check,
     including the hard-coded ADMIN role lists and an RBAC reseed's back-fill,
     treats it as a full administrator)
  4. UserRole rows: ADMIN (home plant, like the reseed back-fill) and
     SUPER_ADMIN (unscoped)

The anchor email (settings.super_admin_email, default info@cgbindia.com) is also
recognised as Super Admin on its own, so a reseed that wipes RolePermission /
UserRole can never lock the organisation out of the module screen. Re-run this
script after any RBAC reseed to restore the role rows.

Run from the backend root:
    python scripts/create_super_admin.py --password "demo123"
    python scripts/create_super_admin.py --email info@cgbindia.com --password "demo123" \
        --name "CGB Super Admin" --plant-code JSL-HSR
    python scripts/create_super_admin.py --dry-run          # report only, writes nothing

Omit --password on an existing account to repair roles without touching the
password. Prerequisite: scripts/create_licensing_tables.py has run, so the
OrganisationModuleEntitlement table exists.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import func, select

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal
from app.core.security import hash_password
from app.models.plant import Plant
from app.models.user import Permission, Role, RolePermission, User, UserRole

SUPER_ADMIN_ROLE_CODE = "SUPER_ADMIN"
BASE_ROLE_CODE = "ADMIN"
PERMISSION = {
    "code": "ORGANISATION.MODULES",
    "module": "ORGANISATION",
    "action": "MODULES",
    "description": "Hide or show modules and screens for the whole organisation (Super Admin)",
}
ROLE = {
    "code": SUPER_ADMIN_ROLE_CODE,
    "name": "Super Administrator",
    "description": (
        "Organisation owner. Everything an Administrator can do, plus hiding or "
        "showing modules and screens for the whole organisation."
    ),
    "isSystem": True,
    "sortOrder": 0,
    "defaultLanding": "/organisation/modules",
}


async def run(args: argparse.Namespace) -> int:
    email = (args.email or get_settings().super_admin_email).strip().lower()
    log: list[str] = []
    async with AsyncSessionLocal() as db:
        # 1. Permission
        perm = (
            await db.execute(select(Permission).where(Permission.code == PERMISSION["code"]))
        ).scalar_one_or_none()
        if perm is None:
            perm = Permission(**PERMISSION)
            db.add(perm)
            await db.flush()
            log.append(f"created permission {PERMISSION['code']}")

        # 2. Role + grant
        role = (
            await db.execute(select(Role).where(Role.code == SUPER_ADMIN_ROLE_CODE))
        ).scalar_one_or_none()
        if role is None:
            role = Role(**ROLE, isActive=True)
            db.add(role)
            await db.flush()
            log.append(f"created role {SUPER_ADMIN_ROLE_CODE}")
        elif not role.isActive:
            role.isActive = True
            log.append(f"re-activated role {SUPER_ADMIN_ROLE_CODE}")

        grant = (
            await db.execute(
                select(RolePermission).where(
                    RolePermission.roleId == role.id, RolePermission.permissionId == perm.id
                )
            )
        ).scalar_one_or_none()
        if grant is None:
            db.add(RolePermission(roleId=role.id, permissionId=perm.id, scope="ALL_PLANTS"))
            log.append(f"granted {PERMISSION['code']} to {SUPER_ADMIN_ROLE_CODE} (ALL_PLANTS)")
        elif grant.scope != "ALL_PLANTS":
            grant.scope = "ALL_PLANTS"
            log.append(f"widened {SUPER_ADMIN_ROLE_CODE} grant to ALL_PLANTS")

        base_role = (
            await db.execute(select(Role).where(Role.code == BASE_ROLE_CODE))
        ).scalar_one_or_none()
        if base_role is None:
            print(f"ERROR: role {BASE_ROLE_CODE} not found — run the RBAC seed first.", file=sys.stderr)
            await db.rollback()
            return 1

        # 3. Account
        user = (
            await db.execute(select(User).where(func.lower(User.email) == email))
        ).scalar_one_or_none()
        if user is None:
            if not args.password:
                print(f"ERROR: {email} does not exist yet — --password is required.", file=sys.stderr)
                await db.rollback()
                return 1
            plant = None
            if args.plant_code:
                plant = (
                    await db.execute(select(Plant).where(Plant.code == args.plant_code))
                ).scalar_one_or_none()
            if plant is None:
                plant = (await db.execute(select(Plant).order_by(Plant.code).limit(1))).scalar_one_or_none()
            if plant is None:
                print("ERROR: no plants exist yet.", file=sys.stderr)
                await db.rollback()
                return 1
            user = User(
                email=email,
                name=args.name,
                passwordHash=hash_password(args.password),
                role=BASE_ROLE_CODE,
                plantId=plant.id,
                designation="Super Administrator",
            )
            db.add(user)
            await db.flush()
            log.append(f"created user {email} (home plant {plant.code}, base role {BASE_ROLE_CODE})")
        else:
            if user.role != BASE_ROLE_CODE:
                log.append(f"base role {user.role} -> {BASE_ROLE_CODE}")
                user.role = BASE_ROLE_CODE
            if args.password:
                user.passwordHash = hash_password(args.password)
                log.append("password reset")

        # 4. Role assignments
        held = {
            (ur.roleId, ur.scopeType, ur.scopeValue)
            for ur in (
                await db.execute(select(UserRole).where(UserRole.userId == user.id))
            ).scalars().all()
        }
        held_roles = {r for r, _, _ in held}
        if base_role.id not in held_roles:
            scope_type = "PLANT" if user.plantId else None
            db.add(UserRole(userId=user.id, roleId=base_role.id, scopeType=scope_type, scopeValue=user.plantId))
            log.append(f"assigned {BASE_ROLE_CODE}")
        if role.id not in held_roles:
            db.add(UserRole(userId=user.id, roleId=role.id, scopeType=None, scopeValue=None))
            log.append(f"assigned {SUPER_ADMIN_ROLE_CODE} (all plants)")

        if args.dry_run:
            await db.rollback()
            print("DRY RUN — nothing written. Would have:")
        else:
            await db.commit()
            print("Done.")
        for line in log or ["nothing to change — already set up"]:
            print(f"  - {line}")
        # ASCII only — the Windows console defaults to cp1252.
        print(f"\nSuper Admin: {email}. Log in and open Organisation > Module Visibility.")
        return 0


def main() -> None:
    p = argparse.ArgumentParser(description="Create or repair the organisation Super Admin")
    p.add_argument("--email", default=None, help="Defaults to SUPER_ADMIN_EMAIL (info@cgbindia.com)")
    p.add_argument("--password", default=None, help="Required when creating the account")
    p.add_argument("--name", default="Super Admin")
    p.add_argument("--plant-code", default="JSL-HSR", help="Home plant for a new account")
    p.add_argument("--dry-run", action="store_true", help="Report what would change; write nothing")
    raise SystemExit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
