# 邻里工具借用站

社区共享工具在线登记系统，使用 FastAPI、SQLite、Jinja2 和 Bootstrap。

## 功能

- 管理员录入电钻、梯子、投影仪等物品，设置库存、押金和是否需要审核。
- 待审核申请会占用库存，避免多个申请审核后发生超借。
- SQLite `BEGIN IMMEDIATE` 写事务保证并发提交时库存检查与写入原子执行。
- 管理员通过后转为在借；在借记录可登记归还。
- 超过预计归还时间且仍在借的记录自动计算为逾期，并在页面中动态标红。
- 物品软停用，停用后不再接受新借用，但历史记录和未结束借用都保留。
- 管理列表支持搜索、状态筛选、分页，并可导出带 UTF-8 BOM 的中文 CSV。
- 页面时间按上海时区展示，数据库时间全部以带 `Z` 的 UTC ISO 8601 文本保存。

## 启动

```powershell
python -m pip install -r requirements.txt
$env:ADMIN_USERNAME = "admin"
$env:ADMIN_PASSWORD = "请替换为强密码"
$env:SESSION_SECRET = "请替换为随机长字符串"
python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

打开 <http://127.0.0.1:8000/>。未设置环境变量时，本地演示账号为
`admin` / `admin123`，部署前必须修改。

数据库默认位于 `data/community_tools.db`，可通过 `LOAN_DATABASE_PATH`
指定其他位置。

## 并发与库存口径

可借数量 = 物品总数量 - 待审核数量 - 在借数量。申请提交时先用写事务占用库存；
审核只改变记录状态，不新增占用。这样即使多位管理员同时审核、多位居民同时提交，
也不会出现超过实物数量的借出。

## 测试

```powershell
python -m pytest
```

测试覆盖并发超借、数量为 0、归还时间早于当前借出时间、审核时预计归还时间已过、
跨零点时间转换与逾期、停用后保留历史、CSV 中文 BOM 等边界。

服务启动后还可以运行真实 HTTP 借还验收：

```powershell
python scripts/smoke_flow.py --password "上一步设置的密码"
```
