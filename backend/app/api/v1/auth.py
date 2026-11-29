import secrets
import uuid
from typing import Optional
from urllib.parse import urlencode
from authlib.integrations.httpx_client import AsyncOAuth2Client
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.core.database import get_db
from app.core.rate_limit import login_limiter
from app.core.security import (
    DUMMY_PASSWORD_HASH,
    create_access_token,
    create_refresh_token,
    decode_token,
    get_password_hash,
    verify_password,
)
from app.models import User, UserRole
from app.schemas.auth import LoginRequest, RefreshRequest, RegisterRequest, TokenResponse

router = APIRouter()

OAUTH_STATE_COOKIE = "oauth_state"
GOOGLE_COOKIE_PATH = "/api/v1/auth/google"


def _issue_tokens(user: User) -> TokenResponse:
    return TokenResponse(
        access_token=create_access_token(
            data={"sub": str(user.id), "role": user.role.value, "email": user.email}
        ),
        refresh_token=create_refresh_token(data={"sub": str(user.id)}),
        token_type="bearer",
    )


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register(
    data: RegisterRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """
    Registers a new user account with email, username, and password.
    Returns access and refresh JWT tokens upon successful creation.
    """
    # Verify uniqueness of email and username
    query = select(User).where(
        or_(User.email == data.email.lower(), User.username == data.username.lower())
    )
    result = await db.execute(query)
    existing_user = result.scalars().first()

    if existing_user:
        if existing_user.email.lower() == data.email.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="A user with this email address already exists",
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="This username is already taken",
            )

    hashed_pw = get_password_hash(data.password)
    new_user = User(
        email=data.email.lower(),
        username=data.username.lower(),
        hashed_password=hashed_pw,
        full_name=data.full_name,
        role=UserRole.ATTENDEE,
        is_active=True,
    )
    db.add(new_user)
    try:
        await db.commit()
    except IntegrityError:
        # Lost a race with a concurrent registration for the same email/username.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="A user with this email or username already exists",
        ) from None
    await db.refresh(new_user)

    return _issue_tokens(new_user)


@router.post("/login", response_model=TokenResponse)
async def login(
    data: LoginRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """
    Authenticates a user with email and password.
    Returns new access and refresh JWT tokens.
    """
    email = data.email.lower()
    login_limiter.check(email)

    result = await db.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    # Always run one bcrypt comparison so unknown emails cost the same as wrong passwords.
    stored_hash = user.hashed_password if user and user.hashed_password else DUMMY_PASSWORD_HASH
    password_ok = verify_password(data.password, stored_hash)

    if not user or not user.hashed_password or not password_ok:
        login_limiter.fail(email)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account has been disabled",
            headers={"WWW-Authenticate": "Bearer"},
        )

    login_limiter.reset(email)
    return _issue_tokens(user)


@router.post("/refresh", response_model=TokenResponse)
async def refresh_tokens(
    data: RefreshRequest,
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """
    Generates a new access token using a valid refresh token.
    """
    payload = decode_token(data.refresh_token, token_type="refresh")

    user_id_str = payload.get("sub")
    if not user_id_str:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token payload",
        )

    try:
        user_id = uuid.UUID(user_id_str)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid subject ID in token",
        ) from None

    query = select(User).where(User.id == user_id)
    result = await db.execute(query)
    user = result.scalar_one_or_none()

    if not user or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User no longer exists or is inactive",
        )

    new_access_token = create_access_token(
        data={"sub": str(user.id), "role": user.role.value, "email": user.email}
    )

    return TokenResponse(
        access_token=new_access_token,
        refresh_token=data.refresh_token,
        token_type="bearer",
    )


@router.post("/logout")
async def logout():
    """
    Stateless logout endpoint. Instructs the client to discard tokens.
    """
    return {"message": "Successfully logged out"}


