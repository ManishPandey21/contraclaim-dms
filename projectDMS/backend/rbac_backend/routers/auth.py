"""
Secure authentication API with comprehensive security measures including rate limiting,
account lockout, and proper session management. Addresses all security vulnerabilities.
"""

from fastapi import APIRouter, Depends, HTTPException, status, Request, Response, Header
from typing import Any, Optional
import logging
from datetime import timedelta, datetime
import jwt
from pydantic import BaseModel, Field

from ..core.security import get_current_user, CurrentUser, create_access_token
from ..core.csrf import clear_csrf_cookie, create_csrf_token, set_csrf_cookie
from ..core.database import get_db
from ..core.config import settings
from ..services.authentication_service import AuthenticationService
from ..services.credential_fields import CREDENTIAL_VERSION_CLAIM
from ..services.authorization_service import AuthorizationService
from ..services.permission_service import PermissionService
from ..services.user_service import UserService
from ..models.user_models import (
    LoginRequest, LoginResponse, TokenResponse, RefreshTokenRequest, UserResponse
)
from ..utils.validation import validate_email, validate_input
from ..utils.error_handler import BaseDomainError, handle_exceptions, AuthenticationError
from ..utils.rate_limiter import RateLimiter
from ..utils.audit_logger import AuditLogger
from ..services.step_up_service import StepUpService, step_up_ttl_seconds

logger = logging.getLogger(__name__)
router = APIRouter()


def access_token_ttl_seconds() -> int:
    """Lifetime of an access token and of its session-store entry, in seconds."""
    return max(1, int(settings.AUTH_ACCESS_TOKEN_TTL_SECONDS))


def _set_auth_cookie(response: Response, token: str, max_age: int) -> None:
    response.set_cookie(
        key=settings.AUTH_COOKIE_NAME,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=bool(settings.AUTH_COOKIE_SECURE),
        samesite=str(settings.AUTH_COOKIE_SAMESITE or "lax").lower(),
        domain=settings.AUTH_COOKIE_DOMAIN,
        path="/",
    )
    set_csrf_cookie(response, max_age=max_age)


def _clear_auth_cookie(response: Response) -> None:
    response.delete_cookie(
        key=settings.AUTH_COOKIE_NAME,
        domain=settings.AUTH_COOKIE_DOMAIN,
        path="/",
    )
    # Also clear a host-only cookie set before AUTH_COOKIE_DOMAIN was configured,
    # otherwise the stale cookie keeps the user logged in after logout.
    if settings.AUTH_COOKIE_DOMAIN:
        response.delete_cookie(key=settings.AUTH_COOKIE_NAME, path="/")
    clear_csrf_cookie(response)


class StepUpRequest(BaseModel):
    password: str = Field(..., min_length=1, max_length=200)
    #: The one action the token will be good for. There is no "any action".
    action: str = Field(..., min_length=1, max_length=120)


class StepUpResponse(BaseModel):
    step_up_token: str
    token_type: str = "step_up"
    expires_in: int


class CsrfTokenResponse(BaseModel):
    csrf_token: str


