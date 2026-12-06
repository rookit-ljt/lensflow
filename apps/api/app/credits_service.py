import secrets
import string
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .db_models import CreditCardCode, CreditTransaction, User, UserWallet


class InsufficientCreditsError(Exception):
    def __init__(self, needed: int, available: int):
        self.needed = needed
        self.available = available
        super().__init__(
            f"积分不足：本次操作需要 {needed} 积分，当前可用 {available} 积分。请充值或兑换积分后重试。"
        )


PRICING_CATALOG = [
    {
        "name": "文本生成 / 扩写",
        "category": "text",
        "cost": 1,
        "unit": "次",
        "description": "剧本、分镜叙事与提示词大模型扩写",
    },
    {
        "name": "标准图片生成 (1K)",
        "category": "image",
        "cost": 2,
        "unit": "张",
        "description": "标准清晰度文生图",
    },
    {
        "name": "高清图片生成 (2K)",
        "category": "image",
        "cost": 4,
        "unit": "张",
        "description": "2K 高清超清文生图",
    },
    {
        "name": "多模态参考图生成 / 重绘",
        "category": "image",
        "cost": 6,
        "unit": "张",
        "description": "包含 1~3 张参考图融合的多模态编辑",
    },
    {
        "name": "视频生成 (MiniMax H3)",
        "category": "video",
        "cost": 25,
        "unit": "次",
        "description": "高清 AI 视频生成 (首尾帧与运动控制)",
    },
    {
        "name": "Chat Agent 对话",
        "category": "agent",
        "cost": 1,
        "unit": "次",
        "description": "AI 创作助手多轮规划与方案构思",
    },
    {
        "name": "Mock 测试调用",
        "category": "mock",
        "cost": 0,
        "unit": "次",
        "description": "本地/无凭证编排测试 (免计费)",
    },
]


def calculate_generation_cost(
    kind: str,
    provider: str,
    model: str | None = None,
    parameters: dict[str, Any] | None = None,
) -> int:
    """Calculate point cost dynamically based on media mode, provider, and parameters."""
    if provider == "mock":
        return 0

    params = parameters or {}
    if kind == "text":
        return 1

    if kind == "image":
        raw_count = params.get("count", 1)
        if isinstance(raw_count, bool) or not isinstance(raw_count, int | float):
            try:
                parsed_count = int(raw_count) if raw_count is not None else 1
            except (TypeError, ValueError):
                parsed_count = 1
        else:
            parsed_count = int(raw_count)
        count = max(1, parsed_count)
        resolution = str(params.get("resolution") or params.get("size") or "1K")
        has_ref = bool(params.get("uploaded_assets") or params.get("context_source_node_ids"))
        base = 2
        if "2K" in resolution:
            base = 4
        if has_ref:
            base = max(base, 6)
        return base * count

    if kind == "video":
        return 25

    return 1


def calculate_agent_run_cost(provider: str) -> int:
    if provider == "mock":
        return 0
    return 1


def get_or_create_wallet(session: Session, user: User) -> UserWallet:
    wallet = session.scalar(select(UserWallet).where(UserWallet.user_id == user.id))
    if wallet is not None:
        return wallet

    # Local development user gets ample testing credits; registered users get starter bonus.
    is_local_user = user.email == "local@localhost.invalid"
    initial_credits = 9999 if is_local_user else 100

    wallet = UserWallet(
        user_id=user.id,
        balance=initial_credits,
        frozen=0,
        total_earned=initial_credits,
        total_spent=0,
    )
    session.add(wallet)
    session.flush()

    if initial_credits > 0:
        tx = CreditTransaction(
            user_id=user.id,
            wallet_id=wallet.id,
            amount=initial_credits,
            balance_after=initial_credits,
            type="grant",
            biz_type="gift",
            biz_id=str(user.id),
            idempotency_key=f"{user.id}:gift:initial",
            description="新用户注册/首次体验赠送积分",
        )
        session.add(tx)
        session.flush()

    return wallet


def _load_wallet_for_update(session: Session, user_id: uuid.UUID) -> UserWallet | None:
    statement = select(UserWallet).where(UserWallet.user_id == user_id)
    bind = session.get_bind()
    if bind is not None and bind.dialect.name != "sqlite":
        statement = statement.with_for_update()
    return session.scalar(statement)


