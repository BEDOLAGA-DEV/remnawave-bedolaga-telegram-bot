"""Тестовые платежи админа (кнопка «Тестовый платёж» в настройках бота) — без билетов.

Метка пишется в ``admin_test_payments`` ДО оплаты, в момент создания счёта.
Транзакция с меткой не даёт билетов ни в быстром пути, ни в сверке — независимо
от настройки розыгрыша «исключать админов».

Сопоставление метки и транзакции:
* есть ``local_payment_id`` (строка провайдера: YooKassa, MulenPay, PayPalych,
  CryptoBot, Freekassa, Kassa AI, RioPay) — точно, по ``<provider>.transaction_id``;
* нет (Telegram Stars, Tribute: счёт без своей строки) — по окну: транзакция того
  же метода того же админа, созданная в ``[created_at, expires_at)``. Окно может
  захватить настоящий платёж админа этим методом — для теста это безопаснее, чем
  выдать билет.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database.models import (
    AdminTestPayment,
    CryptoBotPayment,
    FreekassaPayment,
    KassaAiPayment,
    MulenPayPayment,
    Pal24Payment,
    RioPayPayment,
    Transaction,
    YooKassaPayment,
)


TEST_PAYMENT_WINDOW = timedelta(hours=48)
_PROVIDER_ROWS = {
    'yookassa': YooKassaPayment,
    'mulenpay': MulenPayPayment,
    'pal24': Pal24Payment,
    'cryptobot': CryptoBotPayment,
    'freekassa': FreekassaPayment,
    'kassa_ai': KassaAiPayment,
    'riopay': RioPayPayment,
}


async def record_admin_test_payment(
    db: AsyncSession, *, method: str, user_id: int, local_payment_id: int | None = None
) -> None:
    """Метка тестового платежа. С commit: ссылка на оплату показывается админу после
    этого вызова, и сбой отправки сообщения не должен откатить метку."""
    now = datetime.now(UTC)
    if method not in _PROVIDER_ROWS:
        local_payment_id = None
    db.add(
        AdminTestPayment(
            method=method,
            user_id=user_id,
            local_payment_id=local_payment_id,
            created_at=now,
            expires_at=now + TEST_PAYMENT_WINDOW,
        )
    )
    await db.commit()


def admin_test_payment_clause():
    """SQL-условие «транзакция — тестовый платёж админа» (для ``transactions``).

    Каждый ``EXISTS`` — один уровень вложенности: ``transactions`` коррелирует с
    внешним запросом (во вложенном ``EXISTS`` SQLAlchemy добавил бы её во FROM).
    """
    mark = AdminTestPayment
    clauses = [
        exists(
            select(mark.id).where(
                mark.user_id == Transaction.user_id,
                mark.method == Transaction.payment_method,
                mark.local_payment_id.is_(None),
                Transaction.created_at >= mark.created_at,
                Transaction.created_at < mark.expires_at,
            )
        )
    ]
    for method, model in _PROVIDER_ROWS.items():
        clauses.append(
            exists(
                select(mark.id)
                .join(model, model.id == mark.local_payment_id)
                .where(mark.method == method, model.transaction_id == Transaction.id)
            )
        )
    return or_(*clauses)
