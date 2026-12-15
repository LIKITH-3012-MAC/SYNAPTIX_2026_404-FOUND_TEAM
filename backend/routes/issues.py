"""
RESOLVIT - Issues Routes (CRUD + Full Pipeline) v2

POST   /api/issues           - Create (triggers clustering + SLA + scoring + credits + audit)
GET    /api/issues           - List all issues (filterable, sortable, paginated)
GET    /api/issues/{id}      - Get single issue detail
PATCH  /api/issues/{id}      - Update issue (auth/admin only); awards credits on resolve
DELETE /api/issues/{id}      - Delete issue (admin only)
"""
import uuid
from fastapi import APIRouter, HTTPException, Depends, Query, Request, UploadFile, File, BackgroundTasks
import json
import os
import shutil
from pydantic import BaseModel
from typing import Optional
from models import IssueCreate, IssueUpdate, IssueResponse, MessageResponse, DataResponse
from database import get_db
from auth import get_current_user, require_roles
from core.security import limiter
from services.priority import calculate_priority, predict_sla_breach_risk
from services.clustering import attempt_clustering
from services.blockchain import log_event
from services.escalation import award_credits
from services.workflow_engine import WorkflowEngine
from services.email_service import send_issue_update_email, send_issue_creation_email
from datetime import datetime, timezone

router = APIRouter()


def _serialize_issue(row: dict, show_email: bool = False) -> dict:
    """Serialize DB row to IssueResponse-compatible dict."""
    r = dict(row)
    if not show_email:
        r.pop("reporter_email", None)
    r["id"] = str(r["id"])
    r["reporter_id"] = str(r["reporter_id"])
    if r.get("assigned_authority_id"):
        r["assigned_authority_id"] = str(r["assigned_authority_id"])
    if r.get("cluster_id"):
        r["cluster_id"] = str(r["cluster_id"])

    # Days unresolved
    created = r.get("created_at")
    if created:
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        resolved = r.get("resolved_at")
        if resolved:
            if resolved.tzinfo is None:
                resolved = resolved.replace(tzinfo=timezone.utc)
            delta = (resolved - created).total_seconds()
        else:
            delta = (datetime.now(timezone.utc) - created).total_seconds()
        r["days_unresolved"] = float(round(delta / 86400, 1))

    # SLA countdown in seconds
    for f in ["sla_expires_at", "sla_due_at"]:
        val = r.get(f)
        if val:
            if hasattr(val, "isoformat"):
                r[f] = val.isoformat()
            
            if f == "sla_due_at":
                # Ensure val is datetime for subtraction
                dt_val = val
                if isinstance(val, str):
                    try: dt_val = datetime.fromisoformat(val)
                    except: pass
                
                if hasattr(dt_val, "tzinfo") and dt_val.tzinfo is None:
                    dt_val = dt_val.replace(tzinfo=timezone.utc)
                
                if isinstance(dt_val, datetime):
                    sla_rem = (dt_val - datetime.now(timezone.utc)).total_seconds()
                    r["sla_seconds_remaining"] = max(sla_rem, 0)
                    r["sla_breached"] = sla_rem <= 0

    # Datetime serialization for other fields
    for field in ("created_at", "updated_at", "resolved_at"):
        if r.get(field) and hasattr(r[field], "isoformat"):
            r[field] = r[field].isoformat()

    # Predictive breach risk (0.0–1.0)
    try:
        sla_exp_str = r.get("sla_expires_at") or r.get("sla_due_at")
        sla_exp = None
        if sla_exp_str:
            sla_exp = datetime.fromisoformat(sla_exp_str)
        r["breach_risk"] = predict_sla_breach_risk(
            category=r.get("category", "Other"),
            urgency=r.get("urgency", 3),
            created_at=created or datetime.now(timezone.utc),
            sla_expires_at=sla_exp,
            escalation_level=r.get("escalation_level") or 0,
        )
    except Exception:
        r["breach_risk"] = 0.0

    return r


