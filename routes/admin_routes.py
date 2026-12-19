import logging
from datetime import datetime, timezone
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, EmailStr
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from database import get_db
from models import Event, Order, Payment, User
from schemas import (
    AdminEventApplicationReview,
    AdminEventAccountCreate,
    AdminEventPartnershipUpdate,
)
from auth import hash_password
from routes.auth_routes import get_current_user

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
)

logger = logging.getLogger(__name__)


# =========================================================
# ADMIN ACCESS
# =========================================================


def require_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Akses hanya tersedia untuk Super Admin.",
        )

    return current_user


def require_admin_or_event(
    current_user: User = Depends(get_current_user),
) -> User:
    if current_user.role == "admin":
        return current_user

    if current_user.role == "admin_event":
        if current_user.admin_event_status != "approved":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Akun Admin Event belum disetujui.",
            )

        return current_user

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Akses hanya tersedia untuk admin.",
    )


# =========================================================
# RESPONSE SCHEMAS
# =========================================================


class AdminOrderResponse(BaseModel):
    id: int
    user_id: int
    event_id: int
    event_title: str
    customer_name: str
    customer_email: str
    quantity: int
    total_price: Decimal
    status: str
    created_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminPaymentResponse(BaseModel):
    id: int
    order_id: int
    customer_name: str
    event_title: str
    amount: Decimal
    payment_method: str | None = None
    payment_status: str
    transaction_id: str | None = None
    paid_at: datetime | None = None

    model_config = ConfigDict(from_attributes=True)


class AdminEventApplicationResponse(BaseModel):
    id: int
    name: str
    email: EmailStr
    role: str
    admin_event_status: str
    admin_event_reviewed_by: int | None = None
    admin_event_reviewed_at: datetime | None = None
    admin_event_rejection_reason: str | None = None
    is_partner: bool = False
    partner_until: datetime | None = None
    has_active_partnership: bool = False
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


# =========================================================
# DATABASE HELPERS
# =========================================================


def count_rows(
    db: Session,
    model,
    *conditions,
) -> int:
    query = select(func.count()).select_from(model)

    if conditions:
        query = query.where(*conditions)

    return int(db.scalar(query) or 0)


def get_owned_event_ids_query(
    current_user: User,
):
    query = select(Event.id)

    if current_user.role == "admin_event":
        query = query.where(Event.created_by == current_user.id)

    return query


def get_order_scope_conditions(
    current_user: User,
):
    if current_user.role == "admin":
        return []

    return [Order.event_id.in_(get_owned_event_ids_query(current_user))]


def get_payment_scope_conditions(
    current_user: User,
):
    if current_user.role == "admin":
        return []

    return [
        Payment.order_id.in_(
            select(Order.id).where(
                Order.event_id.in_(get_owned_event_ids_query(current_user))
            )
        )
    ]


# =========================================================
# ADMIN EVENT APPLICATIONS
# GET /admin/admin-event-applications
# =========================================================


@router.get(
    "/admin-event-applications",
    response_model=list[AdminEventApplicationResponse],
)
def get_admin_event_applications(
    db: Session = Depends(get_db),
    _: User = Depends(require_admin),
):
    try:
        users = db.scalars(
            select(User)
            .where(User.admin_event_status.in_(["pending", "approved", "rejected"]))
            .order_by(User.created_at.desc())
        ).all()

        return users

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Gagal mengambil pengajuan Admin Event.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Daftar pengajuan Admin Event gagal dimuat.",
        )


# =========================================================
# REVIEW ADMIN EVENT APPLICATION
# POST /admin/admin-event-applications/{user_id}/review
# =========================================================


