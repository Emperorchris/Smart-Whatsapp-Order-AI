from typing import Any

import httpx
from loguru import logger
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..core import exceptions
from ..core.config import Config
from ..core import utils
from ..db.model import customer_model, staff_model

# Shared HTTP client — reuses TCP connections instead of opening a new one per request
_http_client = httpx.AsyncClient(timeout=30)


# ──────────────────────────────────────────────────────────────
# Infobip WhatsApp API implementation
# ──────────────────────────────────────────────────────────────

INFOBIP_BASE = f"{Config.INFOBIP_BASE_URL}/whatsapp/1/message"
INFOBIP_SENDER = Config.INFOBIP_SENDER_NUMBER


def _infobip_headers() -> dict[str, str]:
    key = Config.INFOBIP_API_KEY
    if not key:
        raise exceptions.InternalServerException(
            "Infobip API key is not configured. Set INFOBIP_API_KEY."
        )
    return {
        "Authorization": f"App {key}",
        "Content-Type": "application/json",
    }


def _infobip_msg_id(data: dict) -> str | None:
    """Extract message ID from Infobip response."""
    return data.get("messageId")


def normalize_phone(number: str) -> str:
    """Normalize a phone number to E.164 digits.
    Handles: +234..., 234..., 0803..., 803..., whatsapp:+234..."""
    value = number.strip()
    if value.lower().startswith("whatsapp:"):
        value = value.split(":", 1)[1].strip()
    value = value.lstrip("+")
    # Convert local Nigerian format to international
    if value.startswith("0") and len(value) >= 10:
        value = "234" + value[1:]
    elif not value.startswith("234") and len(value) >= 9:
        value = "234" + value
    return value


# Keep private alias for internal use
_normalize_phone = normalize_phone


async def download_media(media_id: str) -> bytes:
    """Download media from WhatsApp via Infobip.

    Infobip webhook payloads include a direct media URL (not a media ID),
    so if media_id is already a URL we download it directly.
    Otherwise we use the Infobip media endpoint:
      GET /whatsapp/1/senders/{sender}/media/{mediaId}
    """
    headers = _infobip_headers()

    if media_id.startswith("http"):
        url = media_id
        logger.info("download_media: using direct URL — {}", url)
    else:
        url = f"{Config.INFOBIP_BASE_URL}/whatsapp/1/senders/{INFOBIP_SENDER}/media/{media_id}"

    resp = await _http_client.get(url, headers=headers)
    if resp.status_code != 200:
        logger.error("download_media: failed for media_id={} — {}", media_id, resp.text)
        raise exceptions.InternalServerException("Failed to download media from Infobip.")

    logger.info("download_media: downloaded {} bytes for media_id={}", len(resp.content), media_id)
    return resp.content


async def send_message(
    to: str, body: str, media_urls: list[str] | None = None
) -> dict[str, Any]:
    """Send a text message (and optional media) to a WhatsApp number via Infobip."""
    if not body or not body.strip():
        raise exceptions.BadRequestException("Message body cannot be empty.")

    # WhatsApp text message limit is 4096 characters
    if len(body) > 4096:
        body = body[:4093] + "..."

    phone = _normalize_phone(to)
    headers = _infobip_headers()

    sent_media_ids: list[str] = []

    # Send media first (each as a separate message)
    if media_urls:
        for url in media_urls:
            media_type = _detect_media_type(url)
            endpoint = f"{INFOBIP_BASE}/{media_type}"
            payload = {
                "from": INFOBIP_SENDER,
                "to": phone,
                "content": {"mediaUrl": url},
            }
            try:
                resp = await _http_client.post(endpoint, headers=headers, json=payload)
                resp.raise_for_status()
                data = resp.json()
                msg_id = _infobip_msg_id(data)
                if msg_id:
                    sent_media_ids.append(msg_id)
            except httpx.HTTPError as exc:
                logger.warning("Failed to send media %s: %s", url, exc)

    # Send the text message
    text_payload = {
        "from": INFOBIP_SENDER,
        "to": phone,
        "content": {"text": body.strip()},
    }

    try:
        url = f"{INFOBIP_BASE}/text"
        logger.info("send_message: POST {} to={}", url, phone)
        resp = await _http_client.post(url, headers=headers, json=text_payload)
        logger.info("send_message: HTTP {} response={}", resp.status_code, resp.text[:500])
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        logger.error("Failed to send WhatsApp message: {}", exc)
        raise exceptions.BadRequestException(
            "Failed to send WhatsApp message.", error_detail=str(exc)
        )

    message_id = _infobip_msg_id(data)

    return {
        "message_id": message_id,
        "status": "sent",
        "to": phone,
        "media_ids": sent_media_ids,
    }


