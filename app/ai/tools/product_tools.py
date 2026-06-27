from typing import Optional
from loguru import logger
from langchain_core.tools import tool
from langchain_core.runnables import RunnableConfig
from ...services import product_service, whatsapp_service
from ...services.product_variant_service import get_variants_by_product_id
from ...services.embedding_service import (
    generate_image_embedding_from_url,
    generate_image_embedding_from_byte,
    generate_text_embedding,
    search_by_image,
)
import torch


@tool
async def search_products(
    config: RunnableConfig,
    name: Optional[str] = None,
    description: Optional[str] = None,
    min_price: Optional[float] = None,
    max_price: Optional[float] = None,
    sku: Optional[str] = None,
    tag: Optional[str] = None,
) -> str:
    """Search for products in the store. ALWAYS use the name parameter first — it searches product names.
    Only use tag if you already tried name and got no results.
    Returns a formatted list of matching products with prices and variants."""

    db = config["configurable"]["db"]

    logger.info(
        "search_products called — name={}, description={}, tag={}, min_price={}, max_price={}, sku={}",
        name, description, tag, min_price, max_price, sku,
    )

    products = await product_service.search_products(
        db,
        name=name,
        description=description,
        min_price=min_price,
        max_price=max_price,
        sku=sku,
        tag=tag,
        limit=50,
    )

    # If name search returned nothing, try tag search as fallback
    if not products and name and not tag:
        products = await product_service.search_products(
            db,
            tag=name,
            min_price=min_price,
            max_price=max_price,
            limit=50,
        )

    # If LLM used tag instead of name, try name as fallback
    if not products and tag and not name:
        products = await product_service.search_products(
            db,
            name=tag,
            min_price=min_price,
            max_price=max_price,
            limit=50,
        )

    logger.info("search_products result — {} product(s) found", len(products))

    if not products:
        searched = name or tag or description or "your query"
        return (
            f"No products found matching '{searched}'. This store does NOT sell this item.\n"
            "IMMEDIATELY call list_product_names now — do NOT reply to the customer yet.\n"
            "After list_product_names runs, reply with ONE short sentence only.\n"
            "CRITICAL: Do NOT describe what the store sells using words from the customer's query. "
            "Do NOT invent categories like 'eye care', 'wellness', 'health products', etc. "
            "You do not know what the store sells until you see the list.\n"
            "✅ GOOD: 'We don't sell that at the moment, but check out what we do have!'\n"
            "❌ BAD: 'We've got a wide range of eye care and wellness items' — NEVER do this."
        )

    blocks = []

    for p in products:
        line = f"*{p.name}*\nPrice: *NGN {p.price:,.2f}*"

        variants = await get_variants_by_product_id(db, p.id)
        if variants:
            variant_lines = [
                f"• {', '.join(f'{k}: {val}' for k, val in v.attributes.items())} - NGN {v.product_variant_price:,.2f}"
                for v in variants
            ]
            line += "\n" + "\n".join(variant_lines)

            in_stock = sum(1 for v in variants if v.inventory_quantity > 0)
            line += f"\n({in_stock} variants in stock)"

        if p.media:
            media = next((item for item in p.media if item.type == "image"), None)

            if not media:
                media = next(
                    (item for item in p.media if item.type == "live_image"), None
                )

            if not media:
                media = next((item for item in p.media if item.type == "video"), None)

            if media:
                line += f"\n[PRODUCT_MEDIA]{media.url}[/PRODUCT_MEDIA]"

        blocks.append(f"[PRODUCT_START]\n{line}\n[PRODUCT_END]")

    result = (
        "Here are the products we have:\n\n"
        + "\n\n".join(blocks)
        + "\n\nProducts sent. Stop calling tools and reply to the customer now."
    )
    return result


