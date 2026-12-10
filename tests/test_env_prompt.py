""".env 허용을 기다리며 끝난 작업을 작은 창으로 묻는다 (EnvPromptScreen).

실제 worker 는 띄우지 않는다: 작업 상태는 store 로 직접 만들고(실행 중은 살아 있는 pid 로), 허용(jobs.set_env_access)은
호출 인자만 기록한다. 1초 갱신은 app._tick() 을 직접 불러 진행한다.
"""

import asyncio
import os
import subprocess
import time

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Label  # noqa: E402

from coliday import config, guard, jobs, tui  # noqa: E402
from coliday.store import Store  # noqa: E402
from coliday.tui import (  # noqa: E402
    ENV_PROMPT_EXCERPT_CHARS, ENV_PROMPT_EXCERPT_LINES, ColidayApp, ConfirmScreen, EnvBar, EnvPromptScreen,
    _ENV_BLOCKED, _env_need_excerpt,
)

REASON = f"{guard.NEED_MARKER}\n\nDB_URL 이 .env 에만 있어 마이그레이션을 돌릴 수 없습니다."


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("COLIDAY_HOME", str(tmp_path / "home"))
    return tmp_path


def _git_repo(path):
    path.mkdir()
    (path / "a.txt").write_text("a\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    return path


@pytest.fixture
def repo(tmp_path):
    return _git_repo(tmp_path / "myrepo")


@pytest.fixture(autouse=True)
def _no_arm_delay(monkeypatch):
    """창이 뜬 뒤 키를 버리는 시간을 끈다 (그 시간 자체는 따로 검증한다)."""
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 0.0)


@pytest.fixture
def allowed(monkeypatch):
    """jobs.set_env_access 호출 인자만 기록한다 (실제로 이어서 실행하지 않는다)."""
    calls = []

    def fake(cfg, store, job_id, allow):
        calls.append((job_id, allow))
        return f"작업 #{job_id}: .env 읽기를 허용하고 이어서 시작했습니다."

    monkeypatch.setattr(jobs, "set_env_access", fake)
    return calls


def _running(store, where, prompt="배포 설정 점검"):
    path = str(where.resolve())
    job = store.create_job(prompt=prompt, repo=path, workdir=path, model=None)
    assert store.start_job(job.id, pid=os.getpid())  # 살아 있는 pid: 정리(reconcile)되지 않는다
    return job


def _finish(store, job_id, result=REASON):
    assert store.finish_job(job_id, "succeeded", phase="완료", result=result)


def _rerun(store, job_id):
    """같은 작업을 이어서 시킨 것처럼 다시 실행 중으로 만든다."""
    assert store.requeue_job(job_id, "이어서")
    assert store.start_job(job_id, pid=os.getpid())


def _run(coro):
    asyncio.run(coro)


async def _tick(pilot, app, times=1):
    for _ in range(times):
        app._tick()
        await pilot.pause()
        await pilot.pause()


def _prompts(app) -> list[EnvPromptScreen]:
    return [s for s in app.screen_stack if isinstance(s, EnvPromptScreen)]


def _notes(app, text) -> list[str]:
    return [str(n.message) for n in app._notifications if text in str(n.message)]


def _scenario(cfg, store, repo, body, size=(160, 45)):
    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=size) as pilot:
            await pilot.pause()
            await body(app, pilot)

    try:
        _run(scenario())
    finally:
        store.close()


# 1. 발췌 ───────────────────────────────────────────────────────
def test_발췌는_마커_다음의_빈_줄이_아닌_줄을_상한까지_보여준다():
    assert _env_need_excerpt(None) == "" and _env_need_excerpt("다 했습니다.") == ""
    assert _env_need_excerpt(f"## 보고\n{guard.NEED_MARKER}\n\n이유 하나\n  이유 둘  \n") == "이유 하나\n이유 둘"
    # 마커 줄의 뒷부분도 넣는다
    assert _env_need_excerpt(f"**{guard.NEED_MARKER}**: DB_URL 이 필요\n다음 줄") == "DB_URL 이 필요\n다음 줄"
    assert _env_need_excerpt(f"# **{guard.NEED_MARKER}**\n이유") == "이유"  # 마크다운 꾸밈만 남으면 넣지 않는다
    assert _env_need_excerpt(f"{guard.NEED_MARKER}: DB_URL 이 필요\n다음 줄") == "DB_URL 이 필요\n다음 줄"
    # 줄 수 상한
    many = guard.NEED_MARKER + "\n" + "\n".join(f"줄 {i}" for i in range(10))
    lines = _env_need_excerpt(many).splitlines()
    assert len(lines) == ENV_PROMPT_EXCERPT_LINES and lines[-1].endswith("…")
    # 딱 상한이면 … 가 없다
    exact = guard.NEED_MARKER + "\n" + "\n".join(f"줄 {i}" for i in range(ENV_PROMPT_EXCERPT_LINES))
    assert not _env_need_excerpt(exact).endswith("…")
    # 글자 수 상한
    long = guard.NEED_MARKER + "\n" + "가" * 1000
    text = _env_need_excerpt(long)
    assert text.endswith("…") and len(text) == ENV_PROMPT_EXCERPT_CHARS + 1


