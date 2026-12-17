"""긴 채팅·많은 작업에서도 입력이 막히지 않는가 (coliday 앱 수준 회귀).

- 글자 입력이 화면 전체 레이아웃을 부르지 않는다 (ImeInput·MultiLineInput)
- 긴 채팅도 타임라인 위젯 수에 상한이 있다 (최근 차례만 올리고 '더 보기')
- 1초 갱신이 선택한 작업의 이벤트 전체를 읽지 않고, DB 가 그대로면 목록을 다시 읽지 않는다
- 그래도 1초 갱신 결과(상태·새 이벤트·경과 시간·.env 안내·다른 프로젝트 알림)는 그대로 보인다
- 입력 중 갱신 미루기에는 상한이 있다
- 하드웨어 커서(조합 중인 한글 자리)가 실제로 그려진 커서 칸에 있다
"""

import asyncio
import os
import statistics
import subprocess
import time
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.geometry import Offset  # noqa: E402
from textual.widgets import DataTable, Input, Markdown, TextArea  # noqa: E402

from coliday import config, jobs, team, tui  # noqa: E402
from coliday.store import Store  # noqa: E402
from coliday.textinput import MultiLineInput  # noqa: E402
from coliday.tui import ColidayApp, NewJobScreen, RoleEditScreen, TimelineMore, timeline_text  # noqa: E402

REPORT = "## 보고\n\n" + "- 항목 `code` **굵게** 설명이 길게 이어지는 줄입니다.\n" * 40
ENV_BLOCKED = "에이전트가 .env 파일을 읽으려다 막혔습니다. 읽게 하려면 이 작업에 허용하세요"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("COLIDAY_HOME", str(tmp_path / "home"))
    return tmp_path


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "myrepo"
    r.mkdir()
    (r / "a.txt").write_text("a\n")
    for args in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(r), *args], check=True)
    return r


def _run(coro):
    asyncio.run(coro)


async def _until(pilot, cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return
        await pilot.pause(0.05)
    raise AssertionError("시간 초과")


def _chat(store, repo, turns_count, *, tools=3, report=REPORT, status="succeeded"):
    """차례가 turns_count 개인 끝난 채팅. 차례마다 도구 이벤트 tools 개와 보고 하나."""
    where = str(Path(repo).resolve())
    job = store.create_job(prompt="첫 요청: 주문 화면 만들기", repo=where, workdir=where, model=None)
    for t in range(turns_count):
        if t:
            store.add_event(job.id, "사용자", "prompt", f"{t + 1}번째 요청: 이어서 고쳐 주세요")
        store.add_event(job.id, "팀장", "start", "시작")
        for k in range(tools):
            store.add_event(job.id, "개발자", "tool", f"Bash: ls {t}-{k}")
        store.add_event(job.id, "팀장", "result", f"{t + 1}번째 보고\n\n{report}")
    store.update_job(job.id, status=status, result=report, finished_at=time.time(), phase="완료")
    return store.get_job(job.id)


def _timeline_text(app) -> str:
    return "\n".join(
        w.source if isinstance(w, Markdown) else str(w.content) for w in app.query_one("#timeline").children
    )


def _asks(app) -> list[str]:
    return [str(w.content) for w in app.query_one("#timeline").children if w.has_class("ask")]


def _cell(app, key, col):
    return str(app.query_one("#jobs", DataTable).get_cell(key, col))


def _status_cell(app, job_id):
    """작업 목록 상태 칸의 기호와 그 기호에 칠한 스타일."""
    text = app.query_one("#jobs", DataTable).get_cell(str(job_id), "st")
    mark = text.plain.strip()
    return mark, {str(span.style) for span in text.spans if text.plain[span.start:span.end] == mark}


def _drawn_cursor(widget: Input | TextArea) -> Offset | None:
    """화면에 그려진 커서 칸 (커서 스타일이 칠해진 세그먼트). 구현의 계산식을 쓰지 않는 기준.

    Input 은 첫 줄만, 여러 줄 입력(TextArea)은 보이는 모든 줄을 찾는다.
    """
    component = "text-area--cursor" if isinstance(widget, TextArea) else "input--cursor"
    cursor = widget.get_component_rich_style(component)
    region = widget.content_region
    for y in range(region.height if isinstance(widget, TextArea) else 1):
        x = 0
        for segment in widget.render_line(y):
            style = segment.style
            if (style is not None and not segment.control and style.reverse == cursor.reverse
                    and style.bgcolor == cursor.bgcolor and style.color == cursor.color):
                return Offset(region.x + x, region.y + y)
            x += segment.cell_length
    return None


async def _settle(pilot):
    await pilot.pause()
    await pilot.pause(0.05)


def test_긴_채팅을_골라도_글자_입력은_화면_전체_레이아웃을_부르지_않는다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)  # 1초 갱신이 만드는 레이아웃은 따로 본다
    cfg = config.load()
    store = Store(cfg.db_path)
    _chat(store, repo, 12)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            await _settle(pilot)
            screen = app.screen
            full = []
            original = screen._refresh_layout

            def counted(*args, **kwargs):
                if not kwargs.get("scroll", False):
                    full.append(1)
                return original(*args, **kwargs)

            screen._refresh_layout = counted
            for ch in "안녕하세요반갑습니다한글입력테스트" + "abcdefghijklm":
                chat.insert_text_at_cursor(ch)
                await pilot.pause()
            assert chat.value.endswith("테스트abcdefghijklm")
            assert full == []

    try:
        _run(scenario())
    finally:
        store.close()


