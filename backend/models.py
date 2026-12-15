"""
RESOLVIT - Pydantic Models
Request/Response schemas for all API endpoints
"""
from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import Optional, List, Any, Literal
from datetime import datetime
from uuid import UUID
from enum import Enum


# ── Enums ─────────────────────────────────────────────────────
class UserRole(str, Enum):
    citizen      = "citizen"
    authority    = "authority"
    admin        = "admin"
    ngo          = "ngo"
    ngo_operator = "ngo_operator"

class IssueCategory(str, Enum):
    Roads       = "Roads"
    Water       = "Water"
    Electricity = "Electricity"
    Sanitation  = "Sanitation"
    Safety      = "Safety"
    Environment = "Environment"
    Other       = "Other"

class IssueStatus(str, Enum):
    reported    = "reported"
    verified    = "verified"
    clustered   = "clustered"
    assigned    = "assigned"
    in_progress = "in_progress"
    escalated   = "escalated"
    resolved    = "resolved"
    archived    = "archived"

class ReportStatus(str, Enum):
    submitted            = "submitted"
    under_review         = "under_review"
    clarification_needed = "clarification_needed"
    ngo_assigned         = "ngo_assigned"
    in_progress          = "in_progress"
    awaiting_admin_review = "awaiting_admin_review"
    resolved             = "resolved"
    closed               = "closed"
    rejected             = "rejected"


# ── Auth Schemas ──────────────────────────────────────────────
class UserRegister(BaseModel):
    username:   str = Field(..., min_length=3, max_length=64)
    email:      EmailStr
    password:   str = Field(..., min_length=8, max_length=128)
    role:       UserRole = UserRole.citizen
    full_name:  Optional[str] = None
    department: Optional[str] = None

    @field_validator("password")
    @classmethod
    def password_strength(cls, v):
        if len(v.encode("utf-8")) > 72:
            raise ValueError("Password must not exceed 72 UTF-8 bytes.")
        if not any(c.isupper() for c in v):
            raise ValueError("Password must contain at least one uppercase letter")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain at least one digit")
        return v


class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=128)

    @field_validator("password")
    @classmethod
    def validate_password_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > 72:
            raise ValueError("Password must not exceed 72 UTF-8 bytes.")
        return value


class OAuthLogin(BaseModel):
    id_token: str = Field(..., min_length=20, max_length=8192)
    provider: Literal["auth0"] = "auth0"


class TokenResponse(BaseModel):
    access_token: str
    token_type:   str = "bearer"
    role:         str
    user_id:      str
    username:     str
    department:   Optional[str] = None


class UserResponse(BaseModel):
    id:              str
    username:        str
    email:           Optional[str] = None
    role:            str
    full_name:       Optional[str]
    department:      Optional[str]
    auth_provider:   Optional[str] = 'database'
    profile_picture: Optional[str] = None
    trust_score:     Optional[int] = 100
    points_cache:    Optional[int] = 0
    rank:            Optional[str] = "New Citizen"
    is_suspended:    Optional[bool] = False
    created_at:      Optional[datetime]


# ── Issue Schemas ─────────────────────────────────────────────
class IssueCreate(BaseModel):
    title:       str = Field(..., min_length=10, max_length=256)
    description: str = Field(..., min_length=20)
    category:    IssueCategory
    subcategory: Optional[str] = None
    latitude:    Optional[float] = Field(None, ge=-90, le=90)
    longitude:   Optional[float] = Field(None, ge=-180, le=180)
    location_text: Optional[str] = None
    address:     Optional[str] = None
    urgency:     int = Field(3, ge=1, le=5)
    severity:    int = Field(3, ge=1, le=5)
    impact_scale: int = Field(1, ge=1)
    image_url:   Optional[str] = None
    safety_risk_probability: float = Field(0.1, ge=0.0, le=1.0)
    source:      str = "web"
    user_id:     Optional[str] = None


class IssueUpdate(BaseModel):
    title:                  Optional[str] = None
    description:            Optional[str] = None
    status:                 Optional[IssueStatus] = None
    urgency:                Optional[int] = Field(None, ge=1, le=5)
    severity:               Optional[int] = Field(None, ge=1, le=5)
    impact_scale:           Optional[int] = Field(None, ge=1)
    category:               Optional[IssueCategory] = None
    subcategory:            Optional[str] = None
    assigned_authority_id:  Optional[str] = None
    resolution_note:        Optional[str] = None
    resolution_proof_url:   Optional[str] = None
    safety_risk_probability: Optional[float] = Field(None, ge=0.0, le=1.0)
    is_fake:                Optional[bool] = None
    is_archived:            Optional[bool] = None
    latitude:               Optional[float] = Field(None, ge=-90, le=90)
    longitude:              Optional[float] = Field(None, ge=-180, le=180)
    sla_due_at:             Optional[datetime] = None
    priority_score:         Optional[float] = None
    escalation_level:       Optional[int] = Field(None, ge=0, le=3)