def test_발췌의_대괄호는_markup_으로_해석되지_않고_그대로_보인다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo, prompt="[red]제목[/red] 이 긴 요청\n둘째 줄")

    async def body(app, pilot):
        _finish(store, job.id, f"{guard.NEED_MARKER}\n[bold]DB_URL[/bold] 이 필요합니다 [link=x]")
        await _tick(pilot, app)
        screen = app.screen
        assert isinstance(screen, EnvPromptScreen)
        reason = str(screen.query_one("#env-prompt-reason", Label).render())
        assert "[bold]DB_URL[/bold] 이 필요합니다 [link=x]" in reason
        assert "[red]제목[/red] 이 긴 요청" in str(screen.query_one("#env-prompt-job", Label).render())
        assert "둘째 줄" not in str(screen.query_one("#env-prompt-job", Label).render())

    _scenario(cfg, store, repo, body)


# 2. 트리거 ─────────────────────────────────────────────────────
def test_실행_중이던_작업이_마커로_끝나면_창이_한_번_뜨고_다른_프로젝트_작업도_뜬다(env, repo, tmp_path, allowed):
    other = _git_repo(tmp_path / "other")
    cfg = config.load()
    store = Store(cfg.db_path)
    jobs.add_project(cfg, store, other)
    mine = _running(store, repo)
    theirs = _running(store, other)

    async def body(app, pilot):
        assert app.scope == str(repo.resolve())
        _finish(store, mine.id)
        await _tick(pilot, app, 3)
        assert [s.job_id for s in _prompts(app)] == [mine.id]       # 정확히 하나
        assert f"작업 #{mine.id} 가 .env 읽기 허용을 기다립니다" in str(app.screen.query_one("#dialog-title", Label).render())
        await pilot.press("escape")
        await pilot.pause()
        _finish(store, theirs.id)                                   # 보고 있지 않은 프로젝트의 작업
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [theirs.id]
        assert "other" in str(app.screen.query_one("#env-prompt-job", Label).render())

    _scenario(cfg, store, repo, body)


# 3. 기본 포커스 ────────────────────────────────────────────────
def test_버튼은_키보드_포커스를_받지_않고_Enter_는_나중에다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        assert app.screen.focused is None
        assert not any(b.can_focus for b in app.screen.query(Button))
        await pilot.press("enter")
        await pilot.pause()
        assert not _prompts(app) and allowed == []

    _scenario(cfg, store, repo, body)


# 4. 허용 (a / 한글 ㅁ) ─────────────────────────────────────────
@pytest.mark.parametrize("key", ["a", "ㅁ"])
def test_a_나_한글_ㅁ_다음_Enter_로_두_단계를_거쳐_허용하면_한_번_부르고_알린다(env, repo, allowed, key):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        assert isinstance(screen, EnvPromptScreen)
        await pilot.press(key)
        await pilot.pause()
        assert screen.confirming and allowed == []                 # 한 번으로는 허용되지 않는다
        assert "정말 허용 (Enter)" in str(screen.query_one("#allow", Button).label)
        await pilot.press("enter")
        await pilot.pause()
        assert allowed == [(job.id, True)]
        assert not _prompts(app)
        assert _notes(app, f"작업 #{job.id}: .env 읽기를 허용하고 이어서 시작했습니다.")
        await _tick(pilot, app, 2)
        assert allowed == [(job.id, True)] and not _prompts(app)

    _scenario(cfg, store, repo, body)


