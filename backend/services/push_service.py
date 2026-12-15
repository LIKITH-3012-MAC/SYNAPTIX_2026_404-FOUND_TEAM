"""
RESOLVIT - Enterprise Web Push Notification Service (Production-Ready)
Implements RFC 8292 VAPID Web Push protocol, subscription management,
payload formatting, detailed diagnostic logging, and stale token auto-pruning.
"""

import os
import json
import logging
import base64
import hashlib
import tempfile
from urllib.parse import urlparse
from typing import Dict, Any, List, Optional
from datetime import datetime, timezone

from database import get_db

logger = logging.getLogger(__name__)

# Try importing pywebpush & py_vapid
try:
    from pywebpush import webpush, WebPushException
    from py_vapid import Vapid
    from cryptography.hazmat.primitives import serialization
    PYWEBPUSH_AVAILABLE = True
except ImportError:
    PYWEBPUSH_AVAILABLE = False
    logger.warning("[PUSH] pywebpush or py-vapid not installed. Web push fallback enabled.")

# ----------------------------------------------------
# 1. VAPID Keypair Management
# ----------------------------------------------------
_claims_contact = os.getenv("VAPID_CLAIMS_SUB") or os.getenv("VAPID_CLAIMS_EMAIL") or "admin@resolvit-ai.online"
VAPID_CLAIMS_SUB = _claims_contact if _claims_contact.startswith("mailto:") else f"mailto:{_claims_contact}"

_vapid_keys_cache = None


def get_vapid_key_filepath() -> str:
    """Returns absolute path to the local vapid_private.pem key file."""
    return os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "vapid_private.pem"))


def get_or_create_vapid_keys() -> Dict[str, Any]:
    """Load a stable configured VAPID keypair; never use fake production keys."""
    global _vapid_keys_cache
    if _vapid_keys_cache:
        return _vapid_keys_cache
    if not PYWEBPUSH_AVAILABLE:
        raise RuntimeError("WebPush dependencies are not installed.")

    key_file = get_vapid_key_filepath()
    private_pem = os.getenv("VAPID_PRIVATE_KEY", "").replace("\\n", "\n").strip()

    if private_pem:
        try:
            private_key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
            public_bytes = private_key.public_key().public_bytes(
                encoding=serialization.Encoding.X962,
                format=serialization.PublicFormat.UncompressedPoint
            )
            public_key_b64 = base64.urlsafe_b64encode(public_bytes).rstrip(b"=").decode("ascii")
            configured_public = os.getenv("VAPID_PUBLIC_KEY", "").strip()
            if configured_public and configured_public != public_key_b64:
                raise ValueError("VAPID_PUBLIC_KEY does not match VAPID_PRIVATE_KEY.")
            digest = hashlib.sha256(private_pem.encode("utf-8")).hexdigest()[:16]
            key_file = os.path.join(tempfile.gettempdir(), f"resolvit-vapid-{digest}.pem")
            with open(key_file, "w", encoding="utf-8") as key_handle:
                key_handle.write(private_pem + "\n")
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
            _vapid_keys_cache = {
                "public_key": public_key_b64,
                "private_key_file": key_file,
                "vapid_claims_sub": VAPID_CLAIMS_SUB,
            }
            return _vapid_keys_cache
        except Exception as exc:
            raise RuntimeError("Configured VAPID_PRIVATE_KEY is invalid.") from exc

    if os.getenv("RENDER") or os.getenv("RENDER_EXTERNAL_URL"):
        raise RuntimeError("VAPID_PRIVATE_KEY must be configured as a persistent Render secret.")

    # Local development only: persist a generated keypair in the local backend directory.
    try:
        if os.path.exists(key_file):
            vapid = Vapid.from_file(key_file)
        else:
            vapid = Vapid()
            vapid.generate_keys()
            vapid.save_key(key_file)
        raw_public = vapid.public_key.public_bytes(
            encoding=serialization.Encoding.X962,
            format=serialization.PublicFormat.UncompressedPoint
        )
        public_key_b64 = base64.urlsafe_b64encode(raw_public).rstrip(b"=").decode("ascii")
        _vapid_keys_cache = {
            "public_key": public_key_b64,
            "private_key_file": key_file,
            "vapid_claims_sub": VAPID_CLAIMS_SUB,
        }
        return _vapid_keys_cache
    except Exception as exc:
        raise RuntimeError("Unable to initialize local VAPID keys.") from exc


