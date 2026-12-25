import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile, File, status

from ..core.database import get_db
from ..core.security import get_current_user, CurrentUser
from ..schemas.profile import ProfileRead, ProfileUpdate, ChangePassword
from ..core.config import settings
from ..services.authentication_service import AuthenticationService, SessionRevocationUnavailableError
from ..services import security_email_service
from ..services.user_service import CredentialChangedConcurrentlyError, UserService
from ..services.upload_streaming import read_upload_within_limit
from ..utils.file_validation import sniff_mime_from_bytes
from ..utils.error_handler import BaseDomainError
from ..utils.validation import validate_password_strength

logger = logging.getLogger(__name__)
router = APIRouter(tags=["profiles"])

ALLOWED_IMAGE_MIME_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_PROFILE_PHOTO_SIZE_BYTES = 5 * 1024 * 1024


@router.get("/profiles/health")
async def profiles_health():
    return {"status": "ok"}


@router.get("/profiles/me", response_model=ProfileRead)
async def read_my_profile(
    current_user: CurrentUser = Depends(get_current_user),
    db = Depends(get_db),
):
    """Return the authenticated user's profile details."""
    user_service = UserService(db)
    user = await user_service.get_user_by_id(current_user.id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    return ProfileRead(
        id=user.id,
        first_name=getattr(user, "first_name", None),
        last_name=getattr(user, "last_name", None),
        email=getattr(user, "email", current_user.email),
        job_title=getattr(user, "job_title", None),
        profile_photo_url=getattr(user, "profile_photo_url", None),
    )


@router.put("/profiles/me", response_model=ProfileRead)
async def update_my_profile(
    payload: ProfileUpdate,
    current_user: CurrentUser = Depends(get_current_user),
    db = Depends(get_db),
):
    """
    Update the authenticated user's profile details.
    Supports partial updates of: first_name, last_name, email, job_title.
    """
    user_service = UserService(db)
    # Ensure user exists
    user = await user_service.get_user_by_id(current_user.id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Build $set with provided fields only
    update_fields = {}
    if payload.first_name is not None:
        update_fields["first_name"] = payload.first_name
    if payload.last_name is not None:
        update_fields["last_name"] = payload.last_name
    if payload.email is not None:
        # Check email uniqueness (exclude self)
        try:
            from bson import ObjectId
            oid = ObjectId(str(current_user.id))
        except Exception:
            oid = str(current_user.id)
        existing = await db.users.find_one({"email": payload.email, "_id": {"$ne": oid}})
        if existing:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already in use")
        update_fields["email"] = payload.email
    if payload.job_title is not None:
        # job_title is tolerated even if not part of strict User model; the service returns a light object
        update_fields["job_title"] = payload.job_title
    if payload.profile_photo_url is not None:
        update_fields["profile_photo_url"] = payload.profile_photo_url

    if not update_fields:
        # Nothing to update; return current profile
        return ProfileRead(
            id=user.id,
            first_name=getattr(user, "first_name", None),
            last_name=getattr(user, "last_name", None),
            email=getattr(user, "email", current_user.email),
            job_title=getattr(user, "job_title", None),
            profile_photo_url=getattr(user, "profile_photo_url", None),
        )

    # Apply update
    try:
        from bson import ObjectId
        oid = ObjectId(str(current_user.id))
    except Exception:
        oid = str(current_user.id)

    result = await db.users.update_one({"_id": oid}, {"$set": update_fields})
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    # Return updated profile
    updated = await user_service.get_user_by_id(current_user.id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found after update")

    return ProfileRead(
        id=updated.id,
        first_name=getattr(updated, "first_name", None),
        last_name=getattr(updated, "last_name", None),
        email=getattr(updated, "email", current_user.email),
        job_title=getattr(updated, "job_title", None),
        profile_photo_url=getattr(updated, "profile_photo_url", None),
    )


@router.post("/profiles/photo", response_model=ProfileRead)
async def upload_profile_photo(
    file: UploadFile = File(...),
    current_user: CurrentUser = Depends(get_current_user),
    db=Depends(get_db),
):
    """Upload/update authenticated user's profile photo."""
    if file.content_type not in ALLOWED_IMAGE_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only image files are allowed (jpeg, png, webp, gif).",
        )

    # Capped while reading. The 5 MB rule below used to run *after* the whole
    # body was resident, so it bounded what was stored and not what was held.
    content = await read_upload_within_limit(file, MAX_PROFILE_PHOTO_SIZE_BYTES)
    if not content:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded image is empty.",
        )

    if len(content) > MAX_PROFILE_PHOTO_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Profile photo must be 5MB or less.",
        )

    # The check above the read is on the client's DECLARED `Content-Type`, which
    # is a claim and not a measurement - the same trust this repository refuses
    # to place in a file extension. This one is sniffed from the bytes, and it
    # is also the type that goes into the stored data URL, so the record cannot
    # assert a type the content does not have.
    sniffed = sniff_mime_from_bytes(content, file.filename)
    if sniffed not in ALLOWED_IMAGE_MIME_TYPES:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Only image files are allowed (jpeg, png, webp, gif).",
        )

    import base64

    data_url = f"data:{sniffed};base64,{base64.b64encode(content).decode('utf-8')}"
    if len(data_url.encode("utf-8")) > 7 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Encoded profile photo is too large.",
        )

    user_service = UserService(db)
    user = await user_service.get_user_by_id(current_user.id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    try:
        from bson import ObjectId
        oid = ObjectId(str(current_user.id))
    except Exception:
        oid = str(current_user.id)

    result = await db.users.update_one(
        {"_id": oid},
        {"$set": {"profile_photo_url": data_url}},
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

    updated = await user_service.get_user_by_id(current_user.id)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found after update")

    return ProfileRead(
        id=updated.id,
        first_name=getattr(updated, "first_name", None),
        last_name=getattr(updated, "last_name", None),
        email=getattr(updated, "email", current_user.email),
        job_title=getattr(updated, "job_title", None),
        profile_photo_url=getattr(updated, "profile_photo_url", None),
    )


async def _keep_this_session_only(request: Request, response: Response, db, user_id: str) -> bool:
    """After the person's own password change: this browser stays signed in, every other one is out.

    Only under renewable sessions, and only for the session that made the
    request, which has just proved the old password. Anything going wrong
    leaves the safe outcome the change already produced: every session,
    this one included, is stale and the person signs in again.
    """
    if not settings.AUTH_REFRESH_SESSIONS_ENABLED:
        return False
    session_id = getattr(getattr(request, "state", None), "auth_session_id", None)
    if not session_id or response is None:
        return False
    try:
        from ..core.security import _user_by_id
        from ..core.session_cookies import access_cookie_name
        from ..core.session_tokens import access_ttl_seconds, issue_access_token, session_service
        from ..services.credential_fields import credential_version

        store = session_service(db)
        await store.revoke_user_sessions(
            str(user_id), "password_changed", revoked_by=str(user_id), keep_session_id=session_id
        )
        generation = credential_version(await _user_by_id(db, str(user_id)))
        record = await store.adopt_credential_version(session_id, generation)
        if record is None:
            return False
        response.set_cookie(
            key=access_cookie_name(),
            value=issue_access_token(user_id=str(user_id), session_id=session_id, credential_version=generation),
            max_age=access_ttl_seconds(),
            path="/",
            httponly=True,
            secure=bool(settings.AUTH_COOKIE_SECURE),
            samesite="lax",
        )
        return True
    except Exception as exc:
        logger.error(f"Password changed for user {user_id}; could not keep the current session: {exc}")
        return False


@router.post("/profiles/change-password")
async def change_my_password(
    payload: ChangePassword,
    current_user: CurrentUser = Depends(get_current_user),
    db = Depends(get_db),
    request: Request = None,
    response: Response = None,
):
    """Change password for the authenticated user."""
    # Same policy as the admin reset (routers/users.py::_validate_user_update).
    policy = validate_password_strength(payload.new_password)
    if not policy.is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Password requirements not met: {policy.error}",
        )
    user_service = UserService(db)
    try:
        # One atomic write replaces the hash and advances the credential
        # generation (routers/users.py::update_user does the same), so every
        # token minted under the old password - this session's included - is
        # stale from that moment. The client signs the user out.
        success = await user_service.change_password(
            user_id=current_user.id,
            old_password=payload.current_password,
            new_password=payload.new_password,
        )
        if not success:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Password change failed")
        try:
            await AuthenticationService().revoke_all_sessions(current_user.id)
        except SessionRevocationUnavailableError as exc:
            # Defence in depth only: recorded, never reported as a failed change.
            logger.error(
                f"Password change for user {current_user.id} applied; session-store cleanup failed "
                f"(old tokens are already stale by credential generation): {exc}"
            )
        kept = await _keep_this_session_only(request, response, db, current_user.id)
        security_email_service.notify(db, current_user.id, security_email_service.PASSWORD_CHANGED)
        # The body is unchanged unless this browser was kept signed in, which
        # only renewable sessions can do; the client signs out otherwise.
        if kept:
            return {"message": "Password changed successfully", "signed_in": True}
        return {"message": "Password changed successfully"}
    except CredentialChangedConcurrentlyError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Your password was changed by another request, so this change was not applied. Sign in again.",
        )
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(ve))
    except (BaseDomainError, HTTPException):
        raise
    except Exception:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Internal error changing password")
