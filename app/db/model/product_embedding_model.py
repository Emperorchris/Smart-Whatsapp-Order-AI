from datetime import datetime, timezone
import uuid
from sqlalchemy import UUID, Column, Integer, String, Text, DateTime, ForeignKey, Numeric
from ..base import Base
from ...core import utils
from pgvector.sqlalchemy import Vector

class ProductEmbedding(Base):
    __tablename__ = "product_embeddings"
    id = Column(UUID, primary_key=True, default=uuid.uuid4, index=True, unique=True)
    product_id = Column(ForeignKey("products.id", ondelete="CASCADE"))
    embedding = Column(Vector(512), nullable=False)
    created_at = Column(DateTime, nullable=False, default=datetime.now(tz=timezone.utc))
    updated_at = Column(DateTime, nullable=False, default=datetime.now(tz=timezone.utc), onupdate=datetime.now(tz=timezone.utc))