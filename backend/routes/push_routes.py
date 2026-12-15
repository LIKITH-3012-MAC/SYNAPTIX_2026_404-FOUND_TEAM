"""
RESOLVIT - Push Notification API Endpoints
Handles VAPID key retrieval, client subscriptions, test pushes,
and enterprise broadcast dispatching for administrators and authorities.
"""

from typing import Optional, Dict, Any, List, Literal
from urllib.parse import urlparse
from fastapi import APIRouter, HTTPException, Depends, Request, Request
from pydantic import BaseModel, Field

from database import get_db
from auth import get_current_user
from core.security import limiter
from services.push_service import (
    get_vapid_public_key,
    send_single_push,
    broadcast_push_notification
)

router = APIRouter()

# ----------------------------------------------------
# Pydantic Schemas
# ----------------------------------------------------
class PushKeysSchema(BaseModel):
    p256dh: str = Field(..., min_length=20, max_length=200)
    auth: str = Field(..., min_length=8, max_length=200)

class SubscribePayload(BaseModel):
    endpoint: str = Field(..., min_length=20, max_length=2048)
    keys: PushKeysSchema
    user_role: Optional[str] = "citizen"
    device_type: Optional[str] = "unknown"

class UnsubscribePayload(BaseModel):
    endpoint: str = Field(..., min_length=20, max_length=2048)

class BroadcastPayload(BaseModel):
    title: str = Field(..., min_length=1, max_length=120, example="Critical Alert: Road Maintenance Scheduled")
    body: str = Field(..., min_length=1, max_length=2000, example="Crews will be active in Ward 4 tomorrow morning.")
    icon: Optional[str] = "/icons/icon-192x192.png"
    badge: Optional[str] = "/icons/badge-72x72.png"
    image: Optional[str] = None
    url: Optional[str] = Field("/", max_length=512)
    category: Optional[str] = "announcement"
    priority: Optional[str] = "normal"
    silent: Optional[bool] = False
    actions: Optional[List[Dict[str, str]]] = None
    target_type: Literal["all", "role", "user"] = "all"
    target_filter: Optional[str] = Field(None, max_length=2048)  # e.g., 'citizen', 'authority', 'admin', 'ngo'

class TestPushPayload(BaseModel):
    endpoint: Optional[str] = None


# ----------------------------------------------------
# 1. Public VAPID Key Endpoint
# ----------------------------------------------------
@router.get("/vapid-public-key")
def vapid_public_key():
    """Returns the VAPID public key string for WebPush subscription registration."""
    try:
        key = get_vapid_public_key()
    except RuntimeError:
        raise HTTPException(status_code=503, detail="Push notifications are not configured.")
    return {
        "success": True,
        "public_key": key
    }


