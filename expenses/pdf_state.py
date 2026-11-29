"""The claim values a stored PDF was drawn from.

The PDF is a copy of the claim, so a stored document only means something while
the claim still holds the values it was rendered with. Both the worker and the
serving side need the same answer to "does this file match the record?", so the
field list and the fingerprint live here rather than in the worker.
"""

import hashlib
import json

# The values the claim page and the signing block are drawn from. A build that
# finishes after one of them changed is stale, and a stored PDF is only offered
# for download while these still match.
RENDERED_FIELDS = (
    "recipient_name",
    "description",
    "amount",
    "payment_method",
    "bank_account",
    "status",
    "reviewed_at",
    "signature_id",
    "signed_by_id",
    "treasurer_signature_date",
)


def render_state(expense) -> dict:
    return {field: getattr(expense, field) for field in RENDERED_FIELDS}


def state_digest(state: dict) -> str:
    """Fingerprint a render state, stable across processes and restarts."""
    payload = json.dumps({key: str(value) for key, value in state.items()}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
