from loguru import logger
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from ..db.model.audit_log_model import AuditLog
from ..db.model.cart_item_model import CartItem
from ..db.model.carts_model import Cart
from ..db.model.conversation_model import Conversation
from ..db.model.customer_address_model import CustomerAddress
from ..db.model.customer_model import Customer
from ..db.model.human_hand_off_model import HumanHandOff
from ..db.model.message_model import Message
from ..db.model.order_item_model import OrderItem
from ..db.model.order_model import Order
from ..db.model.order_status_history_model import OrderStatusHistory
from ..db.model.payment_model import Payment
from ..db.model.processed_webhook_model import ProcessedWebhook


# Tables cleared in dependency order (children first to respect FK constraints)
DEMO_RESET_TABLES = [
    OrderStatusHistory,
    OrderItem,
    Payment,
    Order,
    CartItem,
    Cart,
    Message,
    HumanHandOff,
    Conversation,
    CustomerAddress,
    Customer,
    AuditLog,
    ProcessedWebhook,
]


async def reset_demo_data(db: AsyncSession) -> dict:
    """Clear all transactional data while preserving products, categories,
    variants, inventory, staff, bank accounts, and store settings."""
    deleted_counts = {}
    for model in DEMO_RESET_TABLES:
        result = await db.execute(delete(model))
        deleted_counts[model.__tablename__] = result.rowcount

    await db.commit()
    logger.info(f"Demo reset complete: {deleted_counts}")
    return deleted_counts
