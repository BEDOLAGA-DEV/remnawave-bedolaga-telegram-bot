"""Gift recipients never see the buyer's raw email or Telegram id (PUB-11).

/pending returned ``contact_value`` as is (the buyer's email, preferred even
when a username exists, or ``id:<telegram_id>``); /received fell back to it.
Anyone holding a forwarded gift link learned the buyer's contact details.
"""

from types import SimpleNamespace

import pytest

from app.cabinet.routes import gift
from app.database.models import GuestPurchase, GuestPurchaseStatus, Tariff, User
from tests.fixtures.sqlite_memory import memory_session


@pytest.mark.parametrize(
    ('buyer_username', 'contact', 'expected'),
    [
        ('alice', 'alice.private@example.com', '@alice'),
        (None, 'alice.private@example.com', 'a***@example.com'),
        (None, '@alice', '@alice'),
        (None, 'id:123456789', None),
        (None, '', None),
    ],
)
def test_sender_display_masks_contact(buyer_username, contact, expected):
    buyer = SimpleNamespace(username=buyer_username) if buyer_username else None
    purchase = SimpleNamespace(buyer=buyer, contact_value=contact)

    assert gift._gift_sender_display(purchase) == expected


@pytest.mark.parametrize('endpoint', ['pending', 'received'])
async def test_gift_endpoints_do_not_leak_buyer_contact(monkeypatch, endpoint):
    tables = [User.__table__, Tariff.__table__, GuestPurchase.__table__]
    async with memory_session(monkeypatch, tables) as db:
        buyer = User(id=1, telegram_id=555000111, email='buyer.secret@example.com')
        recipient = User(id=2, telegram_id=555000222)
        db.add_all([buyer, recipient])
        await db.flush()
        rows = [
            ('email', 'buyer.secret@example.com'),
            ('telegram', 'id:555000111'),
        ]
        for index, (contact_type, contact_value) in enumerate(rows):
            db.add(
                GuestPurchase(
                    token=f'gift-token-{index:02d}-abcdef',
                    contact_type=contact_type,
                    contact_value=contact_value,
                    is_gift=True,
                    buyer_user_id=1,
                    user_id=2,
                    period_days=30,
                    amount_kopeks=10000,
                    status=GuestPurchaseStatus.PENDING_ACTIVATION.value,
                )
            )
        await db.commit()

        handler = gift.get_pending_gifts if endpoint == 'pending' else gift.get_received_gifts
        gifts = await handler(user=recipient, db=db)

    shown = [item.sender_display for item in gifts]
    assert sorted(shown, key=str) == sorted(['b***@example.com', None], key=str)
    assert not any('buyer.secret' in str(value) or '555000111' in str(value) for value in shown)