class IssueResponse(BaseModel):
    id:                     str
    tracking_id:            Optional[str] = None
    title:                  str
    description:            str
    category:               str
    subcategory:            Optional[str] = None
    latitude:               Optional[float]
    longitude:              Optional[float]
    address:                Optional[str] = None
    ward:                   Optional[str] = None
    district:               Optional[str] = None
    state:                  Optional[str] = None
    pincode:                Optional[str] = None
    urgency:                int
    severity:               Optional[int] = 3
    impact_scale:           int
    image_url:              Optional[str]
    status:                 str
    priority_score:         float
    ai_risk:                Optional[float] = 0.0
    civic_impact_score:     Optional[float] = 0.0
    safety_risk_probability: float
    cluster_id:             Optional[str]
    reporter_id:            str
    reporter_name:          Optional[str] = None
    reporter_full_name:     Optional[str] = None
    assigned_authority_id:  Optional[str]
    authority_name:         Optional[str] = None
    authority_full_name:    Optional[str] = None
    authority_department:   Optional[str] = None
    reporter_email:         Optional[str] = None
    resolution_note:        Optional[str]
    resolution_proof_url:   Optional[str]
    created_at:             datetime
    updated_at:             datetime
    resolved_at:            Optional[datetime]
    sla_hours:              Optional[int] = 48
    sla_expires_at:         Optional[str] = None
    sla_due_at:             Optional[str] = None
    sla_seconds_remaining:  Optional[float] = None
    sla_breached:           Optional[bool] = False
    days_unresolved:        Optional[float] = None
    support_count:          Optional[int] = 0
    upvotes:                Optional[int] = 0
    report_count:           Optional[int] = 1
    escalation_level:       Optional[int] = 0
    source:                 Optional[str] = "web"
    visibility:             Optional[str] = "public"
    is_fake:                Optional[bool] = False
    is_archived:            Optional[bool] = False


# ── Metrics Schemas ───────────────────────────────────────────
class AuthorityMetricsResponse(BaseModel):
    authority_id:       str
    username:           str
    full_name:          Optional[str]
    department:         Optional[str]
    total_assigned:     int
    total_resolved:     int
    total_escalated:    int
    avg_response_time:  float
    avg_resolution_time: float
    resolution_rate:    float
    escalation_rate:    float
    performance_score:  float


# ── Audit Log Schema ──────────────────────────────────────────
class AuditLogResponse(BaseModel):
    id:             str
    issue_id:       str
    event_type:     str
    actor_id:       Optional[str]
    old_value:      Optional[Any]
    new_value:      Optional[Any]
    hash:           str
    previous_hash:  Optional[str]
    timestamp:      datetime


# ── Generic Responses ──────────────────────────────────────────
class MessageResponse(BaseModel):
    success: bool = True
    message: str
    detail:  Optional[Any] = None

from typing import TypeVar, Generic
T = TypeVar("T")

class DataResponse(BaseModel, Generic[T]):
    success: bool = True
    message: Optional[str] = None
    data:    T


# ── Feedback Schemas ──────────────────────────────────────────
class AppFeedbackCreate(BaseModel):
    ui_rating:         int = Field(..., ge=1, le=5)
    ux_rating:         int = Field(..., ge=1, le=5)
    experience_rating: int = Field(..., ge=1, le=5)
    comment:           Optional[str] = None


# ── Resolvit Care Schemas ─────────────────────────────────────
class NGOCreate(BaseModel):
    name:             str = Field(..., min_length=3)
    slug:             str = Field(..., min_length=3)
    description:      Optional[str] = None
    specialization:   Optional[str] = None
    contact_name:     Optional[str] = None
    contact_email:    Optional[EmailStr] = None
    contact_phone:    Optional[str] = None
    operating_region: Optional[str] = None
    district:         Optional[str] = None
    address:          Optional[str] = None
    is_active:        bool = True

class NGOUpdate(BaseModel):
    name:             Optional[str] = None
    slug:             Optional[str] = None
    description:      Optional[str] = None
    specialization:   Optional[str] = None
    contact_name:     Optional[str] = None
    contact_email:    Optional[EmailStr] = None
    contact_phone:    Optional[str] = None
    operating_region: Optional[str] = None
    district:         Optional[str] = None
    address:          Optional[str] = None
    is_active:        Optional[bool] = None

