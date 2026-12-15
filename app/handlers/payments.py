"""Оплата через Telegram Stars (XTR): покупка тарифа напрямую (выдаётся автоматически) и пополнение баланса."""
from __future__ import annotations

import logging

from aiogram import Bot, F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, LabeledPrice, Message, PreCheckoutQuery

from app import keyboards as kb
from app import texts

from config import STAR_PACKS, TARIFFS, Settings
from database import BalanceError, Database

log = logging.getLogger(__name__)
router = Router(name="payments")


def parse_payload(payload: str) -> tuple[int, int] | None:
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "topup" or not parts[1].isdigit() or not parts[2].lstrip("-").isdigit():
        return None
    return int(parts[1]), int(parts[2])


def parse_tariff_payload(payload: str) -> tuple[str, int] | None:
    parts = payload.split(":")
    if len(parts) != 3 or parts[0] != "tariff" or parts[1] not in TARIFFS or not parts[2].lstrip("-").isdigit():
        return None
    return parts[1], int(parts[2])


async def send_tariff_invoice(bot: Bot, user_id: int, code: str) -> bool:
    t = TARIFFS.get(code)
    if t is None or t.price <= 0:
        return False
    perks = "; ".join(p.lstrip("♾📺🚫🎵⚡🔥🚀👑 ") for p in t.perks)
    await bot.send_invoice(
        chat_id=user_id,
        title=f"NYSHORTS {t.title} — {t.days} дней",
        description=(f"{perks}. Тариф включится автоматически сразу после оплаты.")[:255],
        payload=f"tariff:{code}:{user_id}",
        currency="XTR",
        prices=[LabeledPrice(label=f"{t.title} на {t.days} дн.", amount=t.price)],
    )
    return True


@router.callback_query(F.data.startswith("pay:"))
async def cb_pay_tariff(cb: CallbackQuery, bot: Bot) -> None:
    code = cb.data.split(":")[1]
    if not await send_tariff_invoice(bot, cb.from_user.id, code):
        await cb.answer("Тариф недоступен", show_alert=True)
        return
    await cb.answer("Счёт отправлен ⭐")


@router.callback_query(F.data.startswith("topup:"))
async def cb_topup(cb: CallbackQuery, bot: Bot) -> None:
    amount = int(cb.data.split(":")[1])
    if amount not in STAR_PACKS:
        await cb.answer("Неверная сумма", show_alert=True)
        return
    await cb.answer()
    await bot.send_invoice(
        chat_id=cb.from_user.id,
        title=f"Пополнение NYSHORTS: {amount} 🪙",
        description=f"Зачисление {amount} монет на баланс бота NYSHORTS (1 ⭐ = 1 🪙).",
        payload=f"topup:{amount}:{cb.from_user.id}",
        currency="XTR",
        prices=[LabeledPrice(label=f"{amount} монет", amount=amount)],
    )


@router.pre_checkout_query()
async def pre_checkout(query: PreCheckoutQuery) -> None:
    tp = parse_tariff_payload(query.invoice_payload)
    if tp is not None:
        t = TARIFFS[tp[0]]
        if tp[1] != query.from_user.id or query.currency != "XTR" or query.total_amount != t.price:
            await query.answer(ok=False, error_message="Счёт устарел. Откройте «💎 Тарифы» и создайте новый.")
            return
        await query.answer(ok=True)
        return
    parsed = parse_payload(query.invoice_payload)
    if (parsed is None or parsed[0] not in STAR_PACKS or parsed[1] != query.from_user.id
            or query.currency != "XTR" or query.total_amount != parsed[0]):
        await query.answer(ok=False, error_message="Некорректный счёт. Создайте новый в разделе «💰 Баланс».")
        return
    await query.answer(ok=True)


@router.message(F.successful_payment)
async def on_paid(message: Message, db: Database, settings: Settings, bot: Bot) -> None:
    sp = message.successful_payment
    assert sp is not None and message.from_user is not None
    tp = parse_tariff_payload(sp.invoice_payload)
    if tp is not None:
        await on_tariff_paid(message, db, settings, bot, tp[0])
        return
    new_balance = await db.add_payment(message.from_user.id, sp.total_amount, sp.telegram_payment_charge_id,
                                       sp.invoice_payload, sp.currency)
    if new_balance is None:
        return  # повторное уведомление о том же платеже
    await message.answer(f"✅ Оплата получена! Зачислено <b>{sp.total_amount} 🪙</b>.\n"
                         f"Баланс: <b>{new_balance} 🪙</b>\n\nТеперь можно купить тариф в разделе «💎 Тарифы».")
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(admin_id, f"💸 Оплата {sp.total_amount} ⭐ от "
                                             f"<code>{message.from_user.id}</code> (@{message.from_user.username or '—'})\n"
                                             f"charge_id: <code>{sp.telegram_payment_charge_id}</code>")
        except Exception:  # noqa: BLE001
            log.debug("Не удалось уведомить админа %s", admin_id)


async def on_tariff_paid(message: Message, db: Database, settings: Settings, bot: Bot, code: str) -> None:
    sp = message.successful_payment
    assert sp is not None and message.from_user is not None
    uid = message.from_user.id
    await db.ensure_user(uid, message.from_user.username or "", message.from_user.first_name or "")
    try:
        res = await db.pay_tariff(uid, code, sp.total_amount, sp.telegram_payment_charge_id, sp.invoice_payload,
                                  sp.currency)
    except BalanceError:
        # тариф убрали из конфигурации — деньги не теряются, зачисляем на баланс
        await db.add_payment(uid, sp.total_amount, sp.telegram_payment_charge_id, sp.invoice_payload, sp.currency)
        await message.answer(f"✅ Оплата получена, {sp.total_amount} 🪙 зачислены на баланс.")
        return
    if res is None:
        return  # повторное уведомление о том же платеже
    t = TARIFFS[code]
    perks = "\n".join(f"  • {p}" for p in t.perks)
    await message.answer(f"🎉 <b>Спасибо за покупку!</b>\n\nТариф {t.emoji} <b>{t.title}</b> активирован до "
                         f"<b>{texts.fmt_date(res['until'])}</b>.\n\nВаши привилегии:\n{perks}\n\n"
                         + ("📺 Загрузите свой баннер: ⚙️ Настройки → «📺 Загрузить свой баннер».\n"
                            if t.own_banner else "")
                         + "👉 Отправьте ссылку на YouTube-видео!", reply_markup=kb.back_kb("menu:settings", "⚙️ Настройки"))
    for admin_id in settings.admin_ids:
        try:
            await bot.send_message(admin_id, f"💎 Покупка {t.emoji} {t.title} за {sp.total_amount} ⭐ от "
                                             f"<code>{uid}</code> (@{message.from_user.username or '—'})\n"
                                             f"charge_id: <code>{sp.telegram_payment_charge_id}</code>")
        except Exception:  # noqa: BLE001
            log.debug("Не удалось уведомить админа %s", admin_id)


@router.message(Command("paysupport"))
async def cmd_paysupport(message: Message, settings: Settings) -> None:
    await message.answer("💬 <b>Поддержка по платежам</b>\n\nЕсли оплата прошла, но монеты не зачислились, "
                         f"напишите {settings.support_contact} и приложите ваш ID "
                         f"<code>{message.from_user.id if message.from_user else ''}</code>. "
                         "Возврат Stars возможен за неиспользованные монеты.")
