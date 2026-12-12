"""
Корзина на базе Redis.

Структура хранения:
  Ключ:     cart:{session_id}   — Redis Hash
  Поле:     "{product_id}"      — строковый ключ
  Значение: "{quantity}"        — строковое число
  TTL: 7 дней (продлевается при каждом обращении).
"""

from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.dependencies import get_optional_current_user
from app.models import Product, User
from app.pricing import get_unit_price_for_qty
from app.schemas import CartItemAdd, CartItemRead, CartItemRemove, CartRead

router = APIRouter()

CART_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 дней


def _cart_key(session_id: str, user_id: int | None = None) -> str:
    if user_id:
        return f"cart:user:{user_id}"
    return f"cart:{session_id}"


def _get_redis(request: Request):
    return request.app.state.redis


@router.post("/add", response_model=CartRead, summary="Добавить / обновить товар в корзине")
async def add_to_cart(
    body: CartItemAdd,
    request: Request,
    user: User | None = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> CartRead:
    redis = _get_redis(request)

    result = await db.execute(select(Product).where(Product.id == body.product_id))
    product = result.scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Товар с id={body.product_id} не найден")
    # Товары с in_stock=False принимаются под заказ — блокировка корзины убрана

    key = _cart_key(body.session_id, user_id=user.id if user else None)
    await redis.hincrby(key, str(body.product_id), body.quantity)
    await redis.expire(key, CART_TTL_SECONDS)
    return await _build_cart(body.session_id, redis, db, cart_key=key)


@router.get("/{session_id}", response_model=CartRead, summary="Получить содержимое корзины")
async def get_cart(
    session_id: str,
    request: Request,
    user: User | None = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> CartRead:
    redis = _get_redis(request)
    key = _cart_key(session_id, user_id=user.id if user else None)
    return await _build_cart(session_id, redis, db, cart_key=key)


@router.delete("/remove", response_model=CartRead, summary="Удалить позицию из корзины")
async def remove_from_cart(
    body: CartItemRemove,
    request: Request,
    user: User | None = Depends(get_optional_current_user),
    db: AsyncSession = Depends(get_db),
) -> CartRead:
    redis = _get_redis(request)
    key = _cart_key(body.session_id, user_id=user.id if user else None)
    deleted = await redis.hdel(key, str(body.product_id))
    if deleted == 0:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Товар id={body.product_id} не найден в корзине",
        )
    await redis.expire(key, CART_TTL_SECONDS)
    return await _build_cart(body.session_id, redis, db, cart_key=key)


async def _build_cart(session_id: str, redis, db: AsyncSession, cart_key: str | None = None) -> CartRead:
    """Читает корзину из Redis и обогащает данными из PostgreSQL."""
    key = cart_key or _cart_key(session_id)
    raw: dict[str, str] = await redis.hgetall(key)

    if not raw:
        return CartRead(session_id=session_id, items=[], total=Decimal("0.00"))

    product_ids = [int(pid) for pid in raw.keys()]
    result = await db.execute(select(Product).where(Product.id.in_(product_ids)))
    products_map: dict[int, Product] = {p.id: p for p in result.scalars().all()}

    items: list[CartItemRead] = []
    total = Decimal("0.00")

    for pid_str, qty_str in raw.items():
        pid = int(pid_str)
        qty = int(qty_str)
        product = products_map.get(pid)
        if product is None:
            await redis.hdel(key, pid_str)
            continue
        unit_price = get_unit_price_for_qty(product, qty)
        subtotal = unit_price * qty
        total += subtotal
        items.append(CartItemRead(
            product_id=pid,
            quantity=qty,
            name=product.name,
            sku=getattr(product, "sku", None),
            price=unit_price,
            image_url=product.image_url,
            subtotal=subtotal,
            min_order_qty=getattr(product, "min_order_qty", 1) or 1,
            dimensions_mm=getattr(product, "dimensions_mm", None),
            material_specs=getattr(product, "material_specs", None),
            price_tiers=getattr(product, "price_tiers", []) or [],
        ))

    return CartRead(session_id=session_id, items=items, total=total)