async def send_audio(to: str, audio_url: str, caption: str | None = None) -> dict[str, Any]:
    """Send an audio file to a WhatsApp number via Infobip."""
    phone = _normalize_phone(to)
    headers = _infobip_headers()

    payload = {
        "from": INFOBIP_SENDER,
        "to": phone,
        "content": {"mediaUrl": audio_url},
    }

    try:
        resp = await _http_client.post(
            f"{INFOBIP_BASE}/audio", headers=headers, json=payload
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        logger.error("send_audio: failed — {}", exc)
        raise exceptions.BadRequestException("Failed to send audio message.")

    message_id = _infobip_msg_id(data)
    logger.info("send_audio: sent to {} — msg_id={}", phone, message_id)

    # WhatsApp audio messages don't support captions, so send as follow-up text
    if caption and caption.strip():
        await send_message(to=to, body=caption)

    return {"message_id": message_id, "status": "sent", "to": phone}


async def send_product_message(
    to: str, caption: str, media_urls: list[str]
) -> dict[str, Any]:
    """Send product media with caption via Infobip.
    - Single media: sends as image/video with caption attached.
    - Multiple media: sends all plain first, then caption as separate text."""
    phone = _normalize_phone(to)
    headers = _infobip_headers()
    sent_ids: list[str] = []

    if len(media_urls) == 1:
        url = media_urls[0]
        media_type = _detect_media_type(url)
        payload = {
            "from": INFOBIP_SENDER,
            "to": phone,
            "content": {"mediaUrl": url},
        }
        if caption:
            payload["content"]["caption"] = caption.strip()

        try:
            resp = await _http_client.post(
                f"{INFOBIP_BASE}/{media_type}", headers=headers, json=payload
            )
            resp.raise_for_status()
            data = resp.json()
            msg_id = _infobip_msg_id(data)
            if msg_id:
                sent_ids.append(msg_id)
        except httpx.HTTPError as exc:
            logger.warning("Failed to send product media %s: %s", url, exc)

    else:
        # Multiple media — send all plain, then caption as text
        for url in media_urls:
            media_type = _detect_media_type(url)
            payload = {
                "from": INFOBIP_SENDER,
                "to": phone,
                "content": {"mediaUrl": url},
            }
            try:
                resp = await _http_client.post(
                    f"{INFOBIP_BASE}/{media_type}", headers=headers, json=payload
                )
                resp.raise_for_status()
                data = resp.json()
                msg_id = _infobip_msg_id(data)
                if msg_id:
                    sent_ids.append(msg_id)
            except httpx.HTTPError as exc:
                logger.warning("Failed to send product media %s: %s", url, exc)

        if caption:
            text_payload = {
                "from": INFOBIP_SENDER,
                "to": phone,
                "content": {"text": caption.strip()},
            }
            try:
                resp = await _http_client.post(
                    f"{INFOBIP_BASE}/text", headers=headers, json=text_payload
                )
                resp.raise_for_status()
                data = resp.json()
                msg_id = _infobip_msg_id(data)
                if msg_id:
                    sent_ids.append(msg_id)
            except httpx.HTTPError as exc:
                logger.warning("Failed to send product caption: %s", exc)

    return {"status": "sent", "to": phone, "media_ids": sent_ids}


async def send_interactive_buttons(
    to: str,
    body: str,
    buttons: list[dict[str, str]],
    header: str = "",
    footer: str = "",
) -> dict[str, Any]:
    """Send an interactive button message (max 3 buttons) via Infobip.
    buttons: [{"id": "btn_home", "title": "Home"}, ...]"""

    phone = _normalize_phone(to)
    headers = _infobip_headers()

    action_buttons = [
        {"type": "REPLY", "id": btn["id"], "title": btn["title"]}
        for btn in buttons[:3]
    ]

    payload: dict[str, Any] = {
        "from": INFOBIP_SENDER,
        "to": phone,
        "content": {
            "body": {"text": body},
            "action": {"buttons": action_buttons},
        },
    }

    if header:
        payload["content"]["header"] = {"type": "TEXT", "text": header}
    if footer:
        payload["content"]["footer"] = {"text": footer}

    try:
        logger.info(
            "send_interactive_buttons: POST for phone {}", phone
        )
        resp = await _http_client.post(
            f"{INFOBIP_BASE}/interactive/buttons", headers=headers, json=payload
        )
        logger.info(
            "send_interactive_buttons: HTTP {} response={}", resp.status_code, resp.text
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        logger.error("send_interactive_buttons: FAILED for {}: {}", phone, exc)
        raise exceptions.BadRequestException(
            "Failed to send interactive message.", error_detail=str(exc)
        )

    message_id = _infobip_msg_id(data)
    return {"message_id": message_id, "status": "sent", "to": phone}


async def send_interactive_list(
    to: str,
    body: str,
    button_text: str,
    sections: list[dict[str, Any]],
    header: str = "",
    footer: str = "",
) -> dict[str, Any]:
    """Send an interactive list message via Infobip.
    sections: [{"title": "Section", "rows": [{"id": "row_1", "title": "Option 1", "description": "..."}]}]"""

    phone = _normalize_phone(to)
    headers = _infobip_headers()

    payload: dict[str, Any] = {
        "from": INFOBIP_SENDER,
        "to": phone,
        "content": {
            "body": {"text": body},
            "action": {
                "title": button_text,
                "sections": sections,
            },
        },
    }

    if header:
        payload["content"]["header"] = {"type": "TEXT", "text": header}
    if footer:
        payload["content"]["footer"] = {"text": footer}

    try:
        resp = await _http_client.post(
            f"{INFOBIP_BASE}/interactive/list", headers=headers, json=payload
        )
        resp.raise_for_status()
        data = resp.json()
    except httpx.HTTPError as exc:
        logger.error("Failed to send interactive list: %s", exc)
        raise exceptions.BadRequestException(
            "Failed to send interactive message.", error_detail=str(exc)
        )

    message_id = _infobip_msg_id(data)
    return {"message_id": message_id, "status": "sent", "to": phone}


def _detect_media_type(url: str) -> str:
    """Guess media type from URL extension. Defaults to 'image'."""
    lower = url.lower()
    if any(ext in lower for ext in [".mp4", ".mov", ".avi", ".3gp"]):
        return "video"
    if any(ext in lower for ext in [".mp3", ".ogg", ".amr", ".aac"]):
        return "audio"
    if any(ext in lower for ext in [".pdf", ".doc", ".docx", ".xls", ".xlsx"]):
        return "document"
    return "image"


async def identify_staff_by_phone(db: AsyncSession, phone: str):
    """Find a staff member by phone number using all format variants."""
    phone_value = phone.strip().lstrip("+")
    phone_variants = {phone_value, "+" + phone_value}
    if phone_value.startswith("234") and len(phone_value) > 10:
        local = phone_value[3:]
        phone_variants.update({local, "0" + local, "+234" + local})
    elif phone_value.startswith("0") and len(phone_value) >= 10:
        without_zero = phone_value[1:]
        phone_variants.update(
            {without_zero, "234" + without_zero, "+234" + without_zero}
        )
    elif len(phone_value) >= 9:
        phone_variants.update(
            {"0" + phone_value, "234" + phone_value, "+234" + phone_value}
        )

    result = await db.execute(
        select(staff_model.Staff).filter(
            staff_model.Staff.is_active.is_(True),
            staff_model.Staff.whatsapp_number.in_(phone_variants),
        )
    )
    return result.scalars().first()


async def identify_sender(phone: str, db: AsyncSession) -> str:
    if not phone or not phone.strip():
        raise exceptions.BadRequestException("Sender phone number is required.")

    phone_value = phone.strip()
    if phone_value.lower().startswith("whatsapp:"):
        phone_value = phone_value.split(":", 1)[1]
    phone_value = phone_value.lstrip("+")

    # Build all possible phone formats to match against DB
    phone_variants = {phone_value, "+" + phone_value}

    if phone_value.startswith("234") and len(phone_value) > 10:
        local = phone_value[3:]
        phone_variants.add(local)
        phone_variants.add("0" + local)
        phone_variants.add("+234" + local)
    elif phone_value.startswith("0") and len(phone_value) >= 10:
        without_zero = phone_value[1:]
        phone_variants.add(without_zero)
        phone_variants.add("234" + without_zero)
        phone_variants.add("+234" + without_zero)
    elif len(phone_value) >= 9:
        phone_variants.add("0" + phone_value)
        phone_variants.add("234" + phone_value)
        phone_variants.add("+234" + phone_value)

    result = await db.execute(
        select(staff_model.Staff).filter(
            staff_model.Staff.is_active.is_(True),
            staff_model.Staff.whatsapp_number.is_not(None),
            staff_model.Staff.whatsapp_number.in_(phone_variants),
        )
    )
    staff = result.scalars().first()

    if staff:
        return utils.MessageSenderType.STAFF.value

    result = await db.execute(
        select(customer_model.Customer).filter(
            customer_model.Customer.whatsapp_number.in_(phone_variants)
        )
    )
    customer = result.scalars().first()
    if customer:
        return utils.MessageSenderType.CUSTOMER.value

    raise exceptions.NotFoundException(
        "Sender is not a registered customer or staff member."
    )


async def notify_all_staff(
    db: AsyncSession,
    message: str,
    customer_id: str | None = None,
    handoff_id: str | None = None,
) -> dict[str, Any]:
    if not message or not message.strip():
        raise exceptions.BadRequestException("Notification message cannot be empty.")

    full_message = message.strip()
    if customer_id:
        result = await db.execute(
            select(customer_model.Customer).filter(
                customer_model.Customer.id == customer_id
            )
        )
        customer = result.scalars().first()
        if customer:
            full_message += (
                f"\n\n👤 *Customer Details*"
                f"\nName: {customer.name}"
                f"\nWhatsApp: {customer.whatsapp_number}"
                f"\nSegment: {customer.customer_segment or 'N/A'}"
                f"\nStatus: {customer.customer_status}"
            )
            if customer.email:
                full_message += f"\nEmail: {customer.email}"

    result = await db.execute(
        select(staff_model.Staff).filter(
            staff_model.Staff.is_active.is_(True),
            staff_model.Staff.whatsapp_number.is_not(None),
        )
    )
    recipients = result.scalars().all()
    logger.info(
        "notify_all_staff: found {} active staff with whatsapp numbers", len(recipients)
    )

    sent_count = 0
    failed: list[dict[str, str]] = []

    for member in recipients:
        try:
            normalized = _normalize_phone(member.whatsapp_number)
            logger.info(
                "notify_all_staff: sending to '{}' (normalized: '{}')",
                member.whatsapp_number,
                normalized,
            )
            if handoff_id:
                handoff_short_id = str(handoff_id)[:8]
                resp = await send_interactive_buttons(
                    to=member.whatsapp_number,
                    body=full_message,
                    buttons=[
                        {
                            "id": f"claim_cust_{handoff_short_id}",
                            "title": "Claim → Customer",
                        },
                        {"id": f"claim_ai_{handoff_short_id}", "title": "Claim → AI"},
                    ],
                    header="New Handoff Request",
                )
                logger.info(
                    "notify_all_staff: interactive buttons sent to '{}', response: {}",
                    normalized,
                    resp,
                )
            else:
                resp = await send_message(to=member.whatsapp_number, body=full_message)
                logger.info(
                    "notify_all_staff: message sent to '{}', response: {}",
                    normalized,
                    resp,
                )
            sent_count += 1
        except Exception as exc:
            logger.error(
                "notify_all_staff: FAILED to send to '{}': {}",
                member.whatsapp_number,
                exc,
            )
            failed.append(
                {
                    "staff_id": str(member.id),
                    "staff_name": member.name,
                    "error": str(exc),
                }
            )

    logger.info("notify_all_staff: done — sent={}, failed={}", sent_count, len(failed))
    return {
        "total_recipients": len(recipients),
        "sent_count": sent_count,
        "failed_count": len(failed),
        "failed": failed,
    }


# ──────────────────────────────────────────────────────────────
# Meta WhatsApp Cloud API implementation (commented out)
# ──────────────────────────────────────────────────────────────

# META_API_BASE = (
#     f"https://graph.facebook.com/{Config.META_WHATSAPP_API_VERSION}"
#     f"/{Config.META_WHATSAPP_PHONE_NUMBER_ID}/messages"
# )
#
# def _meta_headers() -> dict[str, str]:
#     token = Config.META_WHATSAPP_ACCESS_TOKEN
#     if not token:
#         raise exceptions.InternalServerException(
#             "Meta WhatsApp access token is not configured. Set META_WHATSAPP_ACCESS_TOKEN."
#         )
#     return {
#         "Authorization": f"Bearer {token}",
#         "Content-Type": "application/json",
#     }
#
# async def send_message(to, body, media_urls=None):
#     """Meta implementation — see above for Infobip version."""
#     ...
#
# async def send_interactive_buttons(to, body, buttons, header="", footer=""):
#     """Meta implementation — see above for Infobip version."""
#     ...
#
# async def send_interactive_list(to, body, button_text, sections, header="", footer=""):
#     """Meta implementation — see above for Infobip version."""
#     ...


# ──────────────────────────────────────────────────────────────
# Twilio implementation (commented out — kept for reference)
# ──────────────────────────────────────────────────────────────

# from twilio.base.exceptions import TwilioRestException
# from twilio.rest import Client
#
# def _format_twilio_whatsapp(number: str) -> str:
# 	...
#
# def _get_twilio_client() -> Client:
# 	...
