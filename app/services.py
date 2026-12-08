from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Callable
from zoneinfo import ZoneInfo

from app.db import Database


UTC = timezone.utc
STATUS_LABELS = {
    "pending": "待审核",
    "borrowed": "在借",
    "returned": "已归还",
    "rejected": "已驳回",
    "overdue": "已逾期",
    "late_returned": "逾期归还",
}


class LoanError(Exception):
    """应用内可安全展示给用户的业务错误。"""


class ValidationError(LoanError):
    pass


class NotFoundError(LoanError):
    pass


class StockUnavailableError(LoanError):
    pass


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_utc_text(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("时间必须包含时区")
    return value.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def from_utc_text(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def parse_user_datetime(value: str, default_timezone: ZoneInfo) -> datetime:
    raw = (value or "").strip()
    if not raw:
        raise ValidationError("请填写预计归还时间")
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValidationError("预计归还时间格式不正确") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_timezone)
    return parsed.astimezone(UTC)


def parse_money_to_cents(value: str | int | Decimal) -> int:
    try:
        amount = Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError("押金必须是有效金额") from exc
    if not amount.is_finite() or amount < 0:
        raise ValidationError("押金不能小于 0")
    cents = int((amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if cents > 100_000_000:
        raise ValidationError("押金金额过大")
    return cents


def normalize_phone(value: str) -> str:
    phone = re.sub(r"[\s\-()]", "", (value or "").strip())
    if not re.fullmatch(r"\+?\d{5,20}", phone):
        raise ValidationError("联系电话应为 5 到 20 位数字，可带国际区号")
    return phone


class LoanService:
    def __init__(
        self,
        db: Database,
        *,
        timezone_name: str = "Asia/Shanghai",
        clock: Callable[[], datetime] = utc_now,
    ):
        self.db = db
        self.timezone = ZoneInfo(timezone_name)
        self.clock = clock

    def create_item(
        self,
        *,
        name: str,
        quantity: int,
        deposit: str | int | Decimal,
        requires_review: bool,
    ) -> int:
        clean_name = " ".join((name or "").split())
        if not clean_name:
            raise ValidationError("请填写物品名称")
        if len(clean_name) > 80:
            raise ValidationError("物品名称不能超过 80 个字符")
        if quantity < 0:
            raise ValidationError("物品数量不能小于 0")
        if quantity > 10_000:
            raise ValidationError("物品数量过大")
        now_text = to_utc_text(self.clock())
        with self.db.write() as connection:
            cursor = connection.execute(
                """
                INSERT INTO items
                    (name, quantity, deposit_cents, requires_review, active,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    clean_name,
                    quantity,
                    parse_money_to_cents(deposit),
                    1 if requires_review else 0,
                    now_text,
                    now_text,
                ),
            )
            return int(cursor.lastrowid)

    def set_item_active(self, item_id: int, active: bool) -> None:
        with self.db.write() as connection:
            cursor = connection.execute(
                "UPDATE items SET active = ?, updated_at = ? WHERE id = ?",
                (1 if active else 0, to_utc_text(self.clock()), item_id),
            )
            if cursor.rowcount == 0:
                raise NotFoundError("物品不存在")

    def borrow(
        self,
        *,
        item_id: int,
        requester_name: str,
        requester_phone: str,
        quantity: int,
        expected_return_at: str,
    ) -> int:
        clean_name = " ".join((requester_name or "").split())
        if not clean_name:
            raise ValidationError("请填写姓名")
        if len(clean_name) > 40:
            raise ValidationError("姓名不能超过 40 个字符")
        phone = normalize_phone(requester_phone)
        if quantity < 1:
            raise ValidationError("借用数量必须大于 0")
        if quantity > 100:
            raise ValidationError("单次借用数量过大")

        now = self.clock().astimezone(UTC)
        expected_return = parse_user_datetime(expected_return_at, self.timezone)
        if expected_return <= now:
            raise ValidationError("预计归还时间必须晚于当前时间")

        with self.db.write() as connection:
            item = connection.execute(
                "SELECT * FROM items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if item is None:
                raise NotFoundError("物品不存在")
            if not item["active"]:
                raise ValidationError("该物品已停用，暂不能借用")

            reserved = connection.execute(
                """
                SELECT COALESCE(SUM(quantity), 0) AS reserved
                FROM loans
                WHERE item_id = ? AND status IN ('pending', 'borrowed')
                """,
                (item_id,),
            ).fetchone()["reserved"]
            available = int(item["quantity"]) - int(reserved)
            if quantity > available:
                raise StockUnavailableError(
                    f"可借数量不足，当前最多还能借 {max(available, 0)} 件"
                )

            now_text = to_utc_text(now)
            direct_borrow = not bool(item["requires_review"])
            status = "borrowed" if direct_borrow else "pending"
            cursor = connection.execute(
                """
                INSERT INTO loans
                    (item_id, requester_name, requester_phone, quantity,
                     deposit_cents, expected_return_at, status, requested_at,
                     reviewed_at, borrowed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    clean_name,
                    phone,
                    quantity,
                    int(item["deposit_cents"]) * quantity,
                    to_utc_text(expected_return),
                    status,
                    now_text,
                    now_text if direct_borrow else None,
                    now_text if direct_borrow else None,
                ),
            )
            return int(cursor.lastrowid)

    def approve(self, loan_id: int) -> None:
        now = self.clock().astimezone(UTC)
        with self.db.write() as connection:
            loan = connection.execute(
                "SELECT * FROM loans WHERE id = ?",
                (loan_id,),
            ).fetchone()
            if loan is None:
                raise NotFoundError("借用记录不存在")
            if loan["status"] != "pending":
                raise ValidationError("只有待审核记录可以审核通过")
            if from_utc_text(loan["expected_return_at"]) <= now:
                raise ValidationError("预计归还时间已过，不能审核通过，请驳回申请")
            now_text = to_utc_text(now)
            connection.execute(
                """
                UPDATE loans
                SET status = 'borrowed', reviewed_at = ?, borrowed_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (now_text, now_text, loan_id),
            )

    def reject(self, loan_id: int, reason: str = "") -> None:
        clean_reason = " ".join((reason or "").split())[:200]
        with self.db.write() as connection:
            loan = connection.execute(
                "SELECT status FROM loans WHERE id = ?",
                (loan_id,),
            ).fetchone()
            if loan is None:
                raise NotFoundError("借用记录不存在")
            if loan["status"] != "pending":
                raise ValidationError("只有待审核记录可以驳回")
            connection.execute(
                """
                UPDATE loans
                SET status = 'rejected', reviewed_at = ?, rejection_reason = ?
                WHERE id = ? AND status = 'pending'
                """,
                (to_utc_text(self.clock()), clean_reason, loan_id),
            )

    def return_loan(self, loan_id: int) -> None:
        with self.db.write() as connection:
            loan = connection.execute(
                "SELECT status FROM loans WHERE id = ?",
                (loan_id,),
            ).fetchone()
            if loan is None:
                raise NotFoundError("借用记录不存在")
            if loan["status"] != "borrowed":
                raise ValidationError("只有在借记录可以归还")
            connection.execute(
                """
                UPDATE loans
                SET status = 'returned', returned_at = ?
                WHERE id = ? AND status = 'borrowed'
                """,
                (to_utc_text(self.clock()), loan_id),
            )

    def get_item(self, item_id: int) -> dict | None:
        with self.db.read() as connection:
            row = connection.execute(
                self._item_select() + " WHERE i.id = ?",
                (item_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_public_items(self, query: str = "") -> list[dict]:
        like = f"%{query.strip()}%"
        with self.db.read() as connection:
            rows = connection.execute(
                self._item_select()
                + """
                WHERE i.active = 1 AND (? = '' OR i.name LIKE ?)
                ORDER BY i.created_at DESC, i.id DESC
                """,
                (query.strip(), like),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_admin_items(self) -> list[dict]:
        with self.db.read() as connection:
            rows = connection.execute(
                self._item_select()
                + " ORDER BY i.active DESC, i.created_at DESC, i.id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def dashboard_stats(self) -> dict:
        now_text = to_utc_text(self.clock())
        with self.db.read() as connection:
            stats = connection.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM items WHERE active = 1) AS active_items,
                    (SELECT COALESCE(SUM(quantity), 0) FROM loans
                     WHERE status = 'borrowed') AS borrowed_units,
                    (SELECT COALESCE(SUM(quantity), 0) FROM loans
                     WHERE status = 'borrowed'
                       AND expected_return_at <= ?) AS overdue_units,
                    (SELECT COALESCE(SUM(quantity), 0) FROM loans
                     WHERE status = 'pending') AS pending_units,
                    (SELECT COUNT(*) FROM loans WHERE status = 'pending')
                        AS pending_requests
                """,
                (now_text,),
            ).fetchone()
        return dict(stats)

    def get_loan(self, loan_id: int) -> dict | None:
        with self.db.read() as connection:
            row = connection.execute(
                self._loan_select() + " WHERE l.id = ?",
                (loan_id,),
            ).fetchone()
        if row is None:
            return None
        loan = dict(row)
        self._annotate_loan(loan)
        return loan

    def find_loans_by_phone(self, phone: str) -> list[dict]:
        clean_phone = normalize_phone(phone)
        with self.db.read() as connection:
            rows = connection.execute(
                self._loan_select()
                + """
                WHERE l.requester_phone = ?
                ORDER BY l.requested_at DESC, l.id DESC
                LIMIT 100
                """,
                (clean_phone,),
            ).fetchall()
        loans = [dict(row) for row in rows]
        for loan in loans:
            self._annotate_loan(loan)
        return loans

    def list_loans(
        self,
        *,
        query: str = "",
        status: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> dict:
        clean_query = query.strip()
        like = f"%{clean_query}%"
        where_parts = ["(? = '' OR i.name LIKE ? OR l.requester_name LIKE ? OR l.requester_phone LIKE ?)"]
        params: list[object] = [clean_query, like, like, like]

        now_text = to_utc_text(self.clock())
        if status == "overdue":
            where_parts.append("l.status = 'borrowed' AND l.expected_return_at <= ?")
            params.append(now_text)
        elif status == "late_returned":
            where_parts.append(
                "l.status = 'returned' AND l.returned_at > l.expected_return_at"
            )
        elif status in {"pending", "borrowed", "returned", "rejected"}:
            where_parts.append("l.status = ?")
            params.append(status)

        where = " WHERE " + " AND ".join(where_parts)
        with self.db.read() as connection:
            total = int(
                connection.execute(
                    "SELECT COUNT(*) AS total FROM loans l JOIN items i "
                    "ON i.id = l.item_id" + where,
                    params,
                ).fetchone()["total"]
            )
            total_pages = max(1, (total + page_size - 1) // page_size)
            safe_page = min(max(page, 1), total_pages)
            rows = connection.execute(
                self._loan_select()
                + where
                + " ORDER BY l.requested_at DESC, l.id DESC LIMIT ? OFFSET ?",
                [*params, page_size, (safe_page - 1) * page_size],
            ).fetchall()

        loans = [dict(row) for row in rows]
        for loan in loans:
            self._annotate_loan(loan)
        return {
            "loans": loans,
            "total": total,
            "page": safe_page,
            "page_size": page_size,
            "total_pages": total_pages,
        }

    def export_loans(self, *, query: str = "", status: str = "") -> list[dict]:
        result = self.list_loans(
            query=query,
            status=status,
            page=1,
            page_size=100_000,
        )
        return result["loans"]

    def _annotate_loan(self, loan: dict) -> None:
        now = self.clock().astimezone(UTC)
        expected_return = from_utc_text(loan["expected_return_at"])
        is_overdue = loan["status"] == "borrowed" and expected_return <= now
        was_overdue = (
            loan["status"] == "returned"
            and loan["returned_at"] is not None
            and from_utc_text(loan["returned_at"]) > expected_return
        )
        loan["is_overdue"] = is_overdue
        loan["was_overdue"] = was_overdue
        if is_overdue:
            loan["display_status"] = "overdue"
        elif was_overdue:
            loan["display_status"] = "late_returned"
        else:
            loan["display_status"] = loan["status"]
        loan["display_status_label"] = STATUS_LABELS.get(
            loan["display_status"], loan["display_status"]
        )

    @staticmethod
    def _item_select() -> str:
        return """
            SELECT i.*,
                   i.quantity - COALESCE((
                       SELECT SUM(l.quantity) FROM loans l
                       WHERE l.item_id = i.id
                         AND l.status IN ('pending', 'borrowed')
                   ), 0) AS available_quantity,
                   (SELECT COUNT(*) FROM loans l
                    WHERE l.item_id = i.id) AS history_count
            FROM items i
        """

    @staticmethod
    def _loan_select() -> str:
        return """
            SELECT l.*, i.name AS item_name, i.active AS item_active
            FROM loans l
            JOIN items i ON i.id = l.item_id
        """