def test_60차례_채팅도_타임라인은_최근_차례만_올려_위젯_수에_상한이_있다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 60)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id and len(_asks(app)) == tui._TIMELINE_TURNS)
            await _settle(pilot)
            widgets = len(list(app.screen.walk_children()))
            assert widgets < 2500, widgets  # 창을 쓰기 전 약 1만 개
            asks = _asks(app)
            assert "53번째 요청" in asks[0] and "60번째 요청" in asks[-1]
            more = app.query_one(TimelineMore)
            assert "이전 차례 52개" in str(more.content)
            text = _timeline_text(app)
            assert "60번째 보고" in text and "52번째 보고" not in text and "첫 요청" not in text

            await more.action_more()
            await _settle(pilot)
            asks = _asks(app)
            assert len(asks) == 2 * tui._TIMELINE_TURNS
            assert "45번째 요청" in asks[0] and "60번째 요청" in asks[-1]
            numbers = [int(a.split("\n")[1].split("번째")[0]) for a in asks]
            assert numbers == sorted(numbers) == list(range(45, 61))
            assert "이전 차례 44개" in str(app.query_one(TimelineMore).content)

    try:
        _run(scenario())
    finally:
        store.close()


def test_더_보기를_끝까지_누르면_창을_쓰지_않을_때와_같은_내용이고_Ctrl_Y_복사도_같다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 19, report="짧은 보고")
    copied = []
    monkeypatch.setattr(ColidayApp, "copy_to_clipboard", lambda self, text: copied.append(text))

    async def read(turns_window):
        monkeypatch.setattr(tui, "_TIMELINE_TURNS", turns_window)
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            await _settle(pilot)
            clicks = 0
            while app.query(TimelineMore):
                await app.query_one(TimelineMore).action_more()
                await _settle(pilot)
                clicks += 1
            app.action_copy_timeline()
            return _timeline_text(app), [type(w).__name__ + str(sorted(w.classes)) for w in app.query_one("#timeline").children], clicks

    try:
        full_text, full_kinds, full_clicks = asyncio.run(read(1000))
        windowed_text, windowed_kinds, clicks = asyncio.run(read(8))
        assert full_clicks == 0 and clicks == 2  # 19차례: 8 + 8 + 3
        assert windowed_text == full_text
        assert windowed_kinds == full_kinds
        assert copied[0] == copied[1] == timeline_text(store, store.get_job(job.id))
    finally:
        store.close()


def test_더_보기로_앞_차례를_붙여도_보던_자리는_그대로다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 20)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id and app.query(TimelineMore))
            await _settle(pilot)
            log = app.query_one("#timeline")
            log.scroll_home(animate=False)
            await _settle(pilot)
            children = list(log.children)
            anchor = children[children.index(app.query_one(TimelineMore)) + 1]  # 지금 보이는 가장 앞 차례
            before = anchor.region.y
            await app.query_one(TimelineMore).action_more()
            await _settle(pilot)
            await pilot.pause(0.2)
            assert log.scroll_y > 0
            assert anchor.region.y == before

    try:
        _run(scenario())
    finally:
        store.close()