class NGOResponse(BaseModel):
    id:               str
    name:             str
    slug:             str
    description:      Optional[str]
    specialization:   Optional[str]
    contact_name:     Optional[str]
    contact_email:    Optional[str]
    contact_phone:    Optional[str]
    operating_region: Optional[str]
    district:         Optional[str]
    address:          Optional[str]
    is_active:        bool
    created_by_admin_id: Optional[str] = None
    officer_count:    Optional[int] = 0
    created_at:       datetime
    updated_at:       datetime

class ReportCreate(BaseModel):
    title:         str = Field(..., min_length=5)
    description:   str = Field(..., min_length=10)
    category:      str
    subcategory:   Optional[str] = None
    location_text: Optional[str] = None
    district:      Optional[str] = None
    ward:          Optional[str] = None
    latitude:      Optional[float] = None
    longitude:     Optional[float] = None
    urgency_score: Optional[int] = 3
    severity_level: Optional[int] = 3

class ReportResponse(BaseModel):
    id:             str
    complaint_code: str
    user_id:        str
    title:          str
    description:    str
    category:       str
    subcategory:    Optional[str]
    location_text:  Optional[str]
    district:       Optional[str]
    ward:           Optional[str]
    latitude:       Optional[float]
    longitude:      Optional[float]
    urgency_score:  Optional[int]
    severity_level: Optional[int]
    status:         str
    assigned_ngo_id: Optional[str]
    assigned_admin_id: Optional[str]
    resolution_summary: Optional[str]
    latest_public_update: Optional[str]
    created_at:     datetime
    updated_at:     datetime
    resolved_at:    Optional[datetime]
    closed_at:      Optional[datetime]

class ReportStatusUpdate(BaseModel):
    status:        ReportStatus
    change_reason: Optional[str] = None
    note:          Optional[str] = None

class ReportAssignNGO(BaseModel):
    ngo_id:            str
    assignment_reason: Optional[str] = None

class ReportDispatchEmail(BaseModel):
    subject: str
    body:    str

class ReportNoteCreate(BaseModel):
    note_type:        Optional[str] = "general"
    visibility_scope: Optional[str] = "internal"
    body:             str

class ReportResolve(BaseModel):
    resolution_summary: str
    send_email:         bool = True


class NGOOperatorCreate(BaseModel):
    ngo_id:          str
    user_id:         Optional[str] = None
    email:           Optional[str] = None
    role_within_ngo: Optional[str] = "member"


class NGOOperatorResponse(BaseModel):
    id:              str
    ngo_id:          str
    user_id:         str
    username:        Optional[str] = None
    email:           Optional[str] = None
    full_name:       Optional[str] = None
    role_within_ngo: str
    is_active:       bool
    created_at:      datetime


# ── Broadcast Alert Schemas ───────────────────────────────────
class BroadcastAlertCreate(BaseModel):
    title:         str = Field(..., min_length=3)
    message:       str = Field(..., min_length=5)
    severity:      str = "info"   # info, warning, critical
    target_region: Optional[str] = None
    target_role:   str = "all"    # all, citizen, ngo, volunteer

class BroadcastAlertResponse(BaseModel):
    id:                  str
    title:               str
    message:             str
    severity:            str
    target_region:       Optional[str]
    target_role:         str
    created_by_admin_id: Optional[str]
    created_at:          datetime


# ── Volunteer Schemas ─────────────────────────────────────────
class VolunteerCreate(BaseModel):
    full_name:           str = Field(..., min_length=2)
    email:               EmailStr
    phone:               Optional[str] = None
    skills:              Optional[str] = None
    languages:           Optional[str] = None
    current_region:      Optional[str] = None
    ngo_id:              Optional[str] = None
    availability_status: str = "available"

class VolunteerResponse(BaseModel):
    id:                  str
    ngo_id:              Optional[str]
    full_name:           str
    email:               str
    phone:               Optional[str]
    skills:              Optional[str]
    languages:           Optional[str]
    availability_status: str
    current_region:      Optional[str]
    is_verified:         bool
    created_at:          datetime
    updated_at:          datetime


# ── NGO Assignment Workflow Schemas ───────────────────────────
class NGOAssignmentCreate(BaseModel):
    ngo_name: str
    contact_person_name: str
    email: EmailStr
    phone: Optional[str] = None
    location: Optional[str] = None
    admin_message: Optional[str] = None


class NGOUpdateStatus(BaseModel):
    status: Literal["Assigned", "Accepted", "In Progress", "Solved", "Rejected"]
    update_message: Optional[str] = Field(None, max_length=2000)
    proof_image_url: Optional[str] = Field(None, max_length=2048)