# ----------------------------------------------------
# 2. Subscribe Endpoint
# ----------------------------------------------------
@router.post("/subscribe")
@limiter.limit("10/hour")
def subscribe_device(
    request: Request,
    payload: SubscribePayload,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """Register a WebPush endpoint owned by the authenticated account."""
    parsed = urlparse(payload.endpoint)
    allowed_hosts = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com", "wns.windows.com", "notify.windows.com")
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not hostname or not any(hostname == host or hostname.endswith("." + host) for host in allowed_hosts):
        raise HTTPException(status_code=400, detail="Push endpoint host is not an approved browser push service.")
    user_id = current_user["sub"]
    # Never trust a client-supplied role for notification targeting.
    user_role = current_user.get("role", "citizen")

    try:
        with get_db() as cursor:
            cursor.execute(
                """
                INSERT INTO push_subscriptions 
                (user_id, endpoint, p256dh, auth, user_role, device_type, is_active, updated_at)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE, NOW())
                ON CONFLICT (endpoint) 
                DO UPDATE SET 
                    user_id = EXCLUDED.user_id,
                    p256dh = EXCLUDED.p256dh,
                    auth = EXCLUDED.auth,
                    user_role = EXCLUDED.user_role,
                    device_type = EXCLUDED.device_type,
                    is_active = TRUE,
                    updated_at = NOW()
                WHERE push_subscriptions.user_id = EXCLUDED.user_id;
                """,
                (user_id, payload.endpoint, payload.keys.p256dh, payload.keys.auth, user_role, payload.device_type)
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=409, detail="Push endpoint is already registered to another account.")
        return {
            "success": True,
            "message": "Push subscription registered successfully",
            "endpoint_preview": payload.endpoint[:40] + "..."
        }
    except HTTPException:

        raise

    except Exception:

        raise HTTPException(status_code=500, detail="Unable to save push subscription.")


# ----------------------------------------------------
# 3. Unsubscribe Endpoint
# ----------------------------------------------------
@router.post("/unsubscribe")
@limiter.limit("20/hour")
def unsubscribe_device(request: Request, payload: UnsubscribePayload, current_user: Dict[str, Any] = Depends(get_current_user)):
    """Deactivates only a subscription owned by the authenticated user."""
    try:
        with get_db() as cursor:
            cursor.execute(
                "UPDATE push_subscriptions SET is_active = FALSE, updated_at = NOW() WHERE endpoint = %s AND user_id = %s;",
                (payload.endpoint, current_user["sub"])
            )
            if cursor.rowcount == 0:
                raise HTTPException(status_code=404, detail="Owned active subscription not found.")
        return {
            "success": True,
            "message": "Push subscription deactivated successfully"
        }
    except HTTPException:

        raise

    except Exception:

        raise HTTPException(status_code=500, detail="Unable to update push subscription.")


# ----------------------------------------------------
# 4. Status Check Endpoint
# ----------------------------------------------------
@router.get("/status")
def push_status(current_user: Dict[str, Any] = Depends(get_current_user)):
    """Returns system subscription statistics."""
    try:
        with get_db() as cursor:
            cursor.execute(
                "SELECT COUNT(*) as u_count FROM push_subscriptions WHERE user_id = %s AND is_active = TRUE;",
                (current_user["sub"],)
            )
            u_row = cursor.fetchone()
            user_active = u_row["u_count"] if u_row else 0

        return {
            "success": True,
            "user_active_subscriptions": user_active,
            "vapid_ready": True
        }
    except HTTPException:

        raise

    except Exception:

        raise HTTPException(status_code=500, detail="Push service unavailable.")


# ----------------------------------------------------
# 5. Send Test Notification Endpoint
# ----------------------------------------------------
@router.post("/send-test")
@limiter.limit("5/hour")
def send_test_push(
    request: Request,
    payload: TestPushPayload,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """Sends a test notification only to the authenticated user's own endpoint."""
    endpoint = payload.endpoint
    sub_data = None

    try:
        with get_db() as cursor:
            if endpoint:
                cursor.execute(
                    "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE endpoint = %s AND user_id = %s AND is_active = TRUE LIMIT 1;",
                    (endpoint, current_user["sub"])
                )
            else:
                cursor.execute(
                    "SELECT endpoint, p256dh, auth FROM push_subscriptions WHERE user_id = %s AND is_active = TRUE ORDER BY updated_at DESC LIMIT 1;",
                    (current_user["sub"],)
                )
            sub_data = cursor.fetchone()
    except HTTPException:

        raise

    except Exception:

        raise HTTPException(status_code=500, detail="Push service unavailable.")

    if not sub_data:
        raise HTTPException(status_code=404, detail="No active push subscription found to deliver test notification.")

    test_payload = {
        "title": "⚡ RESOLVIT Test Notification",
        "body": "Your WebPush notification service is active and operating perfectly!",
        "icon": "/icons/icon-192x192.png",
        "badge": "/icons/badge-72x72.png",
        "category": "test",
        "priority": "high",
        "data": {
            "url": "/dashboard.html",
            "timestamp": 123456789
        },
        "actions": [
            {"action": "open", "title": "View Dashboard"},
            {"action": "dismiss", "title": "Dismiss"}
        ]
    }

    diag = send_single_push(dict(sub_data), test_payload)

    return {
        "success": diag.get("success", False),
        "message": "Test push notification dispatched successfully!" if diag.get("success") else f"Failed to deliver push notification: {diag.get('message')}",
        "diagnostics": diag
    }


# ----------------------------------------------------
# 6. Admin Broadcast Endpoint
# ----------------------------------------------------
@router.post("/broadcast")
@limiter.limit("10/hour")
def broadcast_push(
    request: Request,
    payload: BroadcastPayload,
    current_user: Dict[str, Any] = Depends(get_current_user)
):
    """
    Broadcasts real operating system notifications to a validated target audience.
    Restricted to administrators.
    """
    role = current_user.get("role", "").lower()
    if payload.url and (not payload.url.startswith("/") or payload.url.startswith("//")):
        raise HTTPException(status_code=400, detail="Broadcast links must be relative application paths.")
    if payload.target_type in ("role", "user") and not payload.target_filter:
        raise HTTPException(status_code=422, detail="A target filter is required for role or user broadcasts.")
    if role != "admin":
        raise HTTPException(status_code=403, detail="Unauthorized. Only administrators and authorities can broadcast push notifications.")

    res = broadcast_push_notification(
        title=payload.title,
        body=payload.body,
        icon=payload.icon,
        badge=payload.badge,
        image=payload.image,
        url=payload.url,
        category=payload.category or "announcement",
        priority=payload.priority or "normal",
        silent=payload.silent or False,
        actions=payload.actions,
        target_type=payload.target_type or "all",
        target_filter=payload.target_filter,
        sender_user_id=current_user.get("sub")
    )

    return res
