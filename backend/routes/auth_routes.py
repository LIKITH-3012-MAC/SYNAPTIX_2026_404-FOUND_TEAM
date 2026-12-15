from fastapi import APIRouter, HTTPException, status, Depends, Request, Query, BackgroundTasks
from pydantic import BaseModel, EmailStr, Field
from datetime import datetime, timedelta, timezone
import os
import hmac

from database import get_db
from models import MessageResponse, UserLogin, OAuthLogin, UserResponse
from auth import (
    hash_password, verify_password, create_access_token, get_current_user, 
    generate_reset_token, hash_token, generate_otp, create_signup_token,
    decode_token, PASSWORD_RESET_TOKEN_EXPIRE_MINUTES, APP_BASE_URL,
    OTP_EXPIRE_MINUTES, require_roles, verify_auth0_id_token
)
from services.email_service import (
    send_verification_otp_email, send_email, is_placeholder,
    dispatch_email_task, trigger_welcome_email,
    RESEND_API_KEY, RESEND_FROM_EMAIL
)
from core.security import limiter

router = APIRouter()

# ── Models ─────────────────────────────────────────────────────
class SendOTPRequest(BaseModel):
    email: EmailStr

class VerifyOTPRequest(BaseModel):
    email: EmailStr
    otp: str = Field(..., min_length=6, max_length=6, pattern=r"^\d{6}$")

class CompleteSignupRequest(BaseModel):
    signup_token: str = Field(..., min_length=20, max_length=2048)
    full_name: str = Field(..., min_length=1, max_length=120)
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)

# ── Diagnostics (Production Verification) ──────────────────────

@router.get("/health")
def health_check():
    """Readiness check: verify database connectivity without exposing secrets."""
    try:
        with get_db() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        print("[HEALTH] Database readiness check failed.")
        raise HTTPException(status_code=503, detail="Service dependency unavailable.")

    return {
        "success": True,
        "service": "RESOLVIT Backend",
        "dependencies": {
            "database": "ok",
            "email_configured": bool(not is_placeholder(RESEND_API_KEY) and RESEND_FROM_EMAIL),
            "ai_configured": bool(os.getenv("GROQ_API_KEY")),
            "push_configured": bool(os.getenv("VAPID_PRIVATE_KEY")),
        }
    }

@router.get("/email-config-check")
def email_config_check(current_user: dict = Depends(require_roles("admin"))):
    """GET /api/auth/email-config-check - Detailed Resend status."""
    return {
        "resend_api_key_set": not is_placeholder(RESEND_API_KEY),
        "from_email": RESEND_FROM_EMAIL,
        "is_production": os.getenv("RENDER") == "true"
    }

@router.post("/test-email")
@limiter.limit("5/hour")
def test_email_delivery(request: Request, body: dict, current_user: dict = Depends(require_roles("admin"))):
    """POST /api/auth/test-email - Trigger real test email."""
    email = body.get("email", "").strip().lower()
    if not email:
        return {"success": False, "message": "Email is required."}

    print("[EMAIL-TRACE] Admin-triggered test email requested.")
    success = send_email(email, "RESOLVIT Production Test", "<h1>Test Success</h1><p>Resend is working.</p>")
    return {"success": success, "message": "Check Render logs for [EMAIL-FAILURE] if success=false."}