@tool
async def list_product_names(config: RunnableConfig, page: int = 1) -> str:
    """List all available product names with prices. No images, no variants, no descriptions.
    Use this when a customer asks to see all products, what you sell, your catalog, or browse everything.
    Do NOT use search_products for "show all products" — use this instead.
    Results are paginated (20 per page). If has_more is true, tell the customer they can see more."""

    db = config["configurable"]["db"]
    customer_phone = config["configurable"].get("customer_whatsapp_number")

    data = await product_service.get_product_names_paginated(db, page=page)
    products = data["products"]
    has_more = data["has_more"]

    if not products:
        return "We don't have any products available right now."

    lines = [f"• {p['name']} — NGN {p['price']:,.2f}" for p in products]
    text = "Here's what we have:\n\n" + "\n".join(lines)

    # Always send via WhatsApp directly when we have customer context.
    # This avoids relying on the LLM to repeat long lists (which may get summarized).
    if customer_phone:
        try:
            if has_more:
                next_page = page + 1
                await whatsapp_service.send_interactive_buttons(
                    to=customer_phone,
                    body=text,
                    buttons=[
                        {"id": f"products_page_{next_page}", "title": "Show More"}
                    ],
                )
                logger.info(
                    "list_product_names: sent page {} with Show More button", page
                )
                return (
                    "Product list sent with a Show More button. "
                    "Reply in ONE short sentence only. "
                    "Do NOT mention totals, counts, remaining items, or page numbers. "
                    "Do NOT describe or label the store's products — do NOT invent categories from the customer's query. "
                    "✅ GOOD: 'We don't sell that at the moment, but check out what we do have!' "
                    "❌ BAD: 'We've got a wide range of eye care and wellness items.'"
                )

            # Last page: send plain text message with the remaining products
            await whatsapp_service.send_message(to=customer_phone, body=text)
            logger.info("list_product_names: sent final page {} as text", page)
            return (
                "Product list sent. "
                "Reply in ONE short sentence only. "
                "Do NOT mention totals, counts, remaining items, or page numbers. "
                "Do NOT describe or label the store's products — do NOT invent categories from the customer's query. "
                "✅ GOOD: 'We don't sell that at the moment, but check out what we do have!' "
                "❌ BAD: 'We've got a wide range of eye care and wellness items.'"
            )
        except Exception as exc:
            logger.error("list_product_names: failed to send product list — {}", exc)

    # Fallback (e.g. missing customer context in tests)
    return text


@tool
async def get_product_details(config: RunnableConfig, product_name: str) -> str:
    """Get detailed information about a specific product by name.
    Use this when a customer asks about a specific product's details, variants, or availability."""

    db = config["configurable"]["db"]

    products = await product_service.search_products(db, name=product_name)

    if not products:
        return f"No product found matching '{product_name}'."

    p = products[0]
    details = f"*{p.name}*\n"
    details += f"Price: *NGN {p.price:,.2f}*\n"
    if p.description:
        details += f"{p.description}\n"
    if p.sku:
        details += f"SKU: {p.sku}\n"

    variants = await get_variants_by_product_id(db, p.id)
    if variants:
        details += "\nAvailable variants:\n"
        for v in variants:
            attrs = ", ".join(f"{k}: {val}" for k, val in v.attributes.items())
            stock = "In stock" if v.inventory_quantity > 0 else "Out of stock"
            details += f"• {attrs} - NGN {v.product_variant_price:,.2f} ({stock})\n"

    if p.media:
        media = next((item for item in p.media if item.type == "image"), None)

        if not media:
            media = next((item for item in p.media if item.type == "live_image"), None)

        if not media:
            media = next((item for item in p.media if item.type == "video"), None)

        if media:
            details += f"\n[PRODUCT_MEDIA]{media.url}[/PRODUCT_MEDIA]"

    return f"[PRODUCT_START]\n{details}\n[PRODUCT_END]\nProduct details sent. Stop calling tools and reply to the customer now."


async def _find_product(db, product_name: str):
    products = await product_service.search_products(db, name=product_name)
    if not products:
        return None, f"No product found matching '{product_name}'."
    return products[0], None


