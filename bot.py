import asyncio
import html
import os
import re
import uuid
from dataclasses import dataclass, asdict
from typing import Dict, Optional

from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from dotenv import load_dotenv
from openai import AsyncOpenAI

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "").strip()
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4.1-mini").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
SUPPORT_USERNAME = os.getenv("SUPPORT_USERNAME", "@cryptoluxchange").strip()
SERVICE_AREA = os.getenv("SERVICE_AREA", "Los Angeles и Orange County").strip()

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing")
if not ADMIN_ID:
    raise RuntimeError("ADMIN_ID is missing")

bot = Bot(BOT_TOKEN)
dp = Dispatcher(storage=MemoryStorage())
ai = AsyncOpenAI(api_key=OPENAI_API_KEY) if OPENAI_API_KEY else None

# MVP storage. For production, replace with PostgreSQL.
orders: Dict[str, dict] = {}
chat_history: Dict[int, list[dict]] = {}


class OrderForm(StatesGroup):
    direction = State()
    amount = State()
    asset = State()
    network = State()
    city = State()
    desired_time = State()
    contact = State()
    confirm = State()


@dataclass
class Commission:
    amount: float
    fee_usd: Optional[float]
    fee_percent: Optional[float]
    individual: bool = False


def calculate_commission(amount: float) -> Commission:
    """Commission schedule approved by the owner."""
    if amount < 1000:
        return Commission(amount, None, None, individual=True)
    if amount <= 2000:
        return Commission(amount, 100.0, round(100.0 / amount * 100, 2))
    if amount < 5000:
        return Commission(amount, round(amount * 0.05, 2), 5.0)
    if amount < 10000:
        return Commission(amount, round(amount * 0.04, 2), 4.0)
    if amount < 25000:
        return Commission(amount, round(amount * 0.035, 2), 3.5)
    if amount < 50000:
        return Commission(amount, round(amount * 0.03, 2), 3.0)
    return Commission(amount, None, None, individual=True)


def money(value: float) -> str:
    return f"${value:,.2f}".replace(",", " ")


def parse_amount(text: str) -> Optional[float]:
    cleaned = text.lower().replace(",", "").replace(" ", "")
    match = re.search(r"(\d+(?:\.\d+)?)", cleaned)
    if not match:
        return None
    try:
        value = float(match.group(1))
        return value if value > 0 else None
    except ValueError:
        return None


def main_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💱 Создать заявку", callback_data="new_order")],
        [InlineKeyboardButton(text="🤖 Задать вопрос ИИ-менеджеру", callback_data="ai_help")],
        [InlineKeyboardButton(text="💼 Комиссии", callback_data="fees")],
        [InlineKeyboardButton(text="👤 Оператор", callback_data="operator")],
    ])


def directions_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Купить USDT", callback_data="direction:buy")],
        [InlineKeyboardButton(text="Продать USDT", callback_data="direction:sell")],
        [InlineKeyboardButton(text="Другая криптовалюта", callback_data="direction:other")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="home")],
    ])


def networks_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="TRC20", callback_data="network:TRC20"),
            InlineKeyboardButton(text="ERC20", callback_data="network:ERC20"),
        ],
        [
            InlineKeyboardButton(text="BEP20", callback_data="network:BEP20"),
            InlineKeyboardButton(text="Уточнить", callback_data="network:Уточнить"),
        ],
    ])


def admin_actions(order_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✅ Одобрить", callback_data=f"approve:{order_id}"),
            InlineKeyboardButton(text="❌ Отказать", callback_data=f"reject:{order_id}"),
        ],
        [InlineKeyboardButton(text="💬 Связаться с клиентом", callback_data=f"contact:{order_id}")],
    ])