class AuthController:
    """Secure authentication controller with comprehensive security measures."""

    def __init__(
        self,
        auth_service: AuthenticationService,
        user_service: UserService,
        authorization_service: AuthorizationService,
        rate_limiter: RateLimiter,
        audit_logger: AuditLogger
    ):
        self.auth_service = auth_service
        self.user_service = user_service
        self.authorization_service = authorization_service
        self.rate_limiter = rate_limiter
        self.audit_logger = audit_logger
        self.permission_service = PermissionService()

    def _extract_session_id(self, token: str) -> Optional[str]:
        """
        Pull the session_id claim out of a JWT. Returns None on any parsing/validation error.
        """
        if not token:
            return None
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
            session_id = payload.get("session_id")
            return str(session_id) if session_id else None
        except Exception as exc:
            logger.warning("Failed to extract session_id from token: %s", exc)
            return None

    async def _account_id(self, email: str) -> Optional[str]:
        """The id of the account behind an email, read without judging the rest of the record.

        Lockout must work for every account that can sign in, including one
        whose stored record the full user model would reject.
        """
        lookup = getattr(self.user_service, "get_user_by_email_secure", None) or self.user_service.get_user_by_email
        known_user = await lookup(email)
        user_id = getattr(known_user, "id", None)
        return str(user_id) if user_id else None

    async def _is_locked(self, email: str) -> bool:
        """Whether the account behind this email is locked. A lookup that fails says no."""
        try:
            user_id = await self._account_id(email)
            return bool(user_id) and await self.auth_service.is_account_locked(user_id)
        except (BaseDomainError, HTTPException):
            raise
        except Exception:
            return False

    async def verify_credentials(self, login_data: LoginRequest, client_ip: str) -> Any:
        """Check a sign-in attempt and return the user, or raise.

        Everything that decides whether these credentials may sign in: rate
        limits, the password, lockout and account status. It issues nothing, so
        every way of opening a session applies exactly the same checks.
        """
        # Rate limiting for login attempts (prevent brute force)
        await self.rate_limiter.check_ip_limit(
            client_ip,
            cost=1,
            window_seconds=settings.LOGIN_IP_RATE_LIMIT_WINDOW,
            max_requests=settings.LOGIN_IP_RATE_LIMIT_REQUESTS,
        )

        # Email-based rate limiting
        await self.rate_limiter.check_email_limit(
            login_data.email,
            cost=1,
            window_seconds=settings.LOGIN_EMAIL_RATE_LIMIT_WINDOW,
            max_requests=settings.LOGIN_EMAIL_RATE_LIMIT_REQUESTS,
        )

        # Validate input
        validated_email = validate_email(login_data.email)
        password = validate_input(login_data.password, max_length=200, required=True)

        # A locked account is refused before its password is looked at, with
        # the answer a wrong password gets. Checking first and saying "locked"
        # only for the right password would confirm a guess during the lock.
        # Attempts made meanwhile are not counted, so they cannot extend it.
        if await self._is_locked(validated_email):
            self.auth_service.spend_password_check(password)
            await self.audit_logger.log_login_failed(
                validated_email,
                "account_locked",
                client_ip=client_ip
            )
            raise AuthenticationError(
                "Invalid email or password",
                status.HTTP_401_UNAUTHORIZED
            )

        # Authenticate user with secure methods
        user = await self.auth_service.authenticate_user_secure(
            validated_email, password
        )

        # Check account status
        if not user:
            # SECURITY (H5): increment the per-account failed-attempt counter
            # on this (primary) login path. authenticate_user_secure() returns
            # None on a bad password without touching the counter, so account
            # lockout in AuthenticationService never fired for the main app
            # route. Look up the account by email and, if it exists, record the
            # failed attempt so lockout engages after the configured threshold.
            # The response stays generic to avoid user enumeration.
            try:
                known_user_id = await self._account_id(validated_email)
                if known_user_id:
                    await self.auth_service.increment_failed_attempts(known_user_id)
            except Exception:
                # Never let lockout bookkeeping break the login response.
                pass
            await self.audit_logger.log_login_failed(
                validated_email,
                "invalid_credentials",
                client_ip=client_ip
            )
            # Generic error to prevent user enumeration
            raise AuthenticationError(
                "Invalid email or password",
                status.HTTP_401_UNAUTHORIZED
            )

        # Check if account is locked
        if await self.auth_service.is_account_locked(user.id):
            await self.audit_logger.log_login_failed(
                validated_email,
                "account_locked",
                client_ip=client_ip
            )
            raise AuthenticationError(
                "Account is temporarily locked",
                status.HTTP_423_LOCKED
            )

        # Check if account is disabled
        if user.disabled:
            await self.audit_logger.log_login_failed(
                validated_email,
                "account_disabled",
                client_ip=client_ip
            )
            raise AuthenticationError(
                "Account is disabled",
                status.HTTP_401_UNAUTHORIZED
            )

        # Reset failed attempts on successful login
        await self.auth_service.reset_failed_attempts(user.id)
        return user

    async def login_user(
        self,
        login_data: LoginRequest,
        client_ip: str,
        user_agent: str
    ) -> LoginResponse:
        """Authenticate user with comprehensive security validation."""
        try:
            user = await self.verify_credentials(login_data, client_ip)

            # Create access token bound to a single session token
            access_token_ttl = access_token_ttl_seconds()
            access_token_expires = timedelta(seconds=access_token_ttl)
            session_id = await self.auth_service.create_user_session(
                user.id, client_ip, user_agent, access_token_expires
            )
            access_token = create_access_token(
                data={
                    "sub": user.email,
                    "user_id": str(user.id),
                    "session_id": session_id,
                    # The generation of the password just verified (same document).
                    CREDENTIAL_VERSION_CLAIM: user.credential_version,
                },
                expires_delta=access_token_expires
            )

            # Update last login
            await self.user_service.update_last_login(user.id)

            # Audit log successful login
            await self.audit_logger.log_login_successful(
                user.id,
                user.email,
                client_ip=client_ip,
                session_id=session_id,
            )

            # Build user response
            user_info = await self._build_user_response(user)

            return LoginResponse(
                access_token=access_token,
                token_type="bearer",
                expires_in=access_token_ttl,
                user=user_info
            )

        except (BaseDomainError, HTTPException):
            raise
        except Exception as e:
            logger.error(f"Login failed: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Authentication service temporarily unavailable"
            )

    async def refresh_token(
        self,
        current_user: CurrentUser,
        jwt_token: str
    ) -> TokenResponse:
        """Refresh access token with proper validation."""
        try:
            # Rate limiting for token refresh
            await self.rate_limiter.check_user_limit(current_user.id, cost=2)

            session_id = self._extract_session_id(jwt_token)
            if not session_id:
                await self.audit_logger.log_token_refresh_failed(
                    current_user.id, "session_missing"
                )
                raise AuthenticationError(
                    "Session has expired",
                    status.HTTP_401_UNAUTHORIZED
                )

            # Validate current user is still active
            user = await self.user_service.get_user_by_id(current_user.id)
            if not user or user.disabled:
                await self.audit_logger.log_token_refresh_failed(
                    current_user.id, "user_inactive"
                )
                raise AuthenticationError(
                    "User account is no longer active",
                    status.HTTP_401_UNAUTHORIZED
                )

            # Validate session is still active
            if not await self.auth_service.is_session_active(session_id):
                await self.audit_logger.log_token_refresh_failed(
                    current_user.id, "session_expired"
                )
                raise AuthenticationError(
                    "Session has expired",
                    status.HTTP_401_UNAUTHORIZED
                )

            # Never mint from a stale principal: the credential generation this
            # request authenticated under must still be the user's current one.
            if getattr(user, "credential_version", 0) != current_user.credential_version:
                await self.audit_logger.log_token_refresh_failed(
                    current_user.id, "credential_changed"
                )
                raise AuthenticationError(
                    "Session has expired",
                    status.HTTP_401_UNAUTHORIZED
                )

            # Create new access token
            access_token_ttl = access_token_ttl_seconds()
            access_token_expires = timedelta(seconds=access_token_ttl)
            access_token = create_access_token(
                data={
                    "sub": user.email,
                    "user_id": str(user.id),
                    "session_id": session_id,
                    CREDENTIAL_VERSION_CLAIM: current_user.credential_version,
                },
                expires_delta=access_token_expires
            )

            # Extend session
            await self.auth_service.extend_session(session_id, access_token_expires)

            # Audit log. The token is issued and the session extended, so from
            # here on nothing may turn this request into a failure: a 500 would
            # deny the client a token the server has in fact granted, and leave
            # the two disagreeing about the session (F-A8M-6).
            await self._audit_token_refreshed(current_user.id, session_id)

            return TokenResponse(
                access_token=access_token,
                token_type="bearer",
                expires_in=access_token_ttl
            )

        except (BaseDomainError, HTTPException):
            raise
        except Exception as e:
            logger.error(f"Token refresh failed: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Token refresh service temporarily unavailable"
            )

    async def _audit_token_refreshed(self, user_id: str, session_id: str) -> bool:
        """Record a completed refresh, without being able to undo it.

        ``AuditLogger._write_record`` already treats a persistence failure as
        operational rather than fatal — it warns and returns ``False``. This
        applies the same rule one level up, to the call itself, because the
        caller has already mutated state: after ``extend_session`` there is no
        honest failure left to report. The failure is made loud in the log
        rather than silent, and the request still answers with the token it
        genuinely issued.
        """
        try:
            return await self.audit_logger.log_token_refreshed(user_id, session_id)
        except Exception:
            logger.exception(
                "Token refresh audit failed AFTER the session was extended "
                "(user=%s, session=%s); the refresh itself succeeded",
                user_id,
                session_id,
            )
            return False

    async def logout_user(
        self,
        current_user: CurrentUser,
        jwt_token: str
    ) -> dict:
        """Logout user and invalidate session."""
        try:
            session_id = self._extract_session_id(jwt_token)
            # Invalidate session
            if session_id:
                await self.auth_service.invalidate_session(session_id)

            # Audit log
            await self.audit_logger.log_user_logged_out(
                current_user.id, current_user.email
            )

            return {"message": "Logged out successfully"}

        except (BaseDomainError, HTTPException):
            raise
        except Exception as e:
            logger.error(f"Logout failed: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Logout service temporarily unavailable"
            )

    async def get_current_user_info(self, current_user: CurrentUser) -> dict:
        """Get current user information with validation."""
        try:
            if current_user.disabled:
                raise AuthenticationError(
                    "User account is no longer active",
                    status.HTTP_401_UNAUTHORIZED
                )

            user = await self.user_service.get_user_by_id(str(current_user.id))
            if not user:
                raise AuthenticationError(
                    "User account is no longer active",
                    status.HTTP_401_UNAUTHORIZED
                )

            return await self._build_user_response(user)

        except (BaseDomainError, HTTPException):
            raise
        except Exception as e:
            logger.error(f"Get user info failed: {str(e)}")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="User service temporarily unavailable"
            )

    async def _build_user_response(self, user: any) -> dict:
        """
        Build a response payload compatible with models.user.UserResponse.
        Mirrors logic used in users.py for consistency.
        """
        # Resolve names
        org_name = None
        if getattr(user, "organization_id", None):
            try:
                org_name = await self.user_service.get_organization_name(user.organization_id)
            except Exception:
                org_name = None

        project_names: list[str] = []
        if getattr(user, "projects", None):
            try:
                project_names = await self.user_service.get_project_names(user.projects)
            except Exception:
                project_names = []

        # Custom roles are stored on the user by id; the client needs their
        # names to show a role instead of the raw id.
        role_names: dict[str, str] = {}
        if getattr(user, "roles", None):
            try:
                role_names = await self.user_service.get_role_names(
                    [str(role) for role in user.roles]
                )
            except Exception:
                role_names = {}

        # Derive required fields with safe defaults
        first_name = getattr(user, "first_name", None) or getattr(user, "username", "") or "user"
        last_name = getattr(user, "last_name", None) or "-"
        organizations = getattr(user, "organizations", []) or []
        permissions = getattr(user, "permissions", []) or []
        effective_permissions = await self.permission_service.get_effective_permission_names(
            str(getattr(user, "id", ""))
        )
        if effective_permissions:
            permissions = effective_permissions
        is_active = not bool(getattr(user, "disabled", False))
        is_verified = bool(getattr(user, "is_verified", False))
        preferences = getattr(user, "preferences", None) or {
            "emailNotifications": True,
            "sharingAlerts": True,
        }
        created_at = getattr(user, "created_at", None) or datetime.utcnow()
        last_login = getattr(user, "last_login", None)

        return {
            "id": str(getattr(user, "id", "")),
            "username": getattr(user, "username", "") or getattr(user, "email", ""),
            "email": getattr(user, "email", ""),
            "first_name": first_name,
            "last_name": last_name,
            "roles": getattr(user, "roles", []) or [],
            "organization_id": str(getattr(user, "organization_id", "")) if getattr(user, "organization_id", None) else None,
            "organizations": [str(o) for o in organizations],
            "projects": [str(pid) for pid in (getattr(user, "projects", []) or [])],
            "permissions": [str(p) for p in permissions],
            "account_type": getattr(user, "account_type", "client_user") or "client_user",
            "is_active": is_active,
            "is_verified": is_verified,
            "preferences": preferences,
            "created_at": created_at,
            "last_login": last_login,
            "organization_name": org_name,
            "project_names": project_names,
            "role_names": role_names,
        }


