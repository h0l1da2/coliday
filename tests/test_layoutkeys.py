"""한글 자판 상태의 단축키 정규화 (coliday.layoutkeys).

Textual 의 비공개 API(App._check_bindings)에 기대므로, Textual 을 올려 키 처리 경로가 바뀌면 이 파일이 깨져 알려 준다.
키는 실제 터미널 바이트를 Textual 의 파서(XTermParser)로 읽어 드라이버로 넣는다 (터미널에서 들어오는 경로와 같다).
"""

from __future__ import annotations

import asyncio
import inspect

import pytest

pytest.importorskip("textual")

from textual import events  # noqa: E402
from textual._xterm_parser import XTermParser  # noqa: E402
from textual.app import App, ComposeResult  # noqa: E402
from textual.binding import Binding  # noqa: E402
from textual.screen import ModalScreen  # noqa: E402
from textual.widget import Widget  # noqa: E402
from textual.widgets import Button, Input, TextArea  # noqa: E402

from coliday.layoutkeys import DUBEOLSIK, LayoutKeysMixin, latin_key, unrecognized_key  # noqa: E402


def parse(raw: str) -> list[events.Key]:
    return [event for event in XTermParser().feed(raw) if isinstance(event, events.Key)]


async def feed(pilot, raw: str) -> None:
    """터미널이 보낸 바이트를 Textual 파서로 읽어 드라이버 경로로 넣는다 (Pilot.press 와 같은 경로)."""
    app = pilot.app
    keys = parse(raw)
    assert keys, raw
    for key in keys:
        key.set_sender(app)
        app._driver.send_message(key)
    await pilot.pause()
    await pilot.pause()


# ── 매핑 ───────────────────────────────────────────────────

def test_textual_파서가_한글_자판의_ctrl_n을_자모_키로_읽는다():
    # 이 전제가 바뀌면(Textual 이 alternate keys 를 쓰게 되는 등) 정규화가 필요 없거나 달라진다.
    assert [(k.key, k.character) for k in parse("\x1b[12636;5u")] == [("ctrl+ㅜ", None)]
    assert [k.key for k in parse("\x1b[110;5u")] == ["ctrl+n"]
    assert [k.key for k in parse("\x0e")] == ["ctrl+n"]
    assert [k.key for k in parse("\x1b[12610;6u")] == ["ctrl+shift+ㅂ"]


def test_textual은_shift_글자를_대문자_키로_쓴다():
    # 수식키 없는 쌍자음(ㅃ 등)을 대문자로 바꾸는 근거: Shift+q 는 'Q' 로, Ctrl+Shift+q 는 'ctrl+shift+q' 로 읽힌다.
    assert [k.key for k in parse("\x1b[113;2;81u")] == ["Q"]
    assert [k.key for k in parse("\x1b[113;6u")] == ["ctrl+shift+q"]


def test_두벌식_표는_26개_영문자와_shift_7개를_빠짐없이_한_번씩_쓴다():
    lower = [v for v in DUBEOLSIK.values() if v.islower()]
    upper = [v for v in DUBEOLSIK.values() if v.isupper()]
    assert sorted(lower) == [chr(c) for c in range(ord("a"), ord("z") + 1)]
    assert sorted(upper) == sorted("QWERTOP")


@pytest.mark.parametrize("key, focused, want", [
    ("ctrl+ㅜ", False, "ctrl+n"),
    ("ctrl+ㅜ", True, "ctrl+n"),          # 입력칸에서도 수식키가 붙으면 바꾼다 (글자를 넣지 않는다)
    ("alt+ctrl+ㅂ", True, "alt+ctrl+q"),
    ("ctrl+shift+ㅂ", False, "ctrl+shift+q"),
    ("ctrl+ㅃ", False, "ctrl+shift+q"),   # 쌍자음은 Shift 가 눌린 것
    ("alt+ㅖ", False, "alt+shift+p"),
    ("ㅛ", False, "y"),
    ("ㅃ", False, "Q"),
    ("ㅛ", True, None),                    # 입력칸의 글자는 절대 바꾸지 않는다
    ("ㅃ", True, None),
    ("한", False, None),                   # 완성형 글자·표에 없는 키
    ("ctrl+한", False, None),
    ("ctrl+n", False, None),
    ("n", False, None),
    ("ctrl+ж", False, None),
])
def test_자모_키를_같은_자리_영문_키로_바꾼다(key, focused, want):
    assert latin_key(key, focused) == want


@pytest.mark.parametrize("key, want", [
    ("ctrl+ж", True),
    ("alt+ж", True),
    ("ctrl+한", True),
    ("ctrl+middle_dot", True),
    ("ctrl+ㅜ", False),   # 표에 있다
    ("ctrl+n", False),
    ("ctrl+f1", False),
    ("ctrl+home", False),
    ("ж", False),         # 수식키 없음: 글자다
    ("shift+ж", False),
    ("super+ж", False),
])
def test_알아보지_못한_단축키(key, want):
    assert unrecognized_key(key) is want