SYSTEM_PROMPT = """
Ты — ИИ-менеджер Telegram-сервиса CryptoLuxChange.
Отвечай на языке клиента, кратко, спокойно и профессионально.

Твои задачи:
1. Объяснять процесс обмена и комиссии.
2. Собирать недостающие данные для заявки.
3. Никогда самостоятельно не подтверждать встречу, место, время, окончательный курс
   или реквизиты. Это подтверждает только оператор.
4. Никогда не просить seed-фразу, приватный ключ, пароль, код 2FA или удалённый
   доступ к устройству.
5. Не обещать анонимность, обход AML/KYC, банковских правил, налогов или закона.
6. Не давать советы по сокрытию происхождения средств.
7. Не принимать средства и не говорить, что перевод уже безопасен без проверки.
8. Если вопрос нестандартный, спорный или клиент торгуется, скажи, что передашь
   оператору.

Правила комиссии:
- меньше $1,000 — только индивидуальное согласование;
- $1,000–$2,000 включительно — фиксированно $100;
- больше $2,000 и меньше $5,000 — 5%;
- от $5,000 и меньше $10,000 — 4%;
- от $10,000 и меньше $25,000 — 3.5%;
- от $25,000 и меньше $50,000 — 3%;
- от $50,000 — индивидуально.

География: {service_area}.
Курс фиксируется только после подтверждения оператором.
Встреча считается согласованной только после одобрения оператором.
""".strip()


async def ask_ai(user_id: int, text: str) -> str:
    if not ai:
        return (
            "ИИ-менеджер пока не подключён. Оператор получит ваш вопрос. "
            f"Поддержка: {SUPPORT_USERNAME}"
        )

    history = chat_history.setdefault(user_id, [])
    history.append({"role": "user", "content": text})
    history[:] = history[-10:]

    try:
        response = await ai.responses.create(
            model=OPENAI_MODEL,
            instructions=SYSTEM_PROMPT.format(service_area=SERVICE_AREA),
            input=history,
            max_output_tokens=350,
        )
        answer = (response.output_text or "").strip()
        if not answer:
            raise RuntimeError("Empty AI response")
        history.append({"role": "assistant", "content": answer})
        history[:] = history[-10:]
        return answer
    except Exception:
        return (
            "Сейчас ИИ-менеджер временно недоступен. "
            f"Напишите оператору: {SUPPORT_USERNAME}"
        )


@dp.message(CommandStart())
async def start(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "<b>CryptoLuxChange</b>\n\n"
        "Обмен криптовалюты с предварительным расчётом и подтверждением оператором.\n\n"
        "Выберите действие:",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )


@dp.message(Command("menu"))
async def menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Главное меню:", reply_markup=main_menu())


