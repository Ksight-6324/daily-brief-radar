import hashlib
import io
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qsl

import qrcode
import qrcode.image.svg
import requests
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, StrictBool

from subscription.delivery import ACCOUNT_QUERY, Delivery, brief_paused, eligibility, free_access
from subscription.feed import build_feed
from subscription.payments import Alipay
from subscription.store import PLAN_LABELS, PLANS, SECTIONS, Store, normalize_email, stamp, utcnow
from web import archive as archive_pages


STATIC = Path(__file__).with_name("static")
TIP_CODE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}


class Signup(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    preferences: list[str] = Field(default_factory=list, max_length=len(SECTIONS))
    consent: StrictBool


class LoginRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class DeleteRequest(BaseModel):
    confirm_email: str = Field(min_length=3, max_length=254)


class Confirmation(BaseModel):
    token: str = Field(min_length=1, max_length=160)


class Preferences(BaseModel):
    preferences: list[str] = Field(max_length=len(SECTIONS))


class OrderRequest(BaseModel):
    plan: str = Field(max_length=20)


def create_app(store=None, delivery=None, payment=None):
    load_dotenv(Path.cwd() / ".env")
    store = store or Store()
    delivery = delivery or Delivery(store)
    payment = payment or Alipay(store)
    app = FastAPI(title="Daily Brief Radar", docs_url=None, redoc_url=None)
    app.state.store = store
    archive = archive_pages.Archive(store)

    @app.middleware("http")
    async def response_headers(request, call_next):
        response = await call_next(request)
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        response.headers["Cache-Control"] = "no-store" if request.url.path.startswith("/api/") else "no-cache"
        return response

    def account(request):
        authorization = request.headers.get("authorization", "")
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "请从邮件中的管理链接进入")
        try:
            return store.account_for_token(authorization[7:])
        except ValueError as error:
            raise HTTPException(401, "管理链接无效，请使用最新邮件中的链接") from error

    @app.exception_handler(ValueError)
    async def invalid_input(request, error):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": str(error)}, status_code=400)

    @app.get("/health")
    def health():
        with store.connect() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    def contact():
        # Shown on the privacy policy. An unusable address is dropped instead of being published.
        try:
            email = normalize_email(os.environ.get("CONTACT_EMAIL", ""))
        except ValueError:
            email = ""
        return {"email": email, "operator": os.environ.get("OPERATOR_NAME", "").strip()[:80]}

    @app.get("/api/options")
    def options():
        return {
            "topics": [{"id": key, "label": label} for key, label in SECTIONS.items()],
            "plans": [{"id": key, "label": PLAN_LABELS[key], "amount": amount, "days": days}
                      for key, (amount, days) in PLANS.items()],
            "schedule": {"timezone": "Asia/Shanghai", "times": ["08:00", "20:00"]},
            "contact": contact(),
            # Paid renewal is offered only when Alipay is configured and reading is not free for everyone.
            "payments": payments_open(),
            # While the brief is paused the pages show a notice and take no new signups.
            "paused": brief_paused(store),
        }

    def payments_open():
        return not free_access() and all((payment.app_id, payment.seller_id, payment.public_key, payment.private_key))

    def tip_code_dir():
        # Payment codes identify the operator, so they live on the data disk instead of in Git.
        return Path(os.environ.get("BRIEF_TIP_CODE_DIR") or store.path.parent / "tip-codes")

    @app.get("/api/leaderboard")
    def leaderboard():
        return {"tippers": store.leaderboard()}

    @app.get("/api/tip-codes/{channel}")
    def tip_code(channel: str):
        if channel not in ("alipay", "wechat"):
            raise HTTPException(404, "没有这个收款码")
        for suffix, media_type in TIP_CODE_TYPES.items():
            path = tip_code_dir() / (channel + suffix)
            if path.is_file():
                return FileResponse(path, media_type=media_type)
        raise HTTPException(404, "收款码尚未上传")

    @app.post("/api/subscribe")
    def subscribe(values: Signup, request: Request):
        if values.consent is not True:
            raise HTTPException(422, "请主动同意通过邮箱接收每日简报")
        if brief_paused(store):
            raise HTTPException(503, "每日简报暂停中，暂不接受新订阅。恢复后欢迎再来。")
        email_hash = hashlib.sha256(values.email.strip().lower().encode()).hexdigest()
        address = request.client.host if request.client else "unknown"
        ip_hash = hashlib.sha256(address.encode()).hexdigest()
        if not store.allow_request("email:" + email_hash, 3) or not store.allow_request("ip:" + ip_hash, 20):
            raise HTTPException(429, "申请较频繁，请一小时后重试")
        registered = store.register(values.email, values.preferences)
        if registered:
            delivery.enqueue_confirmation(registered)
        return {"message": "如果该邮箱可以订阅，我们会发送一封确认邮件。必须点击邮件中的“确认订阅”，并在打开的页面再点一次确认，否则不会收到简报。"
                           "没看到邮件请查看垃圾邮件文件夹，并点“不是垃圾邮件”、把发件人加入联系人。"}

    @app.post("/api/login")
    def login(values: LoginRequest, request: Request):
        email = normalize_email(values.email)
        address = request.client.host if request.client else "unknown"
        email_hash = hashlib.sha256(email.encode()).hexdigest()
        ip_hash = hashlib.sha256(address.encode()).hexdigest()
        if not store.allow_request("login-email:" + email_hash, 3) or not store.allow_request("login-ip:" + ip_hash, 20):
            raise HTTPException(429, "申请较频繁，请一小时后重试")
        delivery.enqueue_login(email)
        return {"message": "如果该邮箱已订阅，登录链接会发送到收件箱。请检查垃圾邮件文件夹，一小时内有效。"}

    @app.post("/api/confirm")
    def confirm(values: Confirmation):
        subscriber_id = store.confirm(values.token)
        return {"manage_token": store.token(store.subscriber(subscriber_id))}

    def delivery_mode(subscriber_id):
        with store.connect() as conn:
            joined = conn.execute(ACCOUNT_QUERY + " WHERE s.id=?", (subscriber_id,)).fetchone()
        return eligibility(joined, utcnow()) if joined else None

    @app.get("/api/feed")
    def read_feed(request: Request, scope: str = "followed"):
        row = account(request)
        if scope not in ("followed", "all"):
            raise HTTPException(400, "请选择有效范围")
        if not row["confirmed_at"]:
            raise HTTPException(403, "请先确认邮箱")
        # Readers who still receive briefs browse the last week. Others see the latest issue as a preview.
        full = delivery_mode(row["id"]) is not None
        preferences = json.loads(row["preferences"])
        return {"scope": scope, "general": not preferences, "limited": not full,
                "issues": build_feed(store.recent_issues(14 if full else 1), preferences, scope)}

    @app.get("/api/account")
    def read_account(request: Request):
        row = account(request)
        sub = store.subscription(row["id"])
        mode = delivery_mode(row["id"])
        return {"email": row["email"], "status": row["status"], "preferences": json.loads(row["preferences"]),
                "trial_remaining": row["trial_remaining"], "confirmed": bool(row["confirmed_at"]),
                "expires_at": sub["expires_at"] if sub else None, "delivery_mode": mode,
                "payment_configured": payments_open()}

    @app.post("/api/preferences")
    def update_preferences(values: Preferences, request: Request):
        row = account(request)
        store.set_preferences(store.token(row), values.preferences)
        return {"message": "偏好已保存，从下一期简报开始生效。"}

    @app.post("/api/unsubscribe")
    def unsubscribe(request: Request, token: str | None = None):
        if token is None:
            row = account(request)
            token = store.token(row)
        store.unsubscribe(token)
        return {"message": "已退订，每日简报已停止。"}

    @app.post("/api/account/delete")
    def delete_account(values: DeleteRequest, request: Request):
        row = account(request)
        if values.confirm_email.strip().lower() != row["email"]:
            raise HTTPException(400, "输入的邮箱与当前账号不一致")
        store.delete_account(row["id"])
        return {"message": "账号和相关数据已删除。"}

    @app.post("/api/orders")
    def create_order(values: OrderRequest, request: Request):
        row = account(request)
        if not row["confirmed_at"] or row["status"] == "unsubscribed":
            raise HTTPException(403, "请先确认邮箱并保持订阅状态")
        if not payments_open():
            raise HTTPException(503, "支付服务尚未开放，请稍后重试")
        if not store.allow_request("orders:" + row["id"], 12):
            raise HTTPException(429, "创建订单较频繁，请稍后重试")
        with store.connect() as conn:
            existing = conn.execute("""SELECT order_token FROM orders WHERE subscriber_id=? AND plan=?
                AND status='pending' AND created_at>? ORDER BY created_at DESC LIMIT 1""",
                (row["id"], values.plan, stamp(utcnow() - timedelta(minutes=25)))).fetchone()
        order = store.order(existing["order_token"]) if existing else store.create_order(row["id"], values.plan)
        try:
            payment_url = order["qr_code"] or payment.precreate(order)
        except (requests.RequestException, ValueError) as error:
            raise HTTPException(502, "支付宝暂时无法创建收款码，请稍后重试") from error
        expires_at = datetime.fromisoformat(order["created_at"]) + timedelta(minutes=30)
        return {"order_token": order["order_token"], "amount": order["amount"], "payment_url": payment_url,
                "expires_at": stamp(expires_at)}

    def owned_order(order_token, request):
        row = account(request)
        order = store.order(order_token)
        if order is None or order["subscriber_id"] != row["id"]:
            raise HTTPException(404, "订单不存在")
        return order

    @app.get("/api/orders/{order_token}")
    def read_order(order_token: str, request: Request):
        order = owned_order(order_token, request)
        return {"order_token": order["order_token"], "status": order["status"], "amount": order["amount"]}

    @app.get("/api/orders/{order_token}/qr")
    def order_qr(order_token: str, request: Request):
        order = owned_order(order_token, request)
        if not order["qr_code"] or order["status"] != "pending":
            raise HTTPException(400, "订单当前没有可用收款码")
        image = qrcode.make(order["qr_code"], image_factory=qrcode.image.svg.SvgPathImage)
        buffer = io.BytesIO()
        image.save(buffer)
        return Response(buffer.getvalue(), media_type="image/svg+xml")

    @app.post("/api/payments/alipay/notify", response_class=PlainTextResponse)
    async def notify(request: Request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65536:
                return PlainTextResponse("failure", status_code=413)
            body.extend(chunk)
        try:
            fields = parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=100, errors="strict")
            form = dict(fields)
            if len(fields) != len(form):
                raise ValueError("重复回调字段")
            # The verified callback is short and SQLite serializes updates from concurrent callbacks.
            from starlette.concurrency import run_in_threadpool
            await run_in_threadpool(payment.notify, form)
        except (ValueError, UnicodeError):
            return PlainTextResponse("failure", status_code=400)
        return "success"

    @app.get("/privacy")
    def privacy():
        return FileResponse(STATIC / "privacy.html")

    @app.get("/terms")
    def terms():
        return FileResponse(STATIC / "terms.html")

    @app.get("/support")
    def support():
        return FileResponse(STATIC / "support.html")

    @app.get("/archive", response_class=HTMLResponse)
    def archive_index(q: str = "", topic: str = "", page: str = "1"):
        # Public and read-only: only issues whose send time has passed, without any reader data.
        return archive_pages.index_page(archive.issues(), q[:200], topic[:40], archive_pages.page_number(page),
                                        paused=brief_paused(store))

    @app.get("/insight", response_class=HTMLResponse)
    def insight_index(page: str = "1"):
        return archive_pages.insight_page(archive.issues(), archive_pages.page_number(page), paused=brief_paused(store))

    @app.get("/archive/{issue_date}/{edition}", response_class=HTMLResponse)
    def archive_issue(issue_date: str, edition: str):
        found = archive.find(issue_date, edition)
        if found is None:
            return HTMLResponse(archive_pages.missing_page(paused=brief_paused(store)), status_code=404)
        return archive_pages.issue_page(*found, paused=brief_paused(store))

    @app.get("/")
    @app.get("/confirm")
    @app.get("/manage")
    @app.get("/unsubscribe")
    @app.get("/login")
    @app.get("/delete")
    def page():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
