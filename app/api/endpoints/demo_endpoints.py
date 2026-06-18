from fastapi import APIRouter, HTTPException
from app.core.config import Config
from app.core.dependencies import DBSession
from app.services.auth_service import AdminOnly
from app.services.demo_reset_service import reset_demo_data

demo_router = APIRouter(prefix="/demo", tags=["Demo"])


@demo_router.post("/reset")
async def trigger_demo_reset(db: DBSession, staff: AdminOnly):
    """Manually reset all demo data. Requires admin auth. Only works when DEMO_MODE is enabled."""
    if not Config.DEMO_MODE:
        raise HTTPException(status_code=403, detail="Demo mode is not enabled.")

    counts = await reset_demo_data(db)
    return {"message": "Demo data reset successfully.", "deleted": counts}
