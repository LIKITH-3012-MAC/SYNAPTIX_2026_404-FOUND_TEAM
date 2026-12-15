from fastapi import APIRouter, HTTPException, Request, Depends, Query
from fastapi.responses import RedirectResponse
import os
import httpx
import secrets
import base64
import hashlib
from datetime import datetime, timezone

from database import get_db
from auth import create_access_token
from utils.crypto_utils import encrypt_token

router = APIRouter()

# ── Twitter OAuth 2.0 Config ─────────────────────────────────
CLIENT_ID     = os.getenv("TWITTER_CLIENT_ID")
CLIENT_SECRET = os.getenv("TWITTER_CLIENT_SECRET")
# This must match what is in Twitter Dev Portal
REDIRECT_URI  = os.getenv("TWITTER_REDIRECT_URI", "https://resolvit-app-2026.vercel.app/twitter-callback.html")

AUTHORIZE_URL = "https://twitter.com/i/oauth2/authorize"
TOKEN_URL     = "https://api.twitter.com/2/oauth2/token"
USER_ME_URL   = "https://api.twitter.com/2/users/me"

# ── Helpers ──────────────────────────────────────────────────

@router.get("/authorize")
async def twitter_authorize():
    """Direct Twitter OAuth is disabled until server-side state/PKCE binding is implemented."""
    raise HTTPException(
        status_code=410,
        detail="Direct X OAuth is temporarily disabled. Configure X as an Auth0 connection and use the verified Auth0 sign-in flow."
    )


@router.post("/callback")
async def twitter_callback():
    """Reject the legacy callback: it did not validate server-issued OAuth state."""
    raise HTTPException(
        status_code=410,
        detail="Legacy direct X OAuth callback is disabled. Use the verified Auth0 sign-in flow."
    )