# ── Step 1: Send OTP ───────────────────────────────────────────
@router.post("/send-signup-otp", response_model=MessageResponse)
@limiter.limit("5/hour")
def send_signup_otp(request: Request, body: SendOTPRequest, background_tasks: BackgroundTasks):
    """
    POST /api/auth/send-signup-otp
    1. Normalize Email
    2. Invalidate Old OTPs
    3. Generate & Store New Hash
    4. Send Branded Email
    """
    email = body.email.strip().lower()
    print("[EMAIL-TRACE] Signup OTP requested.")
    
    with get_db() as cursor:
        # Check collision first
        cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
        if cursor.fetchone():
            print("[EMAIL-TRACE] Signup email collision.")
            raise HTTPException(status_code=400, detail="An account with this email already exists.")

        # Invalidate old active OTPs for this email
        cursor.execute(
            "UPDATE email_verification_otps SET invalidated_at = NOW(), invalidated_reason = 'new_request' "
            "WHERE email = %s AND verified = FALSE AND invalidated_at IS NULL",
            (email,)
        )

        # Generate OTP & Hash
        otp = generate_otp()
        otp_hash = hash_token(otp)
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=OTP_EXPIRE_MINUTES)

        # Insert new record
        cursor.execute(
            """
            INSERT INTO email_verification_otps (email, otp_hash, expires_at, purpose, requested_ip, user_agent)
            VALUES (%s, %s, %s, 'signup', %s, %s) RETURNING id
            """,
            (email, otp_hash, expires_at, request.client.host if request.client else None, request.headers.get("user-agent"))
        )
        otp_record_id = cursor.fetchone()['id']
        print(f"[EMAIL-TRACE] otp generated and row {otp_record_id} inserted")

        # Send Email (Non-blocking)
        print(f"[EMAIL-TRACE] resend send scheduled")
        send_verification_otp_email(background_tasks, email, otp)
        
        print(f"[EMAIL-TRACE] request accepted")
        return {
            "success": True,
            "message": "Verification code sent successfully to your email."
        }


@router.post("/register", response_model=MessageResponse)
def register_legacy_alias(request: Request, body: SendOTPRequest, background_tasks: BackgroundTasks):
    """
    POST /api/auth/register
    Legacy alias for send-signup-otp to maintain frontend compatibility.
    """
    return send_signup_otp(request, body, background_tasks)

# ── Step 2: Verify OTP ─────────────────────────────────────────
@router.post("/verify-signup-otp")
@limiter.limit("10/minute")
def verify_signup_otp(request: Request, payload: VerifyOTPRequest):
    """
    POST /api/auth/verify-signup-otp
    1. Normalize Email
    2. Fetch Latest Active OTP
    3. Hash & Compare
    4. Guard Attempts/Expiry
    5. Return Signup Token
    """
    email = payload.email.strip().lower()
    otp_input = payload.otp.strip()
    
    print("[OTP-TRACE] Signup OTP verification requested.")
    
    with get_db() as cursor:
        # Fetch latest active record
        cursor.execute(
            "SELECT id, otp_hash, expires_at, attempt_count, max_attempts, verified, invalidated_at FROM email_verification_otps "
            "WHERE email = %s AND verified = FALSE AND invalidated_at IS NULL ORDER BY created_at DESC LIMIT 1 FOR UPDATE",
            (email,)
        )
        row = cursor.fetchone()
        
        if not row:
            print(f"[OTP-TRACE] latest active record found: false")
            return {"success": False, "message": "No active verification code found."}
        
        otp_id = row['id']
        print(f"[OTP-TRACE] latest active record found: true (ID: {otp_id})")
        print(f"[OTP-TRACE] expires_at: {row['expires_at']}")
        print(f"[OTP-TRACE] attempt_count: {row['attempt_count']}")

        # Guard: Expiry
        if row["expires_at"] < datetime.now(timezone.utc):
            print(f"[OTP-TRACE] record id {otp_id} is expired")
            cursor.execute("UPDATE email_verification_otps SET invalidated_at = NOW(), invalidated_reason = 'expired' WHERE id = %s", (otp_id,))
            return {"success": False, "message": "Verification code has expired."}

        # Guard: Attempt Limit
        if row["attempt_count"] >= row["max_attempts"]:
            print(f"[OTP-TRACE] record id {otp_id} exceeded max attempts")
            cursor.execute("UPDATE email_verification_otps SET invalidated_at = NOW(), invalidated_reason = 'too_many_attempts' WHERE id = %s", (otp_id,))
            return {"success": False, "message": "Too many failed attempts. Please request a new code."}

        # Guard: Hash Comparison
        input_hash = hash_token(otp_input)
        if not hmac.compare_digest(input_hash, row["otp_hash"]):
            print(f"[OTP-TRACE] hash comparison failure for id {otp_id}")
            cursor.execute("UPDATE email_verification_otps SET attempt_count = attempt_count + 1 WHERE id = %s", (otp_id,))
            return {"success": False, "message": "Invalid verification code."}

        # Success!
        print(f"[OTP-TRACE] hash comparison success for id {otp_id}")
        print(f"[OTP-TRACE] otp marked verified")
        cursor.execute(
            "UPDATE email_verification_otps SET verified = TRUE, verified_at = NOW() WHERE id = %s",
            (otp_id,)
        )
        
        signup_token = create_signup_token(email)
        return {
            "success": True, 
            "message": "OTP verified successfully.",
            "signup_token": signup_token
        }

