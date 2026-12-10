"""ImeInput 와 하드웨어 커서 맞추기 (작은 App, DB 없음).

커서 기대값은 구현과 같은 공식으로 만들지 않는다: 화면에 **실제로 그려진 커서 칸**(render_line 에서 커서 스타일 세그먼트)을 찾는다.
터미널은 조합 중인 한글을 하드웨어 커서(app.cursor_position) 자리에 그리므로 둘이 같아야 한다.
"""

import asyncio

import pytest

pytest.importorskip("textual")

from textual.app import App, ComposeResult  # noqa: E402
from textual.containers import VerticalScroll  # noqa: E402
from textual.geometry import Offset  # noqa: E402
from textual.screen import ModalScreen  # noqa: E402
from textual.widgets import Button, Input, Static, TextArea  # noqa: E402

from coliday.textinput import ImeInput, cursor_target, sync_cursor  # noqa: E402


def drawn_cursor(widget: Input) -> Offset | None:
    """입력칸 첫 줄을 그려 커서 스타일이 칠해진 칸을 찾는다 (화면 좌표)."""
    cursor = widget.get_component_rich_style("input--cursor")
    x = 0
    for segment in widget.render_line(0):
        style = segment.style
        if (style is not None and not segment.control and style.reverse == cursor.reverse
                and style.bgcolor == cursor.bgcolor and style.color == cursor.color):
            region = widget.content_region
            return Offset(region.x + x, region.y)
        x += segment.cell_length
    return None


class Dialog(ModalScreen[None]):
    def compose(self) -> ComposeResult:
        yield ImeInput(id="field", placeholder="대화 상자 입력")

    def on_mount(self) -> None:
        self.query_one("#field").focus()


class AreaDialog(ModalScreen[None]):
    def compose(self) -> ComposeResult:
        area = TextArea("\n".join(f"{i}번째 줄 가나다라" for i in range(40)), id="area", soft_wrap=True)
        area.cursor_blink = False
        area.styles.height = 8  # 안에서 스크롤하게
        yield area

    def on_mount(self) -> None:
        self.query_one("#area").focus()


class Demo(App[None]):
    CSS = "#chat { border-left: none; border-right: none; } #auto { width: auto; }"

    def __init__(self, cls: type[Input] = ImeInput, blocks: int = 60) -> None:
        super().__init__()
        self._cls = cls
        self._blocks = blocks
        self.fixes = 0

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="log"):
            for i in range(self._blocks):
                yield Static(f"줄 {i}\n" * 3)
        yield Button("버튼", id="btn")
        yield self._cls(id="chat", select_on_focus=False)

    def post_display_hook(self) -> None:
        if sync_cursor(self):
            self.fixes += 1


def _run(coro):
    asyncio.run(coro)


async def _settle(pilot) -> None:
    await pilot.pause()
    await pilot.pause(0.05)  # 한 칸 보정이 한 프레임 늦게 그려질 수 있다


def _full_layouts(screen) -> list[bool]:
    calls: list[bool] = []
    original = screen._refresh_layout

    def counted(*args, **kwargs):
        calls.append(bool(kwargs.get("scroll", False)))
        return original(*args, **kwargs)

    screen._refresh_layout = counted
    return calls


