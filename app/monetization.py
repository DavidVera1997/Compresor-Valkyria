"""Planes, precios, métodos de pago y compras en SQLite.

Misma lógica y misma cuenta de pago que el bot de ladrón de contenido:
catálogo Premium/VIP, períodos con descuento, métodos de pago (incluido el
cobro nativo con Telegram Stars) y aprobación manual del comprobante.

Todo el dinero se guarda en **centavos de USD**. Las cuentas, direcciones y
teléfonos de pago son los mismos que los del otro bot; se pueden cambiar sin
tocar el código con las variables de entorno.
"""
from __future__ import annotations

import datetime as dt
import math
import os
import sqlite3
import threading
import time
import unicodedata
from pathlib import Path
from typing import Optional

MB = 1024 * 1024
FREE_PERIOD_DAYS = int(os.environ.get("FREE_PERIOD_DAYS", "7"))

PLAN_FREE = "free"

STATUS_AWAITING_PROOF = "awaiting_proof"
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_REJECTED = "rejected"
STATUS_EXPIRED = "expired"

# ── Límites por plan ────────────────────────────────────────────────────────
# El plan gratis da 1 vídeo por semana (ventana de 7 días desde el primero)
# y como máximo 2 GB; los planes de pago llevan cuota mensual.
FREE_WEEKLY_COMPRESSIONS = int(
    os.environ.get(
        "FREE_WEEKLY_COMPRESSIONS",
        os.environ.get("FREE_DAILY_COMPRESSIONS", "1"),
    )
)
FREE_MAX_INPUT_MB = int(os.environ.get("FREE_MAX_INPUT_MB", "2000"))
PREMIUM_MONTHLY_COMPRESSIONS = int(
    os.environ.get("PREMIUM_MONTHLY_COMPRESSIONS", "100")
)
VIP_MONTHLY_COMPRESSIONS = int(
    os.environ.get("VIP_MONTHLY_COMPRESSIONS", "1500")
)

PREMIUM_MONTHLY_DAYS = int(os.environ.get("PREMIUM_MONTHLY_DAYS", "30"))

# ── Períodos y descuentos ──────────────────────────────────────────────────
# Formato "meses:descuento". Por defecto mensual (1:0), sin paso de meses.
PLAN_TERMS = {
    int(meses): int(desc)
    for meses, desc in (
        item.strip().split(":")
        for item in os.environ.get("PLAN_TERMS", "1:0").split(",")
        if item.strip() and ":" in item
    )
}
PLAN_TERM_DAYS = int(os.environ.get("PLAN_TERM_DAYS", "30"))

PLAN_TERM_LABELS = {
    1: "1 mes",
    3: "3 meses",
    6: "6 meses",
    12: "12 meses",
}


def term_label(months: int) -> str:
    return PLAN_TERM_LABELS.get(months, f"{months} {'mes' if months == 1 else 'meses'}")


def term_days(months: int) -> int:
    return months * PLAN_TERM_DAYS


