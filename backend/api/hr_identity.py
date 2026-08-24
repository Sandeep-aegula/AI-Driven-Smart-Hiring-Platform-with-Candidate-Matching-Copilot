"""Resolve the signed-in HR user for outbound email.

Every request from the HR portal carries the login JWT, so the sender of an email
is taken from that token rather than from anything the client puts in the body.
When there is no usable token (background jobs, scripts) the configured SMTP
identity is used instead.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import Header
from jose import JWTError, jwt
from sqlalchemy import select

from backend.database.session import get_db_session
from backend.models.entities import HRUser
from backend.scripts.services.email_identity import (
    is_valid_email,
    resolve_sender_email,
    resolve_sender_name,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class HRIdentity:
    """The address candidates see and the name used in the signature."""

    email: str
    name: str

    def merged_with(self, email: str = "", name: str = "") -> "HRIdentity":
        """Fall back to client-supplied values only when the token gave us nothing."""
        if self.email and self.email != resolve_sender_email(""):
            return self
        if is_valid_email(email):
            return HRIdentity(email=resolve_sender_email(email), name=resolve_sender_name(name or self.name))
        return self


def _decode_email(authorization: str | None) -> str:
    if not authorization:
        return ""
    token = authorization[7:] if authorization.lower().startswith("bearer ") else authorization
    try:
        # Imported lazily so the auth route stays the single source of the JWT config.
        from backend.api.routes.auth import ALGORITHM, SECRET_KEY

        payload = jwt.decode(token.strip(), SECRET_KEY, algorithms=[ALGORITHM])
    except JWTError:
        return ""
    email = payload.get("sub") or ""
    return email if is_valid_email(email) else ""


async def get_hr_identity(authorization: str | None = Header(default=None)) -> HRIdentity:
    """FastAPI dependency: the HR account this request is authenticated as."""
    email = _decode_email(authorization)
    if not email:
        return HRIdentity(email=resolve_sender_email(""), name=resolve_sender_name(""))

    name = ""
    try:
        async with get_db_session() as session:
            result = await session.execute(select(HRUser).where(HRUser.email == email))
            user = result.scalar_one_or_none()
            if user:
                name = user.name or ""
    except Exception:
        logger.exception("Could not load the HR profile for %s; using the email only.", email)

    return HRIdentity(email=email, name=resolve_sender_name(name))