@router.get("/google")
async def google_login():
    """
    Initiates Google OAuth2 login flow by redirecting to Google's consent screen.
    The anti-CSRF `state` is also bound to the browser via a short-lived HttpOnly cookie.
    """
    if not settings.GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Google OAuth credentials are not configured",
        )

    client = AsyncOAuth2Client(
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        scope="openid email profile",
    )
    authorization_url, state = client.create_authorization_url(
        "https://accounts.google.com/o/oauth2/v2/auth",
        redirect_uri=settings.GOOGLE_REDIRECT_URI,
    )
    response = RedirectResponse(url=authorization_url)
    response.set_cookie(
        OAUTH_STATE_COOKIE,
        state,
        max_age=600,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        path=GOOGLE_COOKIE_PATH,
    )
    return response


def _frontend_redirect(path_suffix: str) -> RedirectResponse:
    """Redirect to the frontend callback page; always drops the one-time state cookie."""
    response = RedirectResponse(url=f"{settings.FRONTEND_URL.rstrip('/')}/auth/callback{path_suffix}")
    response.delete_cookie(OAUTH_STATE_COOKIE, path=GOOGLE_COOKIE_PATH)
    response.headers["Cache-Control"] = "no-store"
    return response


def _oauth_error(reason: str) -> RedirectResponse:
    return _frontend_redirect("?" + urlencode({"error": reason[:64]}))


@router.get("/google/callback")
async def google_callback(
    request: Request,
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Google OAuth2 callback handler: validates `state`, exchanges the authorization code,
    retrieves the verified Google profile, creates or links the user account, and redirects
    to the frontend with the tokens in the URL fragment (never sent to servers or logged).
    """
    expected_state = request.cookies.get(OAUTH_STATE_COOKIE)
    if not state or not expected_state or not secrets.compare_digest(
        state.encode("utf-8"), expected_state.encode("utf-8")
    ):
        return _oauth_error("invalid_state")

    if error or not code:
        return _oauth_error(error or "missing_code")

    client = AsyncOAuth2Client(
        client_id=settings.GOOGLE_CLIENT_ID,
        client_secret=settings.GOOGLE_CLIENT_SECRET,
        redirect_uri=settings.GOOGLE_REDIRECT_URI,
    )

    try:
        token_data = await client.fetch_token(
            "https://oauth2.googleapis.com/token",
            code=code,
        )
        userinfo_resp = await client.get(
            "https://www.googleapis.com/oauth2/v3/userinfo",
            token=token_data,
        )
        profile = userinfo_resp.json()
    except Exception:
        return _oauth_error("oauth_exchange_failed")

    google_id = profile.get("sub")
    email = (profile.get("email") or "").lower()
    full_name = profile.get("name") or "Google User"
    avatar_url = profile.get("picture")

    if not google_id or not email:
        return _oauth_error("email_not_provided")
    # Never link or create accounts from an email Google has not verified.
    if profile.get("email_verified") not in (True, "true"):
        return _oauth_error("email_not_verified")

    # Prefer the stable Google subject; fall back to email for first-time linking.
    user = (await db.execute(select(User).where(User.google_id == google_id))).scalar_one_or_none()
    if user is None:
        user = (await db.execute(select(User).where(User.email == email))).scalar_one_or_none()

    if user:
        if user.google_id and user.google_id != google_id:
            return _oauth_error("account_conflict")
        if not user.is_active:
            return _oauth_error("account_disabled")
        if not user.google_id:
            user.google_id = google_id
        if avatar_url and not user.avatar_url:
            user.avatar_url = avatar_url
        await db.commit()
    else:
        # Generate base username from email handle
        base_username = email.split("@")[0].replace(".", "_")[:40]
        username = base_username

        # Ensure username uniqueness
        existing_check = await db.execute(select(User).where(User.username == username))
        if existing_check.scalar_one_or_none():
            username = f"{base_username}_{uuid.uuid4().hex[:6]}"

        user = User(
            email=email,
            username=username,
            hashed_password=None,  # Google-only auth
            google_id=google_id,
            full_name=full_name,
            avatar_url=avatar_url,
            role=UserRole.ATTENDEE,
            is_active=True,
        )
        db.add(user)
        await db.commit()
        await db.refresh(user)

    tokens = _issue_tokens(user)
    return _frontend_redirect(
        "#" + urlencode({"access_token": tokens.access_token, "refresh_token": tokens.refresh_token})
    )
