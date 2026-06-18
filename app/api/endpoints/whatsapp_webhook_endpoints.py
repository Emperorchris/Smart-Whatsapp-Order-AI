import asyncio
from loguru import logger
from fastapi import APIRouter, Request, Response
from ...core.dependencies import DBSession
from ...core.rate_limiter import limiter
from ...core import utils, exceptions
from ...db.db_engine import AsyncSessionLocal
from ...services import (
    whatsapp_service,
    whatsapp_staff_webhook_service,
    whatsapp_webhook_processing_service,
    customer_message_handler_service,
)


# Per-conversation locks to prevent concurrent processing of messages
# from the same customer (avoids response mixing/race conditions)
_conversation_locks: dict[str, asyncio.Lock] = {}

# Tracks phone numbers we've asked for a name — next message from them is their name
_pending_name: set[str] = {}

whatsapp_webhook_router = APIRouter(
    prefix="/webhooks/whatsapp", tags=["WhatsApp Webhook"]
)


# ──────────────────────────────────────────────────────────────
# POST — Incoming messages from Infobip
# Infobip does NOT require a GET verification endpoint.
# Just configure the webhook URL in the Infobip portal.
# ──────────────────────────────────────────────────────────────

@whatsapp_webhook_router.post("")
@limiter.limit("60/minute")
async def whatsapp_webhook(request: Request, db: DBSession):
    body = await request.json()

    # Infobip sends delivery/seen reports too — parse_incoming_payload returns None for those
    payload = whatsapp_webhook_processing_service.parse_incoming_payload(body)
    if not payload:
        return Response(content="OK", status_code=200)

    # 1. Prevent duplicate processing
    is_new_event = await whatsapp_webhook_processing_service.ensure_not_duplicate_event(
        db, payload.message_sid
    )
    if not is_new_event:
        return Response(content="OK", status_code=200)

    # 2. Identify sender — unknown numbers are treated as new customers
    try:
        sender_type = await whatsapp_service.identify_sender(payload.sender_number, db)
    except exceptions.NotFoundException:
        sender_type = utils.MessageSenderType.CUSTOMER.value

    logger.info("webhook: sender={} identified as {}", payload.sender_number, sender_type)

    # 3. Handle staff messages
    if sender_type == utils.MessageSenderType.STAFF.value:
        asyncio.create_task(
            _process_staff_message_background(payload)
        )
        return Response(content="OK", status_code=200)

    # 4. Handle pending name collection — if we previously asked for their name,
    #    use this message as their name and create the customer
    phone = payload.sender_number
    if phone in _pending_name:
        name = (payload.body or "").strip()
        if name and len(name) <= 100:
            _pending_name.discard(phone)
            payload.profile_name = name
            logger.info("webhook: collected name '{}' for {}", name, phone)
        else:
            # They sent something weird — ask again
            asyncio.create_task(
                whatsapp_service.send_message(to=phone, body="Please type your name so I can assist you better.")
            )
            return Response(content="OK", status_code=200)

    # 5. Get or create customer — if new and no profile name, ask for it first
    customer = await whatsapp_webhook_processing_service.get_or_create_customer(db, payload)
    if customer is None:
        logger.info("webhook: sender {} is a staff member, skipping customer creation", payload.sender_number)
        return Response(content="OK", status_code=200)

    if customer == "ASK_NAME":
        _pending_name.add(phone)
        asyncio.create_task(
            whatsapp_service.send_message(
                to=phone,
                body="Welcome to YapShop! 🛍️\n\nWhat's your name? I'd love to assist you personally."
            )
        )
        logger.info("webhook: asked {} for their name", phone)
        return Response(content="OK", status_code=200)

    # 5. Get or create active conversation
    active_conversation = (
        await whatsapp_webhook_processing_service.get_or_create_active_conversation(
            db, str(customer.id)
        )
    )

    # 6. Process in background — return 200 IMMEDIATELY so Infobip doesn't retry
    asyncio.create_task(
        _process_message_background(payload, customer, active_conversation, sender_type)
    )

    return Response(content="OK", status_code=200)


# ──────────────────────────────────────────────────────────────
# GET — Meta webhook verification (commented out — not needed for Infobip)
# ──────────────────────────────────────────────────────────────

# @whatsapp_webhook_router.get("")
# async def verify_webhook(request: Request):
#     """Meta sends a GET request to verify the webhook URL during setup.
#     We must return the hub.challenge value if the verify token matches."""
#     params = request.query_params
#     mode = params.get("hub.mode")
#     token = params.get("hub.verify_token")
#     challenge = params.get("hub.challenge")
#
#     if mode == "subscribe" and token == Config.META_WHATSAPP_VERIFY_TOKEN:
#         logger.info("Webhook verified successfully.")
#         return Response(content=challenge, media_type="text/plain")
#
#     logger.warning("Webhook verification failed. Token mismatch.")
#     return Response(content="Forbidden", status_code=403)


async def _process_staff_message_background(payload):
    """Process a staff message in the background with its own DB session."""
    async with AsyncSessionLocal() as db:
        try:
            await whatsapp_staff_webhook_service.handle_staff_incoming_message(
                db,
                payload.sender_number,
                payload.body,
                payload.message_sid,
                interactive_id=payload.interactive_id,
            )
        except Exception:
            logger.opt(exception=True).error(
                "Background staff message processing failed: sender={}, body={!r}",
                payload.sender_number, payload.body[:100],
            )


async def _process_message_background(payload, customer, active_conversation, sender_type=utils.MessageSenderType.CUSTOMER.value):
    """Process the customer message in the background with its own DB session."""
    async with AsyncSessionLocal() as db:
        conv_key = str(active_conversation.id)
        if conv_key not in _conversation_locks:
            _conversation_locks[conv_key] = asyncio.Lock()

        lock = _conversation_locks[conv_key]
        try:
            async with lock:
                await customer_message_handler_service.process_customer_message(
                    db, payload, customer, active_conversation, sender_type
                )
        except Exception:
            logger.opt(exception=True).error(
                "Background message processing failed: customer={}, conversation={}, body={!r}",
                str(customer.id), conv_key, payload.body[:100],
            )
        finally:
            if not lock.locked():
                _conversation_locks.pop(conv_key, None)
