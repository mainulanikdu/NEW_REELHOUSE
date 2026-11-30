"""Integration tests: real ffmpeg, real uploads, real rendered MP4 files. Run: pytest -v"""
import json
import subprocess
import time

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.media import probe

KEY = {"Authorization": "Bearer test-key"}


@pytest.fixture(scope="session")
def samples(tmp_path_factory):
    d = tmp_path_factory.mktemp("samples")
    mp4, mov = d / "sample.mp4", d / "sample.mov"
    # 10s, 640x360: 4s red "intro" then 6s test pattern (hard scene change at 4s) + sine audio
    base = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=red:s=640x360:d=4:r=25",
            "-f", "lavfi", "-i", "testsrc2=s=640x360:d=6:r=25", "-f", "lavfi", "-i", "sine=d=10",
            "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-map", "2:a",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"]
    subprocess.run([*base, str(mp4)], check=True)
    subprocess.run([*base, "-f", "mov", str(mov)], check=True)
    (d / "fake.mp4").write_text("this is not a video")
    return d


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    with TestClient(create_app()) as c:
        yield c


def ins(*ops):
    return json.dumps({"schema_version": "1.0", "video_id": "v1", "operations": list(ops)})


def submit(client, path, instructions, ctype="video/mp4", name=None):
    with open(path, "rb") as f:
        return client.post("/v1/render-jobs", headers=KEY, data={"instructions": instructions},
                           files={"video": (name or path.name, f, ctype)})