@router.post(
    "/admin-event-applications/{user_id}/review",
    response_model=AdminEventApplicationResponse,
)
def review_admin_event_application(
    user_id: int,
    data: AdminEventApplicationReview,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_admin),
):
    try:
        applicant = db.scalar(select(User).where(User.id == user_id).with_for_update())

        if applicant is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User tidak ditemukan.",
            )

        if applicant.admin_event_status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Pengajuan user ini tidak sedang menunggu persetujuan.",
            )

        if applicant.role != "user":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Hanya user biasa yang dapat disetujui menjadi Admin Event.",
            )

        if data.status not in ["approved", "rejected"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Status review tidak valid.",
            )

        applicant.admin_event_status = data.status
        applicant.admin_event_reviewed_by = current_admin.id
        applicant.admin_event_reviewed_at = datetime.now(timezone.utc)

        if data.status == "approved":
            applicant.role = "admin_event"
            applicant.admin_event_rejection_reason = None

        else:
            applicant.role = "user"

            rejection_reason = (
                data.rejection_reason.strip() if data.rejection_reason else ""
            )

            if not rejection_reason:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Alasan penolakan wajib diisi.",
                )

            applicant.admin_event_rejection_reason = rejection_reason

        db.commit()
        db.refresh(applicant)

        return applicant

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Gagal memproses pengajuan Admin Event.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Pengajuan Admin Event gagal diproses.",
        )


# =========================================================
# CREATE ADMIN EVENT ACCOUNT
# POST /admin/admin-event-accounts
# =========================================================


@router.post(
    "/admin-event-accounts",
    response_model=AdminEventApplicationResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_admin_event_account(
    data: AdminEventAccountCreate,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_admin),
):
    name = data.name.strip()
    email = str(data.email).strip().lower()

    if len(name) < 2:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Nama minimal 2 karakter.",
        )

    existing_user = db.scalar(select(User).where(User.email == email))

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email sudah terdaftar.",
        )

    admin_event = User(
        name=name,
        email=email,
        password_hash=hash_password(data.password),
        role="admin_event",
        admin_event_status="approved",
        admin_event_reviewed_by=current_admin.id,
        admin_event_reviewed_at=datetime.now(timezone.utc),
        admin_event_rejection_reason=None,
    )

    try:
        db.add(admin_event)
        db.commit()
        db.refresh(admin_event)

        return admin_event

    except IntegrityError:
        db.rollback()

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email sudah digunakan oleh akun lain.",
        )

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Gagal membuat akun Admin Event.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Akun Admin Event gagal dibuat.",
        )


# =========================================================
# UPDATE PARTNERSHIP STATUS (2.5% CUSTOM FEE)
# PATCH /admin/admin-events/{user_id}/partnership
# =========================================================


@router.patch(
    "/admin-events/{user_id}/partnership",
    response_model=AdminEventApplicationResponse,
)
def update_admin_event_partnership(
    user_id: int,
    data: AdminEventPartnershipUpdate,
    db: Session = Depends(get_db),
    current_admin: User = Depends(require_admin),
):
    """
    Mengaktifkan atau menonaktifkan paket kemitraan (tarif khusus 2.5%)
    untuk akun Admin Event yang sudah disetujui.
    """
    try:
        target_user = db.scalar(
            select(User).where(User.id == user_id).with_for_update()
        )

        if target_user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Akun Admin Event tidak ditemukan.",
            )

        if (
            target_user.role != "admin_event"
            or target_user.admin_event_status != "approved"
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Paket kemitraan hanya berlaku untuk Admin Event yang sudah disetujui.",
            )

        target_user.is_partner = data.is_partner

        if data.is_partner:
            if data.partner_until is not None:
                until = (
                    data.partner_until.replace(tzinfo=timezone.utc)
                    if data.partner_until.tzinfo is None
                    else data.partner_until
                )
                target_user.partner_until = until
            else:
                target_user.partner_until = None
        else:
            target_user.partner_until = None

        db.commit()
        db.refresh(target_user)

        logger.info(
            "Status kemitraan diperbarui: user_id=%s, is_partner=%s, partner_until=%s, by_admin=%s",
            target_user.id,
            target_user.is_partner,
            target_user.partner_until,
            current_admin.id,
        )

        return target_user

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError:
        db.rollback()

        logger.exception(
            "Gagal memperbarui kemitraan Admin Event: user_id=%s",
            user_id,
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Status kemitraan gagal diperbarui.",
        )


# =========================================================
# ADMIN DASHBOARD
# GET /admin/dashboard
# =========================================================


