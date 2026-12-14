"""Unit tests for ``writer.alerts`` and the fallback in ``writer.llm.call_llm``.

The clock, the notifier and ``litellm.completion`` are replaced, so no
osascript process starts and no network call is made.
"""

from __future__ import annotations

import subprocess

import pytest

from openchronicle.config import AlertsConfig, Config, ModelConfig
from openchronicle.writer import alerts
from openchronicle.writer import llm as llm_mod

PORTKEY = ModelConfig(
    model="openai/claude-haiku", base_url="https://api.portkey.ai/v1",
    api_key="pk", api_key_env="", fallback="ollama",
)
OLLAMA = ModelConfig(
    model="ollama_chat/qwen", base_url="http://localhost:11434",
    api_key_env="", extra_params={"think": False},
)
MSGS = [{"role": "user", "content": "p"}]


class _Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, minutes: float) -> None:
        self.now += minutes * 60


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch):
    alerts.reset()
    llm_mod._primary_down_until.clear()
    clock = _Clock()
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(alerts.time, "time", clock)
    monkeypatch.setattr(llm_mod.time, "time", clock)
    monkeypatch.setattr(alerts, "_notify", lambda title, msg: sent.append((title, msg)))
    monkeypatch.delenv("OPENCHRONICLE_LLM_MOCK", raising=False)
    yield clock, sent
    alerts.reset()
    llm_mod._primary_down_until.clear()


def _cfg(**models: ModelConfig) -> Config:
    return Config(models=models, alerts=AlertsConfig(after_minutes=10, repeat_hours=24))


