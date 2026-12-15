from datetime import datetime, timedelta, timezone

from services.priority import calculate_priority


def test_priority_matches_documented_weighted_formula():
    now = datetime.now(timezone.utc)
    score = calculate_priority(
        impact_scale=500,
        urgency=5,
        created_at=now - timedelta(days=15),
        resolved_at=now,
        safety_risk_probability=0.5,
    )
    # 20 impact + 30 urgency + 10 elapsed-time + 5 safety = 65.
    assert score == 65.0


def test_priority_is_clamped_to_documented_range():
    now = datetime.now(timezone.utc)
    score = calculate_priority(
        impact_scale=100000,
        urgency=99,
        created_at=now - timedelta(days=1000),
        safety_risk_probability=4.0,
    )
    assert 0.0 <= score <= 100.0
    assert score == 100.0
