"""Compra de planes (mismo flujo y cuenta que Ladrón de Contenido).

Pasos:

1. **Plan** — Premium o VIP.
2. **Período** — solo si hay varios en ``PLAN_TERMS``; por defecto mensual.
3. **Método de pago** — con los mismos datos de pago que el otro bot.
4. **Comprobante** — el usuario manda una foto o un documento y el
   administrador lo aprueba con botones. Con Telegram Stars no hay
   comprobante: el bot emite la factura y el plan se activa solo cuando
   Telegram confirma el cobro.

El botón de la tienda vive en el mensaje de bienvenida; ``/plans`` abre el
mismo panel y ``/myplan`` resume el plan y el consumo.
"""
from __future__ import annotations

import asyncio
import html
import secrets
import time
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from aiogram import F
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    LabeledPrice,
    Message,
    PreCheckoutQuery,
)

from . import exchange_rate
from .monetization import (
    FREE_MAX_INPUT_MB,
    FREE_WEEKLY_COMPRESSIONS,
    PAYMENT_METHODS,
    PAYMENT_INSTRUCTIONS,
    PLAN_CATALOG,
    PLAN_OPTIONS,
    PLAN_TERMS,
    STATUS_AWAITING_PROOF,
    STATUS_APPROVED,
    STATUS_PENDING,
    STARS_CURRENCY,
    format_price,
    is_cup_method,
    is_stars_method,
    payment_details,
    payment_discount,
    plan_config,
    stars_for_cents,
    term_label,
    term_price_cents,
)

if TYPE_CHECKING:  # pragma: no cover - solo para los tipos
    from .main import CompressorBot

PLAN_PREFIX = "buyplan:"
TERM_PREFIX = "buyterm:"
METHOD_PREFIX = "paymethod:"
REVIEW_PREFIX = "payment:"
BACK_TERMS_PREFIX = "backterms:"
BACK_METHODS_PREFIX = "backmethods:"

PENDING_BUY_TTL = 900  # 15 minutos para elegir el período

CLOSED_TEXT = (
    "🛠️ <b>La compra de planes está cerrada por ahora.</b>\n\n"
    "Estamos haciendo cambios en la tienda. Vuelve en un rato."
)