@tool
async def get_product_media(config: RunnableConfig, product_name: str) -> str:
    """Get all media (images and videos) for a specific product.
    Use this when a customer asks to see all photos and videos of a product."""

    db = config["configurable"]["db"]
    p, err = await _find_product(db, product_name)
    if err:
        return err

    if not p.media:
        return f"*{p.name}* doesn't have any media available."

    urls = ",".join(item.url for item in p.media)
    caption = f"All media for *{p.name}* ({len(p.media)} items)"

    return f"[PRODUCT_START]\n{caption}\n[PRODUCT_MEDIA]{urls}[/PRODUCT_MEDIA]\n[PRODUCT_END]"


@tool
async def get_product_images(config: RunnableConfig, product_name: str) -> str:
    """Get only images (no videos) for a specific product.
    Use this when a customer asks to see photos or pictures of a product."""

    db = config["configurable"]["db"]
    p, err = await _find_product(db, product_name)
    if err:
        return err

    if not p.media:
        return f"*{p.name}* doesn't have any images available."

    images = [item for item in p.media if item.type in ("image", "live_image")]
    if not images:
        return f"*{p.name}* doesn't have any images available."

    urls = ",".join(item.url for item in images)
    caption = f"Images for *{p.name}* ({len(images)} photos)"

    return f"[PRODUCT_START]\n{caption}\n[PRODUCT_MEDIA]{urls}[/PRODUCT_MEDIA]\n[PRODUCT_END]"


@tool
async def get_product_videos(config: RunnableConfig, product_name: str) -> str:
    """Get only videos (no images) for a specific product.
    Use this when a customer asks to see videos or clips of a product."""

    db = config["configurable"]["db"]
    p, err = await _find_product(db, product_name)
    if err:
        return err

    if not p.media:
        return f"*{p.name}* doesn't have any videos available."

    videos = [item for item in p.media if item.type in ("video", "live_video")]
    if not videos:
        return f"*{p.name}* doesn't have any videos available."

    urls = ",".join(item.url for item in videos)
    caption = f"Videos for *{p.name}* ({len(videos)} clips)"

    return f"[PRODUCT_START]\n{caption}\n[PRODUCT_MEDIA]{urls}[/PRODUCT_MEDIA]\n[PRODUCT_END]"


@tool
async def search_product_by_image(
    config: RunnableConfig,
    image_url: str,
    # image_bytes: Optional[bytes] = None,
    # product_name: Optional[str] = None,
    # product_description: Optional[str] = None,
) -> str:
    """Search for products visually similar to an image the customer sent.
    Use this when a customer sends a photo asking 'do you have this?',
    'find this for me', 'is this available?', or similar."""

    db = config["configurable"]["db"]

    # Download image via whatsapp_service (handles Infobip auth)
    image_bytes = await whatsapp_service.download_media(image_url)

    # Generate embedding from customer's image (pure image, no text)
    embedding = await generate_image_embedding_from_byte(image_bytes)
    
    # Search pgvector for nearest matches
    matches = await search_by_image(db, embedding, limit=5)
    
    if not matches:
        return (
            "No visually similar products found. This store does NOT sell this item at the moment.\n"
            "call list_product_names to see all available products and show customer what IS available."
        )
        
    product_ids = [str(m.product_id) for m in matches]
    blocks = []
    for product_id in product_ids:
        product = await product_service.get_product_by_id(db, product_id)
        if not product:
            continue
        line = f"*{product.name}*\nPrice: *NGN {product.price:,.2f}*"
        if product.media:
            media = next((item for item in product.media if item.type == "image"), None)
            if not media:
                media = next((item for item in product.media if item.type == "live_image"), None)
            if not media:
                media = next((item for item in product.media if item.type == "video"), None)
            if media:
                line += f"\n[PRODUCT_MEDIA]{media.url}[/PRODUCT_MEDIA]"
        blocks.append(f"[PRODUCT_START]\n{line}\n[PRODUCT_END]")
    
    return (
        "Here are the products that are visually similar to the image you sent:\n\n"
        + "\n\n".join(blocks)
        + "\n\nProducts sent. Stop calling tools and reply to the customer now."
    )



product_tools = [
    list_product_names,
    search_products,
    get_product_details,
    get_product_media,
    get_product_images,
    get_product_videos,
    search_product_by_image,
]
