import os
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be a number, got {raw!r}") from exc


VALID_PRESETS = {"ultrafast", "superfast", "veryfast", "faster", "fast", "medium", "slow"}


class Settings:
    """All configuration comes from environment variables (see .env.example)."""

    def __init__(self) -> None:
        if load_dotenv is not None:
            load_dotenv(override=False)
        self.data_dir = Path(os.getenv("DATA_DIR", "").strip() or "./data").resolve()
        self.api_key = os.getenv("API_KEY", "").strip()
        self.allow_no_auth = os.getenv("REELHOUSE_ALLOW_NO_AUTH", "").strip() == "1"
        self.supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        self.supabase_anon_key = os.getenv("SUPABASE_ANON_KEY", "").strip()
        self.supabase_enabled = bool(self.supabase_url and self.supabase_anon_key)
        self.cookie_secure = os.getenv("COOKIE_SECURE", "").strip() == "1" or (
            os.getenv("PUBLIC_BASE_URL", "").strip().lower().startswith("https://")
        )
        self.max_upload_mb = max(0, _env_int("MAX_UPLOAD_MB", 500))
        self.max_duration_s = max(1.0, _env_float("MAX_DURATION_S", 600.0))
        self.max_storage_mb = max(0, _env_int("MAX_STORAGE_MB", 350))
        self.max_queued_jobs = max(1, _env_int("MAX_QUEUED_JOBS", 10))
        self.workers = max(1, _env_int("WORKERS", 1))
        self.ffmpeg_timeout_s = max(1, _env_int("FFMPEG_TIMEOUT_S", 300))
        preset = os.getenv("FFMPEG_PRESET", "").strip().lower() or "ultrafast"
        self.ffmpeg_preset = preset if preset in VALID_PRESETS else "ultrafast"
        self.ffmpeg_threads = min(4, max(1, _env_int("FFMPEG_THREADS", 1)))
        self.ffmpeg_crf = min(35, max(14, _env_int("FFMPEG_CRF", 23)))
        self.job_ttl_hours = max(0.0, _env_float("JOB_TTL_HOURS", 72.0))
        self.rate_limit_auth_per_min = max(0, _env_int("RATE_LIMIT_AUTH_PER_MIN", 15))
        self.rate_limit_render_per_min = max(0, _env_int("RATE_LIMIT_RENDER_PER_MIN", 20))
        self.rate_limit_api_per_min = max(0, _env_int("RATE_LIMIT_API_PER_MIN", 180))
        self.font_path = os.getenv("FONT_PATH", "").strip() or "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        self.public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/")
        self.cors_origins = [o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()]
