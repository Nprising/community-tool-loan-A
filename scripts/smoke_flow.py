from __future__ import annotations

import argparse
import re
import uuid
from datetime import datetime, timedelta, timezone

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="对已启动的服务执行真实借还流程")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--username", default="admin")
    parser.add_argument("--password", default="admin123")
    args = parser.parse_args()

    with (
        httpx.Client(base_url=args.base_url, timeout=10) as admin,
        httpx.Client(base_url=args.base_url, timeout=10) as resident,
    ):
        response = admin.post(
            "/admin/login",
            data={"username": args.username, "password": args.password},
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text

        item_name = f"验收电钻-{uuid.uuid4().hex[:6]}"
        response = admin.post(
            "/admin/items",
            data={
                "name": item_name,
                "quantity": "2",
                "deposit": "88.50",
                "requires_review": "on",
            },
            follow_redirects=True,
        )
        assert response.status_code == 200, response.text
        assert item_name in response.text

        response = resident.get("/", params={"q": item_name})
        assert response.status_code == 200, response.text
        match = re.search(r'href="/borrow/(\d+)"', response.text)
        assert match, "首页没有找到新录入物品的借用入口"
        item_id = int(match.group(1))

        due_at = datetime.now(timezone.utc) + timedelta(days=1)
        response = resident.post(
            f"/borrow/{item_id}",
            data={
                "requester_name": "验收居民",
                "requester_phone": "13800138088",
                "quantity": "1",
                "expected_return_at": due_at.isoformat(),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        location_match = re.search(r"/applications/(\d+)", response.headers["location"])
        assert location_match, response.headers["location"]
        loan_id = int(location_match.group(1))

        response = resident.get(
            f"/applications/{loan_id}", params={"phone": "13800138088"}
        )
        assert response.status_code == 200
        assert "待审核" in response.text

        response = admin.post(
            f"/admin/loans/{loan_id}/approve",
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        response = admin.get(f"/admin/loans/{loan_id}")
        assert response.status_code == 200
        assert "在借" in response.text

        response = admin.post(
            f"/admin/loans/{loan_id}/return",
            follow_redirects=False,
        )
        assert response.status_code == 303, response.text
        response = admin.get(f"/admin/loans/{loan_id}")
        assert response.status_code == 200
        assert "已归还" in response.text

        response = admin.get(
            "/admin/loans",
            params={"q": item_name, "status": "returned"},
        )
        assert response.status_code == 200
        assert item_name in response.text
        assert "已归还" in response.text

        response = admin.get("/admin/export/loans.csv")
        assert response.status_code == 200
        assert response.content.startswith(b"\xef\xbb\xbf")
        csv_text = response.content.decode("utf-8-sig")
        assert "物品名称" in csv_text
        assert item_name in csv_text
        assert "预计归还时间（UTC）" in csv_text
        assert "Z" in csv_text

    print(
        "真实服务验收通过："
        f"物品 #{item_id} 录入 → 申请 #{loan_id} 提交 → 管理员审核 → 在借 → 归还；"
        "CSV 中文与 UTF-8 BOM 校验通过。"
    )


if __name__ == "__main__":
    main()