def freeze_credits(
    session: Session,
    user: User,
    amount: int,
    biz_type: str,
    biz_id: str,
    description: str,
) -> bool:
    if amount <= 0:
        return True

    idempotency_key = f"{user.id}:{biz_type}:{biz_id}:freeze"
    existing_tx = session.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == idempotency_key)
    )
    if existing_tx is not None:
        return True

    get_or_create_wallet(session, user)
    for _ in range(3):
        wallet = _load_wallet_for_update(session, user.id)
        if wallet is None:
            raise InsufficientCreditsError(needed=amount, available=0)
        if wallet.balance < amount:
            raise InsufficientCreditsError(needed=amount, available=wallet.balance)

        updated = session.execute(
            update(UserWallet)
            .where(
                UserWallet.id == wallet.id,
                UserWallet.version == wallet.version,
                UserWallet.balance >= amount,
            )
            .values(
                balance=UserWallet.balance - amount,
                frozen=UserWallet.frozen + amount,
                version=UserWallet.version + 1,
            )
        )
        if updated.rowcount == 1:
            session.expire(wallet)
            refreshed = session.get(UserWallet, wallet.id)
            assert refreshed is not None
            tx = CreditTransaction(
                user_id=user.id,
                wallet_id=refreshed.id,
                amount=-amount,
                balance_after=refreshed.balance,
                type="freeze",
                biz_type=biz_type,
                biz_id=biz_id,
                idempotency_key=idempotency_key,
                description=description,
            )
            session.add(tx)
            session.flush()
            return True
        session.expire(wallet)

    latest = session.scalar(select(UserWallet).where(UserWallet.user_id == user.id))
    raise InsufficientCreditsError(needed=amount, available=latest.balance if latest else 0)


def settle_credits(
    session: Session,
    user_id: uuid.UUID,
    amount: int,
    biz_type: str,
    biz_id: str,
    description: str,
) -> bool:
    if amount <= 0:
        return True

    idempotency_key = f"{user_id}:{biz_type}:{biz_id}:consume"
    refund_key = f"{user_id}:{biz_type}:{biz_id}:refund"
    existing_consume = session.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == idempotency_key)
    )
    if existing_consume is not None:
        return True
    existing_refund = session.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == refund_key)
    )
    if existing_refund is not None:
        return False

    for _ in range(3):
        wallet = _load_wallet_for_update(session, user_id)
        if wallet is None:
            return False
        deduct_frozen = min(wallet.frozen, amount)
        updated = session.execute(
            update(UserWallet)
            .where(UserWallet.id == wallet.id, UserWallet.version == wallet.version)
            .values(
                frozen=UserWallet.frozen - deduct_frozen,
                total_spent=UserWallet.total_spent + amount,
                version=UserWallet.version + 1,
            )
        )
        if updated.rowcount == 1:
            session.expire(wallet)
            refreshed = session.get(UserWallet, wallet.id)
            assert refreshed is not None
            tx = CreditTransaction(
                user_id=user_id,
                wallet_id=refreshed.id,
                amount=-amount,
                balance_after=refreshed.balance,
                type="consume",
                biz_type=biz_type,
                biz_id=biz_id,
                idempotency_key=idempotency_key,
                description=description,
            )
            session.add(tx)
            session.flush()
            return True
        session.expire(wallet)
    return False


def refund_credits(
    session: Session,
    user_id: uuid.UUID,
    amount: int,
    biz_type: str,
    biz_id: str,
    description: str,
) -> bool:
    if amount <= 0:
        return True

    idempotency_key = f"{user_id}:{biz_type}:{biz_id}:refund"
    consume_key = f"{user_id}:{biz_type}:{biz_id}:consume"
    existing_refund = session.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == idempotency_key)
    )
    if existing_refund is not None:
        return True
    existing_consume = session.scalar(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == consume_key)
    )
    if existing_consume is not None:
        return False

    for _ in range(3):
        wallet = _load_wallet_for_update(session, user_id)
        if wallet is None:
            return False
        deduct_frozen = min(wallet.frozen, amount)
        updated = session.execute(
            update(UserWallet)
            .where(UserWallet.id == wallet.id, UserWallet.version == wallet.version)
            .values(
                frozen=UserWallet.frozen - deduct_frozen,
                balance=UserWallet.balance + amount,
                version=UserWallet.version + 1,
            )
        )
        if updated.rowcount == 1:
            session.expire(wallet)
            refreshed = session.get(UserWallet, wallet.id)
            assert refreshed is not None
            tx = CreditTransaction(
                user_id=user_id,
                wallet_id=refreshed.id,
                amount=amount,
                balance_after=refreshed.balance,
                type="refund",
                biz_type=biz_type,
                biz_id=biz_id,
                idempotency_key=idempotency_key,
                description=description,
            )
            session.add(tx)
            session.flush()
            return True
        session.expire(wallet)
    return False


