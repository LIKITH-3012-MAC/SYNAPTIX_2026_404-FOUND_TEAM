"""
RESOLVIT - Blockchain Simulation Service
SHA-256 based immutable audit log (append-only chain)
"""
import hashlib
import json
from datetime import datetime, timezone
from database import get_db


def _compute_hash(previous_hash: str, payload: dict) -> str:
    """Compute SHA-256 hash of (previous_hash + serialized payload)."""
    raw = previous_hash + json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def _get_last_hash(cursor, issue_id: str) -> str:
    """Retrieve the hash of the most recent audit log for an issue."""
    cursor.execute(
        "SELECT hash FROM audit_logs WHERE issue_id = %s ORDER BY timestamp DESC, id DESC LIMIT 1",
        (issue_id,)
    )
    row = cursor.fetchone()
    return row["hash"] if row else "0" * 64  # Genesis block


def log_event(
    issue_id: str,
    event_type: str,
    actor_id: str = None,
    old_value: dict = None,
    new_value: dict = None,
    title: str = "",
    description: str = ""
):
    """
    Append a new immutable audit event to the blockchain log.
    Each entry is chained to the previous via SHA-256 hash.
    """
    with get_db() as cursor:
        # Serialize writes per issue so concurrent events cannot fork the chain.
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (str(issue_id),)
        )
        previous_hash = _get_last_hash(cursor, issue_id)

        # Hash payload — must match exactly what verify_chain_integrity reconstructs.
        # title/description are NOT included because they are not stored in the DB
        # and therefore cannot be recovered during chain verification.
        payload = {
            "issue_id":   str(issue_id),
            "event_type": event_type,
            "actor_id":   str(actor_id) if actor_id else None,
            "old_value":  old_value,
            "new_value":  new_value,
            "timestamp":  datetime.now(timezone.utc).isoformat(timespec="microseconds")
        }

        computed_hash = _compute_hash(previous_hash, payload)

        cursor.execute(
            """
            INSERT INTO audit_logs
                (issue_id, event_type, actor_id, old_value, new_value, hash, previous_hash, timestamp)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                issue_id,
                event_type,
                actor_id,
                json.dumps(old_value, default=str) if old_value else None,
                json.dumps(new_value, default=str) if new_value else None,
                computed_hash,
                previous_hash,
                payload["timestamp"]
            )
        )

    return computed_hash


def get_audit_chain(issue_id: str) -> list:
    """Return the full immutable audit chain for an issue."""
    with get_db() as cursor:
        cursor.execute(
            """
            SELECT al.*, u.username as actor_name
            FROM audit_logs al
            LEFT JOIN users u ON al.actor_id = u.id
            WHERE al.issue_id = %s
            ORDER BY al.timestamp ASC, al.id ASC
            """,
            (issue_id,)
        )
        return [dict(row) for row in cursor.fetchall()]


def verify_chain_integrity(issue_id: str) -> dict:
    """
    Verify that the audit chain has not been tampered with.
    Re-computes each hash and checks against stored value.
    """
    chain = get_audit_chain(issue_id)
    if not chain:
        return {"valid": True, "blocks": 0, "tampered_at": None}

    prev_hash = "0" * 64
    for i, block in enumerate(chain):
        # Reconstruct the exact same payload that was hashed in log_event.
        # Use strftime to match the format used in log_event.
        ts = block["timestamp"]
        if isinstance(ts, datetime):
            normalized_ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
        else:
            normalized_ts = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            if normalized_ts.tzinfo is None:
                normalized_ts = normalized_ts.replace(tzinfo=timezone.utc)
        ts_str = normalized_ts.astimezone(timezone.utc).isoformat(timespec="microseconds")

        payload = {
            "issue_id":   str(block["issue_id"]),
            "event_type": block["event_type"],
            "actor_id":   str(block["actor_id"]) if block.get("actor_id") else None,
            "old_value":  block.get("old_value"),
            "new_value":  block.get("new_value"),
            "timestamp":  ts_str
        }
        expected = _compute_hash(prev_hash, payload)
        if expected != block["hash"]:
            # Backward compatibility for legacy entries hashed at second precision.
            legacy_payload = dict(payload)
            legacy_payload["timestamp"] = normalized_ts.strftime("%Y-%m-%dT%H:%M:%S")
            expected = _compute_hash(prev_hash, legacy_payload)
        if expected != block["hash"]:
            return {"valid": False, "blocks": len(chain), "tampered_at": i}
        prev_hash = block["hash"]

    return {"valid": True, "blocks": len(chain), "tampered_at": None}
