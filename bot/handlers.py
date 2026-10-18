from bs4 import BeautifulSoup
from FunPayAPI import enums

from .guard import get_local_code
from .mail import get_steam_guard_code
from .state import is_help_offered, is_paused, mark_help_offered, record
from .telegram import (
    notify_buyer_message,
    notify_code_sent,
    notify_new_order,
)
from .config import (
    TRIGGER_CMD,
    HELP_CMD,
    HELP_COOLDOWN_SECONDS,
    HELP_MESSAGE_DELAY,
    HELP_HINT_TEXT,
    HELP_HINT_TEXT_EN,
    HELP_MESSAGES,
    HELP_MESSAGES_EN,
    CHAT_LANGUAGE_TITLE,
    NATIVE_LANGUAGE,
    MAX_CODE_REQUEST_ATTEMPTS,
    CODE_REQUEST_DELAY,
    CODE_REQUEST_COOLDOWN_SECONDS,
    EMAIL_LOGIN,
    EMAIL_PASSWORD,
    IMAP_SERVER,
    IMAP_PORT,
    MAIL_TIMEOUT,
    REVIEW_REPLY_MIN_STARS,
    REVIEW_REPLY_TEXT,
)

import imaplib
import logging
import re
import threading
import time

logger = logging.getLogger(__name__)

_ORDER_ID_RE = re.compile(r"#([A-Z0-9]{8})")

CHAT_PREVIEW_MESSAGE_ID = 0
SYSTEM_AUTHOR_ID = 0

_last_request_lock = threading.Lock()
_last_request_time: dict[int | str, float] = {}
_last_help_time: dict[int | str, float] = {}


def _connect_mail() -> imaplib.IMAP4_SSL:
    mail = imaplib.IMAP4_SSL(IMAP_SERVER, IMAP_PORT, timeout=MAIL_TIMEOUT)
    mail.login(EMAIL_LOGIN, EMAIL_PASSWORD)
    return mail


def _is_chat_preview(msg) -> bool:
    return (
        getattr(msg, "id", None) == CHAT_PREVIEW_MESSAGE_ID
        and msg.author_id == SYSTEM_AUTHOR_ID
    )


def _is_rate_limited(
    chat_id: int | str,
    last_times: dict[int | str, float],
    cooldown: float,
) -> bool:
    now = time.time()

    with _last_request_lock:
        last = last_times.get(chat_id, 0)

        if now - last < cooldown:
            return True

        last_times[chat_id] = now
        return False


def _send(acc, chat_id, text: str) -> None:
    try:
        acc.send_message(chat_id, text)
    except Exception:
        logger.exception("Ошибка отправки")


def is_foreign_chat(acc, chat_id) -> bool:
    try:
        chat = acc.get_chat(chat_id)
    except Exception:
        logger.exception(
            "Не удалось загрузить чат %s для определения языка.",
            chat_id,
        )
        return False

    parser = BeautifulSoup(chat.html, "html.parser")

    for item in parser.find_all("div", {"class": "param-item"}):
        title = item.find("h5")

        if title is None or title.text.strip() != CHAT_LANGUAGE_TITLE:
            continue

        value = item.find("div")
        return value is not None and value.text.strip() != NATIVE_LANGUAGE

    return False


def _is_buyer(acc, username: str) -> bool:
    try:
        return _buyer_has_valid_order(acc, username)
    except Exception:
        logger.exception(
            "Не удалось проверить заказы покупателя %s.",
            username,
        )
        return False


def _offer_help(acc, msg) -> None:
    if is_help_offered(msg.chat_id):
        return

    if not _is_buyer(acc, msg.author):
        return

    if not mark_help_offered(msg.chat_id):
        return

    if is_foreign_chat(acc, msg.chat_id):
        _send(acc, msg.chat_id, HELP_HINT_TEXT_EN)
    else:
        _send(acc, msg.chat_id, HELP_HINT_TEXT)

    logger.info("Чат %s: предложил покупателю %s.", msg.chat_id, HELP_CMD)


def _send_help(acc, msg) -> None:
    chat_id = msg.chat_id

    if _is_rate_limited(chat_id, _last_help_time, HELP_COOLDOWN_SECONDS):
        logger.info(
            "Повторный %s в чате %s раньше чем через %s секунд, игнорирую.",
            HELP_CMD,
            chat_id,
            HELP_COOLDOWN_SECONDS,
        )
        return

    if not _is_buyer(acc, msg.author):
        logger.info(
            "%s от %s без оплаченного или закрытого заказа, игнорирую.",
            HELP_CMD,
            msg.author,
        )
        return

    mark_help_offered(chat_id)

    parts = HELP_MESSAGES_EN if is_foreign_chat(acc, chat_id) else HELP_MESSAGES

    logger.info("Команда %s от %s в чате %s.", HELP_CMD, msg.author, chat_id)

    for index, part in enumerate(parts):
        if index:
            time.sleep(HELP_MESSAGE_DELAY)

        _send(acc, chat_id, part)


def _buyer_has_valid_order(acc, buyer_username: str) -> bool:
    _, orders = acc.get_sells(
        buyer=buyer_username,
        include_paid=True,
        include_closed=True,
        include_refunded=False,
    )
    return bool(orders)


def _reply_to_review(acc, order_id: str) -> None:
    try:
        order = acc.get_order(order_id)
    except Exception:
        logger.exception(
            "Не удалось получить заказ %s для ответа на отзыв.",
            order_id,
        )
        return

    if order.seller_id != acc.id:
        logger.info(
            "Отзыв к заказу %s оставлен нами как покупателем, пропускаю.",
            order_id,
        )
        return

    review = order.review

    if review is None or review.stars is None or review.reply is not None:
        return

    if review.stars < REVIEW_REPLY_MIN_STARS:
        return

    try:
        acc.send_review(order_id, REVIEW_REPLY_TEXT, review.stars)
        logger.info(
            "Отправлен автоответ на отзыв к заказу %s (%s звёзд).",
            order_id,
            review.stars,
        )
    except Exception:
        logger.exception(
            "Не удалось отправить ответ на отзыв к заказу %s.",
            order_id,
        )