# ── UPLOAD ────────────────────────────────────────────────────
@router.post("/upload", response_model=dict)
@limiter.limit("10/hour")
async def upload_image(request: Request, file: UploadFile = File(...), current_user: dict = Depends(get_current_user)):
    """Upload image to PostgreSQL BLOB store and return a permanent URL."""
    MAX_IMAGE_SIZE = 5 * 1024 * 1024  # 5MB
    try:
        data = await file.read(MAX_IMAGE_SIZE + 1)
        signatures = (
            ("image/jpeg", data.startswith(bytes.fromhex("FFD8FF"))),
            ("image/png", data.startswith(bytes.fromhex("89504E470D0A1A0A"))),
            ("image/gif", data.startswith((b"GIF87a", b"GIF89a"))),
            ("image/webp", len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"),
        )
        detected_type = next((mime for mime, valid in signatures if valid), None)
        if not detected_type or (file.content_type and file.content_type not in (detected_type, "application/octet-stream")):
            raise HTTPException(status_code=400, detail="Unsupported or invalid image content. Upload JPEG, PNG, GIF or WebP.")
        content_type = detected_type

        if len(data) > MAX_IMAGE_SIZE:
            raise HTTPException(status_code=400, detail="Image too large. Maximum 5MB.")
        if len(data) == 0:
            raise HTTPException(status_code=400, detail="Empty file.")
        
        image_id = str(uuid.uuid4())
        original_name = os.path.basename(file.filename or "upload")[:180]
        
        with get_db() as cursor:
            cursor.execute(
                """
                INSERT INTO image_store (id, data, mime_type, original_name, size_bytes)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (image_id, data, content_type, original_name, len(data))
            )
        
        base_url = (os.getenv("PUBLIC_API_URL") or os.getenv("RENDER_EXTERNAL_URL") or str(request.base_url)).rstrip("/")
        if "render.com" in base_url or "vercel.app" in base_url:
            base_url = base_url.replace("http://", "https://")
            
        return {"url": f"{base_url}/api/images/{image_id}"}
    except HTTPException:
        raise

    except Exception:

        raise HTTPException(status_code=500, detail="Internal server error.")


# ── CREATE ────────────────────────────────────────────────────
@router.post("", status_code=201, response_model=DataResponse[IssueResponse])
@limiter.limit("10/minute")
def create_issue(
    request: Request,
    payload: IssueCreate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(require_roles("citizen", "admin", "authority"))
):
    """
    Create a new civic issue using the production-grade WorkflowEngine.
    """
    try:
        reporter_id = current_user["sub"]
        
        # Enforce default source
        if not payload.source or payload.source == "web":
            payload.source = "web"
            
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
            print("[EMAIL-INIT-ERR] Issue confirmation email could not be scheduled.")
        
        return {
            "success": True,
            "message": "Issue created successfully via production pipeline",
            "data": _serialize_issue(issue_data, show_email=True)
        }
    except HTTPException:
        raise
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Issue creation failed.")
        raise HTTPException(status_code=500, detail="Unable to create issue.")

    return {
        "success": True,
        "message": "Issue created successfully",
        "data": _serialize_issue(issue, show_email=True)
    }


# ── LIST ──────────────────────────────────────────────────────
@router.get("", response_model=DataResponse[list[IssueResponse]])
def list_issues(
    category: Optional[str]  = Query(None),
    status:   Optional[str]  = Query(None),
    sort_by:  str            = Query("priority_score", regex="^(priority_score|created_at|impact_scale|urgency|sla_expires_at)$"),
    order:    str            = Query("desc", regex="^(asc|desc)$"),
    limit:    int            = Query(50, ge=1, le=100),
    offset:   int            = Query(0, ge=0),
    current_user: dict       = Depends(get_current_user)
):
    """Paginated, filterable issue list with SLA and credit fields."""
    conditions = []
    params = []

    role = current_user.get("role")
    user_dept = current_user.get("department")

    # Strict Role-Based Visibility
    if role == "admin":
        pass
    elif role == "authority":
        conditions.append("i.assigned_authority_id = %s")
        params.append(current_user["sub"])
        conditions.append("COALESCE(i.is_archived, FALSE) = FALSE")
    else:
        conditions.append("(i.visibility = 'public' OR i.reporter_id = %s)")
        params.append(current_user["sub"])
        conditions.append("COALESCE(i.is_archived, FALSE) = FALSE")
        conditions.append("COALESCE(i.is_fake, FALSE) = FALSE")

    # Additional filters (Category/Status)
    if category:
        conditions.append("i.category = %s")
        params.append(category)

    if status:
        conditions.append("i.status = %s")
        params.append(status)

    where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
    order_clause = f"i.{sort_by} {order.upper()}"

    query = f"""
        SELECT i.*,
               u.username   AS reporter_name,
               u.full_name  AS reporter_full_name,
               u.email      AS reporter_email,
               a.username   AS authority_name,
               a.full_name  AS authority_full_name,
               a.department AS authority_department
        FROM issues i
        LEFT JOIN users u ON i.reporter_id = u.id
        LEFT JOIN users a ON i.assigned_authority_id = a.id
        {where_clause}
        ORDER BY {order_clause}
        LIMIT %s OFFSET %s
    """
    params.extend([limit, offset])

    with get_db() as cursor:
        cursor.execute(query, params)
        rows = cursor.fetchall()

    is_privileged = current_user["role"] in ["admin", "authority"]
    data = [_serialize_issue(dict(r), show_email=is_privileged) for r in rows]
    return {
        "success": True,
        "message": f"Successfully retrieved {len(data)} issues",
        "data": data
    }


# ── GET ONE ───────────────────────────────────────────────────
@router.get("/{issue_id}", response_model=DataResponse[IssueResponse])
def get_issue(
    issue_id: str,
    current_user: dict = Depends(get_current_user)
):
    """Get full details of a single issue with SLA and breach risk."""
    with get_db() as cursor:
        cursor.execute(
            """
            SELECT i.*,
                   u.username   AS reporter_name,
                   u.full_name  AS reporter_full_name,
                   u.email      AS reporter_email,
                   a.username   AS authority_name,
                   a.full_name  AS authority_full_name,
                   a.department AS authority_department
            FROM issues i
            LEFT JOIN users u ON i.reporter_id = u.id
            LEFT JOIN users a ON i.assigned_authority_id = a.id
            WHERE i.id = %s
              AND (
                    i.visibility = 'public'
                    OR i.reporter_id = %s
                    OR %s = 'admin'
                    OR (%s = 'authority' AND i.assigned_authority_id = %s)
              )
            """,
            (issue_id, current_user["sub"], current_user.get("role", "citizen"),
             current_user.get("role", "citizen"), current_user["sub"])
        )
        row = cursor.fetchone()

    if not row:
        raise HTTPException(status_code=404, detail="Issue not found.")
    
    issue_data = dict(row)
    role = current_user.get("role")
    user_dept = current_user.get("department")

    show_email = (current_user["role"] in ["admin", "authority"] or str(issue_data["reporter_id"]) == current_user["sub"])
    return {
        "success": True,
        "data": _serialize_issue(issue_data, show_email=show_email)
    }


# ── UPDATE ────────────────────────────────────────────────────
@router.patch("/{issue_id}", response_model=DataResponse[IssueResponse])
def update_issue(
    issue_id: str,
    payload: IssueUpdate,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(get_current_user)
):
    """Update issue fields. Awards +50 credits to reporter on resolution.
    
    CRITICAL: All DB operations happen in a SINGLE atomic transaction.
    """
    role = str(current_user.get("role", "citizen"))
    if role not in ["admin", "authority"]:
        raise HTTPException(status_code=403, detail="Forbidden: Only Admin and Authority can update issues.")
    
    # Build field update map from payload
    fields = {}
    if payload.title is not None:             fields["title"] = payload.title
    if payload.description is not None:       fields["description"] = payload.description
    if payload.category is not None:          fields["category"] = payload.category.value
    if payload.subcategory is not None:       fields["subcategory"] = payload.subcategory
    if payload.status is not None:            fields["status"] = payload.status.value
    if payload.urgency is not None:           fields["urgency"] = payload.urgency
    if payload.severity is not None:          fields["severity"] = payload.severity
    if payload.impact_scale is not None:      fields["impact_scale"] = payload.impact_scale
    if payload.safety_risk_probability is not None: fields["safety_risk_probability"] = payload.safety_risk_probability
    if payload.assigned_authority_id is not None: fields["assigned_authority_id"] = payload.assigned_authority_id
    if payload.resolution_note is not None:   fields["resolution_note"] = payload.resolution_note
    if payload.resolution_proof_url is not None: fields["resolution_proof_url"] = payload.resolution_proof_url
    if payload.latitude is not None:          fields["latitude"] = payload.latitude
    if payload.longitude is not None:         fields["longitude"] = payload.longitude
    if payload.escalation_level is not None:  fields["escalation_level"] = payload.escalation_level
    if payload.is_fake is not None:           fields["is_fake"] = payload.is_fake
    if payload.is_archived is not None:       fields["is_archived"] = payload.is_archived
    if payload.sla_due_at is not None:        fields["sla_due_at"] = payload.sla_due_at
    if payload.priority_score is not None:
        fields["priority_score"] = payload.priority_score
        fields["priority_manual_override"] = True

    if not fields:
        raise HTTPException(status_code=400, detail="No fields to update.")

    # ═══════════════════════════════════════════════════════════
    # SINGLE ATOMIC TRANSACTION — All reads + writes in one block
    # ═══════════════════════════════════════════════════════════
    with get_db() as cursor:
        # 1. FETCH existing issue (same cursor/transaction)
        cursor.execute("SELECT * FROM issues WHERE id = %s FOR UPDATE", (issue_id,))
        existing = cursor.fetchone()

        if not existing:
            raise HTTPException(status_code=404, detail="Issue not found.")
        if role not in ("admin", "authority", "citizen"):
            raise HTTPException(status_code=403, detail="Your role cannot modify civic issues.")
        if role == "citizen":
            if str(existing.get("reporter_id")) != current_user["sub"]:
                raise HTTPException(status_code=403, detail="You can only edit issues you submitted.")
            allowed_citizen_fields = {"title", "description", "location", "address", "latitude", "longitude", "category", "subcategory"}
            if set(fields) - allowed_citizen_fields:
                raise HTTPException(status_code=403, detail="Citizens may only edit complaint details.")
            if existing["status"] in ("resolved", "archived"):
                raise HTTPException(status_code=409, detail="Closed issues cannot be edited.")
        if role == "authority":
            if str(existing.get("assigned_authority_id")) != current_user["sub"]:
                raise HTTPException(status_code=403, detail="You can only update issues assigned to you.")
            allowed_authority_fields = {"status", "resolution_note", "resolution_proof_url"}
            if set(fields) - allowed_authority_fields:
                raise HTTPException(status_code=403, detail="Authorities may only update status and resolution details.")
            if existing["status"] in ("resolved", "archived"):
                raise HTTPException(status_code=409, detail="Closed issues cannot be changed by authorities.")
        if payload.assigned_authority_id is not None:
            cursor.execute(
                "SELECT 1 FROM users WHERE id = %s AND role = 'authority' AND is_active = TRUE AND COALESCE(is_suspended, FALSE) = FALSE",
                (payload.assigned_authority_id,)
            )
            if not cursor.fetchone():
                raise HTTPException(status_code=400, detail="Select an active authority account.")

        # 2. Detect resolution transition
        is_resolving = (
            payload.status is not None 
            and payload.status.value == "resolved" 
            and existing["status"] != "resolved"
        )

        # 3. Set resolved_at timestamp on first resolution
        if is_resolving and not existing.get("resolved_at"):
            fields["resolved_at"] = datetime.now(timezone.utc)

        # 4. EXECUTE the UPDATE
        set_clauses = ", ".join(f"{k} = %s" for k in fields)
        values = list(fields.values()) + [issue_id]

        cursor.execute(
            f"UPDATE issues SET {set_clauses}, updated_at = NOW() WHERE id = %s RETURNING *",
            values
        )
        updated = dict(cursor.fetchone())

        # 5. Record history for each changed field
        for field, new_val in fields.items():
            old_val = existing.get(field)
            if str(old_val) != str(new_val):
                _add_issue_history(
                    cursor, issue_id, 
                    action_type="status_change" if field == "status" else "field_update", 
                    actor_id=current_user["sub"],
                    actor_role=role,
                    note=f"Update {field.replace('_', ' ')}",
                    old_val={field: str(old_val) if old_val is not None else None},
                    new_val={field: str(new_val) if new_val is not None else None}
                )

        # 6. Admin audit log
        if role == "admin":
            cursor.execute(
                "INSERT INTO admin_audit_logs (admin_id, entity_type, entity_id, action, old_value, new_value) VALUES (%s, 'issue', %s, %s, %s, %s)",
                (
                    current_user["sub"], issue_id, "issue_update", 
                    json.dumps({k: str(existing.get(k)) for k in fields}), 
                    json.dumps({k: str(v) for k, v in fields.items()})
                )
            )

        # 7. Resolution rewards & activity sync
        reporter_id = str(existing["reporter_id"])
        
        if is_resolving:
            # Reward cache and ledger are part of this same transaction.
            award_credits(
                user_id=reporter_id,
                issue_id=issue_id,
                action_type="issue_resolved",
                points=50,
                description=f"Issue resolved: {existing['title'][:60]}",
                cursor=cursor
            )
        else:
            # For non-resolving updates, we still log to activity ledger (sans points)
            cursor.execute(
                """
                INSERT INTO citizen_activity (user_id, issue_id, action, credits_delta, note, created_at)
                VALUES (%s, %s, %s, %s, %s, NOW())
                """,
                (
                    reporter_id,
                    issue_id,
                    f"Issue {payload.status.value if payload.status else 'updated'}", 
                    0, 
                    f"Status: {payload.status.value if payload.status else 'Modified'} | Note: {payload.resolution_note or 'Admin update'}"
                )
            )

        # Keep the audit record in the same transaction as the issue update.
        log_event(
            issue_id=issue_id,
            event_type="updated",
            actor_id=current_user["sub"],
            old_value={k: str(existing.get(k, "")) for k in fields if k in existing},
            new_value={k: str(v) for k, v in fields.items()},
            cursor=cursor,
        )

    # Priority recalculation is safe after the atomic state transition.
    from services.priority import recalculate_issue_priority
    recalculate_issue_priority(issue_id)
    
    # ── EMAIL NOTIFICATION ──
    try:
        with get_db() as cursor:
            # Fetch reporter info
            cursor.execute(
                "SELECT u.email, u.full_name, u.username FROM users u JOIN issues i ON i.reporter_id = u.id WHERE i.id = %s",
                (issue_id,)
            )
            user = cursor.fetchone()
            # Fetch admin/authority name
            cursor.execute("SELECT full_name, username FROM users WHERE id = %s", (current_user["sub"],))
            admin_row = cursor.fetchone()
            admin_name = (admin_row["full_name"] or admin_row["username"]) if admin_row else 'Admin'

            if user:
                email_data = {**updated, "old_status": str(existing.get("status"))}
                for k in ["created_at", "updated_at", "resolved_at"]:
                    if email_data.get(k) and hasattr(email_data[k], "isoformat"):
                        email_data[k] = email_data[k].isoformat()
                
                send_issue_update_email(
                    background_tasks=background_tasks,
                    to_email=user["email"],
                    name=user["full_name"] or user["username"],
                    issue_data=email_data,
                    admin_note=payload.resolution_note,
                    updated_by_name=admin_name
                )
    except Exception as e:
        print("[EMAIL] Issue update notification could not be scheduled.")

    return {
        "success": True,
        "message": "Issue updated successfully",
        "data": _serialize_issue(updated, show_email=True)
    }


def _require_issue_owner_or_staff(cursor, issue_id: str, current_user: dict):
    """Guard issue history/evidence endpoints against cross-user enumeration."""
    cursor.execute(
        "SELECT reporter_id, visibility, assigned_authority_id FROM issues WHERE id = %s",
        (issue_id,)
    )
    issue = cursor.fetchone()
    if not issue:
        raise HTTPException(status_code=404, detail="Issue not found.")
    role = current_user.get("role")
    if role == "admin":
        return issue
    if role == "authority" and str(issue.get("assigned_authority_id")) == current_user.get("sub"):
        return issue
    if str(issue["reporter_id"]) != current_user.get("sub"):
        raise HTTPException(status_code=403, detail="You can only access evidence for your own or assigned issues.")
    return issue


# ── OPERATIONAL ACTIONS ───────────────────────────────────────

def _add_issue_history(cursor, issue_id: str, action_type: str, actor_id: str, actor_role: str, note: Optional[str] = None, old_val = None, new_val = None):
    """Internal helper to record issue transitions."""
    import json
    cursor.execute(
        """
        INSERT INTO issue_history (issue_id, action_type, actor_id, actor_role, note, old_value, new_value)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            issue_id, 
            action_type, 
            actor_id, 
            actor_role, 
            note, 
            json.dumps(old_val) if old_val else None, 
            json.dumps(new_val) if new_val else None
        )
    )