def test_1초_갱신은_선택한_작업의_이벤트를_처음부터_다시_읽지_않는다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 3)
    writer = Store(cfg.db_path)  # worker 처럼 다른 연결
    calls: list[int] = []

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            original = store.events

            def recorded(job_id, after_id=0):
                calls.append(after_id)
                return original(job_id, after_id)

            store.events = recorded
            writer.update_job(job.id, status="running", pid=os.getpid())
            for i in range(3):
                writer.add_event(job.id, "개발자", "tool", f"새 도구 {i}")
                await pilot.pause(0.6)
            await _until(pilot, lambda: "새 도구 2" in _timeline_text(app))
            # 에이전트가 .env 를 읽으려다 막히면 1초 갱신이 알아챈다 (전체를 읽지 않고)
            writer.add_event(job.id, "팀장", "error", ENV_BLOCKED)
            bar = app.query_one("#env-access")
            await _until(pilot, lambda: bar.has_class("-needed"), timeout=4)
            assert calls and 0 not in calls

    try:
        _run(scenario())
    finally:
        writer.close()
        store.close()


def test_다른_작업을_고를_때_이미_막혔던_env는_바로_안내한다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)
    blocked = _chat(store, repo, 9, report="보고")  # 창 밖(첫 차례)의 오류
    store.add_event(blocked.id, "팀장", "error", ENV_BLOCKED)
    plain = _chat(store, repo, 1, report="보고")
    first_turn = [e for e in store.events(blocked.id) if e.kind == "error"]
    assert first_turn

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id is not None)
            bar = app.query_one("#env-access")
            app.select_job(plain.id)
            await _settle(pilot)
            assert not bar.has_class("-needed")
            app.select_job(blocked.id)
            await _settle(pilot)
            assert bar.has_class("-needed")

    try:
        _run(scenario())
    finally:
        store.close()


def test_DB가_그대로면_1초_갱신이_목록을_다시_읽지_않고_바뀌면_다음_갱신에_읽는다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)  # 갱신은 직접 부른다 (결정적)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 2)
    other = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            app._tick()
            refreshed = []
            original = app.refresh_jobs
            app.refresh_jobs = lambda *a, **k: (refreshed.append(1), original(*a, **k))[1]
            for _ in range(3):
                app._tick()
            assert refreshed == []

            other.update_job(job.id, phase="다른 연결이 바꾼 단계")  # 다른 연결의 커밋: data_version 이 바뀐다
            app._tick()
            assert refreshed == [1]
            assert "다른 연결이 바꾼 단계" in _cell(app, str(job.id), "phase")
            app._tick()
            assert refreshed == [1]

            store.update_job(job.id, phase="같은 연결이 바꾼 단계")  # 같은 연결의 쓰기도 놓치지 않는다
            app._tick()
            assert refreshed == [1, 1]
            assert "같은 연결이 바꾼 단계" in _cell(app, str(job.id), "phase")

            cfg.projects_path.write_text(cfg.projects_path.read_text())  # 다른 터미널이 목록 파일을 고침
            os.utime(cfg.projects_path, ns=(time.time_ns() + 10**9, time.time_ns() + 10**9))
            app._tick()
            assert refreshed == [1, 1, 1]

    try:
        _run(scenario())
    finally:
        other.close()
        store.close()


def test_DB가_그대로여도_경과_시간은_흐른다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)
    where = str(repo.resolve())
    job = store.create_job(prompt="방금 시킨 일", repo=where, workdir=where, model=None)
    store.update_job(job.id, status="succeeded", finished_at=time.time())

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id and app._ticks >= 2, timeout=5)
            refreshed = []
            original = app.refresh_jobs
            app.refresh_jobs = lambda *a, **k: (refreshed.append(1), original(*a, **k))[1]
            first = _cell(app, str(job.id), "age")
            await _until(pilot, lambda: _cell(app, str(job.id), "age") != first, timeout=4)
            assert _cell(app, str(job.id), "age").endswith("s")
            assert refreshed == []  # 목록을 다시 읽지 않고도 경과 칸이 바뀐다

    try:
        _run(scenario())
    finally:
        store.close()