def redeem_code(session: Session, user: User, code: str) -> int:
    clean_code = code.strip().upper()
    card = session.scalar(select(CreditCardCode).where(CreditCardCode.code == clean_code))
    if card is None:
        raise HTTPException(status_code=404, detail="兑换码无效或不存在，请检查后重新输入")
    if card.is_redeemed:
        raise HTTPException(status_code=400, detail="该兑换码已被使用过")
    if card.expires_at is not None:
        expires_at = card.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if expires_at <= datetime.now(UTC):
            raise HTTPException(status_code=400, detail="该兑换码已过期")

    now = datetime.now(UTC)
    claimed = session.execute(
        update(CreditCardCode)
        .where(CreditCardCode.id == card.id, CreditCardCode.is_redeemed.is_(False))
        .values(
            is_redeemed=True,
            redeemed_by_user_id=user.id,
            redeemed_at=now,
        )
    )
    if claimed.rowcount != 1:
        raise HTTPException(status_code=400, detail="该兑换码已被使用过")

    get_or_create_wallet(session, user)
    for _ in range(3):
        wallet = _load_wallet_for_update(session, user.id)
        if wallet is None:
            raise HTTPException(status_code=500, detail="钱包状态异常")
        updated = session.execute(
            update(UserWallet)
            .where(UserWallet.id == wallet.id, UserWallet.version == wallet.version)
            .values(
                balance=UserWallet.balance + card.credits,
                total_earned=UserWallet.total_earned + card.credits,
                version=UserWallet.version + 1,
            )
        )
        if updated.rowcount == 1:
            session.expire(wallet)
            refreshed = session.get(UserWallet, wallet.id)
            assert refreshed is not None
            tx = CreditTransaction(
                user_id=user.id,
                wallet_id=refreshed.id,
                amount=card.credits,
                balance_after=refreshed.balance,
                type="redeem",
                biz_type="code",
                biz_id=str(card.id),
                idempotency_key=f"{user.id}:code:{card.id}:redeem",
                description=f"卡密兑换充值: {card.code} (+{card.credits} 积分)",
            )
            session.add(tx)
            session.flush()
            return card.credits
        session.expire(wallet)
    raise HTTPException(status_code=409, detail="钱包并发更新冲突，请重试")


def grant_credits(
    session: Session,
    user_id: uuid.UUID,
    amount: int,
    description: str,
) -> UserWallet:
    user = session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="指定用户不存在")

    wallet = get_or_create_wallet(session, user)
    wallet.balance += amount
    if amount > 0:
        wallet.total_earned += amount

    tx = CreditTransaction(
        user_id=user.id,
        wallet_id=wallet.id,
        amount=amount,
        balance_after=wallet.balance,
        type="grant",
        biz_type="admin",
        biz_id=str(uuid.uuid4()),
        idempotency_key=f"{user.id}:admin:{uuid.uuid4()}",
        description=description or "管理员调整积分",
    )
    session.add(tx)
    session.flush()
    return wallet


def generate_card_codes(
    session: Session,
    count: int = 5,
    credits: int = 100,
    expires_days: int = 30,
) -> list[CreditCardCode]:
    alphabet = string.ascii_uppercase + string.digits
    chars = [c for c in alphabet if c not in "01IO"]  # omit ambiguous characters
    created: list[CreditCardCode] = []
    expires_at = datetime.now(UTC) + timedelta(days=expires_days)

    for _ in range(count):
        part1 = "".join(secrets.choice(chars) for _ in range(4))
        part2 = "".join(secrets.choice(chars) for _ in range(4))
        code_str = f"LENS-{part1}-{part2}"
        card = CreditCardCode(
            code=code_str,
            credits=credits,
            expires_at=expires_at,
        )
        session.add(card)
        created.append(card)

    session.flush()
    return created
