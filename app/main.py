from __future__ import annotations

import csv
import hmac
import io
import os
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import quote, urlencode

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from app.db import Database
from app.services import (
    STATUS_LABELS,
    LoanError,
    LoanService,
    NotFoundError,
    ValidationError,
    from_utc_text,
)


BASE_DIR = Path(__file__).resolve().parent


def create_app(
    *,
    database_path: str | Path | None = None,
    admin_username: str | None = None,
    admin_password: str | None = None,
    session_secret: str | None = None,
) -> FastAPI:
    db_path = Path(
        database_path
        or os.getenv("LOAN_DATABASE_PATH")
        or BASE_DIR.parent / "data" / "community_tools.db"
    )
    db = Database(db_path)
    db.initialize()

    app = FastAPI(title="邻里工具借用站", version="1.0.0")
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret
        or os.getenv("SESSION_SECRET", "dev-only-change-this-session-secret"),
        same_site="lax",
        https_only=False,
        max_age=8 * 60 * 60,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    templates = Jinja2Templates(directory=BASE_DIR / "templates")

    service = LoanService(db)
    app.state.db = db
    app.state.service = service
    app.state.admin_username = admin_username or os.getenv("ADMIN_USERNAME", "admin")
    app.state.admin_password = admin_password or os.getenv("ADMIN_PASSWORD", "admin123")

    def local_time(value: str | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
        if not value:
            return "—"
        return from_utc_text(value).astimezone(service.timezone).strftime(fmt)

    def money(cents: int | None) -> str:
        return f"¥{Decimal(int(cents or 0)) / 100:.2f}"

    def status_class(status: str) -> str:
        return {
            "pending": "warning",
            "borrowed": "primary",
            "returned": "success",
            "rejected": "secondary",
            "overdue": "danger",
            "late_returned": "warning",
        }.get(status, "secondary")

    templates.env.filters["localtime"] = local_time
    templates.env.filters["money"] = money
    templates.env.filters["status_class"] = status_class
    templates.env.filters["urlencode"] = lambda value: quote(str(value or ""), safe="")
    templates.env.globals["status_labels"] = STATUS_LABELS
    templates.env.globals["status_class"] = status_class

    def is_admin(request: Request) -> bool:
        return request.session.get("admin") is True

    def admin_redirect(request: Request) -> RedirectResponse:
        target = quote(str(request.url.path), safe="/")
        return RedirectResponse(f"/admin/login?next={target}", status_code=303)

    def render(
        request: Request,
        name: str,
        context: dict | None = None,
        *,
        status_code: int = 200,
    ):
        payload = {"request": request, "is_admin": is_admin(request)}
        payload.update(context or {})
        return templates.TemplateResponse(
            request=request,
            name=name,
            context=payload,
            status_code=status_code,
        )

    def safe_next(value: str | None) -> str:
        if value and value.startswith("/") and not value.startswith("//"):
            return value
        return "/admin"

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request, q: str = ""):
        return render(
            request,
            "home.html",
            {
                "items": service.list_public_items(q),
                "stats": service.dashboard_stats(),
                "q": q,
            },
        )

    @app.get("/borrow/{item_id}", response_class=HTMLResponse)
    def borrow_form(request: Request, item_id: int):
        item = service.get_item(item_id)
        if item is None or not item["active"]:
            return render(
                request,
                "message.html",
                {"title": "物品不可用", "message": "该物品不存在或已停用。"},
                status_code=404,
            )
        return render(
            request,
            "borrow_form.html",
            {
                "item": item,
                "form": {},
                "now_local_input": service.clock()
                .astimezone(service.timezone)
                .strftime("%Y-%m-%dT%H:%M"),
            },
        )

    @app.post("/borrow/{item_id}", response_class=HTMLResponse)
    def submit_borrow(
        request: Request,
        item_id: int,
        requester_name: str = Form(""),
        requester_phone: str = Form(""),
        quantity: int = Form(0),
        expected_return_at: str = Form(""),
        expected_return_local: str = Form(""),
    ):
        item = service.get_item(item_id)
        if item is None or not item["active"]:
            return render(
                request,
                "message.html",
                {"title": "物品不可用", "message": "该物品不存在或已停用。"},
                status_code=404,
            )
        due_value = expected_return_at.strip() or expected_return_local.strip()
        form = {
            "requester_name": requester_name,
            "requester_phone": requester_phone,
            "quantity": quantity,
            "expected_return_local": expected_return_local,
        }
        try:
            loan_id = service.borrow(
                item_id=item_id,
                requester_name=requester_name,
                requester_phone=requester_phone,
                quantity=quantity,
                expected_return_at=due_value,
            )
        except LoanError as exc:
            return render(
                request,
                "borrow_form.html",
                {
                    "item": service.get_item(item_id),
                    "form": form,
                    "error": str(exc),
                    "now_local_input": service.clock()
                    .astimezone(service.timezone)
                    .strftime("%Y-%m-%dT%H:%M"),
                },
                status_code=400,
            )
        return RedirectResponse(
            f"/applications/{loan_id}?" + urlencode({"phone": requester_phone}),
            status_code=303,
        )

    @app.get("/applications/{loan_id}", response_class=HTMLResponse)
    def application_detail(request: Request, loan_id: int, phone: str = ""):
        loan = service.get_loan(loan_id)
        if loan is None:
            return render(
                request,
                "message.html",
                {"title": "记录不存在", "message": "没有找到这条借用记录。"},
                status_code=404,
            )
        try:
            from app.services import normalize_phone

            authorized = normalize_phone(phone) == loan["requester_phone"]
        except ValidationError:
            authorized = False
        if not authorized:
            return render(
                request,
                "message.html",
                {
                    "title": "需要核对电话",
                    "message": "请在查询页输入登记时的联系电话查看借用记录。",
                },
                status_code=403,
            )
        return render(request, "application_detail.html", {"loan": loan})

    @app.get("/lookup", response_class=HTMLResponse)
    def lookup_form(request: Request, phone: str = "", submitted: int = 0):
        loans = []
        error = ""
        if submitted:
            try:
                loans = service.find_loans_by_phone(phone)
            except LoanError as exc:
                error = str(exc)
        return render(
            request,
            "lookup.html",
            {
                "loans": loans,
                "phone": phone,
                "submitted": submitted,
                "error": error,
            },
        )

    @app.get("/admin/login", response_class=HTMLResponse)
    def admin_login_form(request: Request, next: str = "/admin"):
        if is_admin(request):
            return RedirectResponse(safe_next(next), status_code=303)
        return render(
            request,
            "admin_login.html",
            {"next": safe_next(next), "error": ""},
        )

    @app.post("/admin/login", response_class=HTMLResponse)
    def admin_login(
        request: Request,
        username: str = Form(""),
        password: str = Form(""),
        next: str = Form("/admin"),
    ):
        valid_user = hmac.compare_digest(
            username.encode("utf-8"), app.state.admin_username.encode("utf-8")
        )
        valid_password = hmac.compare_digest(
            password.encode("utf-8"), app.state.admin_password.encode("utf-8")
        )
        if not (valid_user and valid_password):
            return render(
                request,
                "admin_login.html",
                {"next": safe_next(next), "error": "用户名或密码不正确"},
                status_code=401,
            )
        request.session.clear()
        request.session["admin"] = True
        return RedirectResponse(safe_next(next), status_code=303)

    @app.post("/admin/logout")
    def admin_logout(request: Request):
        request.session.clear()
        return RedirectResponse("/admin/login", status_code=303)

    @app.get("/admin", response_class=HTMLResponse)
    def admin_dashboard(request: Request):
        if not is_admin(request):
            return admin_redirect(request)
        recent = service.list_loans(page=1, page_size=8)
        return render(
            request,
            "admin_dashboard.html",
            {
                "stats": service.dashboard_stats(),
                "recent": recent["loans"],
            },
        )

    @app.get("/admin/items", response_class=HTMLResponse)
    def admin_items(request: Request, ok: str = "", error: str = ""):
        if not is_admin(request):
            return admin_redirect(request)
        return render(
            request,
            "admin_items.html",
            {"items": service.list_admin_items(), "ok": ok, "error": error},
        )

    @app.post("/admin/items", response_class=HTMLResponse)
    def admin_create_item(
        request: Request,
        name: str = Form(""),
        quantity: int = Form(0),
        deposit: str = Form("0"),
        requires_review: str | None = Form(None),
    ):
        if not is_admin(request):
            return admin_redirect(request)
        try:
            service.create_item(
                name=name,
                quantity=quantity,
                deposit=deposit,
                requires_review=requires_review == "on",
            )
        except LoanError as exc:
            return render(
                request,
                "admin_items.html",
                {
                    "items": service.list_admin_items(),
                    "error": str(exc),
                    "form": {
                        "name": name,
                        "quantity": quantity,
                        "deposit": deposit,
                        "requires_review": requires_review == "on",
                    },
                },
                status_code=400,
            )
        return RedirectResponse(
            "/admin/items?" + urlencode({"ok": "物品已录入"}),
            status_code=303,
        )

    @app.post("/admin/items/{item_id}/toggle")
    def admin_toggle_item(request: Request, item_id: int, active: str = Form("")):
        if not is_admin(request):
            return admin_redirect(request)
        try:
            service.set_item_active(item_id, active == "1")
        except LoanError as exc:
            return RedirectResponse(
                "/admin/items?" + urlencode({"error": str(exc)}),
                status_code=303,
            )
        return RedirectResponse(
            "/admin/items?" + urlencode({"ok": "物品状态已更新"}),
            status_code=303,
        )

    @app.get("/admin/loans", response_class=HTMLResponse)
    def admin_loans(
        request: Request,
        q: str = "",
        status: str = "",
        page: int = 1,
        ok: str = "",
        error: str = "",
    ):
        if not is_admin(request):
            return admin_redirect(request)
        result = service.list_loans(query=q, status=status, page=page)
        return render(
            request,
            "admin_loans.html",
            {
                "result": result,
                "q": q,
                "status": status,
                "ok": ok,
                "error": error,
            },
        )

    @app.post("/admin/loans/{loan_id}/approve")
    def admin_approve(request: Request, loan_id: int):
        if not is_admin(request):
            return admin_redirect(request)
        try:
            service.approve(loan_id)
            message = {"ok": "审核通过，已转为借出"}
        except LoanError as exc:
            message = {"error": str(exc)}
        return RedirectResponse(
            f"/admin/loans/{loan_id}?" + urlencode(message),
            status_code=303,
        )

    @app.post("/admin/loans/{loan_id}/reject")
    def admin_reject(
        request: Request,
        loan_id: int,
        reason: str = Form(""),
    ):
        if not is_admin(request):
            return admin_redirect(request)
        try:
            service.reject(loan_id, reason)
            message = {"ok": "申请已驳回，库存已释放"}
        except LoanError as exc:
            message = {"error": str(exc)}
        return RedirectResponse(
            f"/admin/loans/{loan_id}?" + urlencode(message),
            status_code=303,
        )

    @app.post("/admin/loans/{loan_id}/return")
    def admin_return(request: Request, loan_id: int):
        if not is_admin(request):
            return admin_redirect(request)
        try:
            service.return_loan(loan_id)
            message = {"ok": "归还登记成功"}
        except LoanError as exc:
            message = {"error": str(exc)}
        return RedirectResponse(
            f"/admin/loans/{loan_id}?" + urlencode(message),
            status_code=303,
        )

    @app.get("/admin/loans/{loan_id}", response_class=HTMLResponse)
    def admin_loan_detail(
        request: Request,
        loan_id: int,
        ok: str = "",
        error: str = "",
    ):
        if not is_admin(request):
            return admin_redirect(request)
        loan = service.get_loan(loan_id)
        if loan is None:
            return render(
                request,
                "message.html",
                {"title": "记录不存在", "message": "没有找到这条借用记录。"},
                status_code=404,
            )
        return render(
            request,
            "admin_loan_detail.html",
            {"loan": loan, "ok": ok, "error": error},
        )

    @app.get("/admin/export/loans.csv")
    def export_csv(request: Request, q: str = "", status: str = ""):
        if not is_admin(request):
            return admin_redirect(request)
        rows = service.export_loans(query=q, status=status)
        output = io.StringIO()
        writer = csv.writer(output, lineterminator="\r\n")
        writer.writerow(
            [
                "申请编号",
                "物品名称",
                "借用数量",
                "总押金（元）",
                "居民姓名",
                "联系电话",
                "申请时间（UTC）",
                "预计归还时间（UTC）",
                "审核时间（UTC）",
                "借出时间（UTC）",
                "实际归还时间（UTC）",
                "状态",
                "驳回原因",
            ]
        )
        for loan in rows:
            writer.writerow(
                [
                    loan["id"],
                    loan["item_name"],
                    loan["quantity"],
                    f"{Decimal(loan['deposit_cents']) / 100:.2f}",
                    loan["requester_name"],
                    loan["requester_phone"],
                    loan["requested_at"],
                    loan["expected_return_at"],
                    loan["reviewed_at"] or "",
                    loan["borrowed_at"] or "",
                    loan["returned_at"] or "",
                    loan["display_status_label"],
                    loan["rejection_reason"] or "",
                ]
            )
        content = "\ufeff" + output.getvalue()
        filename = quote("借用明细.csv")
        return Response(
            content=content.encode("utf-8"),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f"attachment; filename=\"loans.csv\"; filename*=UTF-8''{filename}"
                )
            },
        )

    return app


app = create_app()

