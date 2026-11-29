"""Provision identities and issue signed tokens as a trusted operator."""

import argparse
from getpass import getpass
from uuid import UUID

from sqlalchemy import select

from .auth import issue_token
from .db import create_db_engine, session_factory
from .models import AppUser, Category, Company, CompanyMember, MemberCategoryGrant
from .web_auth import hash_password

ROLES = ("owner", "manager", "employee")


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    company = commands.add_parser("company", help="Create a company and print its ID")
    company.add_argument("name")
    user = commands.add_parser("member", help="Create an identity or update its company membership")
    user.add_argument("company_id", type=UUID)
    user.add_argument("subject")
    user.add_argument("display_name")
    user.add_argument("role", choices=ROLES)
    user.add_argument("--status", choices=("active", "suspended"), default="active")
    category = commands.add_parser("category", help="Create a company category")
    category.add_argument("company_id", type=UUID)
    category.add_argument("name")
    grant = commands.add_parser("grant", help="Grant or revoke category publishing permissions")
    grant.add_argument("company_id", type=UUID)
    grant.add_argument("category_id", type=UUID)
    grant.add_argument("manager_id", type=UUID)
    grant.add_argument("owner_id", type=UUID)
    grant.add_argument("--revoke", action="store_true")
    token = commands.add_parser("token", help="Print a 30-minute bearer token for an existing active member")
    token.add_argument("company_id", type=UUID)
    token.add_argument("subject")
    password = commands.add_parser("password", help="Set an existing user's web password through a hidden prompt")
    password.add_argument("subject")
    return root


def main() -> None:
    cli = parser()
    args = cli.parse_args()
    if args.command == "password":
        password = getpass("New password: ")
        if password != getpass("Confirm password: "):
            cli.error("The passwords do not match")
        try:
            encoded = hash_password(password)
        except ValueError as exc:
            cli.error(str(exc))
    engine = create_db_engine()
    factory = session_factory(engine)
    with factory.begin() as db:
        if args.command == "company":
            company = Company(name=args.name.strip())
            db.add(company)
            db.flush()
            result = company.company_id
        elif args.command == "category":
            category = Category(company_id=args.company_id, name=args.name.strip())
            db.add(category)
            db.flush()
            result = category.category_id
        elif args.command == "member":
            user = db.scalar(select(AppUser).where(AppUser.auth_subject == args.subject))
            if user is None:
                user = AppUser(auth_subject=args.subject, display_name=args.display_name)
                db.add(user)
                db.flush()
            member = db.get(CompanyMember, (args.company_id, user.user_id))
            if member is None:
                member = CompanyMember(company_id=args.company_id, user_id=user.user_id)
                db.add(member)
            member.role = args.role
            member.status = args.status
            result = user.user_id
        elif args.command == "grant":
            owner = db.get(CompanyMember, (args.company_id, args.owner_id))
            manager = db.get(CompanyMember, (args.company_id, args.manager_id))
            if (
                not owner
                or owner.role != "owner"
                or owner.status != "active"
                or not manager
                or manager.role != "manager"
            ):
                cli.error("An active company owner and a company manager are required")
            key = (args.company_id, args.manager_id, args.category_id)
            grant = db.get(MemberCategoryGrant, key)
            if grant is None:
                grant = MemberCategoryGrant(company_id=key[0], user_id=key[1], category_id=key[2])
                db.add(grant)
            grant.can_publish = not args.revoke
            grant.granted_by = args.owner_id
            result = args.category_id
        elif args.command == "password":
            user = db.scalar(select(AppUser).where(AppUser.auth_subject == args.subject).with_for_update())
            if user is None:
                cli.error("The user must already exist")
            user.password_hash = encoded
            result = "Web password updated"
        else:
            user = db.scalar(select(AppUser).where(AppUser.auth_subject == args.subject))
            member = db.get(CompanyMember, (args.company_id, user.user_id)) if user else None
            if not member or member.status != "active":
                cli.error("An active company membership is required")
            result = issue_token(args.subject, args.company_id)
    print(result)


if __name__ == "__main__":
    main()
