"""Parent account endpoints (F2)."""

from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException

from .. import db
from ..config import settings
from ..deps import CurrentParent
from ..schemas import LockSet, LockVerify, ParentUpdate
from ..security import check_lock_password, hash_lock_password
from ..seed import SENSITIVITY_CATEGORIES
from ..services import recommender

router = APIRouter(prefix="/account", tags=["account"])


def _payload(parent: dict) -> dict:
    children = db.list_children(parent["id"])
    return {
        "parent": parent,
        "children": children,
        "children_count": len(children),
        "meta": {
            "app_name": settings.app_name,
            "dev_auth": settings.dev_auth,
            "firebase_configured": settings.firebase_ready,
            "active_model": db.active_model_version(),
            "sensitivity_categories": SENSITIVITY_CATEGORIES,
            "max_recommendations": settings.max_recommendations,
            "default_recommendations": settings.default_recommendations,
            "suggested_replies": recommender.SUGGESTED_REPLIES,
        },
    }


@router.post("/register")
def register(parent: CurrentParent) -> dict:
    """Called right after Firebase creates the account.

    The parent row is created (or refreshed) from the verified token, so the
    mobile app never has to send an e-mail or password to this API.
    """
    return _payload(parent)


@router.get("/me")
def me(parent: CurrentParent) -> dict:
    return _payload(parent)


@router.patch("/me")
def update_me(body: ParentUpdate, parent: CurrentParent) -> dict:
    display_name = body.display_name.strip()
    if display_name:
        with db.get_conn() as conn:
            conn.execute("UPDATE parents SET display_name = ? WHERE id = ?", (display_name, parent["id"]))
    refreshed = db.get_parent(parent["id"]) or parent
    return _payload(refreshed)


# --------------------------------------------------------------------------- #
# Parent lock: the parent re-enters a password before a child's device can switch
# profile or open settings.  This is a stand-in for Firebase re-authentication.
# --------------------------------------------------------------------------- #
MAX_WRONG_TRIES = 5
LOCKOUT_SECONDS = 60
_now = time.monotonic
_wrong_tries: dict[str, tuple[int, float]] = {}      # parent id -> (wrong tries, locked until)


def _check_not_locked_out(parent_id: str) -> None:
    tries, locked_until = _wrong_tries.get(parent_id, (0, 0.0))
    if locked_until and _now() < locked_until:
        raise HTTPException(status_code=429, detail=f"Too many wrong tries. Try again in {int(locked_until - _now()) + 1} seconds.")


def _record_wrong_try(parent_id: str) -> None:
    tries, locked_until = _wrong_tries.get(parent_id, (0, 0.0))
    if locked_until and _now() >= locked_until:
        tries = 0
    tries += 1
    _wrong_tries[parent_id] = (tries, _now() + LOCKOUT_SECONDS if tries >= MAX_WRONG_TRIES else 0.0)


@router.get("/lock")
def lock_status(parent: CurrentParent) -> dict:
    return {"lock_set": db.get_parent_lock(parent["id"]) is not None}


@router.put("/lock")
def set_lock(body: LockSet, parent: CurrentParent) -> dict:
    """Set the parent lock password. Changing an existing one needs the current password."""
    stored = db.get_parent_lock(parent["id"])
    if stored is not None:
        _check_not_locked_out(parent["id"])
        if not body.current_password or not check_lock_password(body.current_password, stored):
            _record_wrong_try(parent["id"])
            raise HTTPException(status_code=403, detail="The current parent password is not correct")
        _wrong_tries.pop(parent["id"], None)
    db.set_parent_lock(parent["id"], hash_lock_password(body.password))
    return {"lock_set": True}


@router.post("/lock/verify")
def verify_lock(body: LockVerify, parent: CurrentParent) -> dict:
    """True only when the password matches. After 5 wrong tries the parent is locked out for a minute."""
    stored = db.get_parent_lock(parent["id"])
    if stored is None:
        return {"verified": False, "lock_set": False}
    _check_not_locked_out(parent["id"])
    if check_lock_password(body.password, stored):
        _wrong_tries.pop(parent["id"], None)
        return {"verified": True, "lock_set": True}
    _record_wrong_try(parent["id"])
    return {"verified": False, "lock_set": True}