@dp.callback_query(F.data == "home")
async def home(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Главное меню:", reply_markup=main_menu())
    await callback.answer()


@dp.callback_query(F.data == "fees")
async def fees(callback: CallbackQuery):
    await callback.message.edit_text(
        "<b>Комиссии CryptoLuxChange</b>\n\n"
        "• До $1 000 — индивидуально\n"
        "• $1 000–$2 000 — фиксированно $100\n"
        "• Более $2 000 до $5 000 — 5%\n"
        "• $5 000–$10 000 — 4%\n"
        "• $10 000–$25 000 — 3.5%\n"
        "• $25 000–$50 000 — 3%\n"
        "• От $50 000 — индивидуально\n\n"
        "Окончательный расчёт и курс подтверждает оператор.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await callback.answer()


@dp.callback_query(F.data == "operator")
async def operator(callback: CallbackQuery):
    await callback.message.edit_text(
        f"Оператор: {SUPPORT_USERNAME}",
        reply_markup=main_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data == "ai_help")
async def ai_help(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text(
        "Напишите вопрос одним сообщением. ИИ-менеджер ответит по условиям сервиса.\n\n"
        "Для возврата в меню отправьте /menu."
    )
    await callback.answer()


@dp.callback_query(F.data == "new_order")
async def new_order(callback: CallbackQuery, state: FSMContext):
    await state.clear()
    await state.set_state(OrderForm.direction)
    await callback.message.edit_text(
        "Выберите направление:",
        reply_markup=directions_menu(),
    )
    await callback.answer()


@dp.callback_query(F.data.startswith("direction:"), OrderForm.direction)
async def set_direction(callback: CallbackQuery, state: FSMContext):
    labels = {
        "buy": "Купить USDT",
        "sell": "Продать USDT",
        "other": "Другая криптовалюта",
    }
    value = callback.data.split(":", 1)[1]
    await state.update_data(direction=labels.get(value, value))
    await state.set_state(OrderForm.amount)
    await callback.message.edit_text(
        "Введите сумму сделки в долларах, например: <code>7500</code>",
        parse_mode="HTML",
    )
    await callback.answer()


@dp.message(OrderForm.amount)
async def set_amount(message: Message, state: FSMContext):
    amount = parse_amount(message.text or "")
    if amount is None:
        await message.answer("Не понял сумму. Введите только число, например: 7500")
        return

    commission = calculate_commission(amount)
    await state.update_data(amount=amount, commission=asdict(commission))

    if commission.individual:
        commission_text = "индивидуальное согласование"
    else:
        commission_text = (
            f"{commission.fee_percent}% — {money(commission.fee_usd)}"
            if amount > 2000
            else f"фиксированно {money(commission.fee_usd)}"
        )

    await state.set_state(OrderForm.asset)
    await message.answer(
        f"Предварительная комиссия: <b>{commission_text}</b>.\n"
        "Окончательные условия подтверждает оператор.\n\n"
        "Укажите валюту: USDT, USDC, BTC, ETH или другую.",
        parse_mode="HTML",
    )


@dp.message(OrderForm.asset)
async def set_asset(message: Message, state: FSMContext):
    await state.update_data(asset=(message.text or "").strip())
    await state.set_state(OrderForm.network)
    await message.answer("Выберите сеть:", reply_markup=networks_menu())


@dp.callback_query(F.data.startswith("network:"), OrderForm.network)
async def set_network(callback: CallbackQuery, state: FSMContext):
    network = callback.data.split(":", 1)[1]
    await state.update_data(network=network)
    await state.set_state(OrderForm.city)
    await callback.message.edit_text(
        f"В каком городе или районе вам удобно провести встречу?\n"
        f"Основная зона: {SERVICE_AREA}."
    )
    await callback.answer()


@dp.message(OrderForm.city)
async def set_city(message: Message, state: FSMContext):
    await state.update_data(city=(message.text or "").strip())
    await state.set_state(OrderForm.desired_time)
    await message.answer(
        "Укажите желаемый день и время. Это пока пожелание — встречу подтвердит оператор."
    )


@dp.message(OrderForm.desired_time)
async def set_time(message: Message, state: FSMContext):
    await state.update_data(desired_time=(message.text or "").strip())
    await state.set_state(OrderForm.contact)
    await message.answer("Оставьте Telegram username или номер телефона для связи:")


@dp.message(OrderForm.contact)
async def set_contact(message: Message, state: FSMContext):
    await state.update_data(contact=(message.text or "").strip())
    data = await state.get_data()
    c = data["commission"]

    if c["individual"]:
        fee_line = "Индивидуально"
    elif data["amount"] <= 2000:
        fee_line = f"Фиксированно {money(c['fee_usd'])}"
    else:
        fee_line = f"{c['fee_percent']}% ({money(c['fee_usd'])})"

    summary = (
        "<b>Проверьте заявку</b>\n\n"
        f"Направление: <b>{html.escape(data['direction'])}</b>\n"
        f"Сумма: <b>{money(data['amount'])}</b>\n"
        f"Комиссия: <b>{fee_line}</b>\n"
        f"Актив: <b>{html.escape(data['asset'])}</b>\n"
        f"Сеть: <b>{html.escape(data['network'])}</b>\n"
        f"Город: <b>{html.escape(data['city'])}</b>\n"
        f"Желаемое время: <b>{html.escape(data['desired_time'])}</b>\n"
        f"Контакт: <b>{html.escape(data['contact'])}</b>\n\n"
        "Отправить оператору?"
    )
    await state.set_state(OrderForm.confirm)
    await message.answer(
        summary,
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="✅ Отправить", callback_data="submit_order")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="home")],
        ]),
        parse_mode="HTML",
    )