def get_vapid_public_key() -> str:
    """Return the active VAPID public key string."""
    return get_or_create_vapid_keys()["public_key"]


# ----------------------------------------------------
# 2. Web Push Transmission Engine & Diagnostic Logger
# ----------------------------------------------------
def send_single_push(
    subscription_info: Dict[str, Any],
    payload_data: Dict[str, Any],
    ttl: int = 86400
) -> Dict[str, Any]:
    """
    Delivers an encrypted WebPush payload to a single endpoint.
    Returns comprehensive diagnostic telemetry detailing every step of execution.
    """
    endpoint = subscription_info.get("endpoint", "")
    parsed = urlparse(endpoint)
    allowed_hosts = ("fcm.googleapis.com", "updates.push.services.mozilla.com", "web.push.apple.com", "wns.windows.com", "notify.windows.com")
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(hostname == host or hostname.endswith("." + host) for host in allowed_hosts):
        return {"success": False, "status_code": 400, "message": "Unapproved push endpoint."}
    try:
        keys = get_or_create_vapid_keys()
    except RuntimeError:
        return {"success": False, "status_code": 503, "message": "Push notifications are not configured."}

    formatted_sub = {
        "endpoint": endpoint,
        "keys": {
            "p256dh": subscription_info.get("p256dh", ""),
            "auth": subscription_info.get("auth", "")
        }
    }

    payload_json = json.dumps(payload_data)

    diagnostic_report = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "endpoint_host": hostname,
        "vapid_claims_sub": VAPID_CLAIMS_SUB,
        "vapid_public_key_preview": keys["public_key"][:30] + "...",
        "payload_title": payload_data.get("title", ""),
        "pywebpush_installed": PYWEBPUSH_AVAILABLE
    }

    if not PYWEBPUSH_AVAILABLE:
        diagnostic_report.update({
            "success": False,
            "status_code": 503,
            "simulated": False,
            "message": "WebPush dependencies are unavailable; no notification was sent."
        })
        return diagnostic_report

    private_key_param = keys.get("private_key_file") or keys.get("private_key")

    try:
        response = webpush(
            subscription_info=formatted_sub,
            data=payload_json,
            vapid_private_key=private_key_param,
            vapid_claims={"sub": VAPID_CLAIMS_SUB},
            ttl=ttl
        )

        status_code = response.status_code if response else 201
        response_text = response.text if (response and hasattr(response, 'text')) else "OK"

        logger.info(f"[PUSH-SUCCESS] Delivered WebPush to {hostname}: HTTP {status_code}")
        diagnostic_report.update({
            "success": True,
            "status_code": status_code,
            "push_provider_response": response_text,
            "message": "Native WebPush notification delivered successfully to push service provider."
        })
        return diagnostic_report

    except WebPushException as ex:
        status_code = getattr(ex.response, "status_code", None)
        response_text = getattr(ex.response, "text", str(ex))
        
        logger.warning(f"[PUSH-FAIL] WebPush error for {hostname}: HTTP {status_code} - {response_text}")

        # If subscription expired or endpoint vanished (404/410), mark inactive in DB
        if status_code in (404, 410):
            try:
                with get_db() as cursor:
                    cursor.execute(
                        "UPDATE push_subscriptions SET is_active = FALSE WHERE endpoint = %s;",
                        (endpoint,)
                    )
                logger.info(f"[PUSH-CLEANUP] Pruned expired subscription (HTTP {status_code}): {hostname}")
                diagnostic_report["pruned_subscription"] = True
            except Exception as db_err:
                logger.error(f"[PUSH-ERROR] Failed to mark inactive: {db_err}")

        diagnostic_report.update({
            "success": False,
            "status_code": status_code,
            "error_type": "WebPushException",
            "push_provider_response": response_text,
            "message": f"Push Service Provider returned HTTP {status_code}: {response_text}"
        })
        return diagnostic_report

    except Exception as general_err:
        logger.error(f"[PUSH-ERROR] Dispatch exception for {hostname}: {general_err}")
        diagnostic_report.update({
            "success": False,
            "status_code": 500,
            "error_type": type(general_err).__name__,
            "push_provider_response": str(general_err),
            "message": f"Internal Push Engine Error: {str(general_err)}"
        })
        return diagnostic_report


