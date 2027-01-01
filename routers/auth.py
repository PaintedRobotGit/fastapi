from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from config import settings
from database import get_db
from access import AccessContext, get_access_context, require_admin
from me import build_user_me
from models import Customer, Partner, User
from oauth_providers import verify_apple_identity_token, verify_google_id_token
from role_utils import get_role_by_name, resolve_role_id_for_signup
from schemas import (
    AppleOAuthRequest,
    AppleSignupRequest,
    GoogleOAuthRequest,
    GoogleSignupRequest,
    LoginRequest,
    RegisterRequest,
    SignupRequest,
    SignupResponse,
    SignupUserInfo,
    TokenResponse,
    UserMe,
)
from security import create_access_token, hash_password, verify_password

router = APIRouter(prefix="/auth", tags=["auth"])


async def _user_by_oauth(db: AsyncSession, provider: str, provider_id: str) -> User | None:
    r = await db.execute(
        select(User).where(User.auth_provider == provider, User.provider_id == provider_id)
    )
    return r.scalars().first()


async def _user_by_email(db: AsyncSession, email: str) -> User | None:
    r = await db.execute(select(User).where(User.email == email))
    return r.scalars().first()


def _issue_token(user_id: int) -> TokenResponse:
    return TokenResponse(access_token=create_access_token(user_id))


async def _partner_owner_role_id(db: AsyncSession) -> int:
    """Look up the partner_owner role ID by name rather than assuming a fixed integer."""
    role = await get_role_by_name(db, "partner_owner")
    if role is None:
        raise HTTPException(status_code=503, detail="Role 'partner_owner' is missing; seed the roles table.")
    return role.id


