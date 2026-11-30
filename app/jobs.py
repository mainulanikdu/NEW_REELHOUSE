import hashlib
import json
import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .config import Settings
from .media import MediaError, probe
from .pipeline import render
from .schemas import Instructions

log = logging.getLogger("reelhouse")
now_iso = lambda: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class JobStore:
    """One folder per job (data/jobs/<id>/): input file, job.json, output.mp4. Survives restarts."""

    def __init__(self, settings: Settings):
        self.s = settings
        self.root = settings.data_dir / "jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self._last_cleanup = 0.0

    def new_id(self) -> str:
        return "rj_" + uuid.uuid4().hex[:8]

    def dir(self, jid: str) -> Path:
        return self.root / jid

    def get(self, jid: str) -> Optional[dict]:
        f = self.dir(jid) / "job.json"
        try:
            return json.loads(f.read_text())
        except (OSError, ValueError):
            return None

    def save(self, jid: str, data: dict) -> None:
        with self.lock:
            f = self.dir(jid) / "job.json"
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, f)

    def update(self, jid: str, **fields) -> None:
        with self.lock:
            d = self.get(jid) or {}
            d.update(fields)
            self.save(jid, d)

    def recover_and_cleanup(self) -> None:
        now = time.time()
        ttl_s = self.s.job_ttl_hours * 3600
        for d in list(self.root.iterdir()):
            if not d.is_dir():
                continue
            job = self.get(d.name)
            if job is None:
                shutil.rmtree(d, ignore_errors=True)
                continue
            if job["status"] in ("queued", "rendering"):
                job.update(status="failed", error="Service restarted before this job finished. Submit it again.", finished_at=now_iso())
                self.save(d.name, job)
            elif now - d.stat().st_mtime > ttl_s:
                shutil.rmtree(d, ignore_errors=True)
        self._last_cleanup = now

    def active_count(self) -> int:
        count = 0
        for d in list(self.root.iterdir()):
            if not d.is_dir():
                continue
            job = self.get(d.name)
            if job and job.get("status") in ("queued", "rendering"):
                count += 1
        return count

    def list_recent(self, owner_id: Optional[str] = None, limit: int = 12) -> list:
        items = []
        for d in list(self.root.iterdir()):
            if not d.is_dir():
                continue
            job = self.get(d.name)
            if not job:
                continue
            if owner_id is not None and job.get("owner_id") != owner_id:
                continue
            items.append(job)
        items.sort(key=lambda j: j.get("created_at") or "", reverse=True)
        return items[:limit]

    def _dir_size(self, path: Path) -> int:
        total = 0
        try:
            for p in path.rglob("*"):
                if p.is_file():
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def enforce_disk_budget(self, keep_jid: Optional[str] = None) -> None:
        limit_mb = self.s.max_storage_mb
        if limit_mb <= 0:
            return
        limit_bytes = limit_mb * 1048576
        entries = []
        total = 0
        for d in list(self.root.iterdir()):
            if not d.is_dir():
                continue
            size = self._dir_size(d)
            total += size
            job = self.get(d.name)
            active = bool(job and job.get("status") in ("queued", "rendering"))
            try:
                mtime = d.stat().st_mtime
            except OSError:
                mtime = 0.0
            entries.append((mtime, d, size, active))
        if total <= limit_bytes:
            return
        entries.sort(key=lambda item: item[0])
        for _, d, size, active in entries:
            if total <= limit_bytes:
                break
            if active or (keep_jid and d.name == keep_jid):
                continue
            shutil.rmtree(d, ignore_errors=True)
            total -= size

    def cleanup_expired(self, min_interval_s: float = 60.0) -> None:
        now = time.time()
        if now - self._last_cleanup < min_interval_s:
            return
        self._last_cleanup = now
        ttl_s = self.s.job_ttl_hours * 3600
        orphan_grace_s = max(3600.0, ttl_s)
        for d in list(self.root.iterdir()):
            if not d.is_dir():
                continue
            try:
                age = now - d.stat().st_mtime
            except OSError:
                continue
            job = self.get(d.name)
            if job is None:
                if age > orphan_grace_s:
                    shutil.rmtree(d, ignore_errors=True)
                continue
            if job["status"] not in ("queued", "rendering") and age > ttl_s:
                shutil.rmtree(d, ignore_errors=True)
        self.enforce_disk_budget()


class Worker:
    def __init__(self, store: JobStore, settings: Settings):
        self.store, self.s = store, settings
        self.pool = ThreadPoolExecutor(max_workers=settings.workers, thread_name_prefix="render")

    def submit(self, jid: str, ins: Instructions, src: Path) -> None:
        self.pool.submit(self._run, jid, ins, src)

    def shutdown(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _run(self, jid: str, ins: Instructions, src: Path) -> None:
        st, last = self.store, [-1]

        def progress(f: float) -> None:
            pct = int(f * 100)
            if pct != last[0]:
                last[0] = pct
                st.update(jid, progress=pct)

        try:
            st.update(jid, status="rendering", progress=0)
            out = render(src, st.dir(jid), ins, self.s, progress)
            h = hashlib.sha256()
            with open(out, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            info = probe(out)
            src.unlink(missing_ok=True)
            st.update(jid, status="completed", progress=100, error=None, duration_s=round(info["duration"], 3),
                      output_sha256=h.hexdigest(), finished_at=now_iso())
            log.info("job %s completed (%.2fs)", jid, info["duration"])
        except MediaError as e:
            log.warning("job %s failed: %s", jid, e)
            src.unlink(missing_ok=True)
            st.update(jid, status="failed", error=str(e), finished_at=now_iso())
        except Exception as e:  # unexpected
            log.exception("job %s crashed", jid)
            src.unlink(missing_ok=True)
            st.update(jid, status="failed", error=f"Internal error: {type(e).__name__}: {e}", finished_at=now_iso())
        finally:
            st.cleanup_expired()
            st.enforce_disk_budget(keep_jid=jid)
