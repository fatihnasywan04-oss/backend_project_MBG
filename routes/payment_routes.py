import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from database import get_db
from models import Event, Order, Payment, User
from order_stock import restore_order_stock
from routes.auth_routes import get_current_user

router = APIRouter(
    prefix="/payments",
    tags=["Payments"],
)

logger = logging.getLogger(__name__)

EXPIRATION_SECONDS = 60


# ============================================================
# SCHEMAS
# ============================================================


class PaymentCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: int = Field(gt=0)

    payment_method: Literal[
        "transfer_bank",
        "e_wallet",
        "qris",
    ]

    payment_provider: str = Field(
        min_length=1,
        max_length=100,
    )

    @field_validator("payment_method", mode="before")
    @classmethod
    def normalize_payment_method(cls, value):
        if value is None:
            return value

        normalized = str(value).strip().lower()

        aliases = {
            "bank_transfer": "transfer_bank",
            "transfer": "transfer_bank",
            "ewallet": "e_wallet",
            "e-wallet": "e_wallet",
        }

        return aliases.get(normalized, normalized)

    @field_validator("payment_provider")
    @classmethod
    def normalize_payment_provider(cls, value):
        value = value.strip()

        if not value:
            raise ValueError("Payment provider tidak boleh kosong.")

        return value


class PaymentResponse(BaseModel):
    id: int
    order_id: int
    payment_method: str | None = None
    payment_provider: str | None = None
    amount: Decimal
    payment_status: str
    transaction_id: str | None = None
    created_at: datetime | None = None
    paid_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


# ============================================================
# AUTHORIZATION
# ============================================================


def require_user(current_user: User) -> None:
    if current_user.role != "user":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=("Fitur pembayaran hanya tersedia " "untuk akun pengguna."),
        )


def require_transaction_admin(current_user: User) -> None:
    if current_user.role == "admin":
        return

    if (
        current_user.role == "admin_event"
        and current_user.admin_event_status == "approved"
    ):
        return

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Anda tidak memiliki akses untuk melihat data pembayaran.",
    )


# ============================================================
# TIME HELPERS
# ============================================================


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(
    value: datetime | None,
) -> datetime | None:
    if value is None:
        return None

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)

    return value.astimezone(timezone.utc)


def order_deadline(
    order: Order,
) -> datetime | None:
    expires_at = getattr(
        order,
        "expires_at",
        None,
    )

    if expires_at is not None:
        return as_utc(expires_at)

    created_at = as_utc(
        getattr(
            order,
            "created_at",
            None,
        )
    )

    if created_at is None:
        return None

    return created_at + timedelta(seconds=EXPIRATION_SECONDS)


def order_is_expired(order: Order) -> bool:
    deadline = order_deadline(order)

    return deadline is not None and utc_now() >= deadline


# ============================================================
# RESPONSE HELPER
# ============================================================


def payment_to_response(
    payment: Payment,
) -> dict:
    return {
        "id": payment.id,
        "order_id": payment.order_id,
        "payment_method": payment.method,
        "payment_provider": payment.payment_provider,
        "amount": payment.amount,
        "payment_status": payment.status,
        "transaction_id": payment.transaction_id,
        "created_at": payment.created_at,
        "paid_at": payment.paid_at,
    }


# ============================================================
# EXPIRE ORDER
# ============================================================


def fail_expired_order(
    db: Session,
    order: Order,
) -> bool:
    """
    Membatalkan order pending yang sudah kedaluwarsa.

    Stok dikembalikan hanya jika stock_reserved=True.
    Semua perubahan dilakukan dalam transaksi pemanggil.
    Fungsi ini tidak melakukan commit.
    """

    if order.status != "pending":
        return False

    if not order_is_expired(order):
        return False

    if order.stock_reserved:
        restore_order_stock(db, order)
        order.stock_reserved = False

    order.status = "cancelled"

    payments = db.scalars(
        select(Payment)
        .where(
            Payment.order_id == order.id,
            Payment.status == "pending",
        )
        .with_for_update()
    ).all()

    for payment in payments:
        payment.status = "failed"

    return True


# ============================================================
# DATABASE HELPERS
# ============================================================


def get_order_for_update(
    db: Session,
    order_id: int,
) -> Order | None:
    return db.scalar(
        select(Order)
        .where(
            Order.id == order_id,
        )
        .with_for_update()
    )