def term_price_cents(price_cents: int, months: int) -> int:
    """Precio de un plan por N meses, con el descuento ya aplicado.

    Nunca por debajo de un mes y redondeado a 10 centavos hacia abajo, para
    que el descuento anunciado sea el real.
    """
    if months <= 1:
        return price_cents
    discount = min(max(PLAN_TERMS.get(months, 0), 0), 99)
    total = price_cents * months * (100 - discount) // 100
    return max((total // 10) * 10, price_cents)


PLAN_CATALOG = {
    "premium": {
        "label": "Premium",
        "price_cents": int(os.environ.get("PREMIUM_PRICE_CENTS", "100")),
        "days": PREMIUM_MONTHLY_DAYS,
        "monthly_compressions": PREMIUM_MONTHLY_COMPRESSIONS,
        "description": "100 compresiones al mes",
    },
    "vip": {
        "label": "VIP",
        "price_cents": int(os.environ.get("VIP_PRICE_CENTS", "200")),
        "days": PREMIUM_MONTHLY_DAYS,
        "monthly_compressions": VIP_MONTHLY_COMPRESSIONS,
        "description": "1.500 compresiones al mes",
    },
}

PLAN_OPTIONS = ("premium", "vip")


def plan_config(plan_id: Optional[str]) -> dict:
    """Ficha del plan. Cualquier id desconocido cae en Premium.

    Un plan heredado o corrupto no puede dejar al usuario sin precio ni sin
    cuota: es mejor tratarle como Premium que romper la compra.
    """
    return PLAN_CATALOG.get((plan_id or "").strip().lower(), PLAN_CATALOG["premium"])


def format_price(cents: int) -> str:
    return f"${int(cents) / 100:.2f}"


# ── Métodos de pago y cuenta ───────────────────────────────────────────────
PAYMENT_METHODS = [
    item.strip()
    for item in os.environ.get(
        "PAYMENT_METHODS",
        "Telegram Stars,Saldo móvil,PayPal,Zelle,USDT BEP20,USDT ERC20,"
        "USDT TRC20,USDC ERC20,BNB,SOL,AVAX,LITE,DOGE,TRX,Bitcoin,GRAM,ETH",
    ).split(",")
    if item.strip()
]

PAYMENT_INSTRUCTIONS = os.environ.get("PAYMENT_INSTRUCTIONS", "").strip()

PAYMENT_DETAILS = {
    "Saldo móvil": "Número de teléfono: 51428204",
    "Zelle": (
        "A nombre de: Ernesto Almaguer\n"
        "Correo: ernestperez643@gmail.com\n\n"
        "⚠️ NO pongas ningún comentario sobre el motivo del pago ni "
        "ninguna nota adicional."
    ),
    "PayPal": (
        "Correo: rifascuba777@gmail.com\n\n"
        "⚠️ NO pongas ningún comentario sobre el motivo del pago ni "
        "ninguna nota adicional."
    ),
    "USDT BEP20": "Red BEP20\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
    "USDT ERC20": "Red ERC20\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
    "BNB": "Red BNB\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
    "SOL": "Red Solana\n5Q66HBWtRfu3sw3UFFaJFx6XimJVHMRsZaLqsaKzE1sz",
    "AVAX": "Red Avalanche\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
    "LITE": "Red Litecoin\nltc1qz6ex40x8dveplctlpstnx3yvfydeur64cxl0jg",
    "DOGE": "Red Dogecoin\nDAeaYf894gc6MQdkDrR3s9ryXiseiUdhnE",
    "USDT TRC20": "Red TRC20\nTBNtay7qLjRTJ3LLadqgQh68sJ1LZcoHcC",
    "USDC ERC20": "Red ERC20\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
    "TRX": "Red TRON\nTBNtay7qLjRTJ3LLadqgQh68sJ1LZcoHcC",
    "Bitcoin": "Red Bitcoin\nbc1q0gnsnrwadvew8gm6zu4fy9gwvanzjme5shlg6f",
    "GRAM": "UQCwyMB3k3egjqKumk9vu8tnHuDIbm0ooQ8pffNFcbxGfgXq",
    "ETH": "Red Ethereum\n0x0d71cf8dCc369af009C234E0B1df36051675D747",
}

PAYMENT_DETAILS_ALIASES = {"saldo": "Saldo móvil"}


def _norm_method(name: str) -> str:
    text = (name or "").strip().lower()
    return "".join(
        ch
        for ch in unicodedata.normalize("NFD", text)
        if unicodedata.category(ch) != "Mn"
    ).replace("  ", " ").strip()


def payment_details(method: str) -> str:
    name = (method or "").strip()
    if name in PAYMENT_DETAILS:
        return PAYMENT_DETAILS[name]
    alias = PAYMENT_DETAILS_ALIASES.get(_norm_method(name))
    return PAYMENT_DETAILS.get(alias, "") if alias else ""


CUP_PAYMENT_METHODS = {"saldo movil", "saldo"}

PAYMENT_DISCOUNTS = {"saldo movil": 40, "saldo": 40}


def payment_discount(method: str) -> int:
    value = PAYMENT_DISCOUNTS.get(_norm_method(method), 0)
    return min(max(int(value or 0), 0), 99)


def is_cup_method(method: str) -> bool:
    return _norm_method(method) in CUP_PAYMENT_METHODS


# ── Telegram Stars ─────────────────────────────────────────────────────────
STARS_METHOD_NAME = (
    os.environ.get("STARS_METHOD_NAME", "Telegram Stars").strip()
    or "Telegram Stars"
)
STARS_ENABLED = os.environ.get("STARS_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
    "",
)
STARS_REWARD_USD = float(os.environ.get("STARS_REWARD_USD", "0.013") or 0.013)
STARS_CURRENCY = "XTR"


def stars_reward_usd() -> float:
    return STARS_REWARD_USD if STARS_REWARD_USD > 0 else 0.013


def stars_for_cents(amount_cents: int) -> int:
    """Stars necesarias para cubrir un importe (redondeo hacia arriba, mín. 1)."""
    try:
        cents = int(amount_cents or 0)
    except (TypeError, ValueError):
        return 0
    if cents <= 0:
        return 0
    return max(1, math.ceil(cents / 100 / stars_reward_usd()))


def is_stars_method(method: str) -> bool:
    return _norm_method(method) == _norm_method(STARS_METHOD_NAME)


if not STARS_ENABLED:
    PAYMENT_METHODS = [
        method for method in PAYMENT_METHODS if not is_stars_method(method)
    ]


# ── Base de datos de usuarios y compras ────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    first_name TEXT NOT NULL DEFAULT '',
    username TEXT NOT NULL DEFAULT '',
    plan TEXT NOT NULL DEFAULT 'free',
    plan_expires_at REAL,
    compressions_day INTEGER NOT NULL DEFAULT 0,
    usage_date TEXT,
    compressions_month INTEGER NOT NULL DEFAULT 0,
    usage_month TEXT,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    plan_id TEXT NOT NULL,
    term_months INTEGER NOT NULL DEFAULT 1,
    amount_cents INTEGER NOT NULL,
    payment_method TEXT,
    status TEXT NOT NULL DEFAULT 'awaiting_proof',
    proof_file_id TEXT,
    proof_type TEXT,
    proof_caption TEXT,
    quote_amount TEXT,
    quote_rate REAL,
    stars INTEGER DEFAULT 0,
    charge_id TEXT,
    created_at REAL NOT NULL,
    reviewed_at REAL,
    activated_at REAL,
    reviewer_id INTEGER,
    reject_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_payments_user ON payments (user_id, status);
"""


class PaymentsDB:
    """Compras y planes en SQLite, con una sola conexión y un candado.

    El bot procesa un vídeo a la vez, pero los callbacks llegan en paralelo:
    el candado evita condiciones de carrera entre «crear compra» y «aprobar».
    """

    def __init__(self, path: Path) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ── Usuarios ────────────────────────────────────────────────────────────
    def get_user(self, user_id: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_or_create_user(
        self, user_id: int, first_name: str = "", username: str = ""
    ) -> dict:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            now = time.time()
            if row is None:
                self._conn.execute(
                    "INSERT INTO users (user_id, first_name, username, "
                    "created_at, last_seen) VALUES (?, ?, ?, ?, ?)",
                    (user_id, first_name, username, now, now),
                )
            else:
                self._conn.execute(
                    "UPDATE users SET first_name = ?, username = ?, "
                    "last_seen = ? WHERE user_id = ?",
                    (first_name, username, now, user_id),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row)

    def active_plan(self, user_id: int) -> str:
        """Plan vigente: ``free`` si no hay plan o ya venció."""
        user = self.get_user(user_id) or {}
        plan = user.get("plan") or PLAN_FREE
        expires = user.get("plan_expires_at") or 0
        if plan in PLAN_CATALOG and float(expires) > time.time():
            return plan
        return PLAN_FREE

    def is_premium(self, user_id: int) -> bool:
        return self.active_plan(user_id) != PLAN_FREE

    def max_input_mb(self, user_id: int, paid_limit: int) -> int:
        """Tope de entrada del plan: el gratis tiene un límite menor."""
        if self.active_plan(user_id) == PLAN_FREE:
            return min(FREE_MAX_INPUT_MB, paid_limit)
        return paid_limit

    def _today(self) -> str:
        return time.strftime("%Y-%m-%d", time.localtime())

    def _month(self) -> str:
        return time.strftime("%Y-%m", time.localtime())

    def _free_used(self, user: dict) -> int:
        """Compresiones usadas en la ventana gratis de 7 días (0 si caducó)."""
        start = str(user.get("usage_date") or "")
        if not start:
            return 0
        try:
            began = dt.date.fromisoformat(start)
        except ValueError:
            return 0
        if (dt.date.today() - began).days >= FREE_PERIOD_DAYS:
            return 0
        return int(user.get("compressions_day") or 0)

    def free_renewal_date(self, user_id: int) -> str:
        """Fecha en que se renueva el vídeo gratis (dd/mm/aaaa)."""
        user = self.get_user(user_id) or {}
        start = str(user.get("usage_date") or "")
        try:
            began = dt.date.fromisoformat(start)
        except ValueError:
            return "—"
        if self._free_used(user) <= 0:
            return "—"
        renew = began + dt.timedelta(days=FREE_PERIOD_DAYS)
        return renew.strftime("%d/%m/%Y")

    def remaining_compressions(self, user_id: int) -> int:
        """Compresiones que le quedan en el período del plan actual."""
        user = self.get_user(user_id) or {}
        plan = self.active_plan(user_id)
        if plan == PLAN_FREE:
            return max(0, FREE_WEEKLY_COMPRESSIONS - self._free_used(user))
        limit = int(plan_config(plan)["monthly_compressions"])
        if user.get("usage_month") != self._month():
            return limit
        return max(0, limit - int(user.get("compressions_month") or 0))

    def consume_compression(self, user_id: int) -> None:
        """Descuenta una compresión del período en curso."""
        today = self._today()
        month = self._month()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return
            plan = PLAN_FREE
            expires = row["plan_expires_at"] or 0
            if row["plan"] in PLAN_CATALOG and float(expires) > time.time():
                plan = row["plan"]
            if plan == PLAN_FREE:
                used = self._free_used(dict(row))
                self._conn.execute(
                    "UPDATE users SET compressions_day = ?, usage_date = ? "
                    "WHERE user_id = ?",
                    (used + 1, today, user_id),
                )
            else:
                count = (
                    int(row["compressions_month"] or 0)
                    if row["usage_month"] == month
                    else 0
                )
                self._conn.execute(
                    "UPDATE users SET compressions_month = ?, usage_month = ? "
                    "WHERE user_id = ?",
                    (count + 1, month, user_id),
                )
            self._conn.commit()

    def refund_compression(self, user_id: int) -> None:
        """Devuelve la compresión reservada si el trabajo no llegó a enviarse."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                return
            plan = PLAN_FREE
            expires = row["plan_expires_at"] or 0
            if row["plan"] in PLAN_CATALOG and float(expires) > time.time():
                plan = row["plan"]
            if plan == PLAN_FREE:
                used = self._free_used(dict(row))
                if used > 0:
                    self._conn.execute(
                        "UPDATE users SET compressions_day = ? WHERE user_id = ?",
                        (used - 1, user_id),
                    )
            else:
                count = int(row["compressions_month"] or 0)
                if count > 0 and row["usage_month"] == self._month():
                    self._conn.execute(
                        "UPDATE users SET compressions_month = ? WHERE user_id = ?",
                        (count - 1, user_id),
                    )
            self._conn.commit()

    def set_plan(self, user_id: int, plan: str, days: int) -> dict:
        """Activa un plan durante N días (o lo retira con ``free``)."""
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            if row is None:
                raise ValueError("El usuario no existe")
            if plan == PLAN_FREE:
                expires = None
            else:
                base = max(now, float(row["plan_expires_at"] or 0))
                expires = base + max(1, int(days)) * 86400
            self._conn.execute(
                "UPDATE users SET plan = ?, plan_expires_at = ?, "
                "compressions_month = 0, usage_month = NULL WHERE user_id = ?",
                (plan, expires, user_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()
            return dict(row)

    # ── Compras ─────────────────────────────────────────────────────────────
    def create_payment(
        self,
        user_id: int,
        plan_id: str,
        amount_cents: int,
        payment_method: str,
        term_months: int = 1,
    ) -> dict:
        """Crea una compra o devuelve la pendiente equivalente."""
        term_months = max(int(term_months or 1), 1)
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM payments WHERE user_id = ? AND plan_id = ? "
                "AND COALESCE(term_months, 1) = ? AND status IN (?, ?) "
                "ORDER BY id DESC LIMIT 1",
                (user_id, plan_id, term_months, STATUS_AWAITING_PROOF, STATUS_PENDING),
            ).fetchone()
            if existing:
                return dict(existing)
            cursor = self._conn.execute(
                "INSERT INTO payments (user_id, plan_id, term_months, "
                "amount_cents, payment_method, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    user_id,
                    plan_id,
                    term_months,
                    amount_cents,
                    payment_method,
                    STATUS_AWAITING_PROOF,
                    time.time(),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            return dict(row)

    def get_payment(self, payment_id: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_user_payment(self, payment_id: int, user_id: int) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ? AND user_id = ?",
                (payment_id, user_id),
            ).fetchone()
            return dict(row) if row else None

    def payment_for_proof(self, user_id: int) -> Optional[dict]:
        """Compra abierta que debe recibir el comprobante del usuario."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE user_id = ? AND status IN (?, ?) "
                "ORDER BY CASE WHEN status = ? THEN 0 ELSE 1 END, "
                "CASE WHEN payment_method IS NULL OR payment_method = '' "
                "THEN 1 ELSE 0 END, id DESC LIMIT 1",
                (
                    user_id,
                    STATUS_AWAITING_PROOF,
                    STATUS_PENDING,
                    STATUS_AWAITING_PROOF,
                ),
            ).fetchone()
            return dict(row) if row else None

    def set_payment_method(
        self, payment_id: int, user_id: int, payment_method: str
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE payments SET payment_method = ? WHERE id = ? "
                "AND user_id = ? AND status = ?",
                (payment_method, payment_id, user_id, STATUS_AWAITING_PROOF),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def update_payment_amount(
        self, payment_id: int, user_id: int, amount_cents: int
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE payments SET amount_cents = ? WHERE id = ? "
                "AND user_id = ? AND status = ?",
                (
                    max(int(amount_cents), 0),
                    payment_id,
                    user_id,
                    STATUS_AWAITING_PROOF,
                ),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def save_payment_proof(
        self,
        payment_id: int,
        user_id: int,
        file_id: str,
        proof_type: str,
        caption: str = "",
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE payments SET proof_file_id = ?, proof_type = ?, "
                "proof_caption = ?, status = ? WHERE id = ? AND user_id = ? "
                "AND status = ?",
                (
                    file_id,
                    proof_type,
                    caption,
                    STATUS_PENDING,
                    payment_id,
                    user_id,
                    STATUS_AWAITING_PROOF,
                ),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def pending_payments(self) -> list[dict]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT p.*, u.first_name, u.username FROM payments p "
                "LEFT JOIN users u ON u.user_id = p.user_id "
                "WHERE p.status = ? ORDER BY p.created_at ASC",
                (STATUS_PENDING,),
            ).fetchall()
            return [dict(row) for row in rows]

    def expire_other_carts(self, user_id: int, keep_payment_id: int) -> int:
        """Deja al usuario con una sola compra abierta: la que está usando."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE payments SET status = ?, reviewed_at = ? "
                "WHERE user_id = ? AND status = ? AND id != ?",
                (
                    STATUS_EXPIRED,
                    time.time(),
                    user_id,
                    STATUS_AWAITING_PROOF,
                    keep_payment_id,
                ),
            )
            self._conn.commit()
            return cursor.rowcount

    def approve_payment(
        self,
        payment_id: int,
        reviewer_id: Optional[int],
        from_status=(STATUS_PENDING,),
        stars: Optional[int] = None,
        charge_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Aprueba y activa una compra en una sola transacción idempotente."""
        if isinstance(from_status, str):
            from_status = (from_status,)
        estados = tuple(from_status) or (STATUS_PENDING,)
        placeholders = ", ".join("?" for _ in estados)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            payment = self._conn.execute(
                f"SELECT * FROM payments WHERE id = ? AND status IN ({placeholders})",
                (payment_id, *estados),
            ).fetchone()
            if payment is None:
                self._conn.rollback()
                return None
            user = self._conn.execute(
                "SELECT * FROM users WHERE user_id = ?", (payment["user_id"],)
            ).fetchone()
            if user is None:
                self._conn.rollback()
                return None
            months = int(payment["term_months"] or 1)
            base = time.time()
            if user["plan_expires_at"] and user["plan_expires_at"] > base:
                base = user["plan_expires_at"]
            expires = base + term_days(months) * 86400
            plan = payment["plan_id"]
            if plan not in PLAN_CATALOG:
                plan = "premium"
            self._conn.execute(
                "UPDATE users SET plan = ?, plan_expires_at = ?, "
                "compressions_month = 0, usage_month = NULL WHERE user_id = ?",
                (plan, expires, payment["user_id"]),
            )
            now = time.time()
            self._conn.execute(
                "UPDATE payments SET status = ?, reviewed_at = ?, "
                "reviewer_id = ?, activated_at = ?, stars = COALESCE(?, stars), "
                f"charge_id = COALESCE(?, charge_id) WHERE id = ? "
                f"AND status IN ({placeholders})",
                (
                    STATUS_APPROVED,
                    now,
                    reviewer_id,
                    now,
                    stars,
                    charge_id,
                    payment_id,
                    *estados,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment_id,)
            ).fetchone()
            return dict(row)

    def reject_payment(
        self, payment_id: int, reviewer_id: int, reason: str = ""
    ) -> Optional[dict]:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE payments SET status = ?, reviewed_at = ?, "
                "reviewer_id = ?, reject_reason = ? WHERE id = ? AND status = ?",
                (
                    STATUS_REJECTED,
                    time.time(),
                    reviewer_id,
                    reason[:500],
                    payment_id,
                    STATUS_PENDING,
                ),
            )
            self._conn.commit()
            if cursor.rowcount != 1:
                return None
            row = self._conn.execute(
                "SELECT * FROM payments WHERE id = ?", (payment_id,)
            ).fetchone()
            return dict(row) if row else None
