import asyncio
from collections.abc import Callable


async def run_file_operation[**P, R](operation: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """Выполняет файловую операцию в потоке и при отмене ждёт освобождения файла."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    cancelled = False
    # asyncio.wait оставляет поток под наблюдением даже при повторной отмене вызывающей задачи.
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not worker.cancelled():
            worker.exception()
        raise asyncio.CancelledError
    return worker.result()
