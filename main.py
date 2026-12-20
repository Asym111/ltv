# main.py
import logging
import os
from datetime import datetime
from urllib.parse import quote

from dotenv import load_dotenv
load_dotenv()

from fastapi import FastAPI, Request
from sqlalchemy import text
from fastapi.staticfiles import StaticFiles
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse, JSONResponse
from collections import defaultdict
import time

import sentry_sdk

# Audit log
logging.basicConfig(level=logging.INFO)
audit_logger = logging.getLogger("audit")
audit_logger.setLevel(logging.INFO)

# Простой in-memory rate limit для /auth (brute-force защита)
_auth_attempts: dict = defaultdict(list)  # ip -> [timestamps]
AUTH_RATE_LIMIT = 10   # попыток
AUTH_RATE_WINDOW = 60  # секунд

from app.core.database import engine, Base, SessionLocal

from app.api.users import router as users_router
from app.api.transactions import router as transactions_router
from app.api.crm import router as crm_router
from app.api.settings_api import router as settings_router
from app.api.ai import router as ai_router
from app.api.analytics import router as analytics_router
from app.api.campaigns import router as campaigns_router
from app.api.accounts_api import router as accounts_router
from app.api.videos_api import router as videos_router
from app.api.whatsapp import router as whatsapp_router
from app.api.broadcasts import router as broadcasts_router
from app.api.reports import router as reports_router
from app.api.tasks import router as tasks_router
from app.api.integration import router as integration_router
from app.api.integration_keys import router as integration_keys_router
from app.core.integration_auth import is_integration_path
from app.models.invites import router as invites_router

from app.web.admin import router as admin_router
from app.web.admin_campaigns import router as admin_campaigns_router
from app.web.auth import router as auth_router
from app.web.admin_accounts_web import router as admin_accounts_router
from app.web.admin_videos_web import router as admin_videos_router
from app.web.superadmin import router as superadmin_router

from app.services.scheduler import start_scheduler

# ✅ чтобы SQLAlchemy увидел модели
import app.models  # noqa: F401
import app.models.campaign  # noqa: F401
import app.models.auth  # noqa: F401
import app.models.invite  # noqa: F401
import app.models.broadcast  # noqa: F401

from app.models.auth import AuthUser

app = FastAPI(title="LTV Loyalty Platform")

# -------------------------
# Глобальная обработка ошибок (без трейсбека клиенту)
# -------------------------

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail},
        headers=exc.headers,
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request, exc):
    return JSONResponse(
        status_code=422,
        content={"detail": "Validation error", "errors": [
            {"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
            for error in exc.errors()
        ]},
    )

@app.exception_handler(Exception)
async def global_exception_handler(request, exc):
    logger = logging.getLogger("LTV")
    logger.error(f"Unhandled error: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error. Our team has been notified."},
    )

# -------------------------
# Sentry
# -------------------------
def _is_prod() -> bool:
    env = (os.getenv("ENV", "") or "").strip().lower()
    return env in {"prod", "production"} or bool(os.getenv("RENDER"))

IS_PROD = _is_prod()

sentry_sdk.init(
    dsn=os.getenv("SENTRY_DSN", ""),
    # На Render ENV может быть не задан — тогда это всё равно рабочий сервер
    environment=(os.getenv("ENV", "") or "").strip() or ("production" if IS_PROD else "development"),
    traces_sample_rate=0.3 if IS_PROD else 1.0,
)

# -------------------------
# CORS
# -------------------------
ALLOWED_ORIGINS = os.getenv("ALLOWED_ORIGINS", "").strip()
if ALLOWED_ORIGINS:
    origins = [o.strip() for o in ALLOWED_ORIGINS.split(",") if o.strip()]
else:
    origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# -------------------------
# DB init
# -------------------------
with engine.begin() as init_conn:
    if engine.dialect.name == "postgresql":
        init_conn.execute(text("SELECT pg_advisory_xact_lock(216451277)"))
    Base.metadata.create_all(bind=init_conn)

# Лёгкие миграции: добавляют недостающие колонки в существующие таблицы
from app.core.migrations import run_startup_migrations
run_startup_migrations(engine)

# ═══════════════════════════════════════════════════════════════
# Запуск фоновых задач
# ═══════════════════════════════════════════════════════════════
# Строго ПОСЛЕ create_all и миграций: задачи ходят в базу, и регистрация
# их раньше создания таблиц — мина на случай, если у задачи однажды
# окажется первый запуск сразу при старте, а не через интервал.
start_scheduler()

# -------------------------
# Static
# -------------------------
app.mount("/static", StaticFiles(directory="static"), name="static")