@router.get("/{issue_id}/history", response_model=DataResponse[list])
def get_issue_history(issue_id: str, current_user: dict = Depends(get_current_user)):
    """Retrieve full audit trail of an issue."""
    with get_db() as cursor:
        _require_issue_owner_or_staff(cursor, issue_id, current_user)
        cursor.execute(
            """
            SELECT h.*, u.username as actor_name, u.role as actor_role
            FROM issue_history h
            LEFT JOIN users u ON h.actor_id = u.id
            WHERE h.issue_id = %s
            ORDER BY h.created_at DESC
            """,
            (issue_id,)
        )
        rows = cursor.fetchall()
    
    results = []
    for r in rows:
        item = dict(r)
        item["id"] = str(item["id"])
        item["issue_id"] = str(item["issue_id"])
        if item.get("actor_id"): item["actor_id"] = str(item["actor_id"])
        if item.get("created_at") and hasattr(item["created_at"], "isoformat"):
            item["created_at"] = item["created_at"].isoformat()
        results.append(item)
    
    return {
        "success": True,
        "data": results
    }

@router.get("/{issue_id}/attachments", response_model=DataResponse[list])
def get_issue_attachments(issue_id: str, current_user: dict = Depends(get_current_user)):
    """Retrieve all evidence/attachments for an issue."""
    with get_db() as cursor:
        _require_issue_owner_or_staff(cursor, issue_id, current_user)
        cursor.execute(
            "SELECT * FROM issue_attachments WHERE issue_id = %s ORDER BY created_at DESC",
            (issue_id,)
        )
        rows = cursor.fetchall()
    
    results = []
    for r in rows:
        item = dict(r)
        item["id"] = str(item["id"])
        item["issue_id"] = str(item["issue_id"])
        if item.get("uploaded_by"): item["uploaded_by"] = str(item["uploaded_by"])
        if item.get("created_at") and hasattr(item["created_at"], "isoformat"):
            item["created_at"] = item["created_at"].isoformat()
        results.append(item)
    return {
        "success": True,
        "data": results
    }

