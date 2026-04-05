"""Клавиатуры для Telegram бота."""

from aiogram.types import (
    InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from analysis.spread_verifier import VerifiedSpread


def main_menu() -> ReplyKeyboardMarkup:
    """Постоянная клавиатура внизу чата."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [
                KeyboardButton(text="📊 Статус"),
                KeyboardButton(text="📈 Топ спреды"),
            ],
            [
                KeyboardButton(text="📝 Позиции"),
                KeyboardButton(text="💰 Статистика"),
            ],
            [
                KeyboardButton(text="📋 Отчёт"),
                KeyboardButton(text="⛔ Блоклист"),
            ],
        ],
        resize_keyboard=True,      # компактный размер кнопок
        persistent=True,           # не скрывается
    )


def alert_keyboard(vs: VerifiedSpread) -> InlineKeyboardMarkup:
    """
    Клавиатура к алерту о спреде.
    Shadow открывается автоматически — кнопок ручного открытия нет.
    """
    sym = vs.symbol
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 Детали",    callback_data=f"details:{sym}"),
        InlineKeyboardButton(text="🔇 Мут токен", callback_data=f"mute:{sym}"),
    )
    return builder.as_markup()


def alert_keyboard_active(sym: str) -> InlineKeyboardMarkup:
    """
    Клавиатура для алерта когда shadow позиция на этот токен уже открыта.
    Вместо кнопок открытия — P&L и закрытие.
    """
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📊 P&L позиции", callback_data=f"pos_pnl:{sym}"),
        InlineKeyboardButton(text="💰 Закрыть",     callback_data=f"close_pos:{sym}"),
    )
    builder.row(
        InlineKeyboardButton(text="📊 Подробнее", callback_data=f"details:{sym}"),
        InlineKeyboardButton(text="🔇 Мут токен", callback_data=f"mute:{sym}"),
    )
    return builder.as_markup()


def positions_keyboard(symbols: list[str]) -> InlineKeyboardMarkup:
    """Клавиатура для списка открытых позиций с кнопкой закрытия."""
    builder = InlineKeyboardBuilder()
    for sym in symbols:
        builder.row(
            InlineKeyboardButton(text=f"❌ Закрыть {sym}", callback_data=f"close_pos:{sym}")
        )
    builder.row(InlineKeyboardButton(text="🔄 Обновить", callback_data="refresh_positions"))
    return builder.as_markup()


def settings_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="📋 Мутированные", callback_data="show_muted"),
        InlineKeyboardButton(text="♻️ Сбросить мут", callback_data="clear_muted"),
    )
    return builder.as_markup()