# ── Step 3: Complete Signup ────────────────────────────────────
@router.post("/complete-signup", status_code=200)
@limiter.limit("5/minute")
def complete_signup(request: Request, payload: CompleteSignupRequest, background_tasks: BackgroundTasks):
    """
    POST /api/auth/complete-signup
    1. Validate Signup Token
    2. Confirm OTP Verification State
    3. Create Actual User
    4. Trigger Welcome Email (non-blocking)
    """
    print(f"[SIGNUP-TRACE] complete-signup called")
    print(f"[SIGNUP-TRACE] signup token received")
    
    try:
        token_data = decode_token(payload.signup_token)
        if token_data.get("type") != "signup_verification":
            raise HTTPException(status_code=401, detail="Invalid signup token.")
        email = token_data.get("sub")
        if not email:
            print(f"[SIGNUP-TRACE] token decode failure")
            return {"success": False, "message": "Invalid token payload."}
        print(f"[SIGNUP-TRACE] token decode success")
        print(f"[SIGNUP-TRACE] email extracted from token")
    except Exception as e:
        print(f"[SIGNUP-TRACE] Token validation failure: {e}")
        return {"success": False, "message": "Invalid or expired signup session."}

    print(f"[SIGNUP-TRACE] username/full_name received")
    if len(payload.password) < 8:
        print(f"[SIGNUP-FAILURE] Password validation failed")
        return {"success": False, "message": "Password does not meet requirements."}
    print(f"[SIGNUP-TRACE] password validation passed")

    try:
        with get_db() as cursor:
            # Final Safety Check: Ensure this email was actually verified in the last 15 mins
            cursor.execute(
                "SELECT id FROM email_verification_otps WHERE email = %s AND verified = TRUE AND verified_at > NOW() - INTERVAL '15 minutes' LIMIT 1",
                (email,)
            )
            if not cursor.fetchone():
                print(f"[SIGNUP-FAILURE] Email verification session expired or not found")
                return {"success": False, "message": "Email verification session expired or not found."}

            # Check collision (username or email)
            cursor.execute("SELECT id FROM users WHERE email = %s OR username = %s LIMIT 1", (email, payload.username))
            if cursor.fetchone():
                print(f"[SIGNUP-TRACE] user already exists true")
                return {"success": False, "message": "Account already exists with this email or username."}
            print(f"[SIGNUP-TRACE] user already exists false")

            if len(payload.password.encode("utf-8")) > 72:
                raise HTTPException(status_code=422, detail="Password must not exceed 72 UTF-8 bytes.")
            pwd_hash = hash_password(payload.password)
            
            # Check if this email is registered as an NGO or has an issue assignment
            cursor.execute(
                "SELECT id FROM ngos WHERE email = %s UNION SELECT id FROM issue_assignments WHERE ngo_email = %s LIMIT 1",
                (email, email)
            )
            is_ngo = cursor.fetchone() is not None
            assigned_role = 'ngo' if is_ngo else 'citizen'

            cursor.execute(
                "INSERT INTO users (full_name, username, email, password_hash, role, auth_provider) VALUES (%s, %s, %s, %s, %s, 'database') RETURNING id",
                (payload.full_name, payload.username, email, pwd_hash, assigned_role)
            )
            user_id = cursor.fetchone()["id"]
            print(f"[SIGNUP-TRACE] user row created")
            # The context manager automatically commits if no exception is raised
            print(f"[SIGNUP-TRACE] db commit success")
            
        # Trigger welcome email (non-blocking background task)
        trigger_welcome_email(background_tasks, str(user_id), email, payload.full_name or payload.username, "database")

        print(f"[SIGNUP-TRACE] returning success response")
        return {
            "success": True,
            "message": "Account created successfully.",
            "user_id": str(user_id)
        }
    except Exception as e:
        print("[SIGNUP-FAILURE] Account creation failed.")
        return {
            "success": False,
            "message": "Unable to create account."
        }

