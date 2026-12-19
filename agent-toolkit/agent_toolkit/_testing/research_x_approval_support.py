import socket


def approval_input(**changes: object) -> dict[str, object]:
    return {
        "approval_id": "approval-initial",
        "host": socket.gethostname(),
        "billing_start": "2026-11-01T00:00:00+00:00",
        "billing_end": "2026-12-01T00:00:00+00:00",
        "expires_at": "2026-12-01T00:00:00+00:00",
        "weekly_cap": 10000,
        "weekly_spent": 0,
        "billing_cap": 10000,
        "billing_spent": 0,
        "unconfirmed": 0,
        "post_price": 1,
        "user_price": 5,
        "uncertain_slot": None,
    } | changes