# Dependency injection
async def get_auth_controller(db = Depends(get_db)) -> AuthController:
    """Factory function for auth controller."""
    auth_service = AuthenticationService()
    user_service = UserService(db)
    authorization_service = AuthorizationService()
    rate_limiter = RateLimiter(scope="auth")
    audit_logger = AuditLogger()

    return AuthController(
        auth_service, user_service, authorization_service,
        rate_limiter, audit_logger
    )


def _earlier_scheme_only() -> None:
    """Refuse the single-token routes once renewable sessions have replaced them.

    A token they issued would authenticate nothing (``core/security.py`` reads
    only the renewable session's cookie then), so answering as if sign-in had
    worked would be a lie the browser discovers one request later.
    """
    if settings.AUTH_REFRESH_SESSIONS_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_410_GONE,
            detail="This sign-in route has been replaced. Reload the application and sign in again",
        )


# API Endpoints
@router.post("/login", response_model=LoginResponse, dependencies=[Depends(_earlier_scheme_only)])
@handle_exceptions
async def login(
    login_data: LoginRequest,
    request: Request,
    response: Response,
    controller: AuthController = Depends(get_auth_controller)
):
    """Login user with comprehensive security validation."""
    client_ip = request.client.host
    user_agent = request.headers.get("user-agent", "unknown")

    login_response = await controller.login_user(login_data, client_ip, user_agent)
    _set_auth_cookie(response, login_response.access_token, login_response.expires_in)
    return login_response