def _int_env(name: str, default: int) -> int:
    raw = (os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        v = int(raw)
        return v if v > 0 else default
    except Exception:
        return default


AUTH_REMEMBER_DAYS = _int_env("AUTH_REMEMBER_DAYS", 30)
SESSION_SECRET = (os.getenv("SESSION_SECRET", "") or "").strip()

COOKIE_SECURE = (os.getenv("COOKIE_SECURE", "1" if IS_PROD else "0") or ("1" if IS_PROD else "0")).strip() == "1"

if IS_PROD:
    weak_secrets = {"", "dev-secret-change-me", "change-me", "changeme"}
    if SESSION_SECRET.strip().lower() in weak_secrets or len(SESSION_SECRET) < 32:
        raise RuntimeError("Unsafe SESSION_SECRET for production. Set strong random secret (>=32 chars).")


def _tenant_snapshot(t) -> dict | None:
    if t is None:
        return None
    return {
        "id": t.id,
        "is_active": bool(getattr(t, "is_active", False)),
        "parent_tenant_id": t.parent_tenant_id,
        "access_until": getattr(t, "access_until", None),
    }


def _load_auth_state(uid, check_session_version: bool, active_tid, home_tid) -> dict:
    """Читает из базы всё, что нужно AuthGuardMiddleware, одной сессией.

    Вызывается в пуле потоков, чтобы не блокировать event loop.
    Возвращает простые словари (не ORM-объекты), логика решений — в middleware.
    """
    from app.models.auth import Tenant

    state: dict = {}
    db = SessionLocal()
    try:
        if check_session_version:
            # Как и раньше: сбой этой проверки не должен ронять запрос
            try:
                user = db.query(AuthUser).filter(AuthUser.id == int(uid)).first()
                state["auth_found"] = user is not None
                state["auth_session_version"] = user.session_version if user else None
            except Exception:
                db.rollback()

        if active_tid:
            try:
                t = db.query(Tenant).filter(Tenant.id == int(active_tid)).first()

                # Активный филиал недоступен или не из нашей сети → домой
                if str(active_tid) != str(home_tid):
                    valid_branch = (
                        t is not None
                        and bool(getattr(t, "is_active", False))
                        and t.parent_tenant_id is not None
                        and str(t.parent_tenant_id) == str(home_tid)
                    )
                    if not valid_branch:
                        state["fell_back_home"] = True
                        t = db.query(Tenant).filter(Tenant.id == int(home_tid)).first()

                state["tenant"] = _tenant_snapshot(t)
                if t is not None and bool(getattr(t, "is_active", False)) and t.parent_tenant_id:
                    root = db.query(Tenant).filter(Tenant.id == int(t.parent_tenant_id)).first()
                    state["root"] = _tenant_snapshot(root)
            except Exception as e:
                state["tenant_error"] = e
    finally:
        db.close()
    return state


class AuthGuardMiddleware(BaseHTTPMiddleware):
    # owner only
    OWNER_ONLY_PATHS = (
        "/admin/settings",
        "/admin/accounts",
        "/api/settings",
    )
    # owner + admin only
    ADMIN_PLUS_PATHS = (
        "/admin/analytics",
        "/admin/campaigns",
        "/admin/whatsapp",
        "/api/analytics",
        "/api/campaigns",
        "/api/whatsapp",
        "/api/ai",
        "/api/reports",
    )
    # owner + admin + manager (cashier and staff blocked)
    MANAGER_PLUS_PATHS = (
        "/admin/clients",
        "/admin/client/",
    )

    async def dispatch(self, request: Request, call_next):
        path = request.url.path

        if is_integration_path(path):
            # Only this namespace uses Bearer dependencies instead of cookies/CSRF.
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        docs_open = not IS_PROD
        if (
            path.startswith("/static")
            or path.startswith("/dev")
            or path in ("/auth", "/auth/", "/logout", "/logout/", "/health", "/favicon.ico")
            or path.startswith("/superadmin")
            # Вебхук статусов официального WhatsApp: защищён секретом в URL
            or path.startswith("/wa-webhook/")
            or (docs_open and (path.startswith("/docs") or path.startswith("/openapi.json") or path.startswith("/redoc")))
        ):
            return await call_next(request)

        if IS_PROD and (path.startswith("/docs") or path.startswith("/openapi.json") or path.startswith("/redoc")):
            return JSONResponse({"detail": "Not found"}, status_code=404)

        sess = request.session or {}
        uid = sess.get("uid")

        if uid:
            # Мультифилиальность: tenant_id = активный контекст (филиал),
            # network_id = корень сети (общая база клиентов и настройки)
            home_tid = sess.get("home_tenant_id") or sess.get("tenant_id")
            active_tid = sess.get("active_tenant_id") or home_tid
            request.state.user = {
                "id":             sess.get("uid"),
                "phone":          sess.get("phone"),
                "name":           sess.get("name"),
                "role":           sess.get("role"),
                "tenant_id":      active_tid,
                "home_tenant_id": home_tid,
                "network_id":     sess.get("network_id") or home_tid,
            }
        else:
            request.state.user = None

        # Обновление сессии при каждом запросе (refresh token)
        if uid and sess.get("uid"):
            try:
                request.session["_last_activity"] = int(time.time())
            except Exception:
                pass

        # Все обращения к базе для проверок ниже — одним заходом и в отдельном
        # потоке: синхронный запрос прямо в async-middleware блокировал весь
        # сервер, и запросы кассиров (например, предпросмотр списания) вставали в очередь.
        need_tenant = (path.startswith("/admin") or path.startswith("/api")) and bool(uid)
        home_tid_pre = sess.get("home_tenant_id") or sess.get("tenant_id")
        active_tid_pre = sess.get("active_tenant_id") or home_tid_pre
        session_ver = sess.get("session_version") if (uid and sess.get("uid")) else None
        auth_state: dict = {}
        if session_ver is not None or (need_tenant and active_tid_pre):
            auth_state = await run_in_threadpool(
                _load_auth_state,
                uid,
                session_ver is not None,
                active_tid_pre if need_tenant else None,
                home_tid_pre if need_tenant else None,
            )

        # Проверка session_version (logout из всех устройств)
        if session_ver is not None and auth_state.get("auth_found"):
            if auth_state.get("auth_session_version") != session_ver:
                request.session.clear()
                if path.startswith("/api"):
                    return JSONResponse({"detail": "Session expired. Please login again."}, status_code=401)
                return RedirectResponse(url="/auth?e=expired", status_code=303)

        # Audit log — логирование доступа к данным
        if path.startswith("/api") and uid:
            try:
                audit_logger.info(
                    f"user_id={uid} role={sess.get('role')} tenant={sess.get('tenant_id')} "
                    f"method={request.method} path={path} "
                    f"ip={request.client.host if request.client else 'unknown'}"
                )
            except Exception:
                pass

        if path.startswith("/admin") or path.startswith("/api"):
            if not uid:
                if path.startswith("/api"):
                    return JSONResponse({"detail": "Not authenticated"}, status_code=401)
                next_url = request.url.path
                if request.url.query:
                    next_url += "?" + request.url.query
                return RedirectResponse(
                    url=f"/auth?next={quote(next_url)}",
                    status_code=303,
                )

            home_tid = sess.get("home_tenant_id") or sess.get("tenant_id")
            active_tid = sess.get("active_tenant_id") or home_tid
            if active_tid:
                if auth_state.get("tenant_error"):
                    # База не ответила — как и раньше, это ошибка запроса, а не тихий пропуск
                    raise auth_state["tenant_error"]

                t = auth_state.get("tenant")
                if auth_state.get("fell_back_home"):
                    request.session["active_tenant_id"] = home_tid
                    active_tid = home_tid
                    if request.state.user is not None:
                        request.state.user["tenant_id"] = home_tid

                if not t or not bool(t.get("is_active")):
                    request.session.clear()
                    if path.startswith("/api"):
                        return JSONResponse({"detail": "Account disabled"}, status_code=403)
                    return RedirectResponse(
                        url=f"/auth?next={quote('/admin')}&e=disabled",
                        status_code=303,
                    )

                # Корень сети: подписка и is_active проверяются по нему
                root = t
                if t.get("parent_tenant_id"):
                    root = auth_state.get("root")
                    if not root or not bool(root.get("is_active")):
                        request.session.clear()
                        if path.startswith("/api"):
                            return JSONResponse({"detail": "Account disabled"}, status_code=403)
                        return RedirectResponse(
                            url=f"/auth?next={quote('/admin')}&e=disabled",
                            status_code=303,
                        )

                network_id = root["id"] if root else int(active_tid)
                if request.state.user is not None:
                    request.state.user["network_id"] = network_id
                if sess.get("network_id") != network_id:
                    request.session["network_id"] = network_id

                access_until = root.get("access_until") if root else None
                if access_until is not None and access_until < datetime.utcnow():
                    request.session.clear()
                    if path.startswith("/api"):
                        return JSONResponse({"detail": "Subscription expired"}, status_code=402)
                    next_url = request.url.path
                    if request.url.query:
                        next_url += "?" + request.url.query
                    return RedirectResponse(
                        url=f"/auth?next={quote(next_url)}&e=expired",
                        status_code=303,
                    )

            role = str(sess.get("role") or "staff").lower()

            if any(path.startswith(p) for p in self.OWNER_ONLY_PATHS):
                if role != "owner":
                    if path.startswith("/api"):
                        return JSONResponse(
                            {"detail": "Доступ запрещён. Требуется роль: owner"},
                            status_code=403,
                        )
                    return RedirectResponse(url="/admin?e=forbidden", status_code=303)

            if any(path.startswith(p) for p in self.ADMIN_PLUS_PATHS):
                if role not in ("owner", "admin"):
                    if path.startswith("/api"):
                        return JSONResponse(
                            {"detail": "Доступ запрещён. Требуется роль: admin или owner"},
                            status_code=403,
                        )
                    return RedirectResponse(url="/admin?e=forbidden", status_code=303)

            if any(path.startswith(p) for p in self.MANAGER_PLUS_PATHS):
                if role not in ("owner", "admin", "manager"):
                    if path.startswith("/api"):
                        return JSONResponse(
                            {"detail": "Доступ запрещён. Требуется роль: manager, admin или owner"},
                            status_code=403,
                        )
                    return RedirectResponse(url="/admin?e=forbidden", status_code=303)

        # CSRF защита для мутирующих запросов
        if request.method in ("POST", "PUT", "PATCH", "DELETE"):
            if path.startswith("/api"):
                csrf_header = request.headers.get("X-CSRF-Token", "")
                csrf_session = sess.get("csrf_token", "")
                if not csrf_session or csrf_header != csrf_session:
                    return JSONResponse({"detail": "CSRF token mismatch"}, status_code=403)

        return await call_next(request)


app.add_middleware(AuthGuardMiddleware)

app.add_middleware(
    SessionMiddleware,
    secret_key=SESSION_SECRET or "dev-secret-change-me",
    max_age=60 * 60 * 24 * AUTH_REMEMBER_DAYS,
    same_site="lax",
    https_only=COOKIE_SECURE,
)


@app.on_event("startup")
def start_broadcast_worker_on_boot():
    """
    Воркер WhatsApp-рассылок: стартует после create_all и миграций,
    сам подхватывает running-рассылки из БД (возобновление после рестарта).
    """
    from app.services.broadcast_worker import start_broadcast_worker
    start_broadcast_worker()

    # Очередь сервисных уведомлений (чеки, возвраты, ДР, сгорание) — только серый номер
    from app.services.notify_queue import start_notify_worker
    start_notify_worker()


@app.on_event("startup")
def bootstrap_owner():
    from app.models.auth import Tenant, AuthUser
    from app.core.security import normalize_phone, hash_password

    owner_phone = (os.getenv("OWNER_PHONE", "") or "").strip()
    owner_password = (os.getenv("OWNER_PASSWORD", "") or "")
    owner_name = (os.getenv("OWNER_NAME", "Owner") or "Owner").strip()

    db = SessionLocal()
    try:
        existing = db.query(AuthUser).count()
        if existing > 0:
            print("[BOOTSTRAP] Users already exist. Skip owner create.")
            return

        if not owner_phone or not owner_password:
            print("[BOOTSTRAP] No OWNER_PHONE/OWNER_PASSWORD. Owner not created.")
            return

        tenant = Tenant(name="Default account", is_active=True)
        db.add(tenant)
        db.flush()

        salt, pw_hash = hash_password(owner_password)
        user = AuthUser(
            tenant_id=tenant.id,
            phone=normalize_phone(owner_phone),
            name=owner_name,
            role="owner",
            password_salt=salt,
            password_hash=pw_hash,
            is_active=True,
        )
        db.add(user)
        db.commit()
        print(f"[BOOTSTRAP] Owner created: {user.phone}")
    finally:
        db.close()


app.include_router(users_router, prefix="/api")
app.include_router(transactions_router, prefix="/api")
app.include_router(crm_router, prefix="/api")
app.include_router(settings_router, prefix="/api")
app.include_router(ai_router, prefix="/api")
app.include_router(analytics_router, prefix="/api")
app.include_router(campaigns_router, prefix="/api")
app.include_router(reports_router, prefix="/api")
app.include_router(tasks_router, prefix="/api")
app.include_router(integration_router)
app.include_router(integration_keys_router, prefix="/api")
app.include_router(invites_router, prefix="/models")

app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(admin_campaigns_router)
app.include_router(accounts_router, prefix="/api")
app.include_router(admin_accounts_router)
app.include_router(videos_router, prefix="/api")
app.include_router(admin_videos_router)
app.include_router(whatsapp_router, prefix="/api")
app.include_router(broadcasts_router, prefix="/api")

from app.api.wa_official_api import router as wa_official_router, webhook_router as wa_webhook_router
app.include_router(wa_official_router, prefix="/api")
app.include_router(wa_webhook_router)
app.include_router(superadmin_router)


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/")
def root(request: Request):
    if request.session.get("uid"):
        return RedirectResponse("/admin", status_code=302)
    return RedirectResponse("/auth", status_code=302)
