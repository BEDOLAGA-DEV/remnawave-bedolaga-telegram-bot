"""Password hashing utilities using bcrypt."""

import asyncio
import weakref

import bcrypt


BCRYPT_ROUNDS = 12

# bcrypt reads at most 72 bytes of input; bcrypt 5 raises on anything longer.
MAX_PASSWORD_BYTES = 72

# One bcrypt round at cost 12 takes ~200 ms of CPU. The bot, webhooks and the
# cabinet share one event loop, so hashing runs in worker threads, and only a
# few at a time: a burst of logins waits for a slot instead of taking every
# thread of the default executor.
MAX_CONCURRENT_HASHES = 4

# A semaphore belongs to one event loop; production has one, tests start several.
_hash_semaphores: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = weakref.WeakKeyDictionary()

# Hash of a random string, checked when there is no real hash to compare
# against, so an unknown account costs as much time as a wrong password.
_DUMMY_HASH: str | None = None


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    semaphore = _hash_semaphores.get(loop)
    if semaphore is None:
        semaphore = asyncio.Semaphore(MAX_CONCURRENT_HASHES)
        _hash_semaphores[loop] = semaphore
    return semaphore


def password_fits_bcrypt(password: str) -> bool:
    return len(password.encode('utf-8')) <= MAX_PASSWORD_BYTES


def hash_password(password: str) -> str:
    """
    Hash a password using bcrypt.

    Args:
        password: Plain text password

    Returns:
        Hashed password string
    """
    password_bytes = password.encode('utf-8')
    salt = bcrypt.gensalt(rounds=BCRYPT_ROUNDS)
    hashed = bcrypt.hashpw(password_bytes, salt)
    return hashed.decode('utf-8')


def verify_password(password: str, password_hash: str) -> bool:
    """
    Verify a password against its hash.

    Args:
        password: Plain text password to verify
        password_hash: Previously hashed password

    Returns:
        True if password matches, False otherwise
    """
    try:
        password_bytes = password.encode('utf-8')
        hash_bytes = password_hash.encode('utf-8')
        return bcrypt.checkpw(password_bytes, hash_bytes)
    except (ValueError, TypeError):
        return False


def _dummy_hash() -> str:
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = hash_password(bcrypt.gensalt().decode('ascii'))
    return _DUMMY_HASH


def _verify_or_burn(password: str, password_hash: str | None) -> bool:
    if not password_hash:
        fitted = password.encode('utf-8')[:MAX_PASSWORD_BYTES].decode('utf-8', 'ignore')
        verify_password(fitted, _dummy_hash())
        return False
    return verify_password(password, password_hash)


async def hash_password_async(password: str) -> str:
    """hash_password in a worker thread, at most MAX_CONCURRENT_HASHES at a time."""
    async with _semaphore():
        return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, password_hash: str | None) -> bool:
    """verify_password in a worker thread, at most MAX_CONCURRENT_HASHES at a time.

    With no stored hash (unknown account, or one without a password) it still
    runs a bcrypt check against a dummy hash and returns False, so the response
    time does not tell those cases apart from a wrong password.
    """
    async with _semaphore():
        return await asyncio.to_thread(_verify_or_burn, password, password_hash)