def test_작업_보기는_허용하지_않고_다른_프로젝트의_그_작업으로_옮긴다(env, repo, tmp_path, allowed):
    other = _git_repo(tmp_path / "other")
    cfg = config.load()
    store = Store(cfg.db_path)
    jobs.add_project(cfg, store, other)
    theirs = _running(store, other)

    async def body(app, pilot):
        _finish(store, theirs.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        await pilot.press("v")
        await pilot.pause()
        assert not _prompts(app) and allowed == []
        assert app.scope == str(other.resolve()) and app.selected_id == theirs.id

    _scenario(cfg, store, repo, body)


# 5. 나중에 ────────────────────────────────────────────────────
def test_나중에를_고르면_다시_뜨지_않고_env_줄은_필요_상태로_남는다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        await pilot.press("escape")
        await pilot.pause()
        app.select_job(job.id)
        await _tick(pilot, app, 3)
        assert not _prompts(app) and allowed == []
        app._env_prompt_candidate(store.get_job(job.id))           # 같은 끝남을 또 보더라도 (같은 결과) 다시 묻지 않는다
        await _tick(pilot, app, 2)
        assert not _prompts(app)
        bar = app.query_one("#env-access", EnvBar)
        assert bar.has_class("-needed") and "Ctrl+L" in str(bar.render())

    _scenario(cfg, store, repo, body)


# 6. 같은 작업이 다시 마커로 끝남 ───────────────────────────────
def test_이어서_실행해_끝난_시각이_바뀌고_다시_마커로_끝나면_한_번_더_묻는다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert len(_prompts(app)) == 1
        await pilot.press("n")
        await pilot.pause()
        first_end = store.get_job(job.id).finished_at
        _rerun(store, job.id)
        await _tick(pilot, app)                                    # 실행 중으로 본다
        time.sleep(0.01)
        _finish(store, job.id)
        assert store.get_job(job.id).finished_at != first_end
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [job.id]

    _scenario(cfg, store, repo, body)


# 7. 입력 중 미루기 ─────────────────────────────────────────────
def test_입력_중에는_미뤘다가_입력이_멈추면_띄운다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        app._typing_at = time.monotonic()                         # 방금 쳤다
        _finish(store, job.id)
        await _tick(pilot, app, 5)                                 # 1초 갱신 미루기 상한을 넘겨 목록은 갱신된다
        assert not _prompts(app) and list(app._env_queue) == [job.id]
        app._typing_at = time.monotonic() - 3.5                   # 3초 넘게 치지 않았다
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [job.id]

    _scenario(cfg, store, repo, body)


# 8. 다른 창이 떠 있으면 대기 ───────────────────────────────────
def test_다른_창이_떠_있으면_기다렸다가_닫은_뒤에_띄운다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        answers = []
        app.push_screen(ConfirmScreen("다른 질문"), answers.append)
        await pilot.pause()
        _finish(store, job.id)
        await _tick(pilot, app, 2)
        assert isinstance(app.screen, ConfirmScreen) and not _prompts(app)
        await pilot.press("n")
        await pilot.pause()
        assert answers == [False]                                  # 확인 창의 답을 빼앗지 않았다
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [job.id]

    _scenario(cfg, store, repo, body)


# 9. 한 번에 하나 ───────────────────────────────────────────────
def test_두_작업이_같이_끝나면_하나씩_차례로_묻는다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    first = _running(store, repo, "첫째")
    second = _running(store, repo, "둘째")

    async def body(app, pilot):
        _finish(store, first.id)
        _finish(store, second.id)
        await _tick(pilot, app, 3)
        assert [s.job_id for s in _prompts(app)] == [first.id] and len(app.screen_stack) == 2
        await pilot.press("escape")
        await pilot.pause()
        assert not _prompts(app)                                    # 바로 이어서 띄우지 않는다
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [second.id] and len(app.screen_stack) == 2

    _scenario(cfg, store, repo, body)


# 10. 그 사이 허용·삭제 ─────────────────────────────────────────
@pytest.mark.parametrize("change", ["allow", "delete"])
def test_대기열에_있는_동안_허용되거나_지워지면_띄우지_않는다(env, repo, allowed, change):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        app._typing_at = time.monotonic() + 3600                   # 계속 입력 중: 대기열에만 넣는다
        _finish(store, job.id)
        await _tick(pilot, app, 5)
        assert list(app._env_queue) == [job.id]
        if change == "allow":
            store.set_allow_env(job.id, True)
        else:
            assert store.delete_job(job.id)
        app._typing_at = float("-inf")
        await _tick(pilot, app, 2)
        assert not _prompts(app) and not app._env_queue and allowed == []

    _scenario(cfg, store, repo, body)


@pytest.mark.parametrize("change", ["allow", "delete", "rerun"])
def test_창이_떠_있는_동안_다른_곳에서_허용_삭제_재실행되면_다음_갱신에_닫힌다(env, repo, allowed, change):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        if change == "allow":
            store.set_allow_env(job.id, True)                      # 다른 터미널의 coliday env 12 allow
        elif change == "delete":
            assert store.delete_job(job.id)
        else:
            _rerun(store, job.id)
        await _tick(pilot, app)
        assert not _prompts(app) and allowed == []

    _scenario(cfg, store, repo, body)


def test_고른_순간_이미_바뀌었으면_허용하지_않는다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        _rerun(store, job.id)                                      # 다음 갱신 전에 다른 곳에서 이어서 실행했다
        await pilot.press("a", "enter")
        await pilot.pause()
        assert allowed == [] and not _prompts(app)
        assert _notes(app, "그사이 다시 실행돼 허용하지 않았습니다")

    _scenario(cfg, store, repo, body)


# 11. 재시작 ───────────────────────────────────────────────────
def test_시작할_때_이미_허용을_기다리는_작업은_창_없이_한_번만_알린다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    waiting = [_running(store, repo, f"작업 {i}") for i in range(2)]
    for job in waiting:
        _finish(store, job.id)
    done = _running(store, repo, "평범한 작업")
    _finish(store, done.id, "다 했습니다.")
    granted = _running(store, repo, "허용한 작업")
    _finish(store, granted.id)
    store.set_allow_env(granted.id, True)

    async def body(app, pilot):
        await _tick(pilot, app, 3)
        assert not _prompts(app)
        notes = _notes(app, ".env 허용을 기다립니다")
        assert notes == [f"작업 #{waiting[0].id}, #{waiting[1].id} 가 .env 허용을 기다립니다 (그 작업을 골라 Ctrl+L)"]

    _scenario(cfg, store, repo, body)


# 12. 회귀: 실행 중 차단만으로는 묻지 않는다 ────────────────────
def test_실행_중_env_읽기가_막힌_것만으로는_묻지_않고_env_줄만_보인다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        store.add_event(job.id, "팀장", "error", f"에이전트가 {_ENV_BLOCKED}. 읽게 하려면 이 작업에 허용하세요")
        _finish(store, job.id, "다른 방법으로 끝냈습니다.")
        app.select_job(job.id)
        await _tick(pilot, app, 3)
        assert not _prompts(app)
        assert app.query_one("#env-access", EnvBar).has_class("-needed")

    _scenario(cfg, store, repo, body)


def test_창이_떠_있는_동안_이어서_실행돼_다시_마커로_끝나면_옛_창을_닫고_새_결과로_묻는다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        old = app.screen
        assert isinstance(old, EnvPromptScreen)
        _rerun(store, job.id)
        await _tick(pilot, app)                                    # 실행 중으로 본다 (창은 이때 닫힌다)
        time.sleep(0.01)
        _finish(store, job.id, f"{guard.NEED_MARKER}\n이번에는 API_KEY 가 필요합니다.")
        await _tick(pilot, app, 2)
        prompts = _prompts(app)
        assert len(prompts) == 1 and prompts[0] is not old
        assert prompts[0].finished_at == store.get_job(job.id).finished_at
        assert "API_KEY" in str(prompts[0].query_one("#env-prompt-reason", Label).render())

    _scenario(cfg, store, repo, body)


def test_창이_떠_있는_동안_다시_마커로_끝났는데_갱신을_못_봤어도_옛_결과의_창은_닫는다(env, repo, allowed):
    """두 번의 1초 갱신 사이에 이어서 실행되고 또 마커로 끝났다: 옛 창(옛 끝난 시각)은 닫힌다."""
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        old = app.screen
        assert isinstance(old, EnvPromptScreen)
        _rerun(store, job.id)
        time.sleep(0.01)
        _finish(store, job.id)
        await _tick(pilot, app)
        assert old not in app.screen_stack and allowed == []
        new_end = store.get_job(job.id).finished_at
        assert list(app._env_queue) == [job.id]                    # 새 결과로 다시 대기열에 넣었다
        await _tick(pilot, app)
        prompts = _prompts(app)
        assert len(prompts) == 1 and prompts[0] is not old and prompts[0].finished_at == new_end

    _scenario(cfg, store, repo, body)


# 리뷰 보완: 실수 키로는 허용되지 않는다 ─────────────────────────
@pytest.mark.parametrize("key", ["a", "ㅁ", "enter"])
def test_창이_뜬_직후의_키는_버린다(env, repo, allowed, monkeypatch, key):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        assert isinstance(screen, EnvPromptScreen)
        await pilot.press(key)                                      # 창이 뜨기 전부터 치던 글자
        await pilot.pause()
        assert app.screen is screen and not screen.confirming and allowed == []
        await pilot.press("enter", "a", "enter")
        await pilot.pause()
        assert app.screen is screen and not screen.confirming and allowed == []
        await pilot.click("#allow")                                 # 클릭도 버린다
        await pilot.pause()
        assert not screen.confirming and allowed == []
        screen._shown_at -= 2                                       # 1초가 지났다
        await pilot.press("a")
        await pilot.pause()
        assert screen.confirming

    _scenario(cfg, store, repo, body)


def _send(pilot, key: str, at: float, character: str | None = None) -> None:
    """키 이벤트를 '그 시각에 생긴 것' 으로 드라이버 경로에 넣는다 (Pilot.press 는 지금 시각으로 만든다)."""
    from textual import events

    if character is None and len(key) == 1:
        character = key
    event = events.Key(key, character)
    event.time = at
    event.set_sender(pilot.app)
    pilot.app._driver.send_message(event)


def _ready(screen) -> None:
    """확인 단계에 들어간 지 1초가 지난 것으로 만든다 (버튼이 켜지는 타이머도 그때 돈다)."""
    screen._confirm_at -= 2
    screen._confirm_ready()


def test_켜지기_전_Enter_가_들어오면_그_확인에서는_Enter_로_허용하지_않고_a_로_새로_시작하면_된다(env, repo, allowed, monkeypatch):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        button = screen.query_one("#allow", Button)
        hint = screen.query_one("#env-prompt-keys", Label)
        await pilot.press("a")
        await pilot.pause()
        assert str(button.label) == "정말 허용 (1초 후 Enter)" and button.disabled   # 켜지기 전: 흐리게
        assert "1초 뒤" in str(hint.render())
        await pilot.press("enter")                                  # 'data⏎' 처럼 이어 친 Enter
        await pilot.pause()
        assert screen.confirming and allowed == [] and app.screen is screen
        assert str(button.label) == "정말 허용 (1초 후 클릭)" and button.disabled
        assert "Enter 가 너무 빨리 눌려" in str(hint.render())
        await pilot.pause(1.1)                                       # 처음 a 부터 1초 지나면 버튼은 켜진다 (클릭용)
        assert str(button.label) == "정말 허용 (클릭)" and not button.disabled
        await pilot.press("enter")                                  # 켜진 뒤의 Enter 도 이번 확인에서는 허용하지 않는다
        await pilot.pause()
        assert screen.confirming and allowed == []
        await pilot.press("a")                                      # a 로 확인을 새로 시작: Enter 금지가 풀린다
        await pilot.pause()
        assert str(button.label) == "정말 허용 (1초 후 Enter)" and "너무 빨리" not in str(hint.render())
        await pilot.pause(1.1)
        assert str(button.label) == "정말 허용 (Enter)" and not button.disabled
        await pilot.press("enter")
        await pilot.pause()
        assert allowed == [(job.id, True)] and not _prompts(app)

    _scenario(cfg, store, repo, body)


def test_다른_글자_키나_Esc_는_확인을_취소하고_취소_직후_Enter_는_창을_닫지_않는다(env, repo, allowed, monkeypatch):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        for cancel in ("x", "escape"):
            await pilot.press("a")
            await pilot.pause()
            _ready(screen)
            await pilot.press(cancel, "enter")                        # 취소한 바로 뒤의 Enter
            await pilot.pause()
            assert not screen.confirming and app.screen is screen and allowed == []
            assert "허용하고 이어서 진행 (a)" in str(screen.query_one("#allow", Button).label)
        screen._cancelled_at -= 2
        await pilot.press("enter")                                  # 취소하고 1초 지난 뒤의 Enter 는 '나중에'
        await pilot.pause()
        assert not _prompts(app) and allowed == []

    _scenario(cfg, store, repo, body)


def test_ㅁ_과_Enter_가_거의_같이_들어오면_Enter_로는_허용되지_않고_ㅁ_을_다시_누르면_된다(env, repo, allowed, monkeypatch):
    from textual._time import get_time

    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        t = get_time()
        _send(pilot, "ㅁ", t)                                         # IME 가 조합하던 ㅁ 을 Enter 와 함께 확정했다
        _send(pilot, "enter", t + 0.01, "\r")
        _send(pilot, "enter", t + 1.2, "\r")                           # 1초 뒤의 Enter 도 이번 확인에서는 허용하지 않는다
        await pilot.pause()
        await pilot.pause()
        assert screen.confirming and allowed == [] and app.screen is screen
        _send(pilot, "ㅁ", t + 1.5)                                   # 확인을 새로 시작
        _send(pilot, "enter", t + 2.6, "\r")
        await pilot.pause()
        await pilot.pause()
        assert allowed == [(job.id, True)] and not _prompts(app)

    _scenario(cfg, store, repo, body)


def test_준비_시간은_처리_시각이_아니라_키가_생긴_시각으로_판단한다(env, repo, allowed, monkeypatch):
    """화면이 멈췄다 풀릴 때 쌓여 있던 키: 늦게 처리돼도 생긴 시각이 준비 시간 안이면 버린다."""
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 10                                       # 10초 전에 떴다
        shown = screen._shown_at
        _send(pilot, "a", shown + 0.2)                               # 뜬 직후에 친 키가 이제야 처리된다
        await pilot.pause()
        await pilot.pause()
        assert not screen.confirming
        _send(pilot, "a", shown + 1.5)
        _send(pilot, "enter", shown + 2.6, "\r")                       # 확인 단계 1.1초 뒤에 생긴 Enter: 허용
        await pilot.pause()
        await pilot.pause()
        assert allowed == [(job.id, True)]

    _scenario(cfg, store, repo, body)


def _hold_enter(pilot, start: float, repeat_delay: float, count: int = 10) -> float:
    """Enter 를 꾹 누른 것처럼: start 에 한 번, start+repeat_delay 부터 30Hz 로 count 번. 마지막 Enter 의 시각을 돌려준다."""
    _send(pilot, "enter", start, "\r")
    last = start
    for i in range(count):
        last = start + repeat_delay + i / 30
        _send(pilot, "enter", last, "\r")
    return last


@pytest.mark.parametrize("repeat_delay, count", [
    (1.2, 10),      # 리뷰 재현: 키 반복 시작 지연이 1초보다 길다 (macOS 최장 약 1.8초, GNOME 2초)
    (1.8, 10),
    (0.0, 42),      # 지연 없이 30Hz 로 1.4초
])
def test_a_직후_Enter_를_꾹_누르면_키_반복_지연과_상관없이_허용되지_않는다(env, repo, allowed, monkeypatch, repeat_delay, count):
    from textual._time import get_time

    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        t = get_time()
        _send(pilot, "a", t)
        last = _hold_enter(pilot, t + 0.13, repeat_delay, count)
        await pilot.pause()
        await pilot.pause()
        assert screen.confirming and allowed == [] and app.screen is screen
        _send(pilot, "enter", last + 5, "\r")                          # 떼고 오래 쉰 뒤의 Enter 도 이번 확인에서는 안 된다
        await pilot.pause()
        await pilot.pause()
        assert allowed == []

    _scenario(cfg, store, repo, body)


def test_Enter_가_막힌_뒤에도_켜진_버튼을_클릭하면_허용한다(env, repo, allowed, monkeypatch):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        await pilot.press("a", "enter")
        await pilot.pause()
        _ready(screen)
        await pilot.pause(0.3)
        assert not screen.query_one("#allow", Button).disabled
        await pilot.click("#allow")
        await pilot.pause()
        assert allowed == [(job.id, True)] and not _prompts(app)

    _scenario(cfg, store, repo, body)


def test_a_로_확인을_새로_시작하면_이전_준비_타이머는_멈춘다(env, repo, allowed, monkeypatch):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        button = screen.query_one("#allow", Button)
        await pilot.press("a")
        await pilot.pause(0.5)
        await pilot.press("a")                                      # 0.5초 뒤 새로 시작: 1초는 여기서부터
        await pilot.pause(0.7)                                       # 처음 a 로부터 1.2초, 새 a 로부터 0.7초
        assert button.disabled and str(button.label) == "정말 허용 (1초 후 Enter)"
        await pilot.pause(0.5)
        assert not button.disabled and str(button.label) == "정말 허용 (Enter)"

    _scenario(cfg, store, repo, body)


def test_고른_뒤_닫히는_중에_들어온_키와_클릭은_버린다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        await pilot.press("a")
        await pilot.pause()
        screen.on_key(_key("enter"))                                 # 같은 루프 차례에 Enter 두 번과 클릭
        screen.on_key(_key("enter"))
        screen._pressed(Button.Pressed(screen.query_one("#later", Button)))
        await pilot.pause()
        await pilot.pause()
        assert allowed == [(job.id, True)] and not _prompts(app) and len(app.screen_stack) == 1

    _scenario(cfg, store, repo, body)


def _key(name):
    from textual import events

    return events.Key(name, "\r" if name == "enter" else None)


@pytest.mark.parametrize("keys", [
    ["down", "enter"], ["right", "enter"], ["tab", "enter"], ["tab", "tab", "enter"], ["up", "enter"],
    ["left", "enter"], ["shift+tab", "enter"], ["space"], ["down", "space"],
])
def test_방향키_Tab_으로는_허용에_갈_수_없다(env, repo, allowed, keys):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        assert isinstance(app.screen, EnvPromptScreen)
        await pilot.press(*keys)
        await pilot.pause()
        assert allowed == []
        assert app.query_one("#chat").value == ""                    # 키가 아래 화면으로 새지 않았다

    _scenario(cfg, store, repo, body)


def test_허용_버튼은_두_번_클릭해야_허용되고_빠른_더블클릭으로는_안_된다(env, repo, allowed, monkeypatch):
    monkeypatch.setattr(tui, "ENV_PROMPT_ARM_SEC", 1.0)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        _finish(store, job.id)
        await _tick(pilot, app)
        screen = app.screen
        screen._shown_at -= 2
        await pilot.click("#allow")
        await pilot.pause(0.3)                                      # 버튼 자체의 눌림 효과(0.2초)는 지났다
        button = screen.query_one("#allow", Button)
        assert button.disabled                                      # 켜지기 전: 흐리고 클릭을 받지 않는다
        button.disabled = False                                     # 켜졌더라도 1초 안에 생긴 클릭은 허용하지 않는다
        await pilot.click("#allow")
        await pilot.pause()
        assert screen.confirming and allowed == []
        await pilot.pause(0.3)
        _ready(screen)
        await pilot.click("#allow")
        await pilot.pause()
        assert allowed == [(job.id, True)] and not _prompts(app)

    _scenario(cfg, store, repo, body)


def test_채팅_입력칸에_실제로_치는_중에는_미룬다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        chat = app.query_one("#chat")
        chat.focus()
        await pilot.pause()
        await pilot.press("h", "i")                                 # Input.Changed → 입력 중
        await pilot.pause()
        assert chat.value == "hi" and time.monotonic() - app._typing_at < 1
        _finish(store, job.id)
        await _tick(pilot, app, 5)
        assert not _prompts(app) and list(app._env_queue) == [job.id]
        await pilot.press("a")                                      # 계속 친다: 창은 여전히 없다
        await _tick(pilot, app)
        assert not _prompts(app) and chat.value == "hia"
        app._typing_at -= tui.ENV_PROMPT_QUIET_SEC + 0.5
        await _tick(pilot, app)
        assert [s.job_id for s in _prompts(app)] == [job.id]

    _scenario(cfg, store, repo, body)


# 리뷰 보완: 터미널 제어 문자 ─────────────────────────────────────
NASTY = "A\x1b[2J\x1b]52;c;aGVsbG8=\x07B\x9b31mC\x08D\rE‮F⁦G⁩\x7fH\x00I\tJ"


def test_창의_제목과_발췌는_터미널_제어_문자를_걸러_그린다(env, repo, allowed):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo, prompt="제목" + NASTY)

    async def body(app, pilot):
        _finish(store, job.id, f"{guard.NEED_MARKER}\n이유" + NASTY)
        await _tick(pilot, app)
        screen = app.screen
        assert isinstance(screen, EnvPromptScreen)
        for selector in ("#env-prompt-job", "#env-prompt-reason"):
            label = screen.query_one(selector, Label)
            drawn = "".join(seg.text for strip in label.render_lines(label.region.reset_offset) for seg in strip)
            assert not any(ch in drawn for ch in "\x1b\x9b\x07\x08\x7f\x00‮⁦⁩"), (selector, drawn)
            assert "␛[2J" in drawn

    _scenario(cfg, store, repo, body)