@router.get("/dashboard")
def get_admin_dashboard(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_event),
):
    try:
        is_super_admin = current_user.role == "admin"

        event_conditions = [
            Event.is_deleted.is_(False),
        ]

        if not is_super_admin:
            event_conditions.append(Event.created_by == current_user.id)

        total_events = count_rows(
            db,
            Event,
            *event_conditions,
        )

        total_users = (
            count_rows(
                db,
                User,
                User.role == "user",
            )
            if is_super_admin
            else 0
        )

        order_conditions = get_order_scope_conditions(current_user)

        total_orders = count_rows(
            db,
            Order,
            *order_conditions,
        )

        pending_orders = count_rows(
            db,
            Order,
            *order_conditions,
            Order.status == "pending",
        )

        paid_orders = count_rows(
            db,
            Order,
            *order_conditions,
            Order.status == "paid",
        )

        payment_conditions = get_payment_scope_conditions(current_user)

        total_payments = count_rows(
            db,
            Payment,
            *payment_conditions,
        )

        pending_payments = count_rows(
            db,
            Payment,
            *payment_conditions,
            Payment.status == "pending",
        )

        successful_payments = count_rows(
            db,
            Payment,
            *payment_conditions,
            Payment.status == "success",
        )

        tickets_sold = (
            db.scalar(
                select(
                    func.coalesce(
                        func.sum(Order.quantity),
                        0,
                    )
                ).where(
                    *order_conditions,
                    Order.status == "paid",
                )
            )
            or 0
        )

        revenue = db.scalar(
            select(
                func.coalesce(
                    func.sum(Payment.amount),
                    Decimal("0"),
                )
            )
            .join(
                Order,
                Payment.order_id == Order.id,
            )
            .where(
                *order_conditions,
                Payment.status == "success",
                Order.status == "paid",
            )
        ) or Decimal("0")

        response = {
            "total_events": total_events,
            "total_users": total_users,
            "total_orders": total_orders,
            "pending_orders": pending_orders,
            "paid_orders": paid_orders,
            "total_payments": total_payments,
            "pending_payments": pending_payments,
            "successful_payments": successful_payments,
            "tickets_sold": int(tickets_sold),
            "revenue": revenue,
        }

        if is_super_admin:
            response["pending_admin_event_applications"] = count_rows(
                db,
                User,
                User.admin_event_status == "pending",
            )
        else:
            response["is_partner"] = current_user.is_partner
            response["partner_until"] = current_user.partner_until
            response["has_active_partnership"] = current_user.has_active_partnership
            response["active_fee_rate"] = (
                Decimal("0.0250")
                if current_user.has_active_partnership
                else Decimal("0.0500")
            )

        return response

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat mengambil dashboard admin.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Dashboard admin gagal dimuat.",
        )


# =========================================================
# GET ALL ORDERS
# GET /admin/orders
# =========================================================


@router.get(
    "/orders",
    response_model=list[AdminOrderResponse],
)
def get_all_orders(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_event),
):
    try:
        query = (
            select(Order)
            .join(
                Event,
                Order.event_id == Event.id,
            )
            .options(
                joinedload(Order.event),
                joinedload(Order.user),
            )
        )

        if current_user.role == "admin_event":
            query = query.where(Event.created_by == current_user.id)

        orders = db.scalars(query.order_by(Order.created_at.desc())).all()

        return [
            {
                "id": order.id,
                "user_id": order.user_id,
                "event_id": order.event_id,
                "event_title": (order.event.title if order.event is not None else ""),
                "customer_name": (order.user.name if order.user is not None else ""),
                "customer_email": (order.user.email if order.user is not None else ""),
                "quantity": order.quantity,
                "total_price": order.total_price,
                "status": order.status,
                "created_at": order.created_at,
            }
            for order in orders
        ]

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat mengambil pesanan.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Daftar pesanan gagal dimuat.",
        )


# =========================================================
# GET ALL PAYMENTS
# GET /admin/payments
# =========================================================