# The former public /reset-admin-demo endpoint has been intentionally removed.
# Administrative recovery must be performed through a verified, out-of-band process.

# ── Standard Auth ──────────────────────────────────────────────

@router.post("/login", response_model=dict)
@limiter.limit("10/minute")
def login(request: Request, payload: UserLogin):
    """
    POST /api/auth/login
    Standard database-driven login using bcrypt and JWT.
    (Used alongside Auth0 for hybrid local/cloud auth).
    """
    email = payload.email.strip().lower()
    print("[AUTH-TRACE] Password login attempt.")

    with get_db() as cursor:
        cursor.execute(
            """
            SELECT id, email, password_hash, role, username, department, is_suspended, is_active, auth_provider, token_version
            FROM users WHERE email = %s
            """,
            (email,)
        )
        user = cursor.fetchone()

    if not user:
        print("[AUTH-TRACE] Password login rejected.")
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    if user["is_suspended"] or user.get("is_active") is False:
        print("[AUTH-TRACE] Inactive account login rejected.")
        raise HTTPException(status_code=403, detail="Your account is unavailable.")

    if user["auth_provider"] != "database":
        print("[AUTH-TRACE] Password login rejected for external identity provider.")
        raise HTTPException(
            status_code=400, 
            detail=f"Please sign in using your {user['auth_provider']} account."
        )

    if not verify_password(payload.password, user["password_hash"]):
        print("[AUTH-TRACE] Password verification failed.")
        raise HTTPException(status_code=401, detail="Invalid email or password.")

    # Success!
    print("[AUTH-TRACE] Password login successful.")
    access_token = create_access_token(
        user_id=str(user["id"]),
        role=user["role"],
        email=user["email"],
        department=user["department"],
        token_version=user["token_version"]
    )

    return {
        "success": True,
        "access_token": access_token,
        "token_type": "bearer",
        "user": {
            "id": str(user["id"]),
            "username": user["username"],
            "email": user["email"],
            "role": user["role"],
            "department": user["department"]
        }
    }


@router.post("/oauth-login", response_model=dict)
@limiter.limit("10/minute")
def oauth_login(request: Request, payload: OAuthLogin, background_tasks: BackgroundTasks):
    """Exchange a server-verified Auth0 OIDC ID token for a local access token."""
    claims = verify_auth0_id_token(payload.id_token)
    email = claims["email"].strip().lower()
    provider_id = claims["sub"]
    display_name = (claims.get("name") or email.split("@", 1)[0]).strip()
    picture = claims.get("picture")

    is_new_user = False
    with get_db() as cursor:
        cursor.execute(
            "SELECT id, email, role, username, department, is_suspended, is_active, auth_provider, token_version FROM users WHERE auth_provider_id = %s",
            (provider_id,)
        )
        user = cursor.fetchone()

        if user and user.get("auth_provider") not in ("database", "auth0"):
            raise HTTPException(status_code=409, detail="This account is linked to another sign-in provider.")

        if not user:
            cursor.execute(
                "SELECT id, email, role, username, department, is_suspended, is_active, auth_provider, auth_provider_id, token_version FROM users WHERE lower(email) = %s",
                (email,)
            )
            user = cursor.fetchone()
            if user:
                if user.get("auth_provider") not in ("database", "auth0"):
                    raise HTTPException(status_code=409, detail="This account is linked to another sign-in provider.")
                if user.get("auth_provider_id") and user.get("auth_provider_id") != provider_id:
                    raise HTTPException(status_code=409, detail="This account is linked to a different OAuth identity.")
                cursor.execute(
                    "UPDATE users SET auth_provider_id = %s, profile_picture = COALESCE(%s, profile_picture) WHERE id = %s",
                    (provider_id, picture, user["id"])
                )
            else:
                is_new_user = True
                base_username = "".join(ch.lower() if ch.isalnum() else "_" for ch in display_name).strip("_")[:48] or email.split("@", 1)[0][:48]
                username = base_username
                cursor.execute("SELECT 1 FROM users WHERE username = %s", (username,))
                if cursor.fetchone():
                    username = f"{base_username}_{generate_otp()[:4]}"
                cursor.execute(
                    """INSERT INTO users
                       (full_name, username, email, auth_provider, auth_provider_id, profile_picture, role)
                       VALUES (%s, %s, %s, 'auth0', %s, %s, 'citizen')
                       RETURNING id, role, username, email, department, is_suspended, is_active, token_version""",
                    (display_name, username, email, provider_id, picture)
                )
                user = cursor.fetchone()

    if not user or user.get("is_suspended") or user.get("is_active") is False:
        raise HTTPException(status_code=403, detail="Your account is unavailable.")

    access_token = create_access_token(
        user_id=str(user["id"]),
        role=user["role"],
        email=user["email"],
        department=user.get("department"),
        token_version=user.get("token_version", 0)
    )
    if is_new_user:
        trigger_welcome_email(background_tasks, str(user["id"]), email, display_name, "auth0")

    return {
        "success": True,
        "access_token": access_token,
        "token_type": "bearer",
        "user_id": str(user["id"]),
        "username": user["username"],
        "email": user["email"],
        "full_name": display_name,
        "role": user["role"],
        "department": user.get("department")
    }


