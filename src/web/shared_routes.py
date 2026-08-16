"""Shared admin routes — password change (available on both roles)."""
from fastapi import APIRouter, Request, HTTPException, Form

router = APIRouter()


@router.post("/change-password")
async def change_password(request: Request, old: str = Form(...), new: str = Form(...)):
    from .auth import verify_password, update_password
    if not verify_password(old):
        raise HTTPException(status_code=403, detail="Current password incorrect")
    if len(new) < 6:
        raise HTTPException(status_code=400, detail="New password too short")
    update_password(new)
    return {"status": "ok"}
