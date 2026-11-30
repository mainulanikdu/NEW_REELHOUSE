from contextlib import asynccontextmanager
import logging
import re
import secrets
import shutil
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import Depends, FastAPI, File, Form, Request, Response, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .auth import AuthError, SupabaseAuthClient
from .config import Settings
from .jobs import JobStore, Worker, now_iso
from .media import MediaError, ffmpeg_version, probe
from .schemas import InstructionError, LoginRequest, SignupRequest, parse_instructions
from .security import RateLimiter, client_ip

JOB_ID = re.compile(r"^rj_[0-9a-f]{8}$")
ALLOWED_EXT = {".mp4", ".mov"}
ALLOWED_TYPES = {"video/mp4", "video/quicktime", "application/octet-stream"}
STATIC_DIR = Path(__file__).resolve().parent / "static"
ACCESS_COOKIE = "rh_access_token"
REFRESH_COOKIE = "rh_refresh_token"
log = logging.getLogger("reelhouse")


class ApiError(Exception):
    def __init__(self, status: int, body: dict, headers: Optional[dict] = None):
        self.status, self.body, self.headers = status, body, headers or {}


def create_app(supabase_client: Optional[SupabaseAuthClient] = None) -> FastAPI:
    s = Settings()
    if supabase_client is not None:
        sb: Optional[SupabaseAuthClient] = supabase_client
    elif s.supabase_enabled:
        sb = SupabaseAuthClient(s.supabase_url, s.supabase_anon_key)
    else:
        sb = None

    auth_mode = "supabase" if sb is not None else ("api_key" if s.api_key else "none")
    if auth_mode == "none" and not s.allow_no_auth:
        raise RuntimeError(
            "Authentication is not configured. Set SUPABASE_URL + SUPABASE_ANON_KEY, "
            "API_KEY, or REELHOUSE_ALLOW_NO_AUTH=1 for local testing only."
        )

    logging.basicConfig(level=logging.INFO)
    store = JobStore(s)
    store.recover_and_cleanup()
    worker = Worker(store, s)
    limiter = RateLimiter()
    version = ffmpeg_version()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            worker.shutdown()

    app = FastAPI(title="REELHOUSE Render Service", version="2.0.0", lifespan=lifespan)
    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.exception_handler(ApiError)
    async def _api_err(_, e: ApiError):
        return JSONResponse(e.body, status_code=e.status, headers=e.headers)

    @app.exception_handler(AuthError)
    async def _auth_err(_, e: AuthError):
        return JSONResponse({"error": e.code, "message": e.message}, status_code=e.status)

    @app.exception_handler(RequestValidationError)
    async def _val_err(_, e: RequestValidationError):
        details = [{"loc": ".".join(str(p) for p in x["loc"]), "msg": x["msg"]} for x in e.errors()]
        return JSONResponse({"error": "invalid_request", "details": details}, status_code=422)

    @app.exception_handler(Exception)
    async def _unhandled_err(_, exc: Exception):
        log.exception("Unhandled application error: %s", exc)
        return JSONResponse(
            {"error": "internal_error", "message": "An unexpected server error occurred. Please try again."},
            status_code=500,
        )

    @app.middleware("http")
    async def _security_and_size_guard(request: Request, call_next):
        cl = request.headers.get("content-length")
        if request.method == "POST" and cl and cl.isdigit() and int(cl) > s.max_upload_mb * 1048576 + 1_000_000:
            return JSONResponse({"error": "file_too_large", "message": f"Upload exceeds {s.max_upload_mb} MB"}, status_code=413)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        return response

    if s.cors_origins:
        explicit_origins = [o for o in s.cors_origins if o != "*"]
        allow_creds = bool(explicit_origins) and "*" not in s.cors_origins
        app.add_middleware(
            CORSMiddleware,
            allow_origins=explicit_origins if allow_creds else s.cors_origins,
            allow_credentials=allow_creds,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
            max_age=600,
        )

    bearer_auth = HTTPBearer(auto_error=False)

    def _is_https(request: Request) -> bool:
        proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
        return s.cookie_secure or proto == "https" or request.url.scheme == "https"

    def _set_session_cookies(response: Response, request: Request, access_token: str, refresh_token: str, expires_in: int) -> None:
        secure = _is_https(request)
        response.set_cookie(
            ACCESS_COOKIE,
            access_token,
            max_age=max(60, expires_in),
            httponly=True,
            secure=secure,
            samesite="lax",
            path="/",
        )
        if refresh_token:
            response.set_cookie(
                REFRESH_COOKIE,
                refresh_token,
                max_age=60 * 60 * 24 * 14,
                httponly=True,
                secure=secure,
                samesite="lax",
                path="/",
            )

    def _clear_session_cookies(response: Response, request: Request) -> None:
        secure = _is_https(request)
        response.delete_cookie(ACCESS_COOKIE, path="/", httponly=True, secure=secure, samesite="lax")
        response.delete_cookie(REFRESH_COOKIE, path="/", httponly=True, secure=secure, samesite="lax")

    def _enforce_rate_limit(request: Request, bucket: str, limit: int) -> None:
        ip = client_ip(request)
        allowed, retry_after = limiter.check(bucket, ip, limit, window_s=60.0)
        if not allowed:
            raise ApiError(
                429,
                {
                    "error": "rate_limited",
                    "message": f"Too many requests. Please retry in {retry_after}s.",
                    "retry_after_s": retry_after,
                },
                headers={"Retry-After": str(retry_after)},
            )

    async def auth(
        request: Request,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_auth),
    ) -> Optional[Dict[str, Any]]:
        if auth_mode == "none":
            return None

        header_token = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
        if s.api_key and header_token and secrets.compare_digest(header_token.encode(), s.api_key.encode()):
            return {"id": "api_key", "email": "", "kind": "api_key"}

        if sb is not None:
            token = header_token or request.cookies.get(ACCESS_COOKIE, "")
            if token:
                user = await sb.verify_token(token)
                if user is not None:
                    return {**user, "kind": "supabase"}
            raise ApiError(
                401,
                {"error": "unauthorized", "message": "Sign in required or session expired."},
                {"WWW-Authenticate": "Bearer"},
            )

        raise ApiError(
            401,
            {"error": "unauthorized", "message": "Missing or invalid bearer token"},
            {"WWW-Authenticate": "Bearer"},
        )

    def public(job: dict, request: Request) -> dict:
        base = s.public_base_url or str(request.base_url).rstrip("/")
        done = job["status"] == "completed"
        return {
            "job_id": job["job_id"],
            "status": job["status"],
            "progress": job.get("progress", 0),
            "error": job.get("error"),
            "duration_s": job.get("duration_s"),
            "output_url": f"{base}/v1/render-jobs/{job['job_id']}/output" if done else None,
            "output_sha256": job.get("output_sha256"),
            "created_at": job.get("created_at"),
            "finished_at": job.get("finished_at"),
        }

    @app.head("/", include_in_schema=False)
    @app.get("/", include_in_schema=False)
    def studio():
        return FileResponse(
            STATIC_DIR / "index.html",
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    # Public liveness probe for Render / load balancers (never leaks secrets)
    @app.get("/healthz")
    def healthz():
        if not version:
            return JSONResponse({"status": "error", "ffmpeg": None, "message": "ffmpeg not found on PATH"}, status_code=503)
        return {"status": "ok", "ffmpeg": version, "auth_mode": auth_mode}

    @app.get("/health", dependencies=[Depends(auth)])
    def health():
        if not version:
            return JSONResponse({"status": "error", "ffmpeg": None, "message": "ffmpeg not found on PATH"}, status_code=503)
        return {
            "status": "ok",
            "ffmpeg": version,
            "auth_required": auth_mode != "none",
            "auth_mode": auth_mode,
        }

    # --- Authentication Routes (Supabase Free Tier) ---
    @app.get("/auth/config")
    def auth_config():
        return {
            "auth_mode": auth_mode,
            "auth_required": auth_mode != "none",
            "supabase_enabled": sb is not None,
            "ffmpeg": version,
            "max_upload_mb": s.max_upload_mb,
            "max_duration_s": s.max_duration_s,
        }

    @app.post("/auth/signup")
    async def auth_signup(payload: SignupRequest, request: Request, response: Response):
        _enforce_rate_limit(request, "auth", s.rate_limit_auth_per_min)
        if sb is None:
            raise ApiError(400, {"error": "auth_not_configured", "message": "Supabase Auth is not enabled on this server."})
        result = await sb.signup(payload.email, payload.password)
        if result["access_token"]:
            _set_session_cookies(response, request, result["access_token"], result["refresh_token"], result["expires_in"])
        return {
            "user": result["user"],
            "authenticated": bool(result["access_token"]),
            "needs_email_confirmation": result["needs_email_confirmation"],
            "access_token": result["access_token"] or None,
        }

    @app.post("/auth/login")
    async def auth_login(payload: LoginRequest, request: Request, response: Response):
        _enforce_rate_limit(request, "auth", s.rate_limit_auth_per_min)
        if sb is None:
            raise ApiError(400, {"error": "auth_not_configured", "message": "Supabase Auth is not enabled on this server."})
        result = await sb.login(payload.email, payload.password)
        _set_session_cookies(response, request, result["access_token"], result["refresh_token"], result["expires_in"])
        return {
            "user": result["user"],
            "authenticated": True,
            "access_token": result["access_token"],
        }

    @app.post("/auth/logout")
    async def auth_logout(
        request: Request,
        response: Response,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_auth),
    ):
        header_token = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
        token = header_token or request.cookies.get(ACCESS_COOKIE, "")
        if sb is not None and token:
            await sb.logout(token)
        _clear_session_cookies(response, request)
        return {"status": "ok"}

    @app.get("/auth/me")
    async def auth_me(
        request: Request,
        response: Response,
        credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_auth),
    ):
        if sb is None:
            return {"authenticated": auth_mode == "none", "auth_mode": auth_mode, "user": None}
        header_token = credentials.credentials if credentials and credentials.scheme.lower() == "bearer" else ""
        token = header_token or request.cookies.get(ACCESS_COOKIE, "")
        if token:
            user = await sb.verify_token(token)
            if user is not None:
                return {"authenticated": True, "auth_mode": auth_mode, "user": user}
        refresh_tok = request.cookies.get(REFRESH_COOKIE, "")
        if refresh_tok:
            try:
                refreshed = await sb.refresh(refresh_tok)
                _set_session_cookies(response, request, refreshed["access_token"], refreshed["refresh_token"], refreshed["expires_in"])
                return {"authenticated": True, "auth_mode": auth_mode, "user": refreshed["user"]}
            except AuthError:
                _clear_session_cookies(response, request)
        return {"authenticated": False, "auth_mode": auth_mode, "user": None}

    # --- Render Job Routes ---
    @app.get("/v1/render-jobs")
    async def list_jobs(request: Request, principal: Optional[Dict[str, Any]] = Depends(auth)):
        _enforce_rate_limit(request, "api", s.rate_limit_api_per_min)
        owner = principal["id"] if principal and principal.get("kind") == "supabase" else None
        jobs = store.list_recent(owner_id=owner, limit=12)
        return {"jobs": [public(j, request) for j in jobs]}

    @app.post("/v1/render-jobs", status_code=202)
    async def create_job(
        request: Request,
        video: UploadFile = File(...),
        instructions: str = Form(...),
        principal: Optional[Dict[str, Any]] = Depends(auth),
    ):
        _enforce_rate_limit(request, "render", s.rate_limit_render_per_min)
        if not version:
            raise ApiError(503, {"error": "renderer_unavailable", "message": "ffmpeg not found on PATH"})
        if store.active_count() >= s.max_queued_jobs:
            raise ApiError(503, {"error": "server_busy", "message": "Render queue is full. Please try again in a moment."})
        try:
            ins = parse_instructions(instructions)
        except InstructionError as e:
            raise ApiError(e.status, e.body)
        ext = Path(video.filename or "").suffix.lower()
        if ext not in ALLOWED_EXT or (video.content_type or "") not in ALLOWED_TYPES:
            raise ApiError(422, {"error": "invalid_video", "message": "Upload an MP4 or MOV file (video/mp4 or video/quicktime)"})
        store.enforce_disk_budget()
        jid = store.new_id()
        jdir = store.dir(jid)
        jdir.mkdir(parents=True)
        src, size, limit = jdir / f"input{ext}", 0, s.max_upload_mb * 1048576
        try:
            with open(src, "wb") as f:
                while chunk := await video.read(1 << 20):
                    size += len(chunk)
                    if size > limit:
                        raise ApiError(413, {"error": "file_too_large", "message": f"Upload exceeds {s.max_upload_mb} MB"})
                    f.write(chunk)
            try:
                info = await run_in_threadpool(probe, src)
            except MediaError as e:
                raise ApiError(422, {"error": "invalid_video", "message": str(e)})
            if info["duration"] > s.max_duration_s:
                raise ApiError(422, {"error": "video_too_long", "message": f"Video is {info['duration']:.0f}s; the limit is {s.max_duration_s:.0f}s"})
        except BaseException:
            shutil.rmtree(jdir, ignore_errors=True)
            raise
        finally:
            await video.close()
        created = now_iso()
        owner_id = principal["id"] if principal and principal.get("kind") == "supabase" else None
        store.save(
            jid,
            {
                "job_id": jid,
                "owner_id": owner_id,
                "status": "queued",
                "progress": 0,
                "error": None,
                "duration_s": None,
                "output_sha256": None,
                "created_at": created,
                "finished_at": None,
                "input": src.name,
            },
        )
        worker.submit(jid, ins, src)
        return {"job_id": jid, "status": "queued", "created_at": created}

    def load(jid: str, principal: Optional[Dict[str, Any]]) -> dict:
        job = store.get(jid) if JOB_ID.match(jid) else None
        if not job:
            raise ApiError(404, {"error": "not_found", "message": "Unknown job"})
        if principal and principal.get("kind") == "supabase":
            if job.get("owner_id") and job["owner_id"] != principal["id"]:
                raise ApiError(404, {"error": "not_found", "message": "Unknown job"})
        return job

    @app.get("/v1/render-jobs/{jid}")
    async def job_status(jid: str, request: Request, principal: Optional[Dict[str, Any]] = Depends(auth)):
        _enforce_rate_limit(request, "api", s.rate_limit_api_per_min)
        return public(load(jid, principal), request)

    @app.get("/v1/render-jobs/{jid}/output")
    async def job_output(jid: str, request: Request, principal: Optional[Dict[str, Any]] = Depends(auth)):
        _enforce_rate_limit(request, "api", s.rate_limit_api_per_min)
        job = load(jid, principal)
        if job["status"] != "completed":
            raise ApiError(409, {"error": "not_ready", "message": f"Job status is '{job['status']}'"})
        out = store.dir(jid) / "output.mp4"
        if not out.is_file():
            raise ApiError(404, {"error": "not_found", "message": "Rendered output file is no longer available"})
        return FileResponse(out, media_type="video/mp4", filename=f"{jid}.mp4")

    return app