def get_payment_for_update(
    db: Session,
    payment_id: int,
) -> Payment | None:
    return db.scalar(
        select(Payment)
        .where(
            Payment.id == payment_id,
        )
        .with_for_update()
    )


# ============================================================
# CREATE PAYMENT
# POST /payments/
# ============================================================


@router.post(
    "/",
    response_model=PaymentResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_payment(
    payload: PaymentCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_user(current_user)

    try:
        # Kunci order terlebih dahulu agar pembuatan
        # pembayaran tidak bertabrakan dengan pembatalan
        # atau konfirmasi pembayaran.
        order = get_order_for_update(
            db,
            payload.order_id,
        )

        if order is None or order.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Pesanan tidak ditemukan.",
            )

        if order.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Pesanan tidak dapat dibayar. " f"Status pesanan: {order.status}."
                ),
            )

        # Periksa masa berlaku order.
        if order_is_expired(order):
            fail_expired_order(
                db,
                order,
            )

            db.commit()

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Waktu pembayaran habis. "
                    "Pesanan dibatalkan. "
                    "Silakan pesan tiket kembali."
                ),
            )

        if not order.stock_reserved:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=("Stok tiket untuk pesanan ini " "tidak sedang direservasi."),
            )

        # Cegah nominal pembayaran yang tidak sesuai
        # dengan total harga pesanan.
        order_amount = Decimal(str(order.total_price))

        if not order_amount.is_finite() or order_amount < 0:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Total harga pesanan tidak valid.",
            )

        # Cari pembayaran pending yang sudah ada.
        existing_payment = db.scalar(
            select(Payment)
            .where(
                Payment.order_id == order.id,
                Payment.status == "pending",
            )
            .with_for_update()
        )

        if existing_payment is not None:
            existing_payment.method = payload.payment_method

            existing_payment.payment_provider = payload.payment_provider

            existing_payment.amount = order_amount

            db.commit()
            db.refresh(existing_payment)

            return payment_to_response(existing_payment)

        payment = Payment(
            order_id=order.id,
            method=payload.payment_method,
            payment_provider=payload.payment_provider,
            amount=order_amount,
            status="pending",
        )

        db.add(payment)
        db.commit()
        db.refresh(payment)

        return payment_to_response(payment)

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat membuat pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Gagal membuat pembayaran.",
        )

    except Exception:
        db.rollback()

        logger.exception("Kesalahan saat membuat pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Terjadi kesalahan saat membuat pembayaran.",
        )


# ============================================================
# CONFIRM PAYMENT
# POST /payments/{payment_id}/confirm
# ============================================================