# ----------------------------------------------------
# 3. Enterprise Broadcast Engine
# ----------------------------------------------------
def broadcast_push_notification(
    title: str,
    body: str,
    icon: Optional[str] = "/icons/icon-192x192.png",
    badge: Optional[str] = "/icons/badge-72x72.png",
    image: Optional[str] = None,
    url: Optional[str] = "/",
    category: str = "announcement",
    priority: str = "normal",
    silent: bool = False,
    actions: Optional[List[Dict[str, str]]] = None,
    target_type: str = "all",
    target_filter: Optional[str] = None,
    sender_user_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Broadcasts a rich operating-system notification to target subscribers.
    Returns detailed delivery diagnostic metrics.
    """

    payload = {
        "title": title,
        "body": body,
        "icon": icon or "/icons/icon-192x192.png",
        "badge": badge or "/icons/badge-72x72.png",
        "image": image,
        "category": category,
        "priority": priority,
        "silent": silent,
        "timestamp": int(datetime.now(timezone.utc).timestamp() * 1000),
        "data": {
            "url": url or "/",
            "category": category,
            "priority": priority
        },
        "actions": actions or [
            {"action": "open", "title": "Open App"},
            {"action": "dismiss", "title": "Dismiss"}
        ]
    }

    subscriptions = []
    try:
        with get_db() as cursor:
            if target_type == "role" and target_filter:
                cursor.execute(
                    "SELECT endpoint, p256dh, auth, user_id, user_role FROM push_subscriptions WHERE is_active = TRUE AND user_role = %s;",
                    (target_filter,)
                )
            elif target_type == "user" and target_filter:
                cursor.execute(
                    "SELECT endpoint, p256dh, auth, user_id, user_role FROM push_subscriptions WHERE is_active = TRUE AND (user_id::text = %s OR endpoint = %s);",
                    (target_filter, target_filter)
                )
            else:
                cursor.execute(
                    "SELECT endpoint, p256dh, auth, user_id, user_role FROM push_subscriptions WHERE is_active = TRUE;"
                )
            subscriptions = cursor.fetchall() or []
    except Exception as db_err:
        logger.error(f"[PUSH-DB-ERROR] Failed to query subscriptions: {db_err}")
        return {"success": False, "error": str(db_err), "sent_count": 0, "diagnostics": []}

    sent_count = 0
    failed_count = 0
    delivery_diagnostics = []

    for sub in subscriptions:
        diag = send_single_push(dict(sub), payload)
        delivery_diagnostics.append(diag)
        if diag.get("success"):
            sent_count += 1
        else:
            failed_count += 1

    try:
        with get_db() as cursor:
            cursor.execute(
                """
                INSERT INTO push_notifications 
                (title, body, icon, badge, image, url, category, priority, target_type, target_filter, sent_by, sent_count, delivered_count)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                """,
                (
                    title, body, icon, badge, image, url, category, priority,
                    target_type, target_filter, sender_user_id, len(subscriptions), sent_count
                )
            )
    except Exception as log_err:
        logger.error(f"[PUSH-LOG-ERROR] Failed to log push broadcast: {log_err}")

    return {
        "success": True,
        "target_type": target_type,
        "target_filter": target_filter,
        "total_subscribers": len(subscriptions),
        "sent_count": sent_count,
        "failed_count": failed_count,
        "diagnostics": delivery_diagnostics
    }
