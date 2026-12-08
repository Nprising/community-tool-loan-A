from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.db import Database
from app.main import create_app
from app.services import LoanService, StockUnavailableError, ValidationError


NOW = datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def service(tmp_path):
    database = Database(tmp_path / "tools.db")
    database.initialize()
    return LoanService(database, clock=lambda: NOW)


def make_item(service: LoanService, *, quantity=3, review=True) -> int:
    return service.create_item(
        name="冲击电钻",
        quantity=quantity,
        deposit="100",
        requires_review=review,
    )


def borrow(service: LoanService, item_id: int, *, quantity=1):
    return service.borrow(
        item_id=item_id,
        requester_name="王阿姨",
        requester_phone="13800138000",
        quantity=quantity,
        expected_return_at="2026-12-09T10:00:00+08:00",
    )


def test_concurrent_submissions_never_overborrow(service: LoanService):
    item_id = make_item(service, quantity=3)

    def submit(index: int):
        try:
            return "ok", borrow(service, item_id)
        except StockUnavailableError:
            return "sold_out", None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(submit, range(8)))

    assert sum(result[0] == "ok" for result in results) == 3
    assert sum(result[0] == "sold_out" for result in results) == 5
    assert service.get_item(item_id)["available_quantity"] == 0
    assert service.list_loans()["total"] == 3


def test_borrow_quantity_zero_is_rejected(service: LoanService):
    item_id = make_item(service)
    with pytest.raises(ValidationError, match="借用数量必须大于 0"):
        borrow(service, item_id, quantity=0)
    assert service.get_item(item_id)["available_quantity"] == 3
    assert service.list_loans()["total"] == 0

    empty_item_id = make_item(service, quantity=0)
    with pytest.raises(StockUnavailableError, match="当前最多还能借 0 件"):
        borrow(service, empty_item_id)
    assert service.get_item(empty_item_id)["available_quantity"] == 0


def test_return_time_must_be_after_borrow_time(service: LoanService):
    item_id = make_item(service)
    with pytest.raises(ValidationError, match="必须晚于当前时间"):
        service.borrow(
            item_id=item_id,
            requester_name="李叔叔",
            requester_phone="13900139000",
            quantity=1,
            expected_return_at="2026-12-08T08:59:59+00:00",
        )
    assert service.list_loans()["total"] == 0


def test_approval_is_blocked_after_due_time(tmp_path):
    database = Database(tmp_path / "tools.db")
    database.initialize()
    current = [NOW]
    service = LoanService(database, clock=lambda: current[0])
    item_id = make_item(service)
    loan_id = borrow(service, item_id)

    current[0] = datetime(2026, 12, 9, 2, 1, tzinfo=timezone.utc)
    with pytest.raises(ValidationError, match="预计归还时间已过"):
        service.approve(loan_id)
    assert service.get_loan(loan_id)["status"] == "pending"


def test_loan_across_midnight_stores_utc_and_returns_correctly(tmp_path):
    database = Database(tmp_path / "tools.db")
    database.initialize()
    current = [datetime(2026, 12, 8, 15, 50, tzinfo=timezone.utc)]  # 上海 23:50
    service = LoanService(database, clock=lambda: current[0])
    item_id = make_item(service, quantity=1)

    loan_id = service.borrow(
        item_id=item_id,
        requester_name="陈师傅",
        requester_phone="13700137000",
        quantity=1,
        expected_return_at="2026-12-09T00:30:00+08:00",  # 上海次日 00:30
    )
    loan = service.get_loan(loan_id)
    assert loan["expected_return_at"].startswith("2026-12-08T16:30:00")
    assert loan["expected_return_at"].endswith("Z")
    assert loan["is_overdue"] is False

    current[0] = datetime(2026, 12, 8, 16, 10, tzinfo=timezone.utc)  # 上海次日 00:10
    service.approve(loan_id)
    assert service.get_loan(loan_id)["status"] == "borrowed"

    current[0] = datetime(2026, 12, 8, 16, 31, tzinfo=timezone.utc)  # 上海次日 00:31
    assert service.get_loan(loan_id)["is_overdue"] is True
    assert service.list_loans(status="overdue")["loans"][0]["display_status"] == "overdue"
    service.return_loan(loan_id)
    returned = service.get_loan(loan_id)
    assert returned["status"] == "returned"
    assert returned["was_overdue"] is True
    assert service.get_item(item_id)["available_quantity"] == 1


def test_deactivated_item_keeps_history_and_can_finish_return(service: LoanService):
    item_id = make_item(service, quantity=1, review=False)
    loan_id = borrow(service, item_id)
    service.set_item_active(item_id, False)

    with pytest.raises(ValidationError, match="已停用"):
        borrow(service, item_id)

    assert service.get_loan(loan_id) is not None
    service.return_loan(loan_id)
    history = service.list_loans()
    assert history["total"] == 1
    assert history["loans"][0]["status"] == "returned"
    assert history["loans"][0]["item_active"] == 0


def test_csv_export_has_utf8_bom_and_chinese(tmp_path):
    db_path = tmp_path / "tools.db"
    app = create_app(
        database_path=db_path,
        admin_username="admin",
        admin_password="test-pass",
        session_secret="test-secret",
    )
    app.state.service.clock = lambda: NOW
    with TestClient(app) as client:
        assert client.post(
            "/admin/login",
            data={"username": "admin", "password": "test-pass"},
            follow_redirects=False,
        ).status_code == 303
        response = client.get("/admin/export/loans.csv")

    assert response.status_code == 200
    assert response.content.startswith(b"\xef\xbb\xbf")
    text = response.content.decode("utf-8-sig")
    assert "申请编号" in text
    assert "预计归还时间（UTC）" in text


def test_admin_records_search_filter_and_pagination_render(tmp_path):
    db_path = tmp_path / "tools.db"
    app = create_app(
        database_path=db_path,
        admin_username="admin",
        admin_password="test-pass",
        session_secret="test-secret",
    )
    app.state.service.clock = lambda: NOW
    item_id = app.state.service.create_item(
        name="折叠梯",
        quantity=30,
        deposit="20",
        requires_review=False,
    )
    for index in range(25):
        app.state.service.borrow(
            item_id=item_id,
            requester_name=f"居民{index:02d}",
            requester_phone=f"1380000{index:04d}",
            quantity=1,
            expected_return_at="2026-12-10T12:00:00+08:00",
        )

    with TestClient(app) as client:
        client.post(
            "/admin/login",
            data={"username": "admin", "password": "test-pass"},
        )
        response = client.get(
            "/admin/loans",
            params={"q": "折叠梯", "status": "borrowed", "page": 2},
        )

    assert response.status_code == 200
    assert "第 2 / 2 页" in response.text
    assert "居民" in response.text
    assert "在借" in response.text