def _code_from_mail(acc, mail, chat_id) -> str | None:
    code = None

    try:
        for attempt in range(
            1,
            MAX_CODE_REQUEST_ATTEMPTS + 1,
        ):

            logger.info(
                f"Попытка {attempt}/{MAX_CODE_REQUEST_ATTEMPTS} "
                "получить Steam Guard код..."
            )

            try:
                code = get_steam_guard_code(mail)

            except (
                imaplib.IMAP4.abort,
                imaplib.IMAP4.error,
                OSError,
            ):

                logger.warning(
                    "IMAP-соединение оборвалось, переподключаюсь..."
                )

                try:
                    mail = _connect_mail()
                    code = get_steam_guard_code(mail)

                except Exception:
                    logger.exception(
                        "Не удалось переподключиться к почте."
                    )

            if code:
                break

            if attempt == 5:
                try:
                    acc.send_message(
                        chat_id,
                        "⏳ Письмо ещё не пришло, продолжаю проверять почту "
                        "(обычно доставка занимает до пары минут)...",
                    )
                except Exception:
                    logger.exception("Ошибка отправки")

            if attempt < MAX_CODE_REQUEST_ATTEMPTS:
                logger.info(
                    f"Код не найден. Ждем {CODE_REQUEST_DELAY} секунд..."
                )
                time.sleep(CODE_REQUEST_DELAY)

    finally:
        try:
            mail.logout()
        except Exception:
            pass

    return code


def handle_event(acc, event) -> None:
    if event.type is enums.EventTypes.NEW_ORDER:
        notify_new_order(event.order)
        return

    if event.type is not enums.EventTypes.NEW_MESSAGE:
        return

    msg = event.message

    if msg.type is enums.MessageTypes.NEW_FEEDBACK:
        if match := _ORDER_ID_RE.search(msg.text or ""):
            _reply_to_review(acc, match.group(1))
        return

    if msg.author_id == acc.id:
        return

    if not msg.text:
        return

    text = msg.text.strip().lower()

    if text == HELP_CMD:
        _send_help(acc, msg)
        return

    if text != TRIGGER_CMD:
        if msg.type is not enums.MessageTypes.NON_SYSTEM:
            return

        if _is_chat_preview(msg):
            logger.info(
                "Чат %s: текст из закладок без автора, в Telegram не шлю.",
                msg.chat_id,
            )
            return

        notify_buyer_message(msg)
        _offer_help(acc, msg)
        return

    chat_id = msg.chat_id
    buyer = msg.author

    logger.info(
        f"Команда !code от {buyer}"
        f" в чате {chat_id}."
    )

    if is_paused():
        logger.info("Выдача кодов на паузе, запрос от %s отклонён.", buyer)
        record("denied")

        try:
            acc.send_message(
                chat_id,
                "⏸ Выдача кодов временно приостановлена, "
                "напишите чуть позже.",
            )
        except Exception:
            logger.exception("Ошибка отправки")

        return

    if _is_rate_limited(
        chat_id,
        _last_request_time,
        CODE_REQUEST_COOLDOWN_SECONDS,
    ):
        logger.info(
            "Повторный запрос от %s раньше чем через %s секунд, игнорирую.",
            buyer,
            CODE_REQUEST_COOLDOWN_SECONDS,
        )

        try:
            acc.send_message(
                chat_id,
                "⏳ Код уже был запрошен недавно, "
                "подождите немного и попробуйте снова.",
            )
        except Exception:
            logger.exception("Ошибка отправки")

        return

    try:
        has_valid_order = _buyer_has_valid_order(acc, buyer)
    except Exception:
        logger.exception(
            "Не удалось проверить заказы покупателя %s.",
            buyer,
        )

        try:
            acc.send_message(
                chat_id,
                "⚠️ Не удалось проверить заказ. Попробуйте позже.",
            )
        except Exception:
            logger.exception("Ошибка отправки")

        return

    if not has_valid_order:
        logger.info(
            "У %s нет оплаченного или закрытого заказа, код не выдан.",
            buyer,
        )
        record("denied")

        try:
            acc.send_message(
                chat_id,
                "❌ Код выдаётся только по оплаченному или закрытому заказу.",
            )
        except Exception:
            logger.exception("Ошибка отправки")

        return

    code = get_local_code()

    if code is None:
        logger.info("Проверяю почту...")

        try:
            mail = _connect_mail()

        except Exception:
            logger.exception("Не удалось подключиться к почте.")

            try:
                acc.send_message(
                    chat_id,
                    "⚠️ Не удалось подключиться к почте для получения кода.",
                )
            except Exception:
                logger.exception("Ошибка отправки")

            return

        code = _code_from_mail(acc, mail, chat_id)

    if code:
        reply = (
            f"🔑 Steam Guard: {code}\n"
            "⭐Буду рад вашему отзыву <3"
        )
    else:
        reply = (
            "⚠️ Не удалось получить Steam Guard код за отведённое время. "
            "Попробуйте отправить !code ещё раз."
        )

    try:
        acc.send_message(chat_id, reply)

        logger.info(
            "Отправлено в чат %s: %s",
            chat_id,
            reply,
        )

        if code:
            notify_code_sent(buyer, code)

    except Exception:
        logger.exception("Ошибка отправки")