def wait(client, jid, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get(f"/v1/render-jobs/{jid}", headers=KEY).json()
        if j["status"] in ("completed", "failed"):
            return j
        time.sleep(0.3)
    raise AssertionError("job timed out")


def render_ok(client, path, instructions, **kw):
    r = submit(client, path, instructions, **kw)
    assert r.status_code == 202, r.text
    assert set(r.json()) == {"job_id", "status", "created_at"} and r.json()["status"] == "queued"
    j = wait(client, r.json()["job_id"])
    assert j["status"] == "completed", j
    out = client.get(j["output_url"], headers=KEY)
    assert out.status_code == 200 and out.headers["content-type"] == "video/mp4"
    assert out.content[4:8] == b"ftyp"  # real MP4 container
    return j, out.content


def info_of(tmp_path, content):
    p = tmp_path / "out.mp4"
    p.write_bytes(content)
    return probe(p), p


def test_health_and_auth(client):
    assert client.get("/health").status_code == 401
    r = client.get("/health", headers=KEY)
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["ffmpeg"]


def test_intro_explicit(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mp4", ins({"op": "shorten_segment", "segment": "intro", "target_duration_s": 2, "segment_end_s": 4}))
    i, _ = info_of(tmp_path, c)
    assert abs(i["duration"] - 8) < 0.3 and abs(j["duration_s"] - i["duration"]) < 0.05 and len(j["output_sha256"]) == 64


def test_intro_scene_detect(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mp4", ins({"op": "shorten_segment", "segment": "intro", "target_duration_s": 2, "segment_end_s": None, "detect": "scene_change", "keep": "last"}))
    assert abs(info_of(tmp_path, c)[0]["duration"] - 8) < 0.4


def test_outro(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mp4", ins({"op": "shorten_segment", "segment": "outro", "target_duration_s": 1, "segment_start_s": 7, "keep": "first"}))
    assert abs(info_of(tmp_path, c)[0]["duration"] - 8) < 0.3


def test_cut_range_mov_input(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mov", ins({"op": "cut_range", "start": 2, "end": 5}), ctype="video/quicktime")
    i, _ = info_of(tmp_path, c)
    assert abs(i["duration"] - 7) < 0.3 and i["has_audio"]


def test_reframe_916(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mp4", ins({"op": "reframe", "aspect": "9:16"}))
    i, _ = info_of(tmp_path, c)
    assert (i["width"], i["height"]) == (1080, 1920)


def frame(path, t):
    return subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1", "-vf", "crop=iw:ih*0.4:0:ih*0.6",
                           "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, check=True).stdout


def test_text_caption_is_burned_in(client, samples, tmp_path):
    cap = {"op": "overlay_text", "text": "Hello REELHOUSE caption", "at": 0, "duration": 3, "style": "bold-yellow"}
    late = dict(cap, at=8)
    _, a = render_ok(client, samples / "sample.mp4", ins(cap))
    _, b = render_ok(client, samples / "sample.mp4", ins(late))
    (tmp_path / "a.mp4").write_bytes(a)
    (tmp_path / "b.mp4").write_bytes(b)
    assert frame(tmp_path / "a.mp4", 1) != frame(tmp_path / "b.mp4", 1)   # caption visible only in a at t=1
    assert frame(tmp_path / "a.mp4", 5) == frame(tmp_path / "a.mp4", 5)


def test_manual_captions_with_special_chars(client, samples):
    render_ok(client, samples / "sample.mp4", ins({"op": "captions", "source": "manual", "segments": [{"start": 0, "end": 2, "text": "50% off: it's \"live\" now"}]}))


def test_chained_operations(client, samples, tmp_path):
    j, c = render_ok(client, samples / "sample.mp4", ins(
        {"op": "shorten_segment", "segment": "intro", "target_duration_s": 2, "segment_end_s": 4},
        {"op": "cut_range", "start": 1, "end": 3},
        {"op": "reframe", "aspect": "9:16", "mode": "pad"},
        {"op": "overlay_text", "text": "Done", "at": 0, "duration": 1}))
    i, _ = info_of(tmp_path, c)
    assert abs(i["duration"] - 6) < 0.4 and (i["width"], i["height"]) == (1080, 1920)


@pytest.mark.parametrize("body,code,err", [
    ("{not json", 422, "invalid_json"),
    (json.dumps({"schema_version": "2.0", "operations": []}), 422, "invalid_instructions"),
    (ins({"op": "cut_range", "start": 5, "end": 2}), 422, "invalid_instructions"),
    (ins({"op": "cut_range", "start": 1, "end": 2, "bogus": 1}), 422, "invalid_instructions"),
    (ins({"op": "shorten_segment", "segment": "intro", "target_duration_s": -1}), 422, "invalid_instructions"),
    (ins({"op": "remove_silence"}, {"op": "speed"}), 422, "unsupported_operation"),
    (ins({"op": "captions", "source": "auto_transcribe"}), 422, "unsupported_operation"),
    (ins({"op": "captions", "source": "manual"}), 422, "invalid_instructions"),
])
def test_validation_errors(client, samples, body, code, err):
    r = submit(client, samples / "sample.mp4", body)
    assert r.status_code == code and r.json()["error"] == err, r.text


def test_unsupported_lists_operations(client, samples):
    r = submit(client, samples / "sample.mp4", ins({"op": "remove_silence"}, {"op": "speed"}, {"op": "cut_range", "start": 1, "end": 2}))
    assert r.json()["operations"] == ["remove_silence", "speed"]


def test_bad_uploads(client, samples):
    ok = ins({"op": "cut_range", "start": 1, "end": 2})
    assert submit(client, samples / "fake.mp4", ok).json()["error"] == "invalid_video"       # not really a video
    assert submit(client, samples / "sample.mp4", ok, name="x.avi").json()["error"] == "invalid_video"  # wrong extension
    assert submit(client, samples / "sample.mp4", ok, ctype="text/plain").status_code == 422
    assert client.post("/v1/render-jobs", headers=KEY, data={"instructions": ok}).status_code == 422  # no file


def test_render_time_failure_reports_error(client, samples):
    r = submit(client, samples / "sample.mp4", ins({"op": "cut_range", "start": 50, "end": 60}))
    j = wait(client, r.json()["job_id"])
    assert j["status"] == "failed" and "beyond the video duration" in j["error"] and j["output_url"] is None
    assert client.get(f"/v1/render-jobs/{j['job_id']}/output", headers=KEY).status_code == 409


def test_unknown_job_and_bad_id(client):
    assert client.get("/v1/render-jobs/rj_00000000", headers=KEY).status_code == 404
    assert client.get("/v1/render-jobs/..%2F..%2Fetc", headers=KEY).status_code == 404


def test_upload_too_large(tmp_path, monkeypatch, samples):
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "d"))
    monkeypatch.setenv("MAX_UPLOAD_MB", "0")
    with TestClient(create_app()) as c:
        r = submit(c, samples / "sample.mp4", ins({"op": "cut_range", "start": 1, "end": 2}))
        assert r.status_code == 413 and r.json()["error"] == "file_too_large"


def test_whitespace_text_rejected(client, samples):
    r1 = submit(client, samples / "sample.mp4", ins({"op": "overlay_text", "text": "   ", "at": 0, "duration": 2}))
    assert r1.status_code == 422 and r1.json()["error"] == "invalid_instructions"
    r2 = submit(client, samples / "sample.mp4", ins({"op": "captions", "source": "manual", "segments": [{"start": 0, "end": 2, "text": "\t  "}]}))
    assert r2.status_code == 422 and r2.json()["error"] == "invalid_instructions"


def test_missing_output_returns_404(tmp_path, monkeypatch, samples):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    with TestClient(create_app()) as c:
        j, _ = render_ok(c, samples / "sample.mp4", ins({"op": "cut_range", "start": 1, "end": 2}))
        jdir = data_dir / "jobs" / j["job_id"]
        assert not list(jdir.glob("input.*"))
        assert not list(jdir.glob("step*.mp4"))
        (jdir / "output.mp4").unlink()
        r = c.get(f"/v1/render-jobs/{j['job_id']}/output", headers=KEY)
        assert r.status_code == 404 and r.json()["error"] == "not_found"


def test_outro_beyond_duration_error_and_temp_cleanup(tmp_path, monkeypatch, samples):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    with TestClient(create_app()) as c:
        r = submit(c, samples / "sample.mp4", ins({"op": "shorten_segment", "segment": "outro", "target_duration_s": 1, "segment_start_s": 25}))
        j = wait(c, r.json()["job_id"])
        assert j["status"] == "failed" and "beyond the video duration" in j["error"]
        jdir = data_dir / "jobs" / j["job_id"]
        assert not list(jdir.glob("input.*"))
        assert not list(jdir.glob("step*.mp4"))


def test_studio_ui_and_no_auth_mode_and_blank_env(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    orphan = data_dir / "jobs" / "rj_deadbeef"
    orphan.mkdir(parents=True)
    (orphan / "input.mp4").write_bytes(b"partial")
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("REELHOUSE_ALLOW_NO_AUTH", "1")
    monkeypatch.setenv("DATA_DIR", str(data_dir))
    monkeypatch.setenv("MAX_UPLOAD_MB", "")
    monkeypatch.setenv("WORKERS", " ")
    with TestClient(create_app()) as c:
        assert not orphan.exists()
        h = c.get("/health")
        assert h.status_code == 200 and h.json()["status"] == "ok" and h.json()["auth_required"] is False
        ui = c.get("/")
        assert ui.status_code == 200 and "text/html" in ui.headers["content-type"]
        assert ui.headers.get("x-content-type-options") == "nosniff"
        css = c.get("/static/styles.css")
        js = c.get("/static/app.js")
        assert css.status_code == 200 and "text/css" in css.headers["content-type"]
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]


def test_low_ram_enc_defaults_and_font_fallback(tmp_path, monkeypatch, samples):
    from app.config import Settings
    from app.pipeline import build_enc_args

    monkeypatch.setenv("API_KEY", "test-key")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("FONT_PATH", "/nonexistent/does-not-exist.ttf")
    s = Settings()
    enc = build_enc_args(s)
    assert enc[enc.index("-preset") + 1] == "ultrafast"
    assert enc[enc.index("-threads") + 1] == "1"

    with TestClient(create_app()) as c:
        j, _ = render_ok(c, samples / "sample.mp4", ins({"op": "overlay_text", "text": "Fallback font works", "at": 0, "duration": 2}))
        assert j["status"] == "completed"


def test_ffmpeg_timeout_and_exact_error_capture():
    from app.media import MediaError, run_ffmpeg

    with pytest.raises(MediaError) as exc_fail:
        run_ffmpeg(["-i", "/nonexistent/no_such_video.mp4", "-f", "null", "-"], 1.0, lambda _: None, timeout=15)
    assert "ffmpeg failed (exit" in str(exc_fail.value)
    assert "no_such_video.mp4" in str(exc_fail.value)

    with pytest.raises(MediaError) as exc_timeout:
        run_ffmpeg(["-re", "-f", "lavfi", "-i", "color=c=black:s=64x64:d=10:r=5", "-f", "null", "-"], 10.0, lambda _: None, timeout=1)
    assert "timed out after 1s" in str(exc_timeout.value)


class _FakeSupabaseAuth:
    def __init__(self):
        self.users = {}
        self.tokens = {}

    async def signup(self, email: str, password: str):
        uid = f"usr_{len(self.users) + 1}"
        user = {"id": uid, "email": email, "created_at": "2026-01-01T00:00:00Z"}
        self.users[email] = (password, user)
        tok = f"tok_{uid}"
        self.tokens[tok] = user
        return {"user": user, "access_token": tok, "refresh_token": f"ref_{uid}", "expires_in": 3600, "needs_email_confirmation": False}

    async def login(self, email: str, password: str):
        from app.auth import AuthError
        entry = self.users.get(email)
        if not entry or entry[0] != password:
            raise AuthError(401, "invalid_credentials", "Invalid email or password")
        user = entry[1]
        tok = f"tok_{user['id']}"
        self.tokens[tok] = user
        return {"user": user, "access_token": tok, "refresh_token": f"ref_{user['id']}", "expires_in": 3600}

    async def refresh(self, refresh_token: str):
        from app.auth import AuthError
        raise AuthError(401, "session_expired", "expired")

    async def verify_token(self, access_token: str):
        return self.tokens.get(access_token)

    async def logout(self, access_token: str):
        self.tokens.pop(access_token, None)


def test_supabase_auth_flow_and_user_isolation(tmp_path, monkeypatch, samples):
    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.delenv("REELHOUSE_ALLOW_NO_AUTH", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CORS_ORIGINS", "https://studio.example.com")
    fake_sb = _FakeSupabaseAuth()

    with TestClient(create_app(supabase_client=fake_sb)) as c:
        # Public liveness & config work without auth
        assert c.get("/healthz").status_code == 200
        cfg = c.get("/auth/config").json()
        assert cfg["auth_mode"] == "supabase" and cfg["supabase_enabled"] is True

        # Protected routes reject unauthenticated requests
        assert c.get("/health").status_code == 401
        assert c.get("/v1/render-jobs").status_code == 401

        # Input validation on signup
        assert c.post("/auth/signup", json={"email": "bad-email", "password": "password123"}).status_code == 422
        assert c.post("/auth/signup", json={"email": "a@example.com", "password": "short"}).status_code == 422

        # User A signup sets HttpOnly session cookie and unlocks protected APIs
        s1 = c.post("/auth/signup", json={"email": "alice@example.com", "password": "password123"})
        assert s1.status_code == 200 and s1.json()["authenticated"] is True
        assert c.get("/auth/me").json()["user"]["email"] == "alice@example.com"
        assert c.get("/health").status_code == 200

        # Submit render job as Alice
        with open(samples / "sample.mp4", "rb") as fh:
            rj = c.post(
                "/v1/render-jobs",
                data={"instructions": ins({"op": "cut_range", "start": 1, "end": 2})},
                files={"video": ("sample.mp4", fh, "video/mp4")},
            )
        assert rj.status_code == 202
        alice_jid = rj.json()["job_id"]
        assert any(j["job_id"] == alice_jid for j in c.get("/v1/render-jobs").json()["jobs"])

        # Logout revokes session
        assert c.post("/auth/logout").status_code == 200
        assert c.get("/auth/me").json()["authenticated"] is False
        assert c.get("/v1/render-jobs").status_code == 401

        # User B cannot access User A's job
        s2 = c.post("/auth/signup", json={"email": "bob@example.com", "password": "password123"})
        assert s2.status_code == 200
        assert c.get(f"/v1/render-jobs/{alice_jid}").status_code == 404
        assert c.get("/v1/render-jobs").json()["jobs"] == []

        # Strict CORS & security headers
        cors = c.get("/healthz", headers={"Origin": "https://studio.example.com"})
        assert cors.headers.get("access-control-allow-origin") == "https://studio.example.com"
        assert cors.headers.get("access-control-allow-credentials") == "true"
        assert cors.headers.get("x-content-type-options") == "nosniff"
        bad_cors = c.get("/healthz", headers={"Origin": "https://evil.example.com"})
        assert "access-control-allow-origin" not in bad_cors.headers


def test_rate_limiting_and_disk_budget_eviction(tmp_path, monkeypatch):
    from app.config import Settings
    from app.jobs import JobStore

    monkeypatch.delenv("API_KEY", raising=False)
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RATE_LIMIT_AUTH_PER_MIN", "2")
    fake_sb = _FakeSupabaseAuth()

    with TestClient(create_app(supabase_client=fake_sb)) as c:
        assert c.post("/auth/login", json={"email": "x@example.com", "password": "wrong"}).status_code == 401
        assert c.post("/auth/login", json={"email": "x@example.com", "password": "wrong"}).status_code == 401
        r3 = c.post("/auth/login", json={"email": "x@example.com", "password": "wrong"})
        assert r3.status_code == 429 and r3.json()["error"] == "rate_limited"
        assert int(r3.headers["retry-after"]) >= 1

    # Disk budget eviction removes oldest completed job when exceeding MAX_STORAGE_MB
    monkeypatch.setenv("MAX_STORAGE_MB", "1")
    store = JobStore(Settings())
    old_dir = store.dir("rj_00000001")
    new_dir = store.dir("rj_00000002")
    old_dir.mkdir(parents=True)
    new_dir.mkdir(parents=True)
    store.save("rj_00000001", {"job_id": "rj_00000001", "status": "completed"})
    store.save("rj_00000002", {"job_id": "rj_00000002", "status": "completed"})
    (old_dir / "output.mp4").write_bytes(b"0" * (700 * 1024))
    (new_dir / "output.mp4").write_bytes(b"1" * (700 * 1024))
    import os
    os.utime(old_dir, (1_000_000, 1_000_000))
    store.enforce_disk_budget(keep_jid="rj_00000002")
    assert not old_dir.exists()
    assert new_dir.exists()