@router.post("/{payment_id}/confirm")
def confirm_payment(
    payment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Konfirmasi pembayaran simulasi.

    Endpoint ini bukan verifikasi pembayaran dari
    payment gateway sungguhan.
    """

    require_user(current_user)

    try:
        # Ambil informasi awal untuk mengetahui order_id.
        # Penguncian dilakukan setelah order ditemukan.
        initial_payment = db.get(
            Payment,
            payment_id,
        )

        if initial_payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Pembayaran tidak ditemukan.",
            )

        # Kunci order terlebih dahulu.
        order = get_order_for_update(
            db,
            initial_payment.order_id,
        )

        if order is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Pesanan tidak ditemukan.",
            )

        if order.user_id != current_user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=("Anda tidak memiliki akses " "ke pembayaran ini."),
            )

        # Setelah order terkunci, kunci payment.
        payment = get_payment_for_update(
            db,
            payment_id,
        )

        if payment is None or payment.order_id != order.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=("Pembayaran tidak ditemukan " "untuk pesanan ini."),
            )

        # Idempotensi: konfirmasi ulang tidak mengubah data.
        if payment.status == "success" and order.status == "paid":
            return {
                "message": "Pembayaran sudah berhasil.",
                "payment_id": payment.id,
                "payment_status": payment.status,
                "order_id": order.id,
                "order_status": order.status,
            }

        if payment.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Pembayaran tidak dapat dikonfirmasi. "
                    f"Status pembayaran: {payment.status}."
                ),
            )

        if order.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Pesanan tidak dapat dibayar. " f"Status pesanan: {order.status}."
                ),
            )

        # Periksa kedaluwarsa sebelum mengonfirmasi pembayaran.
        if order_is_expired(order):
            fail_expired_order(
                db,
                order,
            )

            db.commit()

            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=("Waktu pembayaran habis. " "Pesanan telah dibatalkan."),
            )

        if not order.stock_reserved:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Stok tiket untuk pesanan ini "
                    "tidak sedang direservasi. "
                    "Pembayaran tidak dapat dikonfirmasi."
                ),
            )

        # Pastikan nominal pembayaran sesuai dengan order.
        expected_amount = Decimal(str(order.total_price))
        payment_amount = Decimal(str(payment.amount))

        if (
            not expected_amount.is_finite()
            or not payment_amount.is_finite()
            or payment_amount != expected_amount
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Nominal pembayaran tidak sesuai " "dengan total harga pesanan."
                ),
            )

        # Pembayaran simulasi berhasil.
        payment.status = "success"
        payment.paid_at = utc_now()

        order.status = "paid"

        # Stok sudah dikurangi ketika order dibuat.
        # Jangan mengurangi stok untuk kedua kalinya.
        # Reservasi sementara berubah menjadi tiket terjual.
        order.stock_reserved = False

        db.commit()

        db.refresh(payment)
        db.refresh(order)

        return {
            "message": "Pembayaran berhasil dikonfirmasi.",
            "payment_id": payment.id,
            "payment_status": payment.status,
            "order_id": order.id,
            "order_status": order.status,
        }

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat mengonfirmasi pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Gagal mengonfirmasi pembayaran.",
        )

    except Exception:
        db.rollback()

        logger.exception("Kesalahan saat mengonfirmasi pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Terjadi kesalahan saat mengonfirmasi pembayaran.",
        )


# ============================================================
# GET MY PAYMENTS
# GET /payments/my
# ============================================================


@router.get(
    "/my",
    response_model=list[PaymentResponse],
)
def get_my_payments(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_user(current_user)

    try:
        payments = db.scalars(
            select(Payment)
            .join(
                Order,
                Payment.order_id == Order.id,
            )
            .where(
                Order.user_id == current_user.id,
            )
            .order_by(Payment.id.desc())
        ).all()

        return [payment_to_response(payment) for payment in payments]

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat mengambil daftar pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Daftar pembayaran gagal dimuat.",
        )

    except Exception:
        db.rollback()

        logger.exception("Kesalahan saat mengambil daftar pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Terjadi kesalahan saat memuat daftar pembayaran.",
        )


@router.get(
    "/admin/all",
    response_model=list[PaymentResponse],
)
def get_all_payments_admin(
    event_id: int | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    require_transaction_admin(current_user)

    try:
        query = (
            select(Payment)
            .join(Order, Payment.order_id == Order.id)
            .join(Event, Order.event_id == Event.id)
        )

        if current_user.role == "admin_event":
            query = query.where(Event.created_by == current_user.id)

        if event_id is not None:
            query = query.where(Order.event_id == event_id)

        payments = db.scalars(query.order_by(Payment.id.desc())).all()

        return [payment_to_response(payment) for payment in payments]

    except HTTPException:
        raise

    except SQLAlchemyError:
        db.rollback()
        logger.exception("Database error saat mengambil data pembayaran admin.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Data pembayaran gagal dimuat.",
        )


@router.get(
    "/{payment_id}",
    response_model=PaymentResponse,
)
def get_payment_detail(
    payment_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        query = (
            select(Payment)
            .join(Order, Payment.order_id == Order.id)
            .join(Event, Order.event_id == Event.id)
            .where(Payment.id == payment_id)
        )

        if current_user.role == "user":
            query = query.where(Order.user_id == current_user.id)

        elif current_user.role == "admin_event":
            require_transaction_admin(current_user)
            query = query.where(Event.created_by == current_user.id)

        elif current_user.role != "admin":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Anda tidak memiliki akses ke detail pembayaran.",
            )

        payment = db.scalar(query)

        if payment is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Pembayaran tidak ditemukan atau Anda tidak memiliki akses.",
            )

        return payment_to_response(payment)

    except HTTPException:
        raise

    except SQLAlchemyError:
        db.rollback()
        logger.exception("Database error saat mengambil detail pembayaran.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Detail pembayaran gagal dimuat.",
        )
