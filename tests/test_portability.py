"""交付回归。无模型请求，不要求安装 Git 或 Docker。"""
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml

from app import database
from evaluation import runner
from scripts import check_sqlite, review_host, demo

ROOT = Path(__file__).resolve().parents[1]


def test_archive_does_not_inherit_parent_commit(tmp_path, monkeypatch):
    (tmp_path/".git").mkdir()
    package = tmp_path/"archive"
    (package/"app").mkdir(parents=True)
    source = package/"app"/"service.py"
    source.write_bytes(b"one\r\n")
    monkeypatch.setattr(runner, "ROOT", package)
    monkeypatch.setenv("GIT_DIR", str(tmp_path/".git"))
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected Git lookup"))
    first = runner.revision()
    assert first["base"] is None and re.fullmatch("[a-f0-9]{64}", first["source_sha256"])
    source.write_bytes(b"one\n")
    assert runner.revision() == first
    source.write_bytes(b"two\n")
    assert runner.revision()["source_sha256"] != first["source_sha256"]


@pytest.mark.parametrize("failure", [
    FileNotFoundError(), subprocess.CalledProcessError(128, "git"),
    subprocess.TimeoutExpired("git", 3), PermissionError(),
])
def test_git_optional(tmp_path, monkeypatch, failure):
    (tmp_path/".git").mkdir()
    monkeypatch.setattr(runner, "ROOT", tmp_path)

    def fail(cmd, **kwargs):
        assert cmd[:3] == ["git", "--git-dir", str(tmp_path/".git")]
        assert kwargs["check"] and 0 < kwargs["timeout"] <= 3
        raise failure

    monkeypatch.setattr(subprocess, "run", fail)
    result = runner.revision()
    assert result["base"] is None and len(result["source_sha256"]) == 64


def test_git_commit_validation(tmp_path, monkeypatch):
    (tmp_path/".git").write_text("gitdir: test", encoding="ascii")
    monkeypatch.setattr(runner, "ROOT", tmp_path)
    for stdout, expected in [(b"123abcd\n","123abcd"), (b"HEAD",None), (b"bad\n123abcd",None)]:
        monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=stdout))
        assert runner.revision()["base"] == expected


def test_offline_import_does_not_load_model_credentials(tmp_path):
    # 在新进程中拦截配置读取。测试不允许访问开发者的 .env。
    program = """
import dotenv
def forbidden(*args, **kwargs):
    raise AssertionError("offline settings read")
dotenv.dotenv_values = forbidden
from scripts import review_agent, run_agent
from pathlib import Path
run_agent.HOME = Path.cwd()
run_agent.WORK = Path.cwd() / "workspace"
config = run_agent.configure()
assert not config.providers.zhipu.api_key
"""
    env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONUTF8="1")
    for name in list(env):
        if name.startswith(("ZHIPU_", "NANOBOT_")):
            del env[name]
    result = subprocess.run([sys.executable, "-c", program], cwd=tmp_path, env=env,
                            capture_output=True, timeout=30)
    assert result.returncode == 0


def test_sqlite_feature_probe():
    check_sqlite.check()


