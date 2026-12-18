"""Contests routes for cabinet - user participation in games/contests."""

import random
import unicodedata
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database.crud.contest import get_active_rounds, get_attempt
from app.database.crud.subscription import get_active_subscriptions_by_user_id, get_subscription_by_user_id
from app.database.models import SubscriptionStatus, User


async def _resolve_subscription_for_prize(db, user_id: int):
    """Resolve the subscription that decides contest eligibility."""
    if settings.is_multi_tariff_enabled():
        active_subs = await get_active_subscriptions_by_user_id(db, user_id)
        # Prefer non-daily with most days left
        non_daily = [s for s in active_subs if not (s.tariff and getattr(s.tariff, 'is_daily', False))]
        eligible = non_daily or active_subs
        return max(eligible, key=lambda s: s.days_left) if eligible else None
    return await get_subscription_by_user_id(db, user_id)


from app.services.contest_rotation_service import (
    GAME_ANAGRAM,
    GAME_BLITZ,
    GAME_CIPHER,
    GAME_EMOJI,
    GAME_LOCKS,
    GAME_QUEST,
    GAME_SERVER,
)
from app.services.contests.attempt_service import (
    PRIZE_ERROR_AUTOPAY_BLOCKED,
    PrizeAward,
    contest_attempt_service,
    parse_prize_value,
)
from app.services.contests.enums import PrizeType

from ..dependencies import get_cabinet_db, get_current_cabinet_user


logger = structlog.get_logger(__name__)

router = APIRouter(prefix='/contests', tags=['Cabinet Contests'])


# ============ Schemas ============


class ContestInfo(BaseModel):
    """Contest/game info."""

    id: int
    slug: str
    name: str
    description: str | None = None
    prize_type: str
    prize_value: str
    # The prize as the server pays it (parse_prize_value): days for ``days``,
    # kopeks for ``balance``; null for other types and for a value that would
    # not be paid out.
    prize_days: int | None = None
    prize_amount_kopeks: int | None = None
    is_available: bool
    already_played: bool = False


class ContestGameData(BaseModel):
    """Data for playing a contest game."""

    round_id: int
    game_type: str
    game_data: dict[str, Any]
    instructions: str


class ContestAnswerRequest(BaseModel):
    """Request to submit contest answer.

    Quest and locks games send the picked index: ``"<idx>"``. The older
    ``"<idx>_<x>"`` form is still accepted; everything after ``_`` is ignored.
    """

    round_id: int | None = None
    answer: str = Field(..., max_length=256)


class ContestResult(BaseModel):
    """Result of contest attempt."""

    is_winner: bool
    message: str
    prize_type: str | None = None
    prize_value: str | None = None
    # Set when the win counts but the prize was not credited:
    # autopay_blocked | no_subscription | no_user | invalid_value | unsupported | failed.
    prize_error: str | None = None
    # What was credited on this win; null when nothing of that kind was credited.
    prize_days: int | None = None
    prize_amount_kopeks: int | None = None


def _payable_prize(prize_type: str | None, prize_value: str | None) -> tuple[int | None, int | None]:
    """(days, kopeks) the template pays out, by the same rules as the payout."""
    if prize_type == PrizeType.DAYS.value:
        days = parse_prize_value(prize_type, prize_value)
        return (days if isinstance(days, int) else None), None
    if prize_type == PrizeType.BALANCE.value:
        kopeks = parse_prize_value(prize_type, prize_value)
        return None, (kopeks if isinstance(kopeks, int) else None)
    return None, None


# ============ Helpers ============


def _user_allowed(subscription) -> bool:
    """Check if user is allowed to participate in contests."""
    if not subscription:
        return False
    return subscription.status in {
        SubscriptionStatus.ACTIVE.value,
        SubscriptionStatus.TRIAL.value,
        SubscriptionStatus.LIMITED.value,
    }


# Bot strategies expect "<prefix>_<idx>" for index games.
_INDEX_GAME_PREFIXES = {GAME_QUEST: 'quest', GAME_LOCKS: 'locks'}

_LOSE_MESSAGES = {
    GAME_QUEST: ['Empty node', 'Wrong server', 'Try another'],
    GAME_LOCKS: ['Locked', 'No access', 'Try again'],
    GAME_SERVER: ['Server overloaded', 'No response', 'Try tomorrow'],
}
_DEFAULT_LOSE_MESSAGES = ['Incorrect', 'Try again next round']
_ROUND_FULL_MESSAGE = 'Try again next round'
_AUTOPAY_BLOCKED_MESSAGE = 'Prize not credited: autopay is enabled on your subscription. Please contact support.'
_NOT_CREDITED_MESSAGE = 'Prize not credited. Please contact support.'


