import json
import logging
import math
import os
import threading

from datetime import date, timedelta
from pathlib import Path
from tempfile import NamedTemporaryFile

from .config import (
    CONFIRM_REMINDER_FILE,
    HELP_OFFERED_FILE,
    STATS_FILE,
    STATS_HISTORY_DAYS,
)

logger = logging.getLogger(__name__)

STATS_KEYS = ("orders", "messages", "codes", "denied")

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

_lock = threading.Lock()
_paused = False
_history: dict[str, dict[str, int]] | None = None
_help_offered: set[str] | None = None
_confirm_reminders: dict[str, dict[str, float]] | None = None


def is_paused() -> bool:
    with _lock:
        return _paused


def set_paused(value: bool) -> None:
    global _paused

    with _lock:
        _paused = value


def _stats_path() -> Path:
    return DATA_DIR / STATS_FILE


def _write_json(path: Path, value: object) -> None:
    temporary_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            json.dump(value, temporary, ensure_ascii=False, indent=2, sort_keys=True)
            temporary.flush()
            os.fsync(temporary.fileno())
        temporary_path.replace(path)
    except Exception:
        logger.exception("Не удалось сохранить состояние в %s.", path)
        if temporary_path is not None:
            try:
                temporary_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Не удалось удалить временный файл %s.", temporary_path)


def _read_history() -> dict[str, dict[str, int]]:
    path = _stats_path()

    if not path.exists():
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Не удалось прочитать статистику из %s.", path)
        return {}

    if not isinstance(raw, dict):
        return {}

    history = {}
    for day, counters in raw.items():
        if not isinstance(counters, dict):
            continue
        history[day] = dict.fromkeys(STATS_KEYS, 0)
        for key in STATS_KEYS:
            try:
                history[day][key] = max(0, int(counters.get(key, 0)))
            except (ValueError, TypeError, OverflowError):
                continue
    return history


def _loaded_history() -> dict[str, dict[str, int]]:
    global _history

    if _history is None:
        _history = _read_history()

    return _history


def _prune(history: dict[str, dict[str, int]]) -> None:
    oldest = (date.today() - timedelta(days=STATS_HISTORY_DAYS)).isoformat()

    for day in [day for day in history if day < oldest]:
        del history[day]


def period_start(days: int) -> date:
    return date.today() - timedelta(days=days - 1)


def record(key: str) -> None:
    with _lock:
        history = _loaded_history()
        counters = history.setdefault(
            date.today().isoformat(),
            dict.fromkeys(STATS_KEYS, 0),
        )
        counters[key] = counters.get(key, 0) + 1

        _prune(history)
        _write_json(_stats_path(), history)


def snapshot(days: int = 1) -> dict[str, int]:
    with _lock:
        history = _loaded_history()
        first = period_start(days).isoformat()
        last = date.today().isoformat()

        totals = dict.fromkeys(STATS_KEYS, 0)

        for day, counters in history.items():
            if first <= day <= last:
                for key in STATS_KEYS:
                    totals[key] += counters.get(key, 0)

        return totals


def stats_day() -> date:
    return date.today()


def _help_offered_path() -> Path:
    return DATA_DIR / HELP_OFFERED_FILE


def _read_help_offered() -> set[str]:
    path = _help_offered_path()

    if not path.exists():
        return set()

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Не удалось прочитать список чатов из %s.", path)
        return set()

    if not isinstance(raw, list):
        return set()

    return {str(chat_id) for chat_id in raw}


def _loaded_help_offered() -> set[str]:
    global _help_offered

    if _help_offered is None:
        _help_offered = _read_help_offered()

    return _help_offered


def is_help_offered(chat_id: int | str) -> bool:
    with _lock:
        return str(chat_id) in _loaded_help_offered()


def mark_help_offered(chat_id: int | str) -> bool:
    with _lock:
        chats = _loaded_help_offered()
        key = str(chat_id)

        if key in chats:
            return False

        chats.add(key)
        _write_json(_help_offered_path(), sorted(chats))
        return True


def _confirm_reminders_path() -> Path:
    return DATA_DIR / CONFIRM_REMINDER_FILE


def _read_confirm_reminders() -> dict[str, dict[str, float]]:
    path = _confirm_reminders_path()

    if not path.exists():
        return {}

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        logger.exception("Не удалось прочитать напоминания из %s.", path)
        return {}

    if not isinstance(raw, dict):
        return {}

    reminders = {}
    for order_id, record in raw.items():
        if not isinstance(record, dict):
            continue
        try:
            chat_id = int(record["chat_id"])
            reminded_at = float(record["reminded_at"])
        except (KeyError, ValueError, TypeError, OverflowError):
            continue
        if math.isfinite(reminded_at):
            reminders[order_id] = {"chat_id": chat_id, "reminded_at": reminded_at}
    return reminders


def _loaded_confirm_reminders() -> dict[str, dict[str, float]]:
    global _confirm_reminders

    if _confirm_reminders is None:
        _confirm_reminders = _read_confirm_reminders()

    return _confirm_reminders


def confirm_reminder(order_id: str) -> dict[str, float] | None:
    with _lock:
        record = _loaded_confirm_reminders().get(order_id)
        return dict(record) if record else None


def save_confirm_reminder(
    order_id: str,
    chat_id: int,
    reminded_at: float,
) -> None:
    with _lock:
        reminders = _loaded_confirm_reminders()
        reminders[order_id] = {"chat_id": chat_id, "reminded_at": reminded_at}
        _write_json(_confirm_reminders_path(), reminders)


def keep_confirm_reminders(order_ids: set[str]) -> None:
    with _lock:
        reminders = _loaded_confirm_reminders()
        stale = [order_id for order_id in reminders if order_id not in order_ids]

        if not stale:
            return

        for order_id in stale:
            del reminders[order_id]

        _write_json(_confirm_reminders_path(), reminders)