class _Litellm:
    """Fake litellm.completion: per api_base, an error to raise or None to answer."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import litellm

        self.errors: dict[str, Exception | None] = {}
        self.calls: list[dict] = []
        monkeypatch.setattr(litellm, "completion", self)

    def __call__(self, **kwargs):
        self.calls.append(kwargs)
        error = self.errors.get(kwargs.get("api_base"))
        if error is not None:
            raise error
        return f"answer from {kwargs.get('api_base')}"


BUDGET = RuntimeError("Portkey Usage Limits Policy 7a3c Exceeded for value key metadata._user:x")


def test_route_label() -> None:
    assert llm_mod.route_label(PORTKEY) == "Portkey"
    assert llm_mod.route_label(OLLAMA) == "Ollama"
    assert llm_mod.route_label(ModelConfig(model="gpt-5.4-nano", base_url="https://gw.example/v1")) == "gw.example"
    assert llm_mod.route_label(ModelConfig(model="anthropic/claude-haiku")) == "anthropic"


def test_primary_answers_when_it_works(env, monkeypatch) -> None:
    fake = _Litellm(monkeypatch)
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)
    assert llm_mod.call_llm(cfg, "timeline", messages=MSGS) == "answer from https://api.portkey.ai/v1"
    assert len(fake.calls) == 1


def test_fallback_answers_when_primary_raises(env, monkeypatch) -> None:
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)

    assert llm_mod.call_llm(cfg, "timeline", messages=MSGS) == "answer from http://localhost:11434"
    assert [c["api_base"] for c in fake.calls] == ["https://api.portkey.ai/v1", "http://localhost:11434"]
    assert fake.calls[1]["think"] is False
    assert "extra_headers" not in fake.calls[1]


def test_failing_primary_is_skipped_then_retried(env, monkeypatch) -> None:
    clock, _ = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)

    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    clock.advance(2)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert [c["api_base"] for c in fake.calls][-1:] == ["http://localhost:11434"]
    assert len(fake.calls) == 3  # second call skipped Portkey

    clock.advance(4)
    fake.errors.clear()
    assert llm_mod.call_llm(cfg, "timeline", messages=MSGS) == "answer from https://api.portkey.ai/v1"


def test_stage_without_fallback_raises(env, monkeypatch) -> None:
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    classifier = ModelConfig(**{**PORTKEY.__dict__, "fallback": ""})
    cfg = _cfg(default=PORTKEY, classifier=classifier, ollama=OLLAMA)
    with pytest.raises(RuntimeError):
        llm_mod.call_llm(cfg, "classifier", messages=MSGS)
    assert len(fake.calls) == 1


def test_both_routes_failing_raises_the_last_error(env, monkeypatch) -> None:
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    fake.errors["http://localhost:11434"] = ConnectionError("Connection refused")
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)
    with pytest.raises(ConnectionError):
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)


def test_alert_after_threshold_names_the_fallback_then_repeats_daily(env, monkeypatch) -> None:
    clock, sent = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, reducer=PORTKEY, ollama=OLLAMA)

    llm_mod.call_llm(cfg, "timeline", messages=MSGS)  # minute 0: Portkey fails
    clock.advance(2)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)  # minute 2: Portkey skipped
    clock.advance(3)
    llm_mod.call_llm(cfg, "reducer", messages=MSGS)   # minute 5: retry fails
    assert sent == []

    clock.advance(5)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)  # minute 10: retry fails, alert
    assert len(sent) == 1
    title, msg = sent[0]
    assert title == "OpenChronicle: Portkey unavailable"
    assert "the usage budget is used up" in msg
    assert "Calls for reducer, timeline go to Ollama instead." in msg

    for _ in range(12):  # retries every 5 min for an hour: no repeat yet
        clock.advance(5)
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert len(sent) == 1

    clock.advance(24 * 60)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert [t for t, _ in sent] == [
        "OpenChronicle: Portkey unavailable",
        "OpenChronicle: Portkey still unavailable",
    ]

    clock.advance(5)
    fake.errors.clear()
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert sent[-1][0] == "OpenChronicle: Portkey working again"
    assert "after 25 h 15 min of failures" in sent[-1][1]


def test_alert_says_summaries_degrade_when_nothing_answers(env, monkeypatch) -> None:
    clock, sent = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    fake.errors["http://localhost:11434"] = ConnectionError("Connection refused")
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)

    for _ in range(3):
        with pytest.raises(ConnectionError):
            llm_mod.call_llm(cfg, "timeline", messages=MSGS)
        clock.advance(6)

    titles = [t for t, _ in sent]
    assert "OpenChronicle: Ollama unavailable" in titles
    assert "OpenChronicle: Portkey unavailable" in titles
    ollama_msg = next(m for t, m in sent if "Ollama" in t)
    assert "the server can't be reached" in ollama_msg
    assert "Calls for timeline fail with nothing to answer them" in ollama_msg


def test_alert_separates_stages_with_and_without_a_fallback(env, monkeypatch) -> None:
    clock, sent = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    classifier = ModelConfig(**{**PORTKEY.__dict__, "fallback": ""})
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, classifier=classifier, ollama=OLLAMA)

    with pytest.raises(RuntimeError):
        llm_mod.call_llm(cfg, "classifier", messages=MSGS)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    clock.advance(10)
    with pytest.raises(RuntimeError):
        llm_mod.call_llm(cfg, "classifier", messages=MSGS)

    (title, msg), = sent
    assert title == "OpenChronicle: Portkey unavailable"
    assert "Calls for timeline go to Ollama instead." in msg
    assert "Calls for classifier fail with nothing to answer them" in msg


# ─── start_app ──────────────────────────────────────────────────────────────

OLLAMA_APP = ModelConfig(**{**OLLAMA.__dict__, "start_app": "Ollama"})
REFUSED = ConnectionError("[Errno 61] Connection refused")


@pytest.fixture
def app_env(env, monkeypatch: pytest.MonkeyPatch):
    clock, sent = env
    llm_mod._app_started_at.clear()
    opened: list[list[str]] = []
    server = {"up": False}

    def fake_run(cmd, **kwargs):
        opened.append(cmd)
        server["up"] = True

    monkeypatch.setattr(llm_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(llm_mod, "_server_accepts", lambda url, timeout=1.0: server["up"])
    monkeypatch.setattr(llm_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(llm_mod, "_APP_START_WAIT_SECONDS", 0.05)
    yield clock, sent, opened, server
    llm_mod._app_started_at.clear()


class _Refusing(_Litellm):
    """Fake litellm whose Ollama calls are refused while the fake server is down."""

    def __init__(self, monkeypatch, server) -> None:
        super().__init__(monkeypatch)
        self.server = server

    def __call__(self, **kwargs):
        if kwargs.get("api_base") == "http://localhost:11434" and not self.server["up"]:
            self.calls.append(kwargs)
            raise REFUSED
        return super().__call__(**kwargs)


def test_refused_fallback_opens_the_app_and_retries(app_env, monkeypatch) -> None:
    clock, sent, opened, server = app_env
    fake = _Refusing(monkeypatch, server)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA_APP)

    assert llm_mod.call_llm(cfg, "timeline", messages=MSGS) == "answer from http://localhost:11434"
    assert opened == [["open", "-a", "Ollama"]]
    assert [c["api_base"] for c in fake.calls] == [
        "https://api.portkey.ai/v1", "http://localhost:11434", "http://localhost:11434",
    ]
    clock.advance(11)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert all("Ollama unavailable" not in t for t, _ in sent)


def test_app_is_not_opened_when_the_server_is_up(app_env, monkeypatch) -> None:
    _, _, opened, server = app_env
    server["up"] = True
    fake = _Litellm(monkeypatch)
    fake.errors["http://localhost:11434"] = TimeoutError("Request timed out")
    cfg = _cfg(default=OLLAMA_APP, timeline=OLLAMA_APP)
    with pytest.raises(TimeoutError):
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert opened == []


def test_app_is_opened_at_most_once_per_five_minutes(app_env, monkeypatch) -> None:
    clock, _, opened, server = app_env

    def fake_run(cmd, **kwargs):  # the app opens but its server never comes up
        opened.append(cmd)

    monkeypatch.setattr(llm_mod.subprocess, "run", fake_run)
    fake = _Refusing(monkeypatch, server)
    cfg = _cfg(default=OLLAMA_APP, timeline=OLLAMA_APP)

    for _ in range(3):
        with pytest.raises(ConnectionError):
            llm_mod.call_llm(cfg, "timeline", messages=MSGS)
        clock.advance(2)
    assert len(opened) == 1
    clock.advance(4)
    with pytest.raises(ConnectionError):
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert len(opened) == 2


def test_model_without_start_app_never_opens_anything(app_env, monkeypatch) -> None:
    _, _, opened, server = app_env
    _Refusing(monkeypatch, server)
    cfg = _cfg(default=OLLAMA, timeline=OLLAMA)
    with pytest.raises(ConnectionError):
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert opened == []


def test_success_before_the_threshold_sends_nothing(env, monkeypatch) -> None:
    clock, sent = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = _cfg(default=PORTKEY, timeline=PORTKEY, ollama=OLLAMA)
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    clock.advance(6)
    fake.errors.clear()
    llm_mod.call_llm(cfg, "timeline", messages=MSGS)
    assert sent == []


def test_disabled_alerts_send_nothing(env, monkeypatch) -> None:
    clock, sent = env
    fake = _Litellm(monkeypatch)
    fake.errors["https://api.portkey.ai/v1"] = BUDGET
    cfg = Config(models={"default": PORTKEY, "ollama": OLLAMA}, alerts=AlertsConfig(enabled=False))
    for _ in range(4):
        llm_mod.call_llm(cfg, "timeline", messages=MSGS)
        clock.advance(6)
    assert sent == []


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ("Portkey Usage Limits Policy 7a3c Exceeded for value key metadata._user:x", "usage budget"),
        ("Portkey Error: Invalid API Key. Error Code: 03", "API key was rejected"),
        ("azure-openai error: Too Many Requests", "rate limiting"),
        ("OpenAIException - Connection error.", "can't be reached"),
        ("[Errno 61] Connection refused", "can't be reached"),
        ("something odd", "calls fail with RuntimeError"),
    ],
)
def test_describe(error: str, kind: str) -> None:
    assert kind in alerts.describe(RuntimeError(error))


# ─── delivery ───────────────────────────────────────────────────────────────

def _install_fake_app(root) -> None:
    exe = root / alerts.ALERTS_APP / "Contents" / "MacOS" / "openchronicle-agent"
    exe.parent.mkdir(parents=True)
    exe.write_text("")


@pytest.fixture
def deliver_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENCHRONICLE_ROOT", str(tmp_path))
    runs: list[list[str]] = []
    app_error = {"text": ""}

    def fake_run(cmd, **kwargs):
        runs.append(cmd)
        if cmd[0] == "open" and app_error["text"]:
            err = cmd[cmd.index("--stderr") + 1]
            with open(err, "w") as fh:
                fh.write(app_error["text"])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(alerts.subprocess, "run", fake_run)
    return tmp_path, runs, app_error


def test_delivery_uses_the_alerts_app_when_installed(deliver_env) -> None:
    root, runs, _ = deliver_env
    _install_fake_app(root)
    alerts._deliver("OpenChronicle: Portkey unavailable", "msg")
    (cmd,) = runs
    assert cmd[:6] == ["open", "-n", "-g", "-W", "-a", str(root / alerts.ALERTS_APP)]
    assert cmd[-4:] == ["--args", "--notify", "Portkey unavailable", "msg"]


def test_delivery_falls_back_to_osascript_when_the_app_reports_an_error(deliver_env) -> None:
    root, runs, app_error = deliver_env
    _install_fake_app(root)
    app_error["text"] = "authorization failed: Notifications are not allowed for this application"
    alerts._deliver("OpenChronicle: Portkey unavailable", "msg")
    assert [c[0] for c in runs] == ["open", "osascript"]
    assert runs[1][-2:] == ["OpenChronicle: Portkey unavailable", "msg"]


def test_delivery_uses_osascript_without_the_app(deliver_env) -> None:
    _, runs, _ = deliver_env
    alerts._deliver("OpenChronicle: Ollama unavailable", "msg")
    assert [c[0] for c in runs] == ["osascript"]
