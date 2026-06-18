from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from app.core.config import Config
from app.db.db_engine import AsyncSessionLocal
from app.services.demo_reset_service import reset_demo_data

scheduler = AsyncIOScheduler()


async def _run_demo_reset():
    """Scheduled job: wipe transactional demo data."""
    logger.info("Starting scheduled demo data reset...")
    async with AsyncSessionLocal() as db:
        try:
            counts = await reset_demo_data(db)
            logger.info(f"Scheduled demo reset finished: {counts}")
        except Exception as e:
            logger.error(f"Scheduled demo reset failed: {e}")


def start_scheduler():
    """Start the scheduler. Only registers the demo-reset job when DEMO_MODE is enabled."""
    if not Config.DEMO_MODE:
        logger.info("DEMO_MODE is off — scheduler not started.")
        return

    scheduler.add_job(
        _run_demo_reset,
        trigger=CronTrigger(hour=Config.DEMO_RESET_HOUR, minute=0),
        id="demo_reset",
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        f"Scheduler started — demo reset runs daily at {Config.DEMO_RESET_HOUR:02d}:00 UTC."
    )


def stop_scheduler():
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped.")