@pytest.mark.parametrize("cls, expect_layouts", [(ImeInput, False), (Input, True)])
def test_글자_입력은_화면_전체_레이아웃을_부르지_않는다(cls, expect_layouts):
    """ImeInput 은 0회. 같은 시나리오에서 기본 Input 은 매 글자 전체 레이아웃을 부른다 (이 테스트가 그 차이를 잡는다)."""

    async def scenario():
        app = Demo(cls)
        async with app.run_test(size=(60, 20)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            await _settle(pilot)
            calls = _full_layouts(app.screen)
            for ch in "가나다라마바사아자차카타파하" * 2 + "ab":
                chat.insert_text_at_cursor(ch)
                await pilot.pause()
            full = [c for c in calls if not c]
            assert bool(full) is expect_layouts, f"전체 레이아웃 {len(full)}회"
            assert chat.value.endswith("하ab")

    _run(scenario())


def test_폭이_내용을_따르는_입력칸은_계속_커진다():
    """width:auto 칸은 레이아웃이 필요하다: 낮추지 않는다."""

    class AutoApp(App[None]):
        CSS = "#auto { width: auto; }"

        def compose(self) -> ComposeResult:
            yield ImeInput(id="auto")

    async def scenario():
        app = AutoApp()
        async with app.run_test(size=(80, 10)) as pilot:
            field = app.query_one("#auto", Input)
            field.focus()
            await _settle(pilot)
            before = field.size.width
            field.insert_text_at_cursor("가나다라마바사아자차")
            await _settle(pilot)
            assert field.size.width > before

    _run(scenario())


def test_가로_스크롤과_창_크기_변경은_그대로_동작한다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(40, 12)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            await _settle(pilot)
            chat.insert_text_at_cursor("가" * 60)
            await _settle(pilot)
            assert chat.max_scroll_x > 0 and chat.scroll_x == chat.max_scroll_x
            await pilot.press("home")
            await _settle(pilot)
            assert chat.scroll_x == 0
            await pilot.press("end")
            await _settle(pilot)
            assert chat.scroll_x == chat.max_scroll_x > 0
            await pilot.resize_terminal(70, 12)
            await _settle(pilot)
            await pilot.pause(0.2)
            assert chat.max_scroll_x == chat.virtual_size.width - chat.scrollable_content_region.width
            assert drawn_cursor(chat) is not None

    _run(scenario())


def test_커서는_깜빡이지_않고_늘_그려져_있다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(40, 12)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("한글")
            seen = set()
            for _ in range(8):  # 기본 Input 은 0.5초마다 커서를 숨겼다 보였다 한다
                await pilot.pause(0.15)
                seen.add(drawn_cursor(chat) is not None)
            assert seen == {True}
            assert chat.cursor_blink is False

    _run(scenario())


@pytest.mark.parametrize("text, keys", [
    ("", []),
    ("ab", []),
    ("한글", []),
    ("가" * 60, []),  # 폭을 넘어 가로 스크롤
    ("가" * 60, ["home"]),
    ("가" * 60, ["home", "end"]),
    ("가나다라마", ["left", "left", "left"]),  # 가운데
    ("abc한글def", ["left", "left"]),
])
def test_하드웨어_커서는_그려진_커서_칸에_있다(text, keys):
    async def scenario():
        app = Demo()
        async with app.run_test(size=(40, 12)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            await _settle(pilot)
            chat.insert_text_at_cursor(text)
            await _settle(pilot)
            for key in keys:
                await pilot.press(key)
                await _settle(pilot)
            drawn = drawn_cursor(chat)
            assert drawn is not None
            assert app.cursor_position == drawn

    _run(scenario())


def test_창_크기를_바꿔도_하드웨어_커서가_따라간다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 20)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("가" * 50)
            await _settle(pilot)
            before = app.cursor_position
            await pilot.resize_terminal(45, 14)
            await _settle(pilot)
            await pilot.pause(0.2)
            assert app.cursor_position != before
            assert app.cursor_position == drawn_cursor(chat)

    _run(scenario())


def test_대화_상자를_열고_닫으면_커서가_그_입력칸으로_갔다가_돌아온다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 20)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("채팅 입력")
            await _settle(pilot)
            on_chat = drawn_cursor(chat)
            assert app.cursor_position == on_chat

            await app.push_screen(Dialog())
            await _settle(pilot)
            field = app.screen.query_one("#field", Input)
            assert app.cursor_position == drawn_cursor(field)  # 아무것도 치기 전에도 (조합 첫 글자 자리)
            await pilot.press("가")
            await _settle(pilot)
            assert app.cursor_position == drawn_cursor(field)

            app.pop_screen()
            await _settle(pilot)
            assert app.screen.focused is chat
            assert app.cursor_position == on_chat  # 닫힌 창 자리에 남지 않는다

    _run(scenario())


def test_메인_화면에서_입력칸이_아닌_곳에_포커스면_채팅_입력의_커서에_둔다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 20)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("abc")
            await _settle(pilot)
            on_chat = drawn_cursor(chat)
            app.query_one("#btn", Button).focus()
            await _settle(pilot)
            assert drawn_cursor(chat) is None  # 포커스가 없으면 커서를 그리지 않는다
            assert app.cursor_position == on_chat

    _run(scenario())