@router.post("/signup", response_model=SignupResponse, status_code=201)
async def signup(payload: SignupRequest, db: AsyncSession = Depends(get_db)) -> SignupResponse:
    if await _user_by_email(db, payload.email.lower().strip()):
        raise HTTPException(status_code=409, detail="Email already registered.")
    role_id = await _partner_owner_role_id(db)
    user = User(
        email=payload.email.lower().strip(),
        first_name=payload.first_name,
        last_name=payload.last_name,
        password_hash=hash_password(payload.password),
        role_id=role_id,
        status="active",
        auth_provider="email",
        last_login=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()
    return SignupResponse(
        access_token=create_access_token(user.id),
        email_verified=False,
        user=SignupUserInfo(id=user.id, email=user.email, first_name=user.first_name, role="partner_owner"),
        partner=None,
    )


@router.post("/signup/google", response_model=SignupResponse, status_code=201)
async def signup_google(payload: GoogleSignupRequest, db: AsyncSession = Depends(get_db)) -> SignupResponse:
    if not settings.google_client_id:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured (set GOOGLE_CLIENT_ID).")
    try:
        info = verify_google_id_token(payload.id_token, settings.google_client_id)
    except ValueError as e:
        raise HTTPException(status_code=401, detail="Invalid Google ID token.") from e

    sub = str(info.get("sub") or "")
    email = (info.get("email") or "").lower().strip() or None
    if not sub:
        raise HTTPException(status_code=401, detail="Google token missing subject.")
    if not email:
        raise HTTPException(status_code=400, detail="Google did not return an email.")

    existing = await _user_by_oauth(db, "google", sub) or await _user_by_email(db, email)
    if existing:
        if existing.status != "active":
            raise HTTPException(status_code=401, detail="Account is not active.")
        existing.last_login = datetime.now(timezone.utc)
        await db.flush()
        return SignupResponse(
            access_token=create_access_token(existing.id),
            email_verified=existing.email_verified_at is not None,
            user=SignupUserInfo(id=existing.id, email=existing.email, first_name=existing.first_name, role="partner_owner"),
            partner=None,
        )

    email_verified = bool(info.get("email_verified"))
    role_id = await _partner_owner_role_id(db)
    user = User(
        email=email,
        first_name=info.get("given_name") or None,
        last_name=info.get("family_name") or None,
        avatar_url=info.get("picture") or None,
        auth_provider="google",
        provider_id=sub,
        role_id=role_id,
        status="active",
        email_verified_at=datetime.now(timezone.utc) if email_verified else None,
        last_login=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()
    return SignupResponse(
        access_token=create_access_token(user.id),
        email_verified=email_verified,
        user=SignupUserInfo(id=user.id, email=user.email, first_name=user.first_name, role="partner_owner"),
        partner=None,
    )


@router.post("/signup/apple", response_model=SignupResponse, status_code=201)
async def signup_apple(payload: AppleSignupRequest, db: AsyncSession = Depends(get_db)) -> SignupResponse:
    if not settings.apple_client_id:
        raise HTTPException(status_code=503, detail="Apple OAuth is not configured (set APPLE_CLIENT_ID).")
    try:
        claims = verify_apple_identity_token(payload.identity_token, settings.apple_client_id)
    except Exception as e:
        raise HTTPException(status_code=401, detail="Invalid Apple identity token.") from e

    sub = str(claims.get("sub") or "")
    email = (claims.get("email") or "").lower().strip() or None
    if not sub:
        raise HTTPException(status_code=401, detail="Apple token missing subject.")
    if not email:
        raise HTTPException(status_code=400, detail="Apple did not include an email; cannot create an account.")

    existing = await _user_by_oauth(db, "apple", sub) or await _user_by_email(db, email)
    if existing:
        if existing.status != "active":
            raise HTTPException(status_code=401, detail="Account is not active.")
        existing.last_login = datetime.now(timezone.utc)
        await db.flush()
        email_verified = existing.email_verified_at is not None
        return SignupResponse(
            access_token=create_access_token(existing.id),
            email_verified=email_verified,
            user=SignupUserInfo(id=existing.id, email=existing.email, first_name=existing.first_name, role="partner_owner"),
            partner=None,
        )

    email_verified = bool(claims.get("email_verified", True))
    role_id = await _partner_owner_role_id(db)
    user = User(
        email=email,
        auth_provider="apple",
        provider_id=sub,
        role_id=role_id,
        status="active",
        email_verified_at=datetime.now(timezone.utc) if email_verified else None,
        last_login=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()
    return SignupResponse(
        access_token=create_access_token(user.id),
        email_verified=email_verified,
        user=SignupUserInfo(id=user.id, email=user.email, first_name=user.first_name, role="partner_owner"),
        partner=None,
    )


@router.post("/register", response_model=TokenResponse, status_code=201)
async def register(
    payload: RegisterRequest,
    ctx: AccessContext = Depends(get_access_context),
    db: AsyncSession = Depends(get_db),
) -> TokenResponse:
    """Admin only: create an account with a chosen scope and role. Self-service sign-up is `POST /auth/signup`."""
    require_admin(ctx)
    if payload.partner_id is not None and await db.get(Partner, payload.partner_id) is None:
        raise HTTPException(status_code=400, detail="Partner does not exist for partner_id.")
    if payload.customer_id is not None and await db.get(Customer, payload.customer_id) is None:
        raise HTTPException(status_code=400, detail="Customer does not exist for customer_id.")

    role_id = await resolve_role_id_for_signup(
        db,
        partner_id=payload.partner_id,
        customer_id=payload.customer_id,
        role_id=payload.role_id,
    )
    user = User(
        email=payload.email.lower().strip(),
        first_name=payload.first_name,
        last_name=payload.last_name,
        password_hash=hash_password(payload.password),
        partner_id=payload.partner_id,
        customer_id=payload.customer_id,
        role_id=role_id,
        auth_provider="email",
    )
    db.add(user)
    try:
        await db.flush()
    except IntegrityError as e:
        raise HTTPException(status_code=409, detail="Email already registered.") from e
    user.last_login = datetime.now(timezone.utc)
    await db.refresh(user)
    return _issue_token(user.id)


@router.post("/login", response_model=TokenResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    user = await _user_by_email(db, payload.email.lower().strip())
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if user.status != "active":
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    if user.password_hash is None:
        raise HTTPException(status_code=401, detail="This account uses sign-in with Google or Apple.")
    if not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Invalid email or password.")
    user.last_login = datetime.now(timezone.utc)
    await db.flush()
    return _issue_token(user.id)


@router.post("/oauth/google", response_model=TokenResponse)
async def oauth_google(payload: GoogleOAuthRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    if not settings.google_client_id:
        raise HTTPException(
            status_code=503,
            detail="Google OAuth is not configured (set GOOGLE_CLIENT_ID).",
        )
    try:
        info = verify_google_id_token(payload.id_token, settings.google_client_id)
    except ValueError as e:
        raise HTTPException(status_code=401, detail="Invalid Google ID token.") from e

    sub = str(info.get("sub") or "")
    email = (info.get("email") or "").lower().strip() or None
    if not sub:
        raise HTTPException(status_code=401, detail="Google token missing subject.")

    existing = await _user_by_oauth(db, "google", sub)
    if not existing and email:
        existing = await _user_by_email(db, email)
    if existing:
        if existing.status != "active":
            raise HTTPException(status_code=401, detail="Account is not active.")
        existing.last_login = datetime.now(timezone.utc)
        if email and existing.email != email:
            existing.email = email
        await db.flush()
        return _issue_token(existing.id)

    if not email:
        raise HTTPException(status_code=400, detail="Google did not return an email.")
    email_verified = bool(info.get("email_verified"))
    role_id = await _partner_owner_role_id(db)
    user = User(
        email=email,
        first_name=info.get("given_name") or None,
        last_name=info.get("family_name") or None,
        avatar_url=info.get("picture") or None,
        auth_provider="google",
        provider_id=sub,
        role_id=role_id,
        status="active",
        email_verified_at=datetime.now(timezone.utc) if email_verified else None,
        last_login=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()
    return _issue_token(user.id)


@router.post("/oauth/apple", response_model=TokenResponse)
async def oauth_apple(payload: AppleOAuthRequest, db: AsyncSession = Depends(get_db)) -> TokenResponse:
    if not settings.apple_client_id:
        raise HTTPException(
            status_code=503,
            detail="Apple OAuth is not configured (set APPLE_CLIENT_ID).",
        )
    try:
        claims = verify_apple_identity_token(payload.identity_token, settings.apple_client_id)
    except Exception as e:
        raise HTTPException(status_code=401, detail="Invalid Apple identity token.") from e

    sub = str(claims.get("sub") or "")
    email = (claims.get("email") or "").lower().strip() or None
    if not sub:
        raise HTTPException(status_code=401, detail="Apple token missing subject.")

    existing = await _user_by_oauth(db, "apple", sub)
    if not existing and email:
        existing = await _user_by_email(db, email)
    if existing:
        if existing.status != "active":
            raise HTTPException(status_code=401, detail="Account is not active.")
        existing.last_login = datetime.now(timezone.utc)
        if email and existing.email != email:
            existing.email = email
        await db.flush()
        return _issue_token(existing.id)

    if not email:
        raise HTTPException(status_code=400, detail="Apple did not include an email on this sign-in.")
    email_verified = bool(claims.get("email_verified", True))
    role_id = await _partner_owner_role_id(db)
    user = User(
        email=email,
        auth_provider="apple",
        provider_id=sub,
        role_id=role_id,
        status="active",
        email_verified_at=datetime.now(timezone.utc) if email_verified else None,
        last_login=datetime.now(timezone.utc),
    )
    db.add(user)
    await db.flush()
    return _issue_token(user.id)


@router.get("/me", response_model=UserMe)
async def auth_me(ctx: AccessContext = Depends(get_access_context), db: AsyncSession = Depends(get_db)) -> UserMe:
    return await build_user_me(db, ctx.user)