@router.post("/logout", response_model=MessageResponse)
def logout(current_user: dict = Depends(get_current_user)):
    """Revoke all active access tokens for this account."""
    with get_db() as cursor:
        cursor.execute(
            "UPDATE users SET token_version = token_version + 1, updated_at = NOW() WHERE id = %s",
            (current_user["sub"],)
        )
    return {"success": True, "message": "Session revoked successfully."}


@router.get("/me", response_model=UserResponse)
def get_me(current_user: dict = Depends(get_current_user)):
    """
    GET /api/auth/me
    Returns current user profile.
    """
    user_id = current_user["sub"]
    with get_db() as cursor:
        cursor.execute(
            """
            SELECT id, username, email, role, full_name, department, 
                   auth_provider, profile_picture, trust_score, points_cache, 
                   rank, is_suspended, created_at
            FROM users WHERE id = %s
            """,
            (user_id,)
        )
        row = cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="User not found.")

    item = dict(row)
    item["id"] = str(item["id"])
    return item


# ── Password Reset Flow ──────────────────────────────────────


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    token:    str
    password: str


@router.post("/forgot-password", response_model=MessageResponse)
@limiter.limit("5/hour")
def forgot_password(request: Request, payload: ForgotPasswordRequest, background_tasks: BackgroundTasks):
    """
    POST /api/auth/forgot-password
    1. Check user exists
    2. Generate reset token
    3. Store hashed token in DB
    4. Send email with branded HTML template (inline CSS, Gmail-safe)
    """
    email = payload.email.strip().lower()
    print("[AUTH-TRACE] Password reset requested.")

    # ── Diagnostic: check Resend config at request-time ──
    from services.email_service import RESEND_API_KEY, EMAIL_ENABLED, RESEND_FROM_EMAIL, is_placeholder
    print(f"[AUTH-TRACE] RESEND_API_KEY present: {bool(RESEND_API_KEY)}")
    print(f"[AUTH-TRACE] RESEND_API_KEY is placeholder: {is_placeholder(RESEND_API_KEY)}")
    print(f"[AUTH-TRACE] EMAIL_ENABLED: {EMAIL_ENABLED}")
    print(f"[AUTH-TRACE] Reset email sender configured: {bool(RESEND_FROM_EMAIL)}")

    user = None
    with get_db() as cursor:
        # Check user exists and has a password (not just OAuth)
        cursor.execute("SELECT id, full_name, username, auth_provider FROM users WHERE email = %s", (email,))
        user = cursor.fetchone()
        
        if not user:
            # Silent fail for security, but log it internally
            print("[AUTH-TRACE] Password reset request has no matching account.")
            return {"success": True, "message": "If an account exists, a reset link has been sent."}

        # Handle OAuth users
        if user["auth_provider"] != "database":
            print("[AUTH-TRACE] Password reset skipped for external-only account.")
            # Even for OAuth users, we return "success" to avoid enumeration, 
            # but we can choose whether to send an email or not.
            # Best practice: send an email saying "You usually log in with Google".
            # For now, we'll proceed if they have a password hash, otherwise we'll skip the email send later.
            cursor.execute("SELECT password_hash FROM users WHERE id = %s", (user["id"],))
            pwd_check = cursor.fetchone()
            if not pwd_check or not pwd_check["password_hash"]:
                print(f"[AUTH-TRACE] Skipping email: OAuth user with NO local password.")
                return {"success": True, "message": "If an account exists, a reset link has been sent."}

        print("[AUTH-TRACE] Password reset account found.")

        token = generate_reset_token()
        token_hash = hash_token(token)
        expires_at = datetime.now(timezone.utc) + timedelta(minutes=PASSWORD_RESET_TOKEN_EXPIRE_MINUTES)

        # Invalidate any existing unused tokens for this user to prevent replay/spam
        cursor.execute(
            "UPDATE password_reset_tokens SET invalidated_at = NOW(), invalidated_reason = 'new_request' "
            "WHERE user_id = %s AND used_at IS NULL AND invalidated_at IS NULL",
            (user["id"],)
        )

        cursor.execute(
            "INSERT INTO password_reset_tokens (user_id, email_snapshot, token_hash, expires_at) VALUES (%s, %s, %s, %s)",
            (user["id"], email, token_hash, expires_at)
        )
        print(f"[AUTH-TRACE] TOKEN_CREATED (Expires in {PASSWORD_RESET_TOKEN_EXPIRE_MINUTES}m)")

    # ── DB is now committed. Build email OUTSIDE the DB context. ──
    # Priority: Env FRONTEND_URL > Env APP_BASE_URL > Code Default
    FRONTEND_URL = os.getenv("FRONTEND_URL", os.getenv("APP_BASE_URL", APP_BASE_URL)).rstrip("/")
    reset_link = f"{FRONTEND_URL}/reset-password.html#token={token}"
    user_name = user['full_name'] or user['username']
    
    # Never log reset URLs: they contain bearer credentials.
    
    # Premium inline-CSS email template (Gmail/Outlook safe — no <style> blocks)
    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Reset Your RESOLVIT Password</title>