@router.post("/refresh", response_model=TokenResponse, dependencies=[Depends(_earlier_scheme_only)])
@handle_exceptions
async def refresh_token(
    request: Request,
    response: Response,
    authorization: str = Header(default=""),
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user)
):
    """Refresh access token with proper validation."""
    token = authorization.replace("Bearer ", "").strip()
    if not token:
        token = request.cookies.get(settings.AUTH_COOKIE_NAME, "")
    token_response = await controller.refresh_token(current_user, token)
    _set_auth_cookie(response, token_response.access_token, token_response.expires_in)
    return token_response


@router.post("/logout")
@handle_exceptions
async def logout(
    request: Request,
    response: Response,
    authorization: str = Header(default=""),
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Logout user and invalidate session."""
    if settings.AUTH_REFRESH_SESSIONS_ENABLED:
        # A page loaded before the switch still calls this route. It must end
        # the session it is actually signed in with, not report a sign-out
        # that left that session alive.
        from ..core.session_cookies import clear_session_cookies
        from ..core.session_tokens import session_service

        session_id = getattr(request.state, "auth_session_id", None)
        if session_id:
            await session_service(db).revoke(session_id, "logout", revoked_by=current_user.id)
        await controller.audit_logger.log_user_logged_out(current_user.id, current_user.email)
        clear_session_cookies(response, legacy_name=settings.AUTH_COOKIE_NAME)
        return {"message": "Logged out successfully"}
    token = authorization.replace("Bearer ", "").strip()
    if not token:
        token = request.cookies.get(settings.AUTH_COOKIE_NAME, "")
    result = await controller.logout_user(current_user, token)
    _clear_auth_cookie(response)
    return result


@router.get("/csrf-token", response_model=CsrfTokenResponse)
async def get_csrf_token(request: Request, response: Response):
    """Issue a signed CSRF token cookie for browser clients."""
    if settings.AUTH_REFRESH_SESSIONS_ENABLED:
        # With renewable sessions a CSRF token belongs to a session. A browser
        # that holds one gets that session's token; one that does not has
        # nothing a token could protect yet.
        from ..core.csrf import session_id_from_cookies, set_session_csrf_cookie

        session_id = session_id_from_cookies(request.cookies, "/api/csrf-token")
        if session_id:
            max_age = int(settings.AUTH_SESSION_ABSOLUTE_SECONDS)
            return CsrfTokenResponse(csrf_token=set_session_csrf_cookie(response, session_id, max_age))
        return CsrfTokenResponse(csrf_token="")
    token = create_csrf_token()
    set_csrf_cookie(response, token=token)
    return CsrfTokenResponse(csrf_token=token)


@router.get("/me", response_model=UserResponse)
@handle_exceptions
async def get_current_user_info(
    controller: AuthController = Depends(get_auth_controller),
    current_user: CurrentUser = Depends(get_current_user)
):
    """Get current user information."""
    return await controller.get_current_user_info(current_user)


@router.post("/step-up", response_model=StepUpResponse)
@handle_exceptions
async def issue_step_up_token(
    payload: StepUpRequest,
    request: Request,
    db=Depends(get_db),
    current_user: CurrentUser = Depends(get_current_user),
):
    """Verify password and return a short-lived token for dangerous actions."""
    token = await StepUpService(db).issue_after_password(
        current_user=current_user,
        password=payload.password,
        action=payload.action,
        session_id=getattr(request.state, "auth_session_id", None),
    )
    return StepUpResponse(step_up_token=token, expires_in=step_up_ttl_seconds())