def test_explicit_model_settings_are_isolated(tmp_path, monkeypatch):
    from scripts import settings
    for name in ("ZHIPU_API_KEY", "ZHIPU_MODEL", "ZHIPU_BASE_URL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(settings, "ROOT", tmp_path)
    # 使用随机合成标识，只验证读取和脱敏，不发送任何请求。
    simulated = os.urandom(20).hex()
    (tmp_path/".env").write_text("ZHIPU_API_KEY="+simulated, encoding="utf8")
    monkeypatch.setenv("ZHIPU_BASE_URL", "invalid")
    settings.online_config.cache_clear()
    try:
        with pytest.raises(SystemExit):
            settings.require_key()
        monkeypatch.delenv("ZHIPU_BASE_URL")
        config = settings.require_key()
        assert config.key == simulated and simulated not in repr(config)
        assert config.model == "glm-4.5-flash"
    finally:
        settings.online_config.cache_clear()


def test_container_manifest():
    config = yaml.safe_load((ROOT/"compose.yaml").read_text("utf8"))
    api = config["services"]["api"]
    assert api["ports"] == ["127.0.0.1:8000:8000"]
    assert api["environment"] == {"EXPENSE_DATA_DIR":"/data"}
    assert api["volumes"] == ["expense-data:/data"] and "expense-data" in config["volumes"]
    docker = (ROOT/"Dockerfile").read_text("utf8")
    assert docker.index("COPY requirements-api") < docker.index("COPY app/") < docker.index("USER 10001:10001")
    assert "HEALTHCHECK" in docker and "/health" in docker
    cmd = json.loads(docker.split("\nCMD ")[1])
    assert cmd[:4] == ["python","-m","uvicorn","app.main:create_app"]
    assert cmd[cmd.index("--workers")+1] == "1" and "--no-access-log" in cmd
    rules = [x for x in (ROOT/".dockerignore").read_text("utf8").splitlines() if x and not x.startswith("#")]
    assert rules[0] == "**"
    for entry in rules[1:]:
        assert re.fullmatch(r"!(requirements-api\.txt|(?:app/(?:tools/)?|scripts/)\w+\.py)", entry)
        assert (ROOT/entry[1:]).is_file()
    pins = (ROOT/"requirements-api.txt").read_text("utf8").lower()
    assert all(word not in pins for word in ("nanobot", "openai", "pywin32", "mcp", "pytest"))


def test_demo_cli_isolated_and_noninteractive(tmp_path):
    path = tmp_path/"模拟 space"/"claims.sqlite3"
    env = dict(os.environ, EXPENSE_DATA_DIR=str(path.parent), PYTHONUTF8="1")
    env.pop("ZHIPU_API_KEY", None)

    def cli(*args, expected=0):
        result = subprocess.run([sys.executable,"-m","scripts.demo",*args], cwd=ROOT, env=env,
                                input="确认提交 B001\n", capture_output=True, encoding="utf8", timeout=45)
        assert result.returncode == expected
        return result.stdout

    cli("init-db")
    key = (path.parent/"jwt.key").read_bytes()
    cli("init-db")
    assert (path.parent/"jwt.key").read_bytes() == key
    cli("chat", expected=2)
    cli("status","bad",expected=2)
    cli("recover","../test",expected=2)
    assert "BX101" in cli("list")
    assert "BX101" not in cli("list","--user","U2")
    assert "已取消" in cli("submit")
    assert review_host.counts(path) == (0,0)


def test_demo_confirm_recover_status(tmp_path, monkeypatch, capsys):
    db = tmp_path/"claims.sqlite3"
    monkeypatch.setattr(demo, "SERVICE_DB", db)
    demo.main(["init-db"])
    monkeypatch.setattr(review_host, "terminal", lambda prompt:"确认提交 B001")
    demo.main(["submit"])
    demo.main(["submit"])
    with database.connection(db) as conn:
        (rid, request), = conn.execute("SELECT review_id,first_request_id FROM reviews")
    assert review_host.counts(db) == (1,3)
    capsys.readouterr()
    demo.main(["status",rid])
    assert "PENDING_REVIEW" in capsys.readouterr().out
    demo.main(["recover",request])
    assert rid in capsys.readouterr().out
    demo.main(["recover",request,"--user","U2"])
    assert rid not in capsys.readouterr().out


def test_chat_read_only_and_exit(tmp_path, monkeypatch):
    from scripts import review_agent, run_agent
    path = tmp_path/"claims.sqlite3"
    database.initialize(path)
    prompts = iter(["查询 B001","exit"])
    closed = []

    class Provider:
        async def _ensure_client(self):
            self.hooks = {"request":[], "response":[]}
            return SimpleNamespace(_client=SimpleNamespace(event_hooks=self.hooks))

        async def aclose(self):
            closed.append(True)

    async def ask(cfg, tools, text, instruction, *, provider):
        assert text == "查询 B001"
        request = httpx.Request("POST", "https://open.bigmodel.cn/mock")
        await provider.hooks["request"][0](request)
        await provider.hooks["response"][0](httpx.Response(200, request=request, json={}))
        assert set(tools.tool_names) == {"mcp_expense_"+name for name in review_host.READ}
        assert "BX101" in await tools.execute("mcp_expense_list_claims", {"batch_id":"B001"})
        return SimpleNamespace(stop_reason="completed", error=None, messages=[], final_content="模拟回答")

    from scripts import settings
    monkeypatch.setattr(settings, "online_config", settings.ModelConfig)
    monkeypatch.setattr(run_agent, "require_key", settings.ModelConfig)
    monkeypatch.setattr(run_agent, "make_provider", lambda cfg: Provider())
    monkeypatch.setattr(review_agent, "question", ask)
    monkeypatch.setattr("builtins.input", lambda _:next(prompts))
    asyncio.run(demo.chat(path, "U1"))
    assert list(prompts) == []
    assert closed == [True] and review_host.counts(path) == (0,0)