class AssignPayload(BaseModel):
    authority_id: str
    note: Optional[str] = None

@router.post("/{issue_id}/assign", response_model=MessageResponse)
def assign_issue(issue_id: str, payload: AssignPayload, background_tasks: BackgroundTasks, current_user: dict = Depends(require_roles("admin"))):
    """Only administrators can assign issues to an active authority."""
    with get_db() as cursor:
        cursor.execute("SELECT status, assigned_authority_id, reporter_id FROM issues WHERE id = %s FOR UPDATE", (issue_id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Issue not found")
        cursor.execute(
            "SELECT id FROM users WHERE id = %s AND role = 'authority' AND is_active = TRUE AND COALESCE(is_suspended, FALSE) = FALSE",
            (payload.authority_id,)
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=400, detail="Select an active authority account.")

        cursor.execute(
            "UPDATE issues SET assigned_authority_id = %s, status = 'assigned', updated_at = NOW() WHERE id = %s",
            (payload.authority_id, issue_id)
        )
        _add_issue_history(
            cursor, issue_id, "assigned", current_user["sub"], current_user["role"],
            note=payload.note,
            old_val={"authority_id": str(existing["assigned_authority_id"]) if existing["assigned_authority_id"] else None},
            new_val={"authority_id": payload.authority_id}
        )
        # 🔗 SYNC: Push update to citizen activity ledger
        cursor.execute(
            """
            INSERT INTO citizen_activity (user_id, action, credits_delta, note, created_at)
            VALUES (%s, %s, %s, %s, NOW())
            """,
            (
                str(existing["reporter_id"]), 
                "Issue assigned", 
                0, 
                f"Status: Assigned | Note: {payload.note or 'Assigned to an official'}"
            )
        )
        
    # ── EMAIL NOTIFICATION ──
    try:
        with get_db() as cursor:
            cursor.execute(
                """
                SELECT i.*, u.email, u.full_name, u.username 
                FROM issues i 
                JOIN users u ON i.reporter_id = u.id 
                WHERE i.id = %s
                """,
                (issue_id,)
            )
            row = cursor.fetchone()
            # Fetch admin/authority name
            cursor.execute("SELECT full_name, username FROM users WHERE id = %s", (current_user["sub"],))
            admin_row = cursor.fetchone()
            admin_name = (admin_row["full_name"] or admin_row["username"]) if admin_row else 'Admin'

            if row:
                issue_data = dict(row)
                issue_data["old_status"] = str(existing["status"])
                for k in ["created_at", "updated_at", "resolved_at"]:
                    if issue_data.get(k) and hasattr(issue_data[k], "isoformat"):
                        issue_data[k] = issue_data[k].isoformat()
                
                send_issue_update_email(
                    background_tasks=background_tasks,
                    to_email=issue_data["email"],
                    name=issue_data["full_name"] or issue_data["username"],
                    issue_data=issue_data,
                    admin_note=payload.note,
                    updated_by_name=admin_name
                )
    except Exception:
        print("[EMAIL] Issue update notification could not be scheduled.")

    return {
        "success": True,
        "message": "Issue assigned successfully"
    }

@router.post("/{issue_id}/escalate", response_model=MessageResponse)
def escalate_issue(issue_id: str, background_tasks: BackgroundTasks, note: Optional[str] = Query(None), current_user: dict = Depends(require_roles("admin", "authority"))):
    """Escalate an issue."""
    with get_db() as cursor:
        cursor.execute("SELECT status, escalation_level, reporter_id, assigned_authority_id FROM issues WHERE id = %s FOR UPDATE", (issue_id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Issue not found")
        if current_user["role"] == "authority" and str(existing["assigned_authority_id"]) != current_user["sub"]:
            raise HTTPException(status_code=403, detail="You can only escalate issues assigned to you.")
        if existing["status"] in ("resolved", "archived") or (existing["escalation_level"] or 0) >= 3:
            raise HTTPException(status_code=409, detail="Issue cannot be escalated further.")
        new_level = (existing["escalation_level"] or 0) + 1
        cursor.execute(
            "UPDATE issues SET status = 'escalated', escalation_level = %s, updated_at = NOW() WHERE id = %s",
            (new_level, issue_id)
        )
        _add_issue_history(
            cursor, issue_id, "escalated", current_user["sub"], current_user["role"],
            note=note,
            old_val={"status": existing["status"], "level": existing["escalation_level"]},
            new_val={"status": "escalated", "level": new_level}
        )
        # 🔗 SYNC: Push update to citizen activity ledger
        cursor.execute(
            """
            INSERT INTO citizen_activity (user_id, action, credits_delta, note, created_at)
            VALUES (%s, %s, %s, %s, NOW())
            """,
            (
                str(existing["reporter_id"]), 
                "Issue escalated", 
                0, 
                f"Status: Escalated to Level {new_level} | Note: {note or 'Escalated by Admin'}"
            )
        )
        
    # ── EMAIL NOTIFICATION ──
    try:
        with get_db() as cursor:
            cursor.execute(
                """
                SELECT i.*, u.email, u.full_name, u.username 
                FROM issues i 
                JOIN users u ON i.reporter_id = u.id 
                WHERE i.id = %s
                """,
                (issue_id,)
            )
            row = cursor.fetchone()
            # Fetch admin/authority name
            cursor.execute("SELECT full_name, username FROM users WHERE id = %s", (current_user["sub"],))
            admin_row = cursor.fetchone()
            admin_name = (admin_row["full_name"] or admin_row["username"]) if admin_row else 'Admin'

            if row:
                issue_data = dict(row)
                issue_data["old_status"] = str(existing["status"])
                for k in ["created_at", "updated_at", "resolved_at"]:
                    if issue_data.get(k) and hasattr(issue_data[k], "isoformat"):
                        issue_data[k] = issue_data[k].isoformat()
                
                send_issue_update_email(
                    background_tasks=background_tasks,
                    to_email=issue_data["email"],
                    name=issue_data["full_name"] or issue_data["username"],
                    issue_data=issue_data,
                    admin_note=note,
                    updated_by_name=admin_name
                )
    except Exception as e:
        print("[EMAIL] Issue notification could not be scheduled.")

    return {
        "success": True,
        "message": "Issue escalated successfully"
    }

@router.post("/{issue_id}/resolve", response_model=MessageResponse)
def resolve_issue(issue_id: str, background_tasks: BackgroundTasks, note: Optional[str] = Query(None), current_user: dict = Depends(require_roles("admin", "authority"))):
    """Resolve an issue."""
    with get_db() as cursor:
        cursor.execute("SELECT status, reporter_id, assigned_authority_id FROM issues WHERE id = %s FOR UPDATE", (issue_id,))
        existing = cursor.fetchone()
        if not existing:
            raise HTTPException(status_code=404, detail="Issue not found.")
        if current_user["role"] == "authority" and str(existing["assigned_authority_id"]) != current_user["sub"]:
            raise HTTPException(status_code=403, detail="You can only resolve issues assigned to you.")
        if existing["status"] in ("resolved", "archived"):
            raise HTTPException(status_code=409, detail="Issue is already closed.")
        cursor.execute(
            "UPDATE issues SET status = 'resolved', resolution_note = %s, resolved_at = NOW(), updated_at = NOW() WHERE id = %s AND status NOT IN ('resolved', 'archived') RETURNING id",
            (note, issue_id)
        )
        if not cursor.fetchone():
            raise HTTPException(status_code=409, detail="Issue was resolved by another request.")
        _add_issue_history(
            cursor, issue_id, "resolved", current_user["sub"], current_user["role"],
            note=note
        )
        # Award credits
        award_credits(
            user_id=str(existing["reporter_id"]),
            issue_id=issue_id,
            action_type="issue_resolved",
            points=50,
            description=f"Issue resolved: {issue_id}",
            cursor=cursor
        )
        
    # ── EMAIL NOTIFICATION ──
    try:
        with get_db() as cursor:
            cursor.execute(
                """
                SELECT i.*, u.email, u.full_name, u.username 
                FROM issues i 
                JOIN users u ON i.reporter_id = u.id 
                WHERE i.id = %s
                """,
                (issue_id,)
            )
            row = cursor.fetchone()
            # Fetch admin/authority name
            cursor.execute("SELECT full_name, username FROM users WHERE id = %s", (current_user["sub"],))
            admin_row = cursor.fetchone()
            admin_name = (admin_row["full_name"] or admin_row["username"]) if admin_row else 'Admin'

            if row:
                issue_data = dict(row)
                issue_data["old_status"] = str(existing["status"])
                for k in ["created_at", "updated_at", "resolved_at"]:
                    if issue_data.get(k) and hasattr(issue_data[k], "isoformat"):
                        issue_data[k] = issue_data[k].isoformat()
                
                send_issue_update_email(
                    background_tasks=background_tasks,
                    to_email=issue_data["email"],
                    name=issue_data["full_name"] or issue_data["username"],
                    issue_data=issue_data,
                    admin_note=note,
                    updated_by_name=admin_name
                )
    except Exception as e:
        print("[EMAIL] Issue resolution notification could not be scheduled.")

    return {
        "success": True,
        "message": "Issue resolved successfully"
    }

@router.post("/{issue_id}/archive", response_model=MessageResponse)
def archive_issue(issue_id: str, current_user: dict = Depends(require_roles("admin"))):
    """Archive an issue. Admin only."""
    with get_db() as cursor:
        cursor.execute("SELECT reporter_id FROM issues WHERE id = %s", (issue_id,))
        existing = cursor.fetchone()
        if not existing: raise HTTPException(status_code=404, detail="Issue not found")
        
        cursor.execute("UPDATE issues SET status = 'archived', is_archived = TRUE, updated_at = NOW() WHERE id = %s", (issue_id,))
        _add_issue_history(cursor, issue_id, "archived", current_user["sub"], current_user["role"])
        
        # 🔗 SYNC: Push update to citizen activity ledger
        cursor.execute(
            """
            INSERT INTO citizen_activity (user_id, action, credits_delta, note, created_at)
            VALUES (%s, %s, %s, %s, NOW())
            """,
            (
                str(existing["reporter_id"]), 
                "Issue archived", 
                0, 
                "Status: Archived | Note: Moved to archives"
            )
        )
    return {
        "success": True,
        "message": "Issue archived successfully"
    }