def test_정규화가_기대는_textual_비공개_api가_그대로다():
    sig = inspect.signature(App._check_bindings)
    assert list(sig.parameters) == ["self", "key", "priority"]
    assert inspect.iscoroutinefunction(App._check_bindings)


# ── 앱: priority·화면·위젯·모달 바인딩 모두 ───────────────────────────

class Box(Widget, can_focus=True):
    BINDINGS = [Binding("ctrl+w", "app.hit('widget')")]


class Dialog(ModalScreen[str]):
    BINDINGS = [Binding("y", "dismiss('yes')"), Binding("n", "dismiss('no')"), Binding("ctrl+e", "dismiss('ctrl+e')")]

    def compose(self) -> ComposeResult:
        yield Button("ok")


class Demo(LayoutKeysMixin, App[None]):
    BINDINGS = [
        Binding("ctrl+n", "hit('priority')", priority=True),
        Binding("ctrl+b", "hit('app')"),
        Binding("a", "hit('a')"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self.hits: list[str] = []
        self.notes: list[str] = []

    def compose(self) -> ComposeResult:
        yield Input(id="input")
        yield TextArea(id="area")
        yield Box(id="box")

    def action_hit(self, what: str) -> None:
        self.hits.append(what)

    def notify(self, message, **kw) -> None:  # type: ignore[override]
        self.notes.append(str(message))


def _run(coro):
    asyncio.run(coro)


@pytest.mark.parametrize("focus", ["#input", "#area", "#box"])
def test_한글_ctrl_키가_priority와_일반_바인딩에_맞는다(focus):
    async def scenario():
        app = Demo()
        async with app.run_test() as pilot:
            app.query_one(focus).focus()
            await pilot.pause()
            await feed(pilot, "\x1b[12636;5u")   # ctrl+ㅜ → priority ctrl+n
            await feed(pilot, "\x1b[12640;5u")   # ctrl+ㅠ → 앱의 일반 ctrl+b
            assert app.hits == ["priority", "app"]
            if focus == "#box":
                await feed(pilot, "\x1b[12616;5u")   # ctrl+ㅈ → 위젯의 ctrl+w
                assert app.hits[-1] == "widget"
            assert app.notes == []

    _run(scenario())


def test_입력칸의_한글은_글자로_들어가고_단축키로_바뀌지_않는다():
    async def scenario():
        app = Demo()
        async with app.run_test() as pilot:
            box = app.query_one("#input", Input)
            box.focus()
            await pilot.pause()
            await feed(pilot, "\x1b[12609;;12609u")   # ㅁ (같은 자리 a 는 앱 바인딩이 있다)
            await feed(pilot, "한")
            assert box.value == "ㅁ한"
            area = app.query_one("#area", TextArea)
            area.focus()
            await pilot.pause()
            await feed(pilot, "\x1b[12609;;12609u")
            assert area.text == "ㅁ"
            assert app.hits == []
            # 입력칸 밖에서는 같은 자리 영문 키로 동작한다
            app.query_one("#box").focus()
            await pilot.pause()
            await feed(pilot, "\x1b[12609;;12609u")
            assert app.hits == ["a"]

    _run(scenario())


@pytest.mark.parametrize("raw, want", [
    ("\x1b[12635;;12635u", "yes"),   # ㅛ
    ("\x1b[12636;;12636u", "no"),    # ㅜ
    ("y", "yes"),
    ("\x1b[12599;5u", "ctrl+e"),     # ctrl+ㄷ: 모달의 ctrl 바인딩
])
def test_모달에서_한글_자판의_y_n이_동작한다(raw, want):
    async def scenario():
        app = Demo()
        answers: list[str] = []
        async with app.run_test() as pilot:
            app.push_screen(Dialog(), answers.append)
            await pilot.pause()
            await feed(pilot, raw)
            assert answers == [want]

    _run(scenario())


def test_알아보지_못한_ctrl_키는_한_번만_알린다():
    async def scenario():
        app = Demo()
        async with app.run_test() as pilot:
            app.query_one("#input").focus()
            await pilot.pause()
            await feed(pilot, "\x1b[1078;5u")   # ctrl+ж
            assert len(app.notes) == 1 and "COLIDAY_KITTY_KEYS=0" in app.notes[0] and "ctrl+ж" in app.notes[0]
            await feed(pilot, "\x1b[1078;5u")
            await feed(pilot, "\x1b[1092;5u")   # ctrl+ф
            assert len(app.notes) == 1
            assert app.query_one("#input", Input).value == ""   # 입력에 끼어들지 않는다
            await feed(pilot, "ж")              # 수식키 없는 글자는 그대로 들어간다
            assert app.query_one("#input", Input).value == "ж"

    _run(scenario())


def test_매핑된_자모는_바인딩이_없어도_알리지_않는다():
    async def scenario():
        app = Demo()
        async with app.run_test() as pilot:
            await feed(pilot, "\x1b[12619;5u")   # ctrl+ㅋ = ctrl+z, 바인딩 없음
            assert app.notes == [] and app.hits == []

    _run(scenario())