@dp.callback_query(F.data == "submit_order", OrderForm.confirm)
async def submit_order(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    order_id = uuid.uuid4().hex[:8].upper()
    username = (
        f"@{callback.from_user.username}"
        if callback.from_user.username
        else "username отсутствует"
    )

    order = {
        **data,
        "order_id": order_id,
        "user_id": callback.from_user.id,
        "telegram": username,
        "status": "pending",
    }
    orders[order_id] = order

    c = order["commission"]
    if c["individual"]:
        fee_line = "Индивидуально"
    elif order["amount"] <= 2000:
        fee_line = f"Фиксированно {money(c['fee_usd'])}"
    else:
        fee_line = f"{c['fee_percent']}% ({money(c['fee_usd'])})"

    admin_text = (
        f"🆕 <b>Новая заявка #{order_id}</b>\n\n"
        f"Клиент: {html.escape(username)}\n"
        f"User ID: <code>{order['user_id']}</code>\n"
        f"Направление: <b>{html.escape(order['direction'])}</b>\n"
        f"Сумма: <b>{money(order['amount'])}</b>\n"
        f"Комиссия: <b>{fee_line}</b>\n"
        f"Актив: <b>{html.escape(order['asset'])}</b>\n"
        f"Сеть: <b>{html.escape(order['network'])}</b>\n"
        f"Город: <b>{html.escape(order['city'])}</b>\n"
        f"Желаемое время: <b>{html.escape(order['desired_time'])}</b>\n"
        f"Контакт: <b>{html.escape(order['contact'])}</b>"
    )

    await bot.send_message(
        ADMIN_ID,
        admin_text,
        reply_markup=admin_actions(order_id),
        parse_mode="HTML",
    )
    await callback.message.edit_text(
        f"✅ Заявка <b>#{order_id}</b> отправлена оператору.\n\n"
        "Место, время, окончательный курс и реквизиты действуют только после "
        "подтверждения оператором. До подтверждения ничего не переводите.",
        reply_markup=main_menu(),
        parse_mode="HTML",
    )
    await state.clear()
    await callback.answer()


@dp.callback_query(F.data.startswith("approve:"))
async def approve_order(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    order_id = callback.data.split(":", 1)[1]
    order = orders.get(order_id)
    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    order["status"] = "approved"
    await bot.send_message(
        order["user_id"],
        f"✅ Заявка <b>#{order_id}</b> предварительно одобрена оператором.\n\n"
        "Оператор отдельно подтвердит точное место, время, курс и реквизиты. "
        "До получения этих данных не переводите средства.",
        parse_mode="HTML",
    )
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"Заявка #{order_id} одобрена.")
    await callback.answer()


@dp.callback_query(F.data.startswith("reject:"))
async def reject_order(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    order_id = callback.data.split(":", 1)[1]
    order = orders.get(order_id)
    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    order["status"] = "rejected"
    await bot.send_message(
        order["user_id"],
        f"Заявка <b>#{order_id}</b> сейчас не может быть подтверждена. "
        f"Для уточнения напишите оператору: {SUPPORT_USERNAME}",
        parse_mode="HTML",
    )
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.message.answer(f"Заявка #{order_id} отклонена.")
    await callback.answer()


@dp.callback_query(F.data.startswith("contact:"))
async def contact_client(callback: CallbackQuery):
    if callback.from_user.id != ADMIN_ID:
        await callback.answer("Недостаточно прав", show_alert=True)
        return

    order_id = callback.data.split(":", 1)[1]
    order = orders.get(order_id)
    if not order:
        await callback.answer("Заявка не найдена", show_alert=True)
        return

    await callback.answer()
    await callback.message.answer(
        f"Контакт клиента по заявке #{order_id}: {html.escape(order['contact'])}\n"
        f"Telegram: {html.escape(order['telegram'])}",
        parse_mode="HTML",
    )


@dp.message(F.text)
async def ai_fallback(message: Message):
    # All ordinary messages outside an active order flow go to the AI manager.
    answer = await ask_ai(message.from_user.id, message.text)
    await message.answer(answer)


async def main():
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