class PurchaseFlow:
    def __init__(self, app: "CompressorBot") -> None:
        self.app = app
        self.bot = app.bot
        self.db = app.payments_db
        self.admins = app.settings.owners
        self.log = app.log
        self.pending: dict[str, tuple[int, str, float]] = {}
        self.live_invoices: dict[int, tuple[int, int]] = {}
        self._register()

    # ── Permisos y pasos ────────────────────────────────────────────────────
    def can_buy(self, user_id: int) -> bool:
        """La tienda está abierta por defecto; cerrada solo para admins."""
        return self.app.purchases_enabled or user_id in self.admins

    def _single_term(self) -> Optional[int]:
        terms = sorted(PLAN_TERMS) or [1]
        return terms[0] if len(terms) == 1 else None

    def _store_pending(self, user_id: int, plan_id: str) -> str:
        self._prune_pending()
        token = secrets.token_urlsafe(8)
        self.pending[token] = (user_id, plan_id, time.time() + PENDING_BUY_TTL)
        return token

    def _take_pending(self, token: str, user_id: int) -> Optional[str]:
        entry = self.pending.pop(token, None)
        if entry is None:
            return None
        owner, plan_id, expires_at = entry
        if owner != user_id or time.time() > expires_at:
            return None
        return plan_id

    def _prune_pending(self) -> None:
        now = time.time()
        for token in [t for t, (_, _, exp) in self.pending.items() if exp <= now]:
            self.pending.pop(token, None)

    # ── Botones y textos ────────────────────────────────────────────────────
    def welcome_markup(self, user_id: int) -> Optional[InlineKeyboardMarkup]:
        if not self.can_buy(user_id):
            return None
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="💎 COMPRAR PLAN", callback_data="show_plans")]
            ]
        )

    def _plan_text(self) -> str:
        lines = [
            "💎 <b>Elige tu plan</b>\n",
            "🆓 <b>Gratis</b> — "
            f"{FREE_WEEKLY_COMPRESSIONS} vídeo por semana "
            f"(máx. {FREE_MAX_INPUT_MB} MB)\n",
        ]
        for plan_id in PLAN_OPTIONS:
            plan = plan_config(plan_id)
            lines.append(
                f"<b>{html.escape(plan['label'])}</b> — "
                f"{format_price(plan['price_cents'])} / mes\n"
                f"• {html.escape(plan['description'])}\n"
            )
        return "\n".join(lines)

    def _plans_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text=f"⭐ {plan_config('premium')['label']}",
                        callback_data=f"{PLAN_PREFIX}premium",
                    )
                ],
                [
                    InlineKeyboardButton(
                        text=f"👑 {plan_config('vip')['label']}",
                        callback_data=f"{PLAN_PREFIX}vip",
                    )
                ],
                [InlineKeyboardButton(text="⬅️ Volver", callback_data="back_start")],
            ]
        )

    def _term_text(self, plan_id: str) -> str:
        plan = plan_config(plan_id)
        months_list = sorted(PLAN_TERMS) or [1]
        lines = [f"💎 <b>{html.escape(plan['label'])}</b> — ¿cuántos meses?\n"]
        best = max(PLAN_TERMS.values()) if PLAN_TERMS else 0
        for months in months_list:
            price = term_price_cents(plan["price_cents"], months)
            discount = PLAN_TERMS.get(months, 0)
            price_line = f"<b>{format_price(price)} USD</b>"
            if discount > 0:
                full = format_price(plan["price_cents"] * months)
                price_line += f"  <s>{full}</s>  (−{discount}%)"
            lines.append(f"• {term_label(months)} — {price_line}")
        if best > 0:
            lines.append(f"\n🎁 Ahorras hasta un <b>{best}%</b> por adelantado.")
        return "\n".join(lines)

    def _terms_markup(self, token: str) -> InlineKeyboardMarkup:
        months_list = sorted(PLAN_TERMS) or [1]
        rows = [
            [
                InlineKeyboardButton(
                    text=(
                        f"{term_label(m)} — {PLAN_TERMS[m]}% dto"
                        if PLAN_TERMS.get(m, 0) > 0
                        else term_label(m)
                    ),
                    callback_data=f"{TERM_PREFIX}{token}:{m}",
                )
            ]
            for m in months_list
        ]
        rows.append(
            [InlineKeyboardButton(text="⬅️ Cambiar de plan", callback_data="show_plans")]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _list_price_cents(self, payment: dict) -> int:
        plan = plan_config(payment["plan_id"])
        months = int(payment.get("term_months") or 1)
        return term_price_cents(plan["price_cents"], months)

    def _discounted_amount(self, base_cents: int, discount: int) -> int:
        if discount <= 0:
            return base_cents
        return max((base_cents * (100 - discount) // 100) // 10 * 10, 10)

    def _amount_line(self, payment: dict) -> str:
        amount = int(payment["amount_cents"])
        method = payment.get("payment_method") or ""
        base = self._list_price_cents(payment)
        discount = payment_discount(method)
        if method and discount > 0 and amount < base:
            return (
                f"🎁 Descuento del {discount}% por pagar con "
                f"{html.escape(method)}: {format_price(base)} → "
                f"<b>{format_price(amount)} USD</b>"
            )
        return f"💵 Importe: <b>{format_price(amount)} USD</b>"

    def _plan_label(self, payment: dict) -> str:
        plan = plan_config(payment["plan_id"])
        months = int(payment.get("term_months") or 1)
        return f"{plan['label']} · {term_label(months)}"

    def _methods_text(self, payment: dict) -> str:
        base = self._list_price_cents(payment)
        discounts = []
        for method in PAYMENT_METHODS:
            discount = payment_discount(method)
            if discount <= 0:
                continue
            discounts.append(
                f"• {html.escape(method)}: "
                f"<b>{format_price(self._discounted_amount(base, discount))} USD</b> "
                f"(−{discount}%)"
            )
        discount_block = (
            "\n💡 <b>Precio final según el método:</b>\n" + "\n".join(discounts)
            if discounts
            else ""
        )
        instructions = (
            f"{html.escape(PAYMENT_INSTRUCTIONS)}\n\n"
            if PAYMENT_INSTRUCTIONS
            else ""
        )
        return (
            f"💎 <b>{html.escape(self._plan_label(payment))}</b> — "
            f"{format_price(base)} USD\n"
            f"{discount_block}\n\n"
            f"{instructions}Selecciona el método de pago:"
        )

    def _method_label(self, method: str) -> str:
        if is_stars_method(method):
            return f"⭐ {method}"
        discount = payment_discount(method)
        return f"💳 {method} (−{discount}%)" if discount else f"💳 {method}"

    def _methods_markup(self, payment_id: int) -> InlineKeyboardMarkup:
        rows = []
        for index in range(0, len(PAYMENT_METHODS), 2):
            row = [
                InlineKeyboardButton(
                    text=self._method_label(PAYMENT_METHODS[index]),
                    callback_data=f"{METHOD_PREFIX}{payment_id}:{index}",
                )
            ]
            if index + 1 < len(PAYMENT_METHODS):
                row.append(
                    InlineKeyboardButton(
                        text=self._method_label(PAYMENT_METHODS[index + 1]),
                        callback_data=f"{METHOD_PREFIX}{payment_id}:{index + 1}",
                    )
                )
            rows.append(row)
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def _method_pick_markup(self, payment: dict) -> InlineKeyboardMarkup:
        back = (
            "show_plans"
            if self._single_term() is not None
            else f"{BACK_TERMS_PREFIX}{payment['plan_id']}"
        )
        return InlineKeyboardMarkup(
            inline_keyboard=[
                *self._methods_markup(payment["id"]).inline_keyboard,
                [InlineKeyboardButton(text="⬅️ Volver", callback_data=back)],
            ]
        )

    def _details_text(self, payment: dict, method: str) -> str:
        details = payment_details(method)
        detail_lines = [line.strip() for line in details.splitlines() if line.strip()]
        copy_parts = []
        warnings = []
        for line in detail_lines:
            if line.startswith("⚠️"):
                warnings.append(line)
                continue
            if line.lower().startswith("red "):
                copy_parts.append(f"<code>{html.escape(line)}</code>")
                continue
            if ":" in line:
                label, value = line.split(":", 1)
                copy_parts.append(
                    f"{html.escape(label)}:\n<code>{html.escape(value.strip())}</code>"
                )
            else:
                copy_parts.append(f"<code>{html.escape(line)}</code>")
        copy_block = "\n\n".join(copy_parts) or "<code>Datos de pago no configurados</code>"
        warning_block = "\n".join(html.escape(line) for line in warnings)
        instructions = (
            f"{html.escape(PAYMENT_INSTRUCTIONS)}\n\n"
            if PAYMENT_INSTRUCTIONS
            else ""
        )
        amount = int(payment["amount_cents"])
        cup_block = ""
        cup = exchange_rate.to_cup(amount) if is_cup_method(method) else None
        if is_cup_method(method):
            if cup:
                cup_block = (
                    "🇨🇺 <b>Envía:</b> "
                    f"<code>{exchange_rate.format_cup(cup)}</code> CUP\n"
                    f"{exchange_rate.rate_line()}\n\n"
                )
            else:
                cup_block = (
                    "🇨🇺 <i>Ahora mismo no tengo la tasa USD/CUP; mándame el "
                    "comprobante y ajustamos el importe al aprobar.</i>\n\n"
                )
        if cup:
            closing = (
                "Cuando hagas la transferencia de "
                f"<code>{exchange_rate.format_cup(cup)}</code> CUP "
                f"({format_price(amount)} USD), envía aquí la captura o el "
                "comprobante como foto o documento."
            )
        elif is_cup_method(method):
            closing = (
                f"Cuando hagas el pago del equivalente a "
                f"<b>{format_price(amount)} USD</b> en CUP, envía aquí la "
                "captura o el comprobante como foto o documento."
            )
        else:
            closing = (
                f"Cuando hagas el pago de <b>{format_price(amount)} USD</b>, "
                "envía aquí la captura o el comprobante como foto o documento."
            )
        return (
            f"✅ Método seleccionado: <b>{html.escape(method)}</b>\n\n"
            f"{self._amount_line(payment)}\n\n"
            f"{copy_block}\n\n"
            f"{warning_block + chr(10) * 2 if warning_block else ''}"
            f"{cup_block}"
            f"{instructions}{closing}"
        )

    def _review_text(self, payment: dict) -> str:
        method = payment.get("payment_method") or "sin método"
        return (
            "ℹ️ <b>Esta compra ya tiene el comprobante en revisión</b>\n\n"
            f"Método registrado: <b>{html.escape(str(method))}</b>\n"
            f"Importe: <b>{format_price(int(payment['amount_cents']))} USD</b>\n\n"
            "El método ya no se puede cambiar porque el administrador está "
            "verificando ese pago. Si necesitas corregir algo, escríbele "
            "directamente."
        )

    def _stars_text(self, payment: dict) -> str:
        stars = stars_for_cents(int(payment["amount_cents"]))
        return (
            "⭐ <b>Factura de Telegram Stars enviada</b>\n\n"
            f"💎 {html.escape(self._plan_label(payment))}\n"
            f"⭐ Importe: <b>{stars} Stars</b> "
            f"({format_price(int(payment['amount_cents']))} USD)\n\n"
            "Pulsa la factura que acabo de enviarte (aquí debajo) y confirma "
            "el pago. El plan se activa <b>solo</b>, en cuanto Telegram "
            "confirme el cobro.\n\n"
            "<i>Si la factura no aparece, vuelve atrás y elige el método otra vez.</i>"
        )

    def _summary_text(self, payment: dict) -> str:
        plan = plan_config(payment["plan_id"])
        user = self.db.get_user(payment["user_id"]) or {}
        name = payment.get("first_name") or user.get("first_name") or "Sin nombre"
        username_value = payment.get("username") or user.get("username")
        username = f"@{username_value}" if username_value else "sin username"
        months = int(payment.get("term_months") or 1)
        method = payment.get("payment_method") or "no indicado"
        return (
            f"🧾 <b>Compra #{payment['id']}</b>\n"
            f"👤 {html.escape(str(name))} ({html.escape(str(username))})\n"
            f"🆔 <code>{payment['user_id']}</code>\n"
            f"💎 Plan: <b>{html.escape(str(plan['label']))} · "
            f"{html.escape(term_label(months))}</b>\n"
            f"💰 Importe: <b>{format_price(int(payment['amount_cents']))} USD</b>\n"
            f"💳 Método: <b>{html.escape(str(method))}</b>"
        )

    def _review_markup(self, payment_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="✅ Aprobar",
                        callback_data=f"{REVIEW_PREFIX}approve:{payment_id}",
                    ),
                    InlineKeyboardButton(
                        text="❌ Rechazar",
                        callback_data=f"{REVIEW_PREFIX}reject:{payment_id}",
                    ),
                ]
            ]
        )

    # ── Flujo de compra ─────────────────────────────────────────────────────
    async def _drop_invoice(self, user_id: int) -> None:
        """Retira la factura de Stars viva: abandonada sigue siendo pagable."""
        location = self.live_invoices.pop(int(user_id), None)
        if location is None:
            return
        chat_id, message_id = location
        try:
            await self.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except Exception:
            self.log.debug("No se pudo retirar la factura de Stars", exc_info=True)

    async def _send_stars_invoice(self, user_id: int, payment: dict) -> bool:
        stars = stars_for_cents(int(payment["amount_cents"]))
        if stars <= 0:
            return False
        await self._drop_invoice(user_id)
        months = int(payment.get("term_months") or 1)
        plan = plan_config(payment["plan_id"])
        title = f"{plan['label']} · {term_label(months)}"[:32]
        description = (
            f"Acceso a {plan['label']} durante {term_label(months)}. "
            f"{plan['description']}. Pago seguro con Telegram Stars."
        )[:255]
        try:
            message = await self.bot.send_invoice(
                chat_id=user_id,
                title=title,
                description=description,
                payload=f"stars:{payment['id']}",
                provider_token="",
                currency=STARS_CURRENCY,
                prices=[LabeledPrice(label=title, amount=stars)],
            )
        except Exception:
            self.log.exception(
                "No se pudo enviar la factura de Stars de la compra #%s",
                payment.get("id"),
            )
            return False
        self.live_invoices[int(user_id)] = (message.chat.id, message.message_id)
        self.log.info(
            "Factura de Stars enviada: compra #%s, %s Stars", payment["id"], stars
        )
        return True

    async def _start_flow(
        self, callback: CallbackQuery, plan_id: str, months: int
    ) -> None:
        plan = plan_config(plan_id)
        price = term_price_cents(plan["price_cents"], months)
        user_id = callback.from_user.id
        self.db.get_or_create_user(
            user_id,
            callback.from_user.first_name or "",
            getattr(callback.from_user, "username", None) or "",
        )
        payment = self.db.create_payment(user_id, plan_id, price, "", months)
        await callback.answer()
        if payment["status"] != STATUS_AWAITING_PROOF:
            await callback.message.edit_text(
                self._review_text(payment),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⬅️ Volver a los planes",
                                callback_data=f"{BACK_TERMS_PREFIX}{plan_id}",
                            )
                        ]
                    ]
                ),
            )
            return
        self.db.expire_other_carts(user_id, payment["id"])
        await callback.message.edit_text(
            self._methods_text(payment),
            reply_markup=self._method_pick_markup(payment),
        )

    def _repriced(self, payment: dict, method: str) -> dict:
        if payment["status"] != STATUS_AWAITING_PROOF:
            return payment
        base = self._list_price_cents(payment)
        amount = self._discounted_amount(base, payment_discount(method))
        if (
            (payment.get("payment_method") or "").strip() == method.strip()
            and amount == int(payment["amount_cents"])
        ):
            return payment
        if not self.db.update_payment_amount(payment["id"], payment["user_id"], amount):
            return self.db.get_payment(payment["id"]) or payment
        return {**payment, "amount_cents": amount}

    # ── Registro de handlers ────────────────────────────────────────────────
    def _register(self) -> None:
        dp = self.app.dp

        dp.callback_query.register(
            self.on_callback,
            F.data.startswith(PLAN_PREFIX)
            | F.data.startswith(TERM_PREFIX)
            | F.data.startswith(METHOD_PREFIX)
            | F.data.startswith(BACK_TERMS_PREFIX)
            | F.data.startswith(BACK_METHODS_PREFIX)
            | F.data.startswith(REVIEW_PREFIX)
            | F.data.startswith("paid:")
            | (F.data == "show_plans")
            | (F.data == "back_start"),
        )
        dp.message.register(self.on_plans, Command("plans", "buy", "premium"))
        dp.message.register(self.on_myplan, Command("myplan"))
        dp.message.register(self.on_pending, Command("payments"))
        dp.message.register(self.on_rate, Command("tasa", "rate"))
        dp.message.register(self.on_proof, _is_proof_message)
        dp.message.register(self.on_successful_payment, F.successful_payment)
        dp.pre_checkout_query.register(self.on_pre_checkout)
        dp.channel_post.register(self.on_channel_post)

    async def on_callback(self, callback: CallbackQuery) -> None:
        data = callback.data or ""
        user_id = callback.from_user.id
        if data == "back_start":
            if not self.can_buy(user_id):
                await callback.answer("Todavía no está disponible", show_alert=True)
                return
            await callback.answer()
            await callback.message.edit_text(
                self.app.welcome_text(callback.from_user.first_name),
                reply_markup=self.welcome_markup(user_id),
            )
            return
        if data == "show_plans":
            if not self.can_buy(user_id):
                await callback.answer("Todavía no está disponible", show_alert=True)
                await callback.message.edit_text(
                    CLOSED_TEXT, reply_markup=InlineKeyboardMarkup(inline_keyboard=[])
                )
                return
            await self._drop_invoice(user_id)
            await callback.answer()
            await callback.message.edit_text(
                self._plan_text(), reply_markup=self._plans_markup()
            )
            return
        if data.startswith(REVIEW_PREFIX):
            await self._review(callback, data)
            return
        if not self.can_buy(user_id):
            await callback.answer("Todavía no está disponible", show_alert=True)
            return

        if data.startswith(PLAN_PREFIX):
            plan_id = data.split(":", 1)[1]
            if plan_id not in PLAN_CATALOG:
                await callback.answer("Plan no disponible", show_alert=True)
                return
            single = self._single_term()
            if single is not None:
                await self._start_flow(callback, plan_id, single)
                return
            token = self._store_pending(user_id, plan_id)
            await callback.answer()
            await callback.message.edit_text(
                self._term_text(plan_id), reply_markup=self._terms_markup(token)
            )
            return

        if data.startswith(TERM_PREFIX):
            _, token, raw_months = data.split(":")
            try:
                months = int(raw_months)
            except ValueError:
                months = 0
            plan_id = self._take_pending(token, user_id)
            if plan_id is None or months not in PLAN_TERMS:
                await callback.answer(
                    "La selección caducó. Vuelve a elegir el plan.", show_alert=True
                )
                await callback.message.edit_text(
                    self._plan_text(), reply_markup=self._plans_markup()
                )
                return
            await self._start_flow(callback, plan_id, months)
            return

        if data.startswith(BACK_TERMS_PREFIX):
            plan_id = data.split(":", 1)[1]
            await self._drop_invoice(user_id)
            if self._single_term() is not None:
                await callback.answer()
                await callback.message.edit_text(
                    self._plan_text(), reply_markup=self._plans_markup()
                )
                return
            token = self._store_pending(user_id, plan_id)
            await callback.answer()
            await callback.message.edit_text(
                self._term_text(plan_id), reply_markup=self._terms_markup(token)
            )
            return

        if data.startswith(BACK_METHODS_PREFIX):
            payment_id = int(data.split(":", 1)[1])
            payment = self.db.get_user_payment(payment_id, user_id)
            if payment is None:
                await callback.answer("Esta compra ya no está disponible", show_alert=True)
                await callback.message.edit_text(
                    self._plan_text(), reply_markup=self._plans_markup()
                )
                return
            await callback.answer()
            if payment["status"] != STATUS_AWAITING_PROOF:
                await callback.message.edit_text(
                    self._review_text(payment),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="⬅️ Volver a los planes",
                                    callback_data=f"{BACK_TERMS_PREFIX}{payment['plan_id']}",
                                )
                            ]
                        ]
                    ),
                )
                return
            await self._drop_invoice(user_id)
            await callback.message.edit_text(
                self._methods_text(payment),
                reply_markup=self._method_pick_markup(payment),
            )
            return

        if data.startswith(METHOD_PREFIX):
            await self._choose_method(callback)
            return

        if data.startswith("paid:"):
            payment_id = int(data.split(":", 1)[1])
            payment = self.db.get_user_payment(payment_id, user_id)
            if payment is None or payment["status"] not in (
                STATUS_AWAITING_PROOF,
                STATUS_PENDING,
            ):
                await callback.answer(
                    "Esta compra ya no está disponible", show_alert=True
                )
                return
            if is_stars_method(payment.get("payment_method") or ""):
                await callback.answer(
                    "⭐ Este pago se cobra solo con Telegram Stars: confirma "
                    "la factura que te envié.",
                    show_alert=True,
                )
                return
            await callback.answer("Envía ahora tu comprobante")
            await callback.message.edit_text(
                "✅ <b>Pago marcado como realizado</b>\n\n"
                "Ahora envía la captura o comprobante como foto o documento.\n"
                "El administrador lo revisará y activará tu plan si todo está "
                "correcto.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⬅️ Volver",
                                callback_data=f"{BACK_METHODS_PREFIX}{payment_id}",
                            )
                        ]
                    ]
                ),
            )
            return

    async def _choose_method(self, callback: CallbackQuery) -> None:
        user_id = callback.from_user.id
        await self._drop_invoice(user_id)
        _, raw_payment_id, raw_index = callback.data.split(":")
        payment_id = int(raw_payment_id)
        index = int(raw_index)
        if index >= len(PAYMENT_METHODS):
            await callback.answer("Método no disponible", show_alert=True)
            return
        payment = self.db.get_user_payment(payment_id, user_id)
        if payment is None or payment["status"] not in (
            STATUS_AWAITING_PROOF,
            STATUS_PENDING,
        ):
            await callback.answer("Esta compra ya no está disponible", show_alert=True)
            return
        if payment["status"] != STATUS_AWAITING_PROOF:
            await callback.answer("Ya enviaste el comprobante", show_alert=True)
            await callback.message.edit_text(
                self._review_text(payment),
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="⬅️ Volver a los planes",
                                callback_data=f"{BACK_TERMS_PREFIX}{payment['plan_id']}",
                            )
                        ]
                    ]
                ),
            )
            return
        method = PAYMENT_METHODS[index]
        if is_cup_method(method):
            # La tasa se refresca al abrir la pantalla (con tope de tiempo para
            # que un canal lento no deje el botón colgado).
            try:
                await asyncio.wait_for(exchange_rate.ensure_fresh(), 10)
            except Exception:
                self.log.debug("Sin tasa fresca al elegir %s", method)
        if not self.db.set_payment_method(payment_id, user_id, method):
            await callback.answer("Esta compra ya no está disponible", show_alert=True)
            await callback.message.edit_text(
                self._plan_text(), reply_markup=self._plans_markup()
            )
            return
        payment = self._repriced(payment, method)
        if is_stars_method(method):
            await callback.answer()
            if await self._send_stars_invoice(user_id, payment):
                await callback.message.edit_text(
                    self._stars_text(payment),
                    reply_markup=InlineKeyboardMarkup(
                        inline_keyboard=[
                            [
                                InlineKeyboardButton(
                                    text="⬅️ Volver",
                                    callback_data=f"{BACK_METHODS_PREFIX}{payment_id}",
                                )
                            ]
                        ]
                    ),
                )
            else:
                await callback.message.edit_text(
                    "⚠️ <b>No pude enviarte la factura de Telegram Stars.</b>\n\n"
                    "Vuelve a intentarlo en un momento o elige otro método de pago.",
                    reply_markup=self._method_pick_markup(payment),
                )
            return
        await callback.answer()
        await callback.message.edit_text(
            self._details_text(payment, method),
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Ya realicé el pago",
                            callback_data=f"paid:{payment_id}",
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            text="⬅️ Volver",
                            callback_data=f"{BACK_METHODS_PREFIX}{payment_id}",
                        )
                    ],
                ]
            ),
        )

    async def _review(self, callback: CallbackQuery, data: str) -> None:
        if callback.from_user.id not in self.admins:
            await callback.answer("⛔ No autorizado", show_alert=True)
            return
        _, action, raw_id = data.split(":")
        payment_id = int(raw_id)
        if action == "approve":
            payment = self.db.approve_payment(payment_id, callback.from_user.id)
            if payment is None:
                await callback.answer("La compra ya fue revisada", show_alert=True)
                return
            await callback.answer("Compra aprobada")
            try:
                if callback.message.photo or callback.message.document:
                    await callback.message.edit_caption(
                        (callback.message.caption or "") + "\n\n✅ APROBADA",
                        reply_markup=None,
                    )
                else:
                    await callback.message.edit_text(
                        (callback.message.text or "") + "\n\n✅ APROBADA",
                        reply_markup=None,
                    )
            except Exception:
                pass
            await self._notify_buyer(payment, approved=True)
            return
        payment = self.db.reject_payment(
            payment_id, callback.from_user.id, "Comprobante rechazado"
        )
        if payment is None:
            await callback.answer("La compra ya fue revisada", show_alert=True)
            return
        await callback.answer("Compra rechazada")
        try:
            if callback.message.photo or callback.message.document:
                await callback.message.edit_caption(
                    (callback.message.caption or "") + "\n\n❌ RECHAZADA",
                    reply_markup=None,
                )
            else:
                await callback.message.edit_text(
                    (callback.message.text or "") + "\n\n❌ RECHAZADA",
                    reply_markup=None,
                )
        except Exception:
            pass
        await self._notify_buyer(payment, approved=False)

    # ── Mensajes de entrada ────────────────────────────────────────────────
    async def on_plans(self, message: Message) -> None:
        if not message.from_user:
            return
        self.db.get_or_create_user(
            message.from_user.id,
            message.from_user.first_name or "",
            getattr(message.from_user, "username", None) or "",
        )
        if not self.can_buy(message.from_user.id):
            await message.reply(CLOSED_TEXT)
            return
        await message.reply(self._plan_text(), reply_markup=self._plans_markup())

    async def on_myplan(self, message: Message) -> None:
        if not message.from_user:
            return
        user_id = message.from_user.id
        user = self.db.get_or_create_user(
            user_id,
            message.from_user.first_name or "",
            getattr(message.from_user, "username", None) or "",
        )
        if user_id in self.admins:
            await message.reply(
                "🛡️ <b>Propietario</b>\n\nSin límites de compresiones.",
            )
            return
        plan_id = self.db.active_plan(user_id)
        remaining = self.db.remaining_compressions(user_id)
        if plan_id == "free":
            await message.reply(
                "🆓 <b>Tu plan:</b> Gratis\n\n"
                f"Vídeos disponibles esta semana: <b>{remaining}</b>\n"
                "Máximo por vídeo: "
                f"<b>{self.db.max_input_mb(user_id, self.app.settings.max_input_mb)} MB</b>\n"
                + (
                    f"🔄 Se renueva: <b>{self.db.free_renewal_date(user_id)}</b>\n\n"
                    if remaining <= 0
                    else "\n"
                )
                + "Usa /plans para ver los planes de pago.",
                reply_markup=self.welcome_markup(user_id),
            )
            return
        plan = plan_config(plan_id)
        expires = user.get("plan_expires_at") or 0
        expiry = (
            time.strftime("%d/%m/%Y", time.localtime(expires)) if expires else "—"
        )
        await message.reply(
            f"⭐ <b>Tu plan:</b> {html.escape(plan['label'])}\n"
            f"📅 Vence: <b>{expiry}</b>\n"
            f"Compresiones disponibles este mes: <b>{remaining}</b>\n"
            f"Máximo por vídeo: "
            f"<b>{self.db.max_input_mb(user_id, self.app.settings.max_input_mb)} MB</b>",
            reply_markup=self.welcome_markup(user_id),
        )

    async def on_pending(self, message: Message) -> None:
        if not message.from_user or message.from_user.id not in self.admins:
            return
        payments = self.db.pending_payments()
        if not payments:
            await message.reply("✅ No hay compras pendientes de revisión.")
            return
        for payment in payments:
            await message.reply(
                self._summary_text(payment),
                reply_markup=self._review_markup(payment["id"]),
            )

    async def on_proof(self, message: Message) -> None:
        if not message.from_user:
            return
        payment = self.db.payment_for_proof(message.from_user.id)
        if payment is None:
            await message.reply(
                "📹 Envíame un vídeo (como vídeo o como archivo) y lo comprimiré."
            )
            return
        if payment["status"] != STATUS_AWAITING_PROOF:
            await message.reply("Esta compra ya tiene un comprobante recibido.")
            return
        if not payment.get("payment_method"):
            await message.reply(
                "💳 <b>Todavía no has elegido el método de pago</b>\n\n"
                f"Tu compra de <b>{html.escape(self._plan_label(payment))}</b> "
                "no tiene método asignado, y hasta que no lo elijas no puedo "
                "guardar el comprobante.\n\n"
                "Pulsa el botón de abajo y elige el método de pago; después "
                "vuelve aquí y envía la captura.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [
                            InlineKeyboardButton(
                                text="💳 Elegir método de pago",
                                callback_data="show_plans",
                            )
                        ]
                    ]
                ),
            )
            return
        if is_stars_method(payment["payment_method"]):
            await message.reply(
                "⭐ Este pago se cobra automáticamente con Telegram Stars: "
                "confirma la factura que te envié y el plan se activa solo."
            )
            return
        if message.photo:
            file_id = message.photo[-1].file_id
            proof_type = "photo"
        elif message.document:
            file_id = message.document.file_id
            proof_type = "document"
        else:
            return
        saved = self.db.save_payment_proof(
            payment["id"],
            message.from_user.id,
            file_id,
            proof_type,
            message.caption or "",
        )
        if not saved:
            await message.reply("Esta compra ya tiene un comprobante recibido.")
            return
        self.db.expire_other_carts(message.from_user.id, payment["id"])
        updated = self.db.get_payment(payment["id"]) or payment
        await message.reply(
            f"✅ Comprobante recibido para la compra <b>#{payment['id']}</b>: "
            f"<b>{html.escape(self._plan_label(payment))}</b> · "
            f"{format_price(int(payment['amount_cents']))} USD.\n"
            "Está pendiente de revisión; te avisaré cuando el administrador "
            "responda."
        )
        await self._notify_admins(updated)

    async def on_rate(self, message: Message, command: CommandObject) -> None:
        """Muestra o fija la tasa USD→CUP a mano (solo propietarios)."""
        if not message.from_user or message.from_user.id not in self.admins:
            return
        raw = (command.args or "").replace(",", ".").strip()
        if raw:
            if exchange_rate.set_manual_rate(raw):
                await message.reply(
                    "✅ <b>Tasa fijada</b>\n"
                    f"{exchange_rate.rate_line()}\n\n"
                    "Se volverá a leer del canal cuando toque el refresco."
                )
            else:
                await message.reply("Uso: <code>/tasa 980</code>")
            return
        if exchange_rate.usd_rate():
            await message.reply(
                f"{exchange_rate.rate_line()}\n\n"
                "Para fijarla a mano: <code>/tasa 980</code>\n"
                f"Canal: {html.escape(exchange_rate.channel_url())}"
            )
        else:
            await message.reply(
                "Ahora no tengo tasa USD/CUP.\n"
                "Fíjala con <code>/tasa 980</code>"
            )

    async def on_channel_post(self, message: Message) -> None:
        """Guarda la tasa si el bot es admin del canal y llega un post nuevo.

        Es la red de seguridad de la vista web: el bot recibe los posts del
        canal donde es administrador, así que el mensaje de la tasa se guarda
        en cuanto se publica (o cuando se reenvía al bot).
        """
        text = message.text or message.caption or ""
        username = (message.chat.username or "").lstrip("@").lower()
        if username and username != exchange_rate.channel_name().lower():
            return  # otro canal donde el bot es admin: no es la tasa
        if text and exchange_rate.store_from_text(text, source="canal"):
            self.log.info("Tasa actualizada desde el canal")

    async def on_pre_checkout(self, query: PreCheckoutQuery) -> None:
        payment_id = self._parse_payload(query.invoice_payload)
        payment = self.db.get_payment(payment_id) if payment_id else None
        ok = bool(
            payment
            and int(payment["user_id"]) == int(query.from_user.id)
            and payment["status"] in (STATUS_AWAITING_PROOF, "expired")
            and is_stars_method(payment.get("payment_method") or "")
            and (query.currency or "").upper() == STARS_CURRENCY
            and int(query.total_amount or 0)
            == stars_for_cents(int(payment["amount_cents"]))
        )
        try:
            await self.bot.answer_pre_checkout_query(
                pre_checkout_query_id=query.id,
                ok=ok,
                error_message=None
                if ok
                else "Este pago ya no está disponible. Genera la factura de "
                "nuevo desde /plans.",
            )
        except Exception:
            self.log.exception("No se pudo responder el pre-checkout de Stars")
            return
        if not ok:
            self.log.info(
                "Pre-checkout de Stars rechazado (compra #%s, usuario %s)",
                payment_id,
                query.from_user.id,
            )

    async def on_successful_payment(self, message: Message) -> None:
        payment_data = message.successful_payment
        if payment_data is None:
            return
        if (payment_data.currency or "").upper() != STARS_CURRENCY:
            return
        payment_id = self._parse_payload(payment_data.invoice_payload)
        if payment_id is None:
            self.log.error(
                "Pago con Stars con payload inválido: %r",
                payment_data.invoice_payload,
            )
            return
        stars = int(payment_data.total_amount or 0)
        charge_id = payment_data.telegram_payment_charge_id
        payment = self.db.approve_payment(
            payment_id,
            None,
            from_status=(STATUS_AWAITING_PROOF, "expired"),
            stars=stars,
            charge_id=charge_id,
        )
        if payment is None:
            existing = self.db.get_payment(payment_id)
            if existing is not None and existing["status"] == STATUS_APPROVED:
                self.log.warning(
                    "Compra #%s cobrada dos veces en Stars (cargo %s)",
                    payment_id,
                    charge_id,
                )
            else:
                self.log.error(
                    "Cobro con Stars de una compra que no se pudo activar: #%s",
                    payment_id,
                )
            return
        self.live_invoices.pop(int(payment["user_id"]), None)
        self.log.info(
            "Plan activado por Stars: compra #%s, %s Stars (usuario %s)",
            payment["id"],
            stars,
            payment["user_id"],
        )
        await self._notify_buyer(payment, approved=True)
        for admin_id in self.admins:
            try:
                await self.bot.send_message(
                    admin_id,
                    "⭐ <b>Pago con Telegram Stars</b> (cobrado automáticamente)\n\n"
                    + self._summary_text(payment)
                    + f"\n⭐ Importe: <b>{stars} Stars</b>\n"
                    f"🔖 Cargo: <code>{html.escape(str(charge_id or '—'))}</code>\n\n"
                    "✅ Acceso entregado. No hay nada que aprobar.",
                )
            except Exception:
                continue

    # ── Avisos ──────────────────────────────────────────────────────────────
    async def _notify_buyer(self, payment: dict, *, approved: bool) -> None:
        plan = plan_config(payment["plan_id"])
        months = int(payment.get("term_months") or 1)
        try:
            if not approved:
                await self.bot.send_message(
                    payment["user_id"],
                    "❌ Tu comprobante fue rechazado. Revisa los datos y vuelve "
                    "a usar /plans para enviar una nueva compra.",
                )
                return
            user = self.db.get_user(payment["user_id"]) or {}
            expires = user.get("plan_expires_at") or 0
            expiry = (
                time.strftime("%d/%m/%Y", time.localtime(expires)) if expires else "—"
            )
            await self.bot.send_message(
                payment["user_id"],
                "🎉 <b>Pago aprobado</b>\n\n"
                f"Tu plan <b>{html.escape(plan['label'])}</b> está activo por "
                f"<b>{html.escape(term_label(months))}</b>.\n"
                f"📅 Vence: <b>{expiry}</b>\n\n"
                "Usa /myplan para consultar tu consumo.",
            )
        except Exception:
            self.log.debug("No se pudo avisar al comprador", exc_info=True)

    async def _notify_admins(self, payment: dict) -> None:
        text = self._summary_text(payment)
        if payment.get("proof_caption"):
            text += f"\n📝 Nota: {html.escape(str(payment['proof_caption'])[:300])}"
        for admin_id in self.admins:
            try:
                if payment["proof_type"] == "photo":
                    await self.bot.send_photo(
                        admin_id,
                        payment["proof_file_id"],
                        caption=text,
                        reply_markup=self._review_markup(payment["id"]),
                    )
                else:
                    await self.bot.send_document(
                        admin_id,
                        payment["proof_file_id"],
                        caption=text,
                        reply_markup=self._review_markup(payment["id"]),
                    )
            except Exception:
                continue

    @staticmethod
    def _parse_payload(payload: Optional[str]) -> Optional[int]:
        parts = str(payload or "").split(":")
        if len(parts) != 2 or parts[0] != "stars":
            return None
        try:
            value = int(parts[1])
        except ValueError:
            return None
        return value if value > 0 else None


def _is_proof_message(message: Message) -> bool:
    """¿Es un comprobante (foto o documento que no es un vídeo)?"""
    if message.photo:
        return True
    document = message.document
    if document is None:
        return False
    if (document.mime_type or "").lower().startswith("video/"):
        return False
    from .main import VIDEO_EXTENSIONS

    suffix = Path(document.file_name or "").suffix.lower()
    return suffix not in VIDEO_EXTENSIONS