def test_다른_연결이_바꾼_상태와_새_이벤트와_다른_프로젝트_종료가_1초_갱신으로_보인다(env, repo, tmp_path):
    cfg = config.load()
    store = Store(cfg.db_path)
    other_repo = tmp_path / "other"
    other_repo.mkdir()
    subprocess.run(["git", "init", "-q", str(other_repo)], check=True)
    jobs.add_project(cfg, store, other_repo)
    job = _chat(store, repo, 1, status="running")
    store.update_job(job.id, pid=os.getpid())
    theirs = store.create_job(prompt="다른 프로젝트 일", repo=str(other_repo.resolve()), workdir=str(other_repo.resolve()),
                              model=None)
    store.start_job(theirs.id, pid=os.getpid())
    writer = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            chat = app.query_one("#chat", MultiLineInput)
            assert "실행 중" in chat.placeholder
            writer.add_event(job.id, "개발자", "tool", "마지막 도구")
            writer.finish_job(job.id, "succeeded", phase="끝남")
            writer.finish_job(theirs.id, "failed", phase="실패")
            await _until(pilot, lambda: "마지막 도구" in _timeline_text(app), timeout=3)
            await _until(pilot, lambda: "이어서 시킬 일" in chat.placeholder, timeout=3)
            # 끝난 작업도 실행 중과 같은 ● 이고 색(초록)으로 구분한다 (9e5832f)
            await _until(pilot, lambda: _status_cell(app, job.id) == ("●", {"green"}), timeout=3)
            await _until(pilot, lambda: any(f"#{theirs.id} 실패" in str(n.message) for n in app._notifications), timeout=3)

    try:
        _run(scenario())
    finally:
        writer.close()
        store.close()


def test_입력_중에는_갱신을_미루되_연속_3번까지만이다(env, repo, monkeypatch):
    monkeypatch.setattr(tui, "POLL_SEC", 3600)
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 1)
    other = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            app._tick()
            ran = []
            original = app.refresh_jobs
            app.refresh_jobs = lambda *a, **k: (ran.append(1), original(*a, **k))[1]
            other.update_job(job.id, phase="바뀜")
            app.query_one("#chat", MultiLineInput).insert_text_at_cursor("가")
            await pilot.pause()
            for _ in range(3):
                app._tick()
                assert ran == []  # 방금 쳤다: 미룬다
            app._tick()
            assert ran == [1]  # 3번 미뤘으면 친 직후라도 갱신한다

            app._typing_at = time.monotonic() - tui.TYPING_QUIET_SEC - 0.1  # 입력을 멈췄다
            other.update_job(job.id, phase="또 바뀜")
            app._tick()
            assert ran == [1, 1]

    try:
        _run(scenario())
    finally:
        other.close()
        store.close()


def test_계속_치는_중에도_상태_변경은_4초_안에_보인다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 1)
    other = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id)
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            changed_at = seen_at = None
            start = time.monotonic()
            while time.monotonic() - start < 5.5:
                chat.insert_text_at_cursor("가")  # 0.2초마다 한 글자 (조합이 끝날 때마다 들어오는 글자)
                await pilot.pause(0.2)
                if changed_at is None and time.monotonic() - start > 0.5:
                    other.update_job(job.id, phase="치는 중에 바뀐 단계")
                    changed_at = time.monotonic()
                if changed_at and seen_at is None and "치는 중에 바뀐 단계" in _cell(app, str(job.id), "phase"):
                    seen_at = time.monotonic()
            assert seen_at is not None and seen_at - changed_at < 4.0

    try:
        _run(scenario())
    finally:
        other.close()
        store.close()


# ── 하드웨어 커서: 조합 중인 한글이 뜨는 자리 ─────────────────────────────