def test_타임라인의_이벤트와_보고도_제어_문자를_거른다(env, repo):
    from coliday.store import EventRow
    from coliday.tui import _ask_block, _event_line

    line = _event_line(EventRow(id=1, job_id=1, ts=time.time(), actor="팀장", kind="text", message=NASTY)).plain
    assert "\x1b" not in line and "\x9b" not in line and "‮" not in line and "␛[2J" in line
    assert "\x1b" not in str(_ask_block(time.time(), NASTY).content)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _running(store, repo)

    async def body(app, pilot):
        report = app._report(store.get_job(job.id), "## 보고\n" + NASTY)
        source = report._initial_markdown                           # 마운트 전 Markdown 에 넘긴 글
        assert "\x1b" not in source and "\u202e" not in source and "␛" in source

    _scenario(cfg, store, repo, body)


# 리뷰 보완: 두 곳에서 동시에 허용 ───────────────────────────────
def test_두_곳에서_같이_허용해도_처음_한_곳만_이어서_실행한다(env, repo, monkeypatch):
    cfg = config.load()
    first, second = Store(cfg.db_path), Store(cfg.db_path)
    continued = []
    monkeypatch.setattr(jobs, "continue_job", lambda cfg, store, job_id, prompt, **kw: continued.append((job_id, kw)))
    waiting = _running(first, repo)
    _finish(first, waiting.id)
    running = _running(first, repo, "실행 중")
    try:
        # 둘 다 아직 허용 안 됨을 읽은 뒤(앞의 확인을 지난 뒤) 허용하는 순서를 만든다
        real_allow = Store.allow_env
        monkeypatch.setattr(Store, "allow_env", lambda self, job_id: False)
        a = jobs.set_env_access(cfg, first, waiting.id, True)
        b = jobs.set_env_access(cfg, second, waiting.id, True)
        jobs.set_env_access(cfg, first, running.id, True)
        jobs.set_env_access(cfg, second, running.id, True)
        monkeypatch.setattr(Store, "allow_env", real_allow)
        assert "이어서 시작했습니다" in a and "이미" in b
        assert continued == [(waiting.id, {"allow_env": True})]
        for job_id in (waiting.id, running.id):
            granted = [e for e in first.events(job_id) if e.kind == "phase" and "읽기를 허용했습니다" in e.message]
            assert len(granted) == 1, job_id
        assert [e.message for e in first.events(running.id) if e.message == guard.ALLOWED_NOTE] == [guard.ALLOWED_NOTE]
        assert first.allow_env(waiting.id) and first.allow_env(running.id)
    finally:
        first.close()
        second.close()