</head>
<body style="margin:0;padding:0;background-color:#f1f5f9;font-family:'Segoe UI','Helvetica Neue',Arial,sans-serif;-webkit-font-smoothing:antialiased;">

<table width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:#f1f5f9;padding:32px 16px;">
<tr><td align="center">

<table width="600" cellpadding="0" cellspacing="0" border="0" style="max-width:600px;width:100%;background-color:#ffffff;border-radius:16px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,0.08);">

    <!-- HEADER -->
    <tr><td style="background:linear-gradient(135deg,#4f46e5 0%,#7c3aed 100%);padding:40px;text-align:center;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="font-size:28px;font-weight:800;color:#ffffff;letter-spacing:3px;text-transform:uppercase;">🔐 RESOLVIT</td></tr>
            <tr><td style="font-size:13px;color:rgba(255,255,255,0.8);padding-top:8px;letter-spacing:1px;">Secure Password Recovery</td></tr>
        </table>
    </td></tr>

    <!-- BODY -->
    <tr><td style="padding:48px 40px;">

        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:28px;">
            <tr><td style="font-size:20px;font-weight:700;color:#0f172a;">Hi {user_name},</td></tr>
            <tr><td style="font-size:15px;color:#475569;line-height:1.7;padding-top:14px;">
                We received a request to reset your RESOLVIT account password. Click the button below to create a new password:
            </td></tr>
        </table>

        <!-- CTA BUTTON -->
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin:32px 0;">
            <tr><td align="center">
                <a href="{reset_link}" style="display:inline-block;background:#4f46e5;color:#ffffff;padding:16px 40px;text-decoration:none;border-radius:10px;font-weight:700;font-size:16px;letter-spacing:0.3px;">RESET PASSWORD</a>
            </td></tr>
        </table>

        <!-- EXPIRY INFO -->
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-bottom:24px;">
            <tr><td style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;padding:18px;text-align:center;">
                <span style="font-size:13px;color:#64748b;">⏰ This link will expire in <strong style="color:#0f172a;">{PASSWORD_RESET_TOKEN_EXPIRE_MINUTES} minutes</strong></span>
            </td></tr>
        </table>

        <!-- SECURITY NOTE -->
        <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="font-size:13px;color:#94a3b8;line-height:1.7;">
                If you did not request this password reset, you can safely ignore this email. Your account remains secure.
            </td></tr>
        </table>

        <!-- FALLBACK LINK -->
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="margin-top:24px;">
            <tr><td style="font-size:12px;color:#94a3b8;line-height:1.6;">
                If the button above doesn't work, copy and paste this link into your browser:<br>
                <a href="{reset_link}" style="color:#4f46e5;word-break:break-all;font-size:12px;">{reset_link}</a>
            </td></tr>
        </table>

    </td></tr>

    <!-- FOOTER -->
    <tr><td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:28px 40px;text-align:center;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0">
            <tr><td style="font-size:12px;color:#94a3b8;line-height:1.8;">
                This is an automated security notification from RESOLVIT.<br>
                Please do not reply directly to this email.
            </td></tr>
            <tr><td style="padding-top:12px;font-size:11px;color:#cbd5e1;">
                &copy; 2026 RESOLVIT AI. Digital Civic Intelligence Stack.
            </td></tr>
        </table>
    </td></tr>

