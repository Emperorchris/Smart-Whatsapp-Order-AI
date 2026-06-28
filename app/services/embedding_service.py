import httpx
from loguru import logger
from transformers import CLIPModel, CLIPProcessor
import torch
from PIL import Image
from io import BytesIO
from ..db.model import product_embedding_model
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete

_model = CLIPModel.from_pretrained("openai/clip-vit-base-patch32")
_processor = CLIPProcessor.from_pretrained("openai/clip-vit-base-patch32")



async def generate_text_embedding(
    text: str,
) -> list[float]:
    """Generate an embedding for a given text."""
    try:
        inputs = _processor(text=[text], return_tensors="pt", padding=True, truncation=True)

        with torch.no_grad():
            output = _model.get_text_features(**inputs)

        # Handle both raw tensor and model output object
        embedding = output if isinstance(output, torch.Tensor) else output.pooler_output
        embedding = embedding / embedding.norm(dim=-1, keepdim=True)
        return embedding[0].tolist()
    except Exception as e:
        logger.error(f"Error generating text embedding: {e}")
        raise


async def generate_image_embedding_from_byte(
    image_bytes: bytes,
) -> list[float]:
    """Generate an embedding for an image from its byte representation."""
    try:
        image = Image.open(BytesIO(image_bytes)).convert("RGB")
        inputs = _processor(images=image, return_tensors="pt")

        with torch.no_grad():
            output = _model.get_image_features(**inputs)

        # Handle both raw tensor and BaseModelOutputWithPooling
        embedding = output if isinstance(output, torch.Tensor) else output.pooler_output
        embedding = embedding / embedding.norm(dim=-1, keepdim=True)
        return embedding[0].tolist()
    except Exception as e:
        logger.error(f"Error generating image embedding: {e}")
        raise
    
    
async def generate_image_embedding_from_url(
    image_url: str,
) -> list[float]:
    """Generate an embedding for an image from its URL."""
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(image_url)
            response.raise_for_status()
            image_bytes = response.content

        return await generate_image_embedding_from_byte(image_bytes)
    except Exception as e:
        logger.error(f"Error fetching image from URL {image_url}: {e}")
        raise
    
    
async def generate_product_embedding(
    image_bytes: bytes = None,
    image_url: str = None,
    product_name: str = "",
    product_description: str = "",
    image_weight: float = 0.5,
    text_weight: float = 0.5,
) -> list[float]:
    """Combined embedding for a product using both image and text for accurate matching."""
    
    if image_bytes:
        image_embedding = await generate_image_embedding_from_byte(image_bytes)
    elif image_url:
        image_embedding = await generate_image_embedding_from_url(image_url)
    else:
        raise ValueError("Either image_bytes or image_url must be provided for image embedding.")
    
    if product_name or product_description:
        text_embedding = await generate_text_embedding(f"{product_name} {product_description}")
    else:
        text_embedding = None
    
    # Weighted combination
    img_tensor = torch.tensor(image_embedding) if image_embedding else None
    text_tensor = torch.tensor(text_embedding) if text_embedding else None
    if img_tensor is not None and text_tensor is not None:
        embedding = image_weight * img_tensor + text_weight * text_tensor
    elif img_tensor is not None:
        embedding = img_tensor
    elif text_tensor is not None:
        embedding = text_tensor
    else:
        raise ValueError("Both image_embedding and text_embedding cannot be None.")
    
    embedding = embedding / embedding.norm(dim=-1, keepdim=True)
    return embedding.tolist()
    
    
    
    
    
    
async def store_product_embedding(
    db: AsyncSession, product_id: str, embedding: list[float]
):
    """Upsert embedding for a product."""
    existing = await db.execute(
        select(product_embedding_model.ProductEmbedding).where(product_embedding_model.ProductEmbedding.product_id == product_id)
    )
    row = existing.scalars().first()

    if row:
        row.embedding = embedding
    else:
        db.add(product_embedding_model.ProductEmbedding(product_id=product_id, embedding=embedding))

    await db.commit()
    
    
    
async def search_by_image(
    db: AsyncSession, image_embedding: list[float], limit: int = 5, threshold: float = 0.35
) -> list:
    """Find products with visually similar images using cosine distance."""
    results = await db.execute(
        select(product_embedding_model.ProductEmbedding)
        .order_by(product_embedding_model.ProductEmbedding.embedding.cosine_distance(image_embedding))
        .limit(limit)
    )
    matches = results.scalars().all()

    # Filter by similarity threshold (lower distance = more similar)
    # for match in matches:
    #     distance = match.embedding.cosine_distance_value(image_embedding)
    #     logger.info(f"Product ID: {match.product_id}, Cosine Distance: {distance}")
    #     if distance < threshold:
    #        return match
    
    return [m for m in matches if m.embedding.cosine_distance_value(image_embedding) < threshold]


async def delete_product_embedding(db: AsyncSession, product_id: str):
    """Remove embedding when a product is deleted."""
    await db.execute(
        delete(product_embedding_model.ProductEmbedding).where(product_embedding_model.ProductEmbedding.product_id == product_id)
    )
    await db.commit()
