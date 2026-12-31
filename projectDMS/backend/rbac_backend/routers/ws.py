import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect

from ..core.config import settings
from ..core.database import get_db
from ..core.security import principal_from_access_token, principal_from_session_access_token
from ..core.csrf import origin_is_trusted
from ..core.session_cookies import access_cookie_name
from ..dependencies import get_notification_service
from ..utils.notification_service import NotificationService

router = APIRouter(prefix="/ws", tags=["websockets"])
logger = logging.getLogger(__name__)

#: 4401: not authenticated. 1013 ("try again later"): the session or role store
#: is unavailable, the WebSocket counterpart of the HTTP path's 503.
UNAUTHENTICATED_CLOSE = 4401
TRY_AGAIN_LATER_CLOSE = 1013
POLICY_VIOLATION_CLOSE = 1008


@router.websocket("/notifications")
async def websocket_notifications(
    websocket: WebSocket,
    notification_service: NotificationService = Depends(get_notification_service),
    db=Depends(get_db),
):
    """WebSocket endpoint for real-time notifications.

    Authentication strategy:
      * The HttpOnly auth cookie set by the API login flow, and nothing else
      * Development only: user_id query parameter when ALLOW_DEV_HEADERS=True

    A ``token`` query parameter is refused outright, valid or not, and even
    beside a valid cookie: a URL is written to access logs and kept in browser
    history, so a credential must never travel in one. Refusing the handshake
    (rather than ignoring the parameter) keeps a client that still sends one
    from working by accident.

    A token opens the socket exactly when it would authenticate an HTTP request:
    ``principal_from_access_token`` is the check ``get_current_user`` runs (token
    type, revocation floor, session liveness, existing account). A disabled
    account is refused as ``get_current_active_user`` refuses it. The connection
    is keyed by the resolved principal's id, never by an unchecked token claim.
    """
    if "token" in websocket.query_params:
        logger.warning("WebSocket refused: a credential was sent in the URL")
        await websocket.close(code=UNAUTHENTICATED_CLOSE)
        return

    # A page on another site can open a socket to this one; the browser says
    # which page is asking. A client that states no origin is not a browser
    # page and holds no cookie of ours.
    origin = websocket.headers.get("origin")
    if origin and not origin_is_trusted(
        origin,
        host=websocket.headers.get("host", ""),
        scheme="https" if websocket.url.scheme == "wss" else "http",
    ):
        logger.warning("WebSocket refused: opened from another origin")
        await websocket.close(code=POLICY_VIOLATION_CLOSE)
        return

    renewable = bool(settings.AUTH_REFRESH_SESSIONS_ENABLED)
    token = websocket.cookies.get(access_cookie_name() if renewable else settings.AUTH_COOKIE_NAME)
    user_id: Optional[str] = None

    if token:
        try:
            if renewable:
                authenticated = await principal_from_session_access_token(token, db)
                principal = authenticated[0] if authenticated else None
            else:
                principal = await principal_from_access_token(token, db)
        except HTTPException as exc:
            logger.error("WebSocket auth unavailable: %s", exc.detail)
            await websocket.close(code=TRY_AGAIN_LATER_CLOSE)
            return
        if principal is not None and principal.id and not principal.disabled:
            user_id = str(principal.id)
        else:
            logger.warning("WebSocket auth failed: token does not authenticate an active account")
    if not user_id and settings.ALLOW_DEV_HEADERS:
        user_id = websocket.query_params.get("user_id")

    if not user_id:
        await websocket.close(code=UNAUTHENTICATED_CLOSE)
        return

    await notification_service.manager.connect(websocket, user_id)
    try:
        while True:
            message = await websocket.receive_text()
            if message == "ping":
                await websocket.send_text("pong")
    except WebSocketDisconnect:
        await notification_service.manager.disconnect(user_id, websocket)
    except Exception as exc:  # noqa: BLE001
        logger.error("WebSocket error for %s: %s", user_id, exc)
        await notification_service.manager.disconnect(user_id, websocket)
        await websocket.close(code=1011)