def test_채팅_입력의_하드웨어_커서는_끝_줄감김_Home_창크기변경에도_그려진_칸에_있다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(100, 30)) as pilot:
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            await _settle(pilot)
            assert app.cursor_position == _drawn_cursor(chat)  # 빈 칸
            chat.insert_text_at_cursor("한글")
            await _settle(pilot)
            assert app.cursor_position == _drawn_cursor(chat)  # 끝 (+1 아님)
            for _ in range(60):
                chat.insert_text_at_cursor("가")
            await _settle(pilot)
            assert chat.scroll_x == 0 and chat.wrapped_document.height > 1  # 가로로 스크롤하지 않고 줄이 감긴다
            assert chat.content_region.height == chat.wrapped_document.height  # 감긴 줄만큼 칸이 자란다
            assert _drawn_cursor(chat) is not None
            assert app.cursor_position == _drawn_cursor(chat)  # 감긴 마지막 줄
            await pilot.press("home")
            await _settle(pilot)
            assert app.cursor_position == _drawn_cursor(chat)
            await pilot.press("end")
            await _settle(pilot)
            await pilot.resize_terminal(80, 24)
            await _settle(pilot)
            await pilot.pause(0.2)
            assert app.cursor_position == _drawn_cursor(chat)  # 창 크기 변경

    try:
        _run(scenario())
    finally:
        store.close()


def test_새_작업_창을_연_직후와_닫은_직후_하드웨어_커서(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(100, 30)) as pilot:
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            chat.insert_text_at_cursor("쓰던 글")
            await _settle(pilot)
            on_chat = _drawn_cursor(chat)
            await pilot.press("ctrl+n")
            await _settle(pilot)
            assert isinstance(app.screen, NewJobScreen)
            prompt = app.screen.query_one("#prompt", MultiLineInput)
            assert app.cursor_position == _drawn_cursor(prompt)  # 아무것도 치기 전에 (첫 조합 글자 자리)
            await pilot.press("가")
            await _settle(pilot)
            assert app.cursor_position == _drawn_cursor(prompt)
            await pilot.press("escape")
            await _settle(pilot)
            assert app.screen.focused is chat
            assert app.cursor_position == on_chat  # 닫힌 창 자리에 남지 않는다

    try:
        _run(scenario())
    finally:
        store.close()


def test_작업_목록에_포커스가_있으면_하드웨어_커서는_채팅_입력에_있다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)
    _chat(store, repo, 1)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(100, 30)) as pilot:
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            chat.insert_text_at_cursor("abc")
            await _settle(pilot)
            on_chat = _drawn_cursor(chat)
            app.query_one("#jobs", DataTable).focus()
            await _settle(pilot)
            assert app.cursor_position == on_chat
            await pilot.press("d")  # 목록에서 글자를 치면 채팅 입력으로 들어간다
            await _settle(pilot)
            assert chat.value == "abcd"
            assert app.cursor_position == _drawn_cursor(chat)

    try:
        _run(scenario())
    finally:
        store.close()


def test_역할_고치기_창의_여러_줄_입력도_하드웨어_커서가_커서_칸에_있다(env, repo):
    cfg = config.load()
    store = Store(cfg.db_path)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(100, 24)) as pilot:
            definition = {"prompt": "\n".join(f"{i}번째 지시 줄" for i in range(60))}
            await app.push_screen(RoleEditScreen(cfg, team.LEAD_ROLE, definition))
            await _settle(pilot)
            area = app.screen.query_one("#role-prompt", TextArea)
            assert app.screen.focused is area and area.cursor_blink is False
            for _ in range(5):
                await pilot.press("pagedown")
            await _settle(pilot)
            assert area.scroll_y > 0
            assert app.cursor_position == area.cursor_screen_offset
            assert area.content_region.contains(*app.cursor_position)

    try:
        _run(scenario())
    finally:
        store.close()


def test_가만히_있으면_하드웨어_커서를_다시_고치지_않는다(env, repo, monkeypatch):
    cfg = config.load()
    store = Store(cfg.db_path)
    _chat(store, repo, 2)
    fixes = []
    real = tui.textinput.sync_cursor
    monkeypatch.setattr(tui.textinput, "sync_cursor", lambda app, *a: fixes.append(real(app, *a)) or fixes[-1])

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(100, 30)) as pilot:
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            chat.insert_text_at_cursor("가나다")
            await pilot.pause(0.5)
            fixes.clear()
            await pilot.pause(2.2)  # 1초 갱신 두 번 포함
            assert True not in fixes

    try:
        _run(scenario())
    finally:
        store.close()