@router.get(
    "/payments",
    response_model=list[AdminPaymentResponse],
)
def get_all_payments(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_event),
):
    try:
        query = (
            select(Payment)
            .join(
                Order,
                Payment.order_id == Order.id,
            )
            .join(
                Event,
                Order.event_id == Event.id,
            )
            .options(
                joinedload(Payment.order).joinedload(Order.user),
                joinedload(Payment.order).joinedload(Order.event),
            )
        )

        if current_user.role == "admin_event":
            query = query.where(Event.created_by == current_user.id)

        payments = db.scalars(query.order_by(Payment.created_at.desc())).all()

        return [
            {
                "id": payment.id,
                "order_id": payment.order_id,
                "customer_name": (
                    payment.order.user.name
                    if payment.order and payment.order.user
                    else ""
                ),
                "event_title": (
                    payment.order.event.title
                    if payment.order and payment.order.event
                    else ""
                ),
                "amount": payment.amount,
                "payment_method": payment.method,
                "payment_status": payment.status,
                "transaction_id": payment.transaction_id,
                "paid_at": payment.paid_at,
            }
            for payment in payments
        ]

    except SQLAlchemyError:
        db.rollback()

        logger.exception("Database error saat mengambil pembayaran.")

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Daftar pembayaran gagal dimuat.",
        )


# =========================================================
# GET EVENT REPORTS
# GET /admin/reports/events
# =========================================================


@router.get("/reports/events")
def get_admin_event_reports(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_event),
):
    try:
        end_column = func.coalesce(Event.end_date, Event.event_date)

        event_query = (
            select(
                Event,
                User.name.label("creator_name"),
                User.role.label("creator_role"),
            )
            .outerjoin(User, Event.created_by == User.id)
            .where(Event.approval_status == "approved")
        )

        if current_user.role == "admin_event":
            event_query = event_query.where(Event.created_by == current_user.id)

        event_rows = db.execute(event_query.order_by(end_column.desc())).all()

        if not event_rows:
            return {
                "total_events": 0,
                "total_paid_orders": 0,
                "total_tickets_sold": 0,
                "total_sales": Decimal("0"),
                "total_platform_fee": Decimal("0"),
                "total_net_income": Decimal("0"),
                "reports": [],
            }

        event_ids = [row.Event.id for row in event_rows]

        sales_rows = db.execute(
            select(
                Order.event_id.label("event_id"),
                func.count(Order.id).label("paid_order_count"),
                func.coalesce(func.sum(Order.quantity), 0).label("tickets_sold"),
                func.coalesce(func.sum(Order.total_price), Decimal("0")).label(
                    "total_sales"
                ),
            )
            .where(
                Order.event_id.in_(event_ids),
                Order.status == "paid",
            )
            .group_by(Order.event_id)
        ).all()

        sales_by_event = {row.event_id: row for row in sales_rows}

        reports = []

        total_paid_orders = 0
        total_tickets_sold = 0
        total_sales_all = Decimal("0")
        total_fee_all = Decimal("0")
        total_net_all = Decimal("0")

        for row in event_rows:
            event = row.Event
            agg = sales_by_event.get(event.id)

            paid_orders = int(agg.paid_order_count) if agg else 0
            tickets_sold = int(agg.tickets_sold) if agg else 0
            total_sales = Decimal(str(agg.total_sales)) if agg else Decimal("0")

            event_fee_rate = (
                Decimal(str(event.applied_fee_rate))
                if event.applied_fee_rate is not None
                else Decimal("0.0500")
            )

            platform_fee = (total_sales * event_fee_rate).quantize(Decimal("0.01"))
            net_income = total_sales - platform_fee

            total_paid_orders += paid_orders
            total_tickets_sold += tickets_sold
            total_sales_all += total_sales
            total_fee_all += platform_fee
            total_net_all += net_income

            reports.append(
                {
                    "event_id": event.id,
                    "event_name": event.title,
                    "creator_id": event.created_by,
                    "creator_name": row.creator_name or "Super Admin",
                    "creator_role": row.creator_role or "admin",
                    "end_date": event.end_date or event.event_date,
                    "paid_order_count": paid_orders,
                    "tickets_sold": tickets_sold,
                    "total_sales": total_sales,
                    "applied_fee_rate": event_fee_rate,
                    "platform_fee": platform_fee,
                    "net_income": net_income,
                }
            )

        return {
            "total_events": len(event_rows),
            "total_paid_orders": total_paid_orders,
            "total_tickets_sold": total_tickets_sold,
            "total_sales": total_sales_all,
            "total_platform_fee": total_fee_all,
            "total_net_income": total_net_all,
            "reports": reports,
        }

    except SQLAlchemyError:
        db.rollback()
        logger.exception("Database error saat memuat laporan event.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Laporan penjualan event gagal dimuat.",
        )