def _normalize_answer(game_type: str, raw_answer: str) -> str | None:
    """Convert a cabinet answer to the strategy format; ``None`` if malformed."""
    answer = raw_answer.strip()
    if any(unicodedata.category(char) == 'Cc' for char in answer):
        return None
    prefix = _INDEX_GAME_PREFIXES.get(game_type)
    if prefix:
        idx = answer.split('_', 1)[0]
        if not (idx.isascii() and idx.isdigit()):
            return None
        return f'{prefix}_{int(idx)}'
    if game_type == GAME_BLITZ:
        return answer.lower()
    return answer


def _format_rubles(kopeks: int) -> str:
    if kopeks % 100 == 0:
        return str(kopeks // 100)
    return f'{kopeks / 100:.2f}'


def _prize_text(prize: PrizeAward | None) -> str:
    """Prize part of the win message, in the format the cabinet already shows."""
    if prize is None:
        return ''
    if prize.error == PRIZE_ERROR_AUTOPAY_BLOCKED:
        return _AUTOPAY_BLOCKED_MESSAGE
    if prize.error:
        return _NOT_CREDITED_MESSAGE
    if prize.prize_type == PrizeType.DAYS.value:
        return f'Subscription extended by {prize.days} days'
    if prize.prize_type == PrizeType.BALANCE.value:
        return f'Balance increased by {_format_rubles(prize.kopeks)}'
    return prize.custom_text


# ============ Routes ============


class ContestsCountResponse(BaseModel):
    """Count of available contests."""

    count: int


@router.get('/count', response_model=ContestsCountResponse)
async def get_contests_count(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get count of contests available for the user."""
    subscription = await _resolve_subscription_for_prize(db, user.id)

    if not _user_allowed(subscription):
        return ContestsCountResponse(count=0)

    active_rounds = await get_active_rounds(db)

    # Count unique available contests (not yet played)
    count = 0
    seen_templates = set()
    for rnd in active_rounds:
        if not rnd.template or not rnd.template.is_enabled:
            continue
        tpl_slug = rnd.template.slug if rnd.template else ''
        if tpl_slug in seen_templates:
            continue
        seen_templates.add(tpl_slug)

        # Check if user already played this round
        attempt = await get_attempt(db, rnd.id, user.id)
        if not attempt:
            count += 1

    return ContestsCountResponse(count=count)


@router.get('', response_model=list[ContestInfo])
async def get_contests(
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get list of available contests/games."""
    subscription = await _resolve_subscription_for_prize(db, user.id)

    if not _user_allowed(subscription):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Contests are only available for users with active or trial subscriptions',
        )

    active_rounds = await get_active_rounds(db)

    # Group by template to avoid duplicates
    unique_templates = {}
    for rnd in active_rounds:
        if not rnd.template or not rnd.template.is_enabled:
            continue
        tpl_slug = rnd.template.slug if rnd.template else ''
        if tpl_slug not in unique_templates:
            unique_templates[tpl_slug] = rnd

    contests = []
    for tpl_slug, rnd in unique_templates.items():
        # Check if user already played this round
        attempt = await get_attempt(db, rnd.id, user.id)
        prize_days, prize_amount_kopeks = _payable_prize(rnd.template.prize_type, rnd.template.prize_value)

        contests.append(
            ContestInfo(
                id=rnd.id,
                slug=tpl_slug,
                name=rnd.template.name if rnd.template else tpl_slug,
                description=rnd.template.description if rnd.template else None,
                prize_type=rnd.template.prize_type if rnd.template else 'days',
                prize_value=rnd.template.prize_value if rnd.template else '1',
                prize_days=prize_days,
                prize_amount_kopeks=prize_amount_kopeks,
                is_available=True,
                already_played=attempt is not None,
            )
        )

    return contests


@router.get('/{round_id}', response_model=ContestGameData)
async def get_contest_game(
    round_id: int,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Get game data for a specific contest round."""
    subscription = await _resolve_subscription_for_prize(db, user.id)

    if not _user_allowed(subscription):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Contests are only available for users with active or trial subscriptions',
        )

    active_rounds = await get_active_rounds(db)
    round_obj = next((r for r in active_rounds if r.id == round_id), None)

    if not round_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Contest round not found or already finished',
        )

    if not round_obj.template or not round_obj.template.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This contest is disabled',
        )

    # Check if already played
    attempt = await get_attempt(db, round_id, user.id)
    if attempt:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='You have already played this round',
        )

    tpl = round_obj.template
    game_type = tpl.slug
    game_data = {}
    instructions = ''

    if game_type == GAME_QUEST:
        rows = round_obj.payload.get('rows', 3)
        cols = round_obj.payload.get('cols', 3)
        game_data = {
            'rows': rows,
            'cols': cols,
            'grid_size': rows * cols,
        }
        instructions = 'Select one of the nodes in the grid. Find the hidden server!'

    elif game_type == GAME_LOCKS:
        total = round_obj.payload.get('total', 20)
        game_data = {
            'total': total,
        }
        instructions = 'Find the unlocked button among the locks!'

    elif game_type == GAME_SERVER:
        flags = round_obj.payload.get('flags') or []
        shuffled_flags = flags.copy()
        random.shuffle(shuffled_flags)
        game_data = {
            'flags': shuffled_flags,
        }
        instructions = 'Choose a server by clicking on a flag!'

    elif game_type == GAME_CIPHER:
        question = round_obj.payload.get('question', '')
        game_data = {
            'question': question,
            'input_type': 'text',
        }
        instructions = 'Decrypt the cipher and enter the answer!'

    elif game_type == GAME_EMOJI:
        question = round_obj.payload.get('question', '🤔')
        emoji_list = question.split()
        random.shuffle(emoji_list)
        game_data = {
            'question': ' '.join(emoji_list),
            'input_type': 'text',
        }
        instructions = 'Guess the service by emojis!'

    elif game_type == GAME_ANAGRAM:
        letters = round_obj.payload.get('letters', '')
        game_data = {
            'letters': letters,
            'input_type': 'text',
        }
        instructions = 'Make a word from the given letters!'

    elif game_type == GAME_BLITZ:
        game_data = {
            'button_text': "I'm here!",
        }
        instructions = 'Click the button as fast as you can!'

    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Unknown contest type',
        )

    return ContestGameData(
        round_id=round_id,
        game_type=game_type,
        game_data=game_data,
        instructions=instructions,
    )


@router.post('/{round_id}/answer', response_model=ContestResult)
async def submit_contest_answer(
    round_id: int,
    request: ContestAnswerRequest,
    user: User = Depends(get_current_cabinet_user),
    db: AsyncSession = Depends(get_cabinet_db),
):
    """Submit answer for a contest round. The outcome is decided on the server."""
    subscription = await _resolve_subscription_for_prize(db, user.id)

    if not _user_allowed(subscription):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail='Contests are only available for users with active or trial subscriptions',
        )

    active_rounds = await get_active_rounds(db)
    round_obj = next((r for r in active_rounds if r.id == round_id), None)

    if not round_obj:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Contest round not found or already finished',
        )

    tpl = round_obj.template
    if not tpl or not tpl.is_enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This contest is disabled',
        )

    # Read before the service commits or rolls back the session.
    game_type = tpl.slug
    prize_type = tpl.prize_type
    prize_value = tpl.prize_value
    user_id = user.id
    language = user.language or 'ru'

    answer = _normalize_answer(game_type, request.answer)
    if answer is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Invalid answer format',
        )

    result = await contest_attempt_service.submit_answer(
        db,
        round_id=round_id,
        user_id=user_id,
        answer=answer,
        language=language,
    )

    if result.round_finished:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail='Contest round not found or already finished',
        )
    if result.disabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='This contest is disabled',
        )
    if result.unsupported:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='Unknown contest type',
        )
    if result.already_played:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail='You have already played this round',
        )
    if not result.success:
        # Only a transient failure is left here: nothing was saved, the answer can be sent again.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail='Could not process the answer, please try again',
        )

    if result.is_winner:
        credited = result.prize if result.prize and not result.prize.error else None
        return ContestResult(
            is_winner=True,
            message=f'🎉 Congratulations! You won! {_prize_text(result.prize)}',
            prize_type=prize_type,
            prize_value=prize_value,
            prize_error=result.prize.error if result.prize else None,
            prize_days=credited.days if credited and credited.prize_type == PrizeType.DAYS.value else None,
            prize_amount_kopeks=(
                credited.kopeks if credited and credited.prize_type == PrizeType.BALANCE.value else None
            ),
        )

    if result.answer_correct:
        # Correct, but every winner slot of the round is already taken.
        return ContestResult(is_winner=False, message=_ROUND_FULL_MESSAGE)

    messages = _LOSE_MESSAGES.get(game_type, _DEFAULT_LOSE_MESSAGES)
    return ContestResult(
        is_winner=False,
        message=random.choice(messages),
    )