def test_kitty_키보드_프로토콜은_환경_변수로_끈다():
    from coliday import cli

    environ = {"COLIDAY_KITTY_KEYS": "0"}
    cli._terminal_env(environ)
    assert environ["TEXTUAL_DISABLE_KITTY_KEY"] == "1"
    untouched = {"COLIDAY_KITTY_KEYS": "1"}
    cli._terminal_env(untouched)
    assert "TEXTUAL_DISABLE_KITTY_KEY" not in untouched
    assert "TEXTUAL_DISABLE_KITTY_KEY" not in (lambda e: (cli._terminal_env(e), e)[1])({})


def test_긴_채팅에서_글자가_화면에_나오기까지_오래_걸리지_않는다(env, repo):
    """시간 검사는 넉넉하게 하나만 (창을 쓰기 전 60차례 채팅 median 약 100ms, 고친 뒤 수 ms)."""
    cfg = config.load()
    store = Store(cfg.db_path)
    _chat(store, repo, 60, tools=10)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        shown: list[float] = []
        real_hook = app.post_display_hook

        def hook():
            shown.append(time.perf_counter())
            real_hook()

        app.post_display_hook = hook
        async with app.run_test(size=(160, 45)) as pilot:
            await _until(pilot, lambda: app.selected_id is not None)
            chat = app.query_one("#chat", MultiLineInput)
            chat.focus()
            await pilot.pause(0.5)
            delays = []
            for _ in range(25):
                shown.clear()
                t0 = time.perf_counter()
                chat.insert_text_at_cursor("한")
                while not shown and time.perf_counter() - t0 < 2:
                    await asyncio.sleep(0.001)
                delays.append((shown[0] if shown else time.perf_counter()) - t0)
                await asyncio.sleep(0.05)
            assert statistics.median(delays) < 0.04, delays

    try:
        _run(scenario())
    finally:
        store.close()


def test_창_너비가_바뀌면_1초_갱신을_기다리지_않고_묶음_패널을_새_너비로_다시_자른다(env, repo, monkeypatch):
    """1초 갱신은 DB 가 그대로면 패널을 건너뛴다: 너비에 맞춰 자른 줄은 크기 변경에서 바로 다시 그려야 한다."""
    from types import SimpleNamespace

    from coliday import topics

    monkeypatch.setattr(tui, "POLL_SEC", 3600)  # 1초 갱신 없이도
    cfg = config.load()
    store = Store(cfg.db_path)
    job = _chat(store, repo, 1)
    name = "아주 긴 묶음 이름 " * 12
    phase = SimpleNamespace(id=1, job_id=job.id, position=1, start_index=1, end_index=1, name=name, summary="")
    listed = SimpleNamespace(job_id=job.id, revision=1, loose=(), queued=(), more=0,
                             phases=(SimpleNamespace(phase=phase, turns=(), turn_count=1, hidden=0),))
    monkeypatch.setattr(topics, "panel_phases", lambda store, job_id, **kw: listed)

    def first_row(app) -> str:
        return str(app.query_one("#bundle").get_option_at_index(0).prompt)

    async def scenario():
        app = ColidayApp(cfg, store, default_dir=str(repo))
        async with app.run_test(size=(120, 40)) as pilot:
            await _until(pilot, lambda: app.selected_id == job.id and first_row(app).endswith("…"))
            await _settle(pilot)
            panel = app.query_one("#bundle")
            narrow = first_row(app)
            assert len(narrow) <= panel.scrollable_content_region.width
            # 포커스로 패널 높이가 바뀌어도 (너비는 그대로) 내용은 그대로이고 오류 없이 다시 맞춘다
            app.screen.set_focus(panel)
            await _settle(pilot)
            assert first_row(app) == narrow
            await pilot.resize_terminal(200, 40)
            await _settle(pilot)
            await pilot.pause(0.2)
            wide = first_row(app)
            assert len(wide) > len(narrow)
            assert len(wide) <= panel.scrollable_content_region.width

    try:
        _run(scenario())
    finally:
        store.close()


def test_cli를_가져와도_textual은_아직_가져오지_않는다(tmp_path):
    """COLIDAY_KITTY_KEYS 는 textual 을 가져오기 전에 옮겨야 효과가 있다 (textual 은 가져올 때 환경 변수를 한 번 읽는다)."""
    import sys

    src = str(Path(__file__).parents[1] / "src")
    code = "import sys, coliday.cli; print('textual' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                         env={**os.environ, "PYTHONPATH": src, "COLIDAY_HOME": str(tmp_path / "home")})
    assert out.stdout.strip() == "False"