</table>
</td></tr>
</table>

</body>
</html>"""

    # Dispatch via Background Task
    print("[AUTH-TRACE] Password reset email scheduled.")
    background_tasks.add_task(dispatch_email_task, email, "Reset your RESOLVIT password 🔐", html, template_name="forgot_password")
    print(f"[AUTH-TRACE] Task scheduled successfully")
    
    return {
        "success": True,
        "message": "If an account exists, a reset link has been sent."
    }


@router.get("/verify-reset-token", response_model=MessageResponse)
@limiter.limit("10/minute")
def verify_reset_token(request: Request, token: str = Query(...)):
    """
    GET /api/auth/verify-reset-token
    Validates the password reset token before showing the UI.
    """
    token_hash = hash_token(token)
    with get_db() as cursor:
        cursor.execute(
            "SELECT id, expires_at, used_at FROM password_reset_tokens WHERE token_hash = %s AND invalidated_at IS NULL",
            (token_hash,)
        )
        row = cursor.fetchone()

        if not row:
            raise HTTPException(status_code=400, detail="Invalid reset token.")
        
        if row["used_at"]:
            raise HTTPException(status_code=410, detail="This token has already been used.")
        
        if row["expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(status_code=410, detail="This token has expired.")

    return {"success": True, "message": "Token is valid."}


@router.post("/reset-password", response_model=MessageResponse)
@limiter.limit("5/minute")
def reset_password(request: Request, payload: ResetPasswordRequest):
    """
    POST /api/auth/reset-password
    1. Verify token
    2. Hash new password
    3. Update user table
    4. Invalidate token
    """
    token_hash = hash_token(payload.token)
    
    with get_db() as cursor:
        cursor.execute(
            "SELECT id, user_id, expires_at, used_at FROM password_reset_tokens WHERE token_hash = %s AND invalidated_at IS NULL FOR UPDATE",
            (token_hash,)
        )
        token_row = cursor.fetchone()

        if not token_row or token_row["used_at"] or token_row["expires_at"] < datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="Invalid or expired reset token.")
        if len(payload.password.encode("utf-8")) > 72 or len(payload.password) < 8:
            raise HTTPException(status_code=422, detail="Password must be 8–72 UTF-8 bytes.")

        # Update password
        new_pwd_hash = hash_password(payload.password)
        cursor.execute(
            "UPDATE users SET password_hash = %s, token_version = token_version + 1, updated_at = NOW() WHERE id = %s",
            (new_pwd_hash, token_row["user_id"])
        )

        # Mark token as used
        cursor.execute(
            "UPDATE password_reset_tokens SET used_at = NOW() WHERE id = %s",
            (token_row["id"],)
        )
        cursor.execute(
            """UPDATE password_reset_tokens
               SET invalidated_at = NOW(), invalidated_reason = 'password_reset'
               WHERE user_id = %s AND id <> %s AND used_at IS NULL AND invalidated_at IS NULL""",
            (token_row["user_id"], token_row["id"])
        )

    return {"success": True, "message": "Password has been reset successfully."}


# ── Dashboard & Profile Aliases ────────────────────────────────

@router.get("/profile")
def get_user_profile(current_user: dict = Depends(get_current_user)):
    """
    GET /api/user/profile
    Returns full profile with aggregated stats from both main platform and care module.
    """
    user_data = get_me(current_user)
    user_id = current_user["sub"]
    
    with get_db() as cursor:
        # 1. Count from main 'issues' table
        cursor.execute("SELECT COUNT(*) AS total_count, COUNT(*) FILTER (WHERE status = 'resolved') AS resolved_count FROM issues WHERE reporter_id = %s", (user_id,))
        issues_data = cursor.fetchone()
        
        # 2. Count from 'reports' (Care module) table
        # Note: reports table uses 'user_id' whereas issues uses 'reporter_id'
        cursor.execute("SELECT COUNT(*) AS total_count, COUNT(*) FILTER (WHERE status = 'resolved') AS resolved_count FROM reports WHERE user_id = %s", (user_id,))
        reports_data = cursor.fetchone()

        total_issues = (issues_data['total_count'] if issues_data else 0) + (reports_data['total_count'] if reports_data else 0)
        total_resolved = (issues_data['resolved_count'] if issues_data else 0) + (reports_data['resolved_count'] if reports_data else 0)
        active_ops = total_issues - total_resolved

    return {
        "success": True,
        "user": user_data,
        "stats": {
            "total_points": user_data.get("points_cache", 0),
            "rank": user_data.get("rank", "Citizen"),
            "issues_count": total_issues,
            "resolved_count": total_resolved,
            "active_count": active_ops
        },
        "badges": []
    }


@router.get("/history")
def get_user_history(current_user: dict = Depends(get_current_user)):
    """
    GET /api/user/history
    Returns a unified timeline of activity from both Issues and Reports.
    """
    user_id = current_user["sub"]
    
    query = """
    (SELECT id, title, category, status, created_at, 'issue' as type FROM issues WHERE reporter_id = %s)
    UNION ALL
    (SELECT id, title, category, status, created_at, 'report' as type FROM reports WHERE user_id = %s)
    ORDER BY created_at DESC
    LIMIT 20
    """
    
    with get_db() as cursor:
        cursor.execute(query, (user_id, user_id))
        rows = cursor.fetchall()
        
    results = []
    for r in rows:
        item = dict(r)
        item["id"] = str(item["id"])
        if item.get("created_at") and hasattr(item["created_at"], "isoformat"):
            item["created_at"] = item["created_at"].isoformat()
        results.append(item)
        
    return {
        "success": True,
        "data": results
    }


@router.get("/issues")
def get_user_issues_route(current_user: dict = Depends(get_current_user)):
    """
    GET /api/user/issues
    Returns issues reported by this user.
    """
    with get_db() as cursor:
        cursor.execute("SELECT * FROM issues WHERE reporter_id = %s ORDER BY created_at DESC", (current_user["sub"],))
        rows = cursor.fetchall()
        
    # Local import to avoid circular dependency
    from routes.issues import _serialize_issue
    return [ _serialize_issue(dict(r), show_email=True) for r in rows ]


@router.get("/activity")
def get_user_activity(current_user: dict = Depends(get_current_user)):
    """
    GET /api/user/activity
    Returns recent audit logs for this user.
    """
    with get_db() as cursor:
        try:
            cursor.execute(
                "SELECT id, issue_id, action_type AS event, points, created_at, description FROM civic_credits WHERE user_id = %s ORDER BY created_at DESC LIMIT 50", 
                (current_user["sub"],)
            )
            rows = cursor.fetchall()
        except:
            cursor.connection.rollback()
            try:
                # Fallback to audit logs if civic_credits schema is different
                cursor.execute(
                    "SELECT id, issue_id, event_type AS event, created_at, description FROM audit_logs WHERE actor_id = %s ORDER BY created_at DESC LIMIT 50", 
                    (current_user["sub"],)
                )
                rows = cursor.fetchall()
            except:
                rows = []
        
    results = []
    for r in rows:
        item = dict(r)
        item["id"] = str(item["id"])
        if item.get("issue_id"): item["issue_id"] = str(item["issue_id"])
        if item.get("created_at") and hasattr(item["created_at"], "isoformat"):
            item["created_at"] = item["created_at"].isoformat()
        results.append(item)
    return results
