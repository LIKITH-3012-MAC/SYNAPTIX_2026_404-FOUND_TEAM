"""
RESOLVIT - Authentication Module
JWT token management + bcrypt password hashing
"""
import os
import bcrypt
import httpx
from datetime import datetime, timedelta
from typing import Optional
from jose import JWTError, jwt
from fastapi import HTTPException, status, Depends
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials

# ── Config ───────────────────────────────────────────────────
SECRET_KEY = os.getenv("SECRET_KEY")
if not SECRET_KEY or len(SECRET_KEY) < 32:
    raise RuntimeError("SECRET_KEY must be configured with at least 32 characters.")
ALGORITHM    = "HS256"
ACCESS_TOKEN_EXPIRE_HOURS = max(1, int(os.getenv("ACCESS_TOKEN_EXPIRE_HOURS", "1")))
PASSWORD_RESET_TOKEN_EXPIRE_MINUTES = int(os.getenv("PASSWORD_RESET_TOKEN_EXPIRE_MINUTES", "30"))
OTP_EXPIRE_MINUTES = int(os.getenv("OTP_EXPIRE_MINUTES", "5"))
SIGNUP_TOKEN_EXPIRE_MINUTES = 15
APP_BASE_URL = os.getenv("APP_BASE_URL", "https://www.resolvit-ai.online")

bearer_scheme = HTTPBearer()


# ── Password Utilities ────────────────────────────────────────
def hash_password(plain: str) -> str:
    """Hash a plaintext password using bcrypt."""
    return bcrypt.hashpw(plain.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """Verify a plaintext password against a bcrypt hash without leaking format errors."""
    try:
        if not isinstance(plain, str) or not isinstance(hashed, str):
            return False
        encoded = plain.encode("utf-8")
        if len(encoded) > 72:
            return False
        return bcrypt.checkpw(encoded, hashed.encode("utf-8"))
    except (ValueError, TypeError, AttributeError):
        return False


# ── Password Reset Token Utilities ───────────────────────────
def generate_reset_token() -> str:
    """Generate a secure random token for password reset."""
    import secrets
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """Hash a token or OTP using SHA-256 for secure storage."""
    import hashlib
    return hashlib.sha256(token.encode()).hexdigest()


def generate_otp() -> str:
    """Generate a 6-digit numeric OTP."""
    import secrets
    return "".join([str(secrets.randbelow(10)) for _ in range(6)])


# ── JWT Utilities ─────────────────────────────────────────────
def create_access_token(user_id: str, role: str, email: str, department: Optional[str] = None, token_version: int = 0) -> str:
    """Create a signed JWT access token."""
    payload = {
        "sub": user_id,
        "type": "access",
        "ver": int(token_version),
        "role": role,
        "email": email,
        "department": department,
        "iat": datetime.utcnow(),
        "exp": datetime.utcnow() + timedelta(hours=ACCESS_TOKEN_EXPIRE_HOURS)
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def create_signup_token(email: str) -> str:
    """Create a short-lived JWT token for completing signup after OTP verification."""
    payload = {
        "sub": email,
        "type": "signup_verification",
        "iat": datetime.utcnow(),
        "exp": datetime.utcnow() + timedelta(minutes=SIGNUP_TOKEN_EXPIRE_MINUTES)
    }
    return jwt.encode(payload, SECRET_KEY, algorithm=ALGORITHM)


def verify_auth0_id_token(id_token: str) -> dict:
    """Verify an Auth0-issued OIDC ID token against the tenant JWKS."""
    domain = os.getenv("AUTH0_DOMAIN", "").strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    audience = os.getenv("AUTH0_AUDIENCE", "").strip()
    if not domain or not audience:
        raise HTTPException(status_code=503, detail="OAuth sign-in is not configured on the server.")
    try:
        header = jwt.get_unverified_header(id_token)
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise ValueError("Unsupported ID token signing algorithm.")
        response = httpx.get(f"https://{domain}/.well-known/jwks.json", timeout=5.0)
        response.raise_for_status()
        jwks = response.json().get("keys", [])
        key = next((item for item in jwks if item.get("kid") == header["kid"]), None)
        if not key:
            raise ValueError("Signing key not found.")
        claims = jwt.decode(
            id_token,
            key,
            algorithms=["RS256"],
            audience=audience,
            issuer=f"https://{domain}/",
            options={"require_exp": True, "require_iat": True, "require_sub": True},
        )
        token_audiences = claims.get("aud")
        if isinstance(token_audiences, list) and len(token_audiences) > 1 and claims.get("azp") != audience:
            raise ValueError("OAuth token was issued to an unexpected client.")
        if not claims.get("sub"):
            raise ValueError("OAuth identity subject is missing.")
        if not claims.get("email") or claims.get("email_verified") is not True:
            raise ValueError("A verified email address is required.")
        return claims
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=401, detail="OAuth identity token is invalid or expired.")


def decode_token(token: str) -> dict:
    """Decode and validate a JWT token. Returns payload dict."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        if payload.get("role") == "ngo_operator":
            payload["role"] = "ngo"
        return payload
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )


# ── FastAPI Auth Dependency ───────────────────────────────────
bearer_optional_scheme = HTTPBearer(auto_error=False)

def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(bearer_scheme)) -> dict:
    """Validate access JWT and re-check live account status and role."""
    token_data = decode_token(credentials.credentials)
    if token_data.get("type") != "access":
        raise HTTPException(status_code=401, detail="Access token required.")
    from database import get_db
    with get_db() as cursor:
        cursor.execute(
            "SELECT id, role, email, department, is_active, is_suspended, token_version FROM users WHERE id = %s",
            (token_data.get("sub"),)
        )
        user = cursor.fetchone()
    if not user or user.get("is_suspended") or user.get("is_active") is False:
        raise HTTPException(status_code=401, detail="Account is unavailable. Please sign in again.")
    if int(token_data.get("ver", 0)) != int(user.get("token_version") or 0):
        raise HTTPException(status_code=401, detail="Session has been revoked. Please sign in again.")
    token_data.update({
        "role": "ngo" if user["role"] == "ngo_operator" else user["role"],
        "email": user.get("email"),
        "department": user.get("department"),
    })
    return token_data


def get_optional_current_user(credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_optional_scheme)) -> Optional[dict]:
    """FastAPI dependency: extract current user from JWT if present, otherwise return None."""
    if not credentials or not credentials.credentials:
        return None
    try:
        return get_current_user(credentials)
    except HTTPException as exc:
        if exc.status_code == 401:
            return None
        raise


def require_roles(*allowed_roles: str):
    """
    Returns a FastAPI dependency that enforces role-based access.
    Usage: Depends(require_roles('admin', 'authority'))
    """
    def role_checker(current_user: dict = Depends(get_current_user)) -> dict:
        user_role = str(current_user.get("role", "")).lower()
        allowed = [r.lower() for r in allowed_roles]
        if user_role not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"⛔ Access denied (Role Required: {', '.join(allowed_roles)})"
            )
        return current_user
    return role_checker
