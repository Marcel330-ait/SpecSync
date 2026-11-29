"""Poll the configured Gmail pilot without holding up the import and Agent worker queues."""

import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from threading import Event, Thread
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from ..auth import Actor
from ..common import ApiError
from ..models import CompanyMember
from .business import gmail_pilot_directory
from .gmail_client import GmailPilotClient

logger = logging.getLogger(__name__)
_POLL_SECONDS = 30


def _configured_actor() -> Actor | None:
    if os.getenv("SPECSYNC_GMAIL_AUTO_POLL") != "1":
        return None
    try:
        actor = Actor(
            company_id=UUID(os.environ["SPECSYNC_GMAIL_PILOT_COMPANY_ID"]),
            user_id=UUID(os.environ["SPECSYNC_GMAIL_PILOT_OWNER_ID"]),
            role="owner",
        )
    except (KeyError, ValueError):
        return None
    return actor if gmail_pilot_directory(actor) is not None else None


def _poll_once(factory: sessionmaker[Session], actor: Actor) -> int:
    from .gmail_api import synchronize_gmail

    directory = gmail_pilot_directory(actor)
    if directory is None or not GmailPilotClient.configured(directory):
        return 0
    with factory.begin() as db:
        active_owner = db.scalar(
            select(CompanyMember.user_id).where(
                CompanyMember.company_id == actor.company_id,
                CompanyMember.user_id == actor.user_id,
                CompanyMember.status == "active",
                CompanyMember.role == "owner",
            )
        )
        if active_owner is None:
            return 0
        return synchronize_gmail(db, actor, background=True)["imported"]


def _poll_loop(factory: sessionmaker[Session], actor: Actor, stopped: Event) -> None:
    previous_error = None
    while not stopped.is_set():
        error_code = None
        try:
            imported = _poll_once(factory, actor)
            if imported:
                logger.info("gmail_pilot.poll_completed imported=%d", imported)
        except ApiError as error:
            error_code = error.code
        except SQLAlchemyError:
            error_code = "database_unavailable"
        except Exception:  # noqa: BLE001 - Keep polling without exposing unclassified mailbox errors.
            error_code = "poll_failed"
        if error_code is not None and error_code != previous_error:
            logger.warning("gmail_pilot.poll_failed code=%s", error_code)
        previous_error = error_code
        stopped.wait(_POLL_SECONDS)


@contextmanager
def gmail_polling(factory: sessionmaker[Session], *, run: bool) -> Iterator[None]:
    actor = _configured_actor() if run else None
    if actor is None:
        yield
        return
    stopped = Event()
    poller = Thread(target=_poll_loop, args=(factory, actor, stopped), name="specsync-gmail-pilot", daemon=True)
    poller.start()
    try:
        yield
    finally:
        stopped.set()
        poller.join(timeout=2)
