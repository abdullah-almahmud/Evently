from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
import bcrypt
import jwt
from fastapi import HTTPException, status
from jwt import PyJWTError
from app.core.config import settings

# bcrypt only reads the first 72 bytes and bcrypt>=5 raises on longer input, so hashing
# and verification must truncate identically or long passwords can never log in.
_BCRYPT_MAX_BYTES = 72

# Valid hash of a throwaway string: lets login spend the same time for unknown emails.
DUMMY_PASSWORD_HASH = "$2b$12$33wi2xU4qXGLylqs2gOHgO90A1cISy7ZXgxtqm6wsVTSne5pCC4Sa"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verifies a plain-text password against a bcrypt hashed password."""
    try:
        return bcrypt.checkpw(
            plain_password.encode("utf-8")[:_BCRYPT_MAX_BYTES],
            hashed_password.encode("utf-8"),
        )
    except Exception:
        return False


def get_password_hash(password: str) -> str:
    """Generates a secure bcrypt hash for the provided password."""
    pw_bytes = password.encode("utf-8")[:_BCRYPT_MAX_BYTES]
    salt = bcrypt.gensalt()
    return bcrypt.hashpw(pw_bytes, salt).decode("utf-8")


def create_access_token(data: Dict[str, Any], expires_delta: Optional[timedelta] = None) -> str:
    """Creates a signed JWT access token with expiration."""
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "type": "access"})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def create_refresh_token(data: Dict[str, Any]) -> str:
    """Creates a signed JWT refresh token with extended expiration."""
    to_encode = data.copy()
    expire = datetime.now(timezone.utc) + timedelta(days=settings.REFRESH_TOKEN_EXPIRE_DAYS)
    to_encode.update({"exp": expire, "type": "refresh"})
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_token(token: str, token_type: str = "access") -> Dict[str, Any]:
    """
    Decodes and validates a JWT of the expected type ("access" or "refresh").
    Raises HTTPException 401 if invalid, expired, or of a different type, so a
    long-lived refresh token can never be replayed as an access token.
    """
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Could not validate credentials",
        headers={"WWW-Authenticate": "Bearer"},
    )
    try:
        payload = jwt.decode(
            token,
            settings.SECRET_KEY,
            algorithms=[settings.ALGORITHM],
            options={"require": ["exp"]},
        )
    except PyJWTError as e:
        raise unauthorized from e
    if payload.get("type") != token_type:
        raise unauthorized
    return payload


def create_qr_token(ticket_id: str, event_id: str, user_id: str) -> str:
    """Creates a signed, non-expiring JWT token specifically for ticket QR codes."""
    to_encode = {
        "sub": ticket_id,
        "ticket_id": ticket_id,
        "event_id": event_id,
        "user_id": user_id,
        "type": "ticket_qr",
        "iat": datetime.now(timezone.utc),
    }
    return jwt.encode(to_encode, settings.SECRET_KEY, algorithm=settings.ALGORITHM)


def decode_qr_token(token: str) -> Dict[str, Any]:
    """
    Decodes and validates a ticket QR token.
    Raises HTTPException 400 if invalid or of incorrect type.
    """
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
    except PyJWTError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired ticket QR code",
        ) from e
    if payload.get("type") != "ticket_qr":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid ticket QR token type",
        )
    return payload