def test_이어서_실행하지_못하면_허용을_되돌린다(env, repo, monkeypatch):
    cfg = config.load()
    store = Store(cfg.db_path)

    def fail(*args, **kwargs):
        raise jobs.JobError("작업 디렉토리가 없습니다")

    monkeypatch.setattr(jobs, "continue_job", fail)
    job = _running(store, repo)
    _finish(store, job.id)
    try:
        with pytest.raises(jobs.JobError):
            jobs.set_env_access(cfg, store, job.id, True)
        assert not store.allow_env(job.id)
    finally:
        store.close()


def test_다시_대기열에_넣은_뒤_worker_를_못_띄워도_허용은_되돌리지_않는다(env, repo, monkeypatch):
    cfg = config.load()
    store = Store(cfg.db_path)

    def no_worker(cfg, job_id):
        raise OSError("worker 를 띄우지 못했습니다")

    monkeypatch.setattr(jobs, "_spawn_worker", no_worker)
    job = _running(store, repo)
    _finish(store, job.id)
    try:
        with pytest.raises(OSError):
            jobs.set_env_access(cfg, store, job.id, True)
        now = store.get_job(job.id)
        assert now.status == "queued"                                # 다시 넣은 대기 요청은 남아 있다
        assert store.allow_env(job.id)                               # 그 요청은 허용된 상태로 실행돼야 한다
    finally:
        store.close()
