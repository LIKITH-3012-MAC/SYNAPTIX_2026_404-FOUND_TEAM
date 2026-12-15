"""
RESOLVIT AI COPILOT
Chatbot Router
"""

import uuid
from datetime import datetime, timezone
from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Request
from pydantic import BaseModel, Field
from typing import List, Optional, Literal

from database import get_db
from auth import get_current_user, get_optional_current_user, require_roles
from core.security import limiter
from services.ai_service import stream_groq_chat
from services.workflow_engine import WorkflowEngine
from services.email_service import send_issue_creation_email
from models import IssueCreate, IssueResponse, DataResponse

router = APIRouter()

# -----------------------------
# Pydantic Schemas
# -----------------------------
class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(..., min_length=1, max_length=3000)

class ChatRequest(BaseModel):
    messages: List[ChatMessage] = Field(..., min_length=1, max_length=12)
    # Retained for legacy payload compatibility; never used for authorization.
    user_role: Optional[str] = None

class ChatResponse(BaseModel):
    text: str
    action: str
    sources: List[str]

# Using IssueCreate directly for intake to ensure consistency

# -----------------------------
# Endpoints
# -----------------------------

@router.post("/chat", response_model=ChatResponse)
@limiter.limit("20/minute")
async def process_chat(
    request: Request,
    payload: ChatRequest,
    current_user: Optional[dict] = Depends(get_optional_current_user),
):
    """AI chat with bounded input, rate limiting and server-derived role context."""
    if not payload.messages or payload.messages[0].role != "user":
        raise HTTPException(status_code=422, detail="Conversation must start with a user message.")
    messages_dict = [{"role": msg.role, "content": msg.content} for msg in payload.messages]
    role = current_user.get("role", "citizen") if current_user else "citizen"
    try:
        return await stream_groq_chat(messages_dict, role)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502, detail="AI service is temporarily unavailable.")


@router.post("/chat/complaint-intake", status_code=201, response_model=DataResponse[IssueResponse])
def chat_complaint_intake(
    payload: IssueCreate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(require_roles("citizen"))
):
    """
    Processes a structured complaint sent from the Copilot.
    MANDATORY LOGIN: Protected by Depends(get_current_user).
    """
    try:
        reporter_id = current_user["sub"]
        
        # Enforce source
        payload.source = "copilot_chat"
        
        issue_data = WorkflowEngine.process_new_issue(payload, reporter_id)

        # Dispatch complaint confirmation email in background
        try:
            with get_db() as cursor:
                cursor.execute(
                    "SELECT email, full_name, username FROM users WHERE id = %s",
                    (reporter_id,)
                )
                user = cursor.fetchone()
                if user:
                    to_email = user["email"]
                    name = user["full_name"] or user["username"] or "Citizen"
                    send_issue_creation_email(background_tasks, to_email, name, issue_data)
        except Exception as mail_err:
            print("[EMAIL-INIT-ERR] Complaint confirmation email could not be scheduled.")

        # Use issues.py serializer to format output safely
        from routes.issues import _serialize_issue
        return {
            "success": True,
            "message": "Issue intelligently routed and created via AI Copilot",
            "data": _serialize_issue(issue_data, show_email=True)
        }
    except HTTPException:
        raise
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Copilot complaint intake failed.")
        raise HTTPException(status_code=500, detail="Unable to process complaint intake.")