def test_대화_상자의_입력칸이_아닌_곳에_포커스면_커서를_건드리지_않는다():
    class ButtonDialog(ModalScreen[None]):
        def compose(self) -> ComposeResult:
            yield Button("확인", id="ok")

        def on_mount(self) -> None:
            self.query_one("#ok").focus()

    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 20)) as pilot:
            await app.push_screen(ButtonDialog())
            await _settle(pilot)
            assert cursor_target(app) is None
            assert sync_cursor(app) is False

    _run(scenario())


def test_TextArea는_스크롤해도_그_커서_칸에_둔다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 16)) as pilot:
            await app.push_screen(AreaDialog())
            await _settle(pilot)
            area = app.screen.query_one("#area", TextArea)
            for _ in range(6):
                await pilot.press("pagedown")
            await _settle(pilot)
            assert area.scroll_y > 0
            region = area.content_region
            assert app.cursor_position == area.cursor_screen_offset
            assert region.contains(*app.cursor_position)
            for _ in range(3):
                await pilot.press("pageup")
            await _settle(pilot)
            assert app.cursor_position == area.cursor_screen_offset

    _run(scenario())


def test_맞춘_뒤에는_가만히_있어도_다시_고치지_않는다():
    async def scenario():
        app = Demo()
        async with app.run_test(size=(60, 20)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("가나다" * 10)
            await _settle(pilot)
            await pilot.pause(0.3)
            fixes = app.fixes
            await pilot.pause(2)
            assert app.fixes == fixes  # 무한 갱신 없음

    _run(scenario())


def test_비밀번호_칸은_점_하나를_한_칸으로_센다():
    class PasswordApp(Demo):
        def compose(self) -> ComposeResult:
            yield ImeInput(id="chat", password=True)

    async def scenario():
        app = PasswordApp()
        async with app.run_test(size=(40, 8)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            chat.insert_text_at_cursor("한글비번")
            await _settle(pilot)
            assert app.cursor_position == drawn_cursor(chat)

    _run(scenario())


def test_포커스를_받은_첫_프레임부터_하드웨어_커서가_맞다():
    """렌더 뒤 보정(sync_cursor) 없이 ImeInput 만으로: 포커스 직후 그려진 첫 프레임의 커서 위치."""

    class NoSync(App[None]):
        def __init__(self) -> None:
            super().__init__()
            self.frames: list[tuple] = []

        def compose(self) -> ComposeResult:
            yield Button("버튼", id="btn")
            yield ImeInput(value="가나다", id="field", select_on_focus=False)

        def post_display_hook(self) -> None:
            field = self.query_one("#field", Input)
            if field.has_focus:
                self.frames.append((self.cursor_position, drawn_cursor(field)))

    async def scenario():
        app = NoSync()
        async with app.run_test(size=(40, 10)) as pilot:
            app.query_one("#btn").focus()
            await _settle(pilot)
            app.query_one("#field").focus()
            await _settle(pilot)
            assert app.frames
            cursor, drawn = app.frames[0]
            assert drawn is not None and cursor == drawn

    _run(scenario())


def test_비밀번호_칸에_한글이_넘쳐도_커서가_그려진_칸에_있다():
    class PasswordApp(Demo):
        def compose(self) -> ComposeResult:
            yield ImeInput(id="chat", password=True)

    async def scenario():
        app = PasswordApp()
        async with app.run_test(size=(30, 8)) as pilot:
            chat = app.query_one("#chat", Input)
            chat.focus()
            for ch in "한글비밀번호" * 8:  # '•' 48칸: 폭을 넘는다
                chat.insert_text_at_cursor(ch)
            await _settle(pilot)
            assert chat.scroll_x > 0
            drawn = drawn_cursor(chat)
            assert drawn is not None and app.cursor_position == drawn
            for _ in range(33):  # 가운데로: 2칸으로 세면 '보인다'고 착각해 스크롤하지 않는 자리
                await pilot.press("left")
            await _settle(pilot)
            drawn = drawn_cursor(chat)
            assert drawn is not None and app.cursor_position == drawn
            await pilot.press("home")
            await _settle(pilot)
            assert chat.scroll_x == 0 and app.cursor_position == drawn_cursor(chat)

    _run(scenario())
