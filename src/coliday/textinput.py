"""한글(IME) 입력에 맞춘 입력칸과 하드웨어 커서 맞추기.

터미널은 조합 중인 글자(예: 'ㅎ' → '하' → '한')를 앱에 보내지 않고 **하드웨어 커서 자리**에 직접 그린다.
Textual 은 커서를 숨긴 채 렌더할 때마다 하드웨어 커서를 `app.cursor_position` 으로 옮기는데, 기본 Input 은
- 글 끝에서는 그 값을 한 칸 오른쪽(+1)으로 두고,
- 가로 스크롤 전에 계산해 넘친 입력에서는 화면 밖을 가리키고,
- 창 크기가 바뀌거나 대화 상자가 닫혀도 고치지 않는다.
그래서 조합 글자가 엉뚱한 곳에 보였다. 또 글자 하나마다 화면 전체 레이아웃을 다시 계산해(virtual_size 가 layout 반응형)
큰 화면에서는 키 입력이 수십~수백 ms 늦었다.

여러 줄 입력(채팅·새 작업 요청)은 `MultiLineInput`(TextArea 기반)을 쓴다. Input 은 여러 줄을 붙여 넣으면 첫 줄만 넣는다.
Enter 는 보내기(Submitted), Shift+Enter·Ctrl+J·Alt+Enter 는 줄바꿈이다. 터미널이 Shift+Enter 를 Enter 와 구분해 보내려면
kitty 키보드 프로토콜이 필요하다 (없으면 Ctrl+J 만 줄바꿈이다. Option+Enter 는 `ESC CR` 이라 Enter 로 읽힌다).

Textual 의 비공개 동작(`Input._watch_value` 안의 refresh, `_position_to_cell`)에 기대는 코드는 이 파일에만 둔다.
Textual 을 올리면 tests/test_textinput.py 가 깨져 알려 준다 (pyproject 는 textual>=8,<9).
"""

from __future__ import annotations

from textual import events
from textual.actions import SkipAction
from textual.app import App
from textual.binding import Binding
from textual.css.query import NoMatches
from textual.geometry import Offset, Region
from textual.message import Message
from textual.reactive import reactive
from textual.widget import Widget
from textual.widgets import Input, TextArea

from coliday import safetext

__all__ = ["ImeInput", "ImeTextArea", "MultiLineInput", "cursor_target", "hardware_cursor", "sync_cursor"]


class ImeInput(Input):
    """Input 과 같다. 다른 점:

    1. 값이 바뀔 때 화면 전체 레이아웃 대신 이 칸만 다시 그린다 (크기가 내용을 따르는 width/height:auto 칸은 예외).
       가로 스크롤은 virtual_size·max_scroll_x 를 위젯 속성에서 바로 읽으므로 그대로 동작한다.
    2. 커서가 깜빡이지 않는다: 깜빡일 때마다(0.5초) 입력 줄을 다시 그려 조합 중인 글자 위로 화면을 쓴다.
    3. 하드웨어 커서를 실제로 그려진 커서 칸에 둔다 (Textual 값의 끝 +1, 스크롤 전 계산을 바로잡는다).
    """

    cursor_blink = reactive(False, init=False)

    _in_value_watch = False

    def _watch_value(self, value: str) -> None:
        self._in_value_watch = True
        try:
            super()._watch_value(value)
        finally:
            self._in_value_watch = False

    def refresh(self, *regions: Region, repaint: bool = True, layout: bool = False, recompose: bool = False) -> ImeInput:
        if layout and self._in_value_watch and not self.styles.auto_dimensions:
            layout = False  # virtual_size 바뀜이 부른 전체 레이아웃: 크기는 그대로라 이 칸만 다시 그리면 된다
        super().refresh(*regions, repaint=repaint, layout=layout, recompose=recompose)
        return self

    def _watch_selection(self, selection) -> None:  # type: ignore[no-untyped-def]
        super()._watch_selection(selection)
        if self._initial_value and self.has_focus:
            # Textual 은 값이 처음 바뀔 때 스크롤하지 않는다: 빈 칸에 긴 글을 붙여 넣으면 커서가 화면 밖에 남는다.
            self._show_cursor_cell()
        self._place_cursor()

    def watch_scroll_x(self, old_value: float, new_value: float) -> None:
        super().watch_scroll_x(old_value, new_value)
        self._place_cursor()  # 가로 스크롤은 커서 계산 뒤에 일어난다: 스크롤한 뒤 값으로 다시 맞춘다

    def _on_focus(self, event) -> None:  # type: ignore[no-untyped-def]
        # Textual 은 MRO 의 클래스마다 _on_focus 를 따로 부른다 (이 메서드 다음에 Input._on_focus 가 돈다): super 를 부르지 않는다.
        # Input 처리(선택·app.cursor_position 설정)가 끝난 뒤, 다음 렌더 전에 보정한다.
        self.call_next(self._focused)

    def _focused(self) -> None:
        if not self.has_focus:
            return
        self._show_cursor_cell()  # 긴 기본값(폴더 경로 등)이 든 칸에 들어오면 커서가 보이게 (조합 글자가 그 자리에 뜬다)
        self._place_cursor()

    def _position_to_cell(self, position: int) -> int:
        # 비밀번호 칸은 글자마다 '•' 한 칸으로 그린다: 2칸 글자(한글)가 들어가도 그린 모양 기준으로 센다 (스크롤·커서 모두).
        return position if self.password else super()._position_to_cell(position)

    def _cell_offset_to_index(self, offset: int) -> int:
        if not self.password:
            return super()._cell_offset_to_index(offset)
        return min(max(offset + int(self.scroll_x), 0), len(self.value))  # 마우스 클릭도 '•' 한 칸 기준

    def on_resize(self) -> None:
        if self.has_focus:  # 칸이 좁아지면 Textual 은 스크롤을 고치지 않아 끝의 커서가 화면 밖에 남는다
            self.call_after_refresh(self._show_cursor_cell)

    def _show_cursor_cell(self) -> None:
        self.scroll_to_region(Region(self._cursor_offset, 0, width=1, height=1), force=True, animate=False)

    def _place_cursor(self) -> None:
        _place_cursor(self)


def _place_cursor(widget: Widget) -> None:
    """Textual 이 방금 넣은 app.cursor_position 을 실제 커서 칸으로 덮어쓴다 (첫 프레임부터 맞게).

    포커스가 없는 칸의 값이 바뀌어도 Textual 은 하드웨어 커서를 그 칸으로 옮긴다: 그때도 포커스 기준 목표로 되돌린다.
    아직 배치 전이라 목표를 모르면 그대로 둔다 (렌더 뒤 sync_cursor 가 맞춘다).
    """
    if not widget.is_mounted:
        return
    app = widget.app
    want = cursor_target(app, getattr(app, "cursor_fallback", "#chat"))
    if want is not None:
        app.cursor_position = want


class ImeTextArea(TextArea):
    """TextArea 와 같다. 다른 점:

    1. 커서가 깜빡이지 않는다 (ImeInput 과 같은 이유: 깜빡일 때마다 조합 중인 글자 위로 줄을 다시 그린다).
    2. 하드웨어 커서를 포커스 기준 목표에 둔다: 기본 TextArea 는 포커스가 없어도 글이 바뀌거나 스크롤되면
       app.cursor_position 을 자기 커서로 옮긴다.
    3. 붙여 넣은 글의 \r\n·\r 을 \n 으로 바꾸고 터미널 제어 문자를 걸러 낸다 (safetext.printable).
    4. 기본값: 줄 강조 없음, 자동 줄바꿈(soft wrap).
    """

    cursor_blink = reactive(False, init=False)

    def __init__(self, text: str = "", *, soft_wrap: bool = True, highlight_cursor_line: bool = False,
                 **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__(text, soft_wrap=soft_wrap, highlight_cursor_line=highlight_cursor_line, **kwargs)

    async def _on_paste(self, event: events.Paste) -> None:
        # Textual 은 MRO 의 _on_paste 를 클래스마다 부른다: TextArea._on_paste 가 한 번 더 넣지 않게 막는다.
        event.stop()
        event.prevent_default()
        self.paste_text(event.text)

    def paste_text(self, text: str) -> None:
        """붙여 넣기: 선택 영역(없으면 커서 자리)을 걸러 낸 글로 바꾸고 커서를 그 끝에 둔다."""
        if self.read_only:
            return
        text = safetext.printable(text)
        if text:
            self.replace(text, *self.selection, maintain_selection_offset=False)

    def _watch_selection(self, previous_selection, selection) -> None:  # type: ignore[no-untyped-def]
        super()._watch_selection(previous_selection, selection)
        _place_cursor(self)

    def _watch_scroll_x(self) -> None:
        super()._watch_scroll_x()
        _place_cursor(self)

    def _watch_scroll_y(self) -> None:
        super()._watch_scroll_y()
        _place_cursor(self)

    def _watch_has_focus(self, focus: bool) -> None:
        super()._watch_has_focus(focus)
        _place_cursor(self)

    def on_resize(self) -> None:
        if self.has_focus:  # 높이가 자라거나 줄이 다시 감기면 커서가 화면 밖에 남을 수 있다
            self.call_after_refresh(self.scroll_cursor_visible)


class MultiLineInput(ImeTextArea):
    """여러 줄을 받는 한 칸 입력. 내용만큼 자라고(max-height 까지) 그 뒤로는 안에서 스크롤한다.

    - Enter: Submitted 를 보낸다 (줄을 넣지 않는다).
    - Shift+Enter · Ctrl+J · Alt+Enter: 줄바꿈. priority 바인딩이라 한글 자판의 Ctrl+ㅓ 도 Ctrl+J 로 잡힌다 (LayoutKeysMixin).
    - PgUp/PgDn 은 처리하지 않고 넘긴다 (앱의 타임라인 스크롤).
    - Input 과 같은 이름의 API: value, insert_text_at_cursor, placeholder, clear.
    """

    DEFAULT_CSS = """
    MultiLineInput {
        height: auto;
        min-height: 3;
        max-height: 8;
    }
    """

    BINDINGS = [Binding("shift+enter,ctrl+j,alt+enter", "newline", "줄바꿈", show=False, priority=True)]

    class Submitted(Message):
        """Enter 를 눌렀다. value 는 그때의 글 전체 (여러 줄)."""

        def __init__(self, input: MultiLineInput, value: str) -> None:
            super().__init__()
            self.input = input
            self.value = value

        @property
        def control(self) -> MultiLineInput:
            return self.input

    async def _on_key(self, event: events.Key) -> None:
        if event.key == "enter":
            # TextArea._on_key 가 줄을 넣지 않게 막는다 (super 를 부르지 않는다: Textual 이 MRO 마다 따로 부른다)
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self, self.text))

    def action_newline(self) -> None:
        if self.read_only:
            return
        self.replace("\n", *self.selection, maintain_selection_offset=False)

    def action_cursor_page_up(self) -> None:
        raise SkipAction()

    def action_cursor_page_down(self) -> None:
        raise SkipAction()

    @property
    def value(self) -> str:
        return self.text

    @value.setter
    def value(self, text: str) -> None:
        self.load_text(text)
        self.move_cursor(self.document.end)

    def insert_text_at_cursor(self, text: str) -> None:
        """커서 자리(선택 영역이 있으면 그 자리)에 글을 넣는다. 걸러 내지 않는다 (키 입력 한 글자용)."""
        self.replace(text, *self.selection, maintain_selection_offset=False)


def hardware_cursor(widget: Widget) -> Offset | None:
    """입력 위젯에 실제로 그려진 커서 칸의 화면 좌표. 화면에 없으면 None.

    Input: 내용 영역 x + 커서 앞 글의 칸 수 - 가로 스크롤 (Textual 의 끝 +1 없이). 비밀번호 칸은 '•' 한 칸씩.
    TextArea: cursor_screen_offset (줄 번호 칸·스크롤 반영).
    """
    if not widget.is_mounted or not widget.display:
        return None
    region = widget.content_region
    if not region.area:
        return None
    if isinstance(widget, Input):
        position = widget.cursor_position
        # 비밀번호 칸은 '•' 한 칸씩 그린다 (ImeInput 은 _position_to_cell 이 이미 그렇게 센다. 기본 Input 도 그린 모양 기준으로)
        cells = position if widget.password else widget._position_to_cell(position)
        x = region.x + cells - int(widget.scroll_x)
        return Offset(min(max(x, region.x), region.right - 1), region.y)
    if isinstance(widget, TextArea):
        x, y = widget.cursor_screen_offset
        return Offset(min(max(x, region.x), region.right - 1), min(max(y, region.y), region.bottom - 1))
    return None


def cursor_target(app: App, fallback: str | Widget | None = "#chat") -> Offset | None:
    """하드웨어 커서가 있어야 할 곳. 건드리지 않아야 하면 None.

    1. 현재 화면에서 포커스가 Input/TextArea 면 그 커서 칸.
    2. 맨 아래(메인) 화면이고 포커스가 입력칸이 아니면 fallback(채팅 입력) 의 커서 칸: 메인 화면에서는 어디에
       포커스가 있든 글자가 채팅 입력으로 가므로 조합 중인 첫 글자도 그 자리에 보여야 한다.
    3. 대화 상자에서 입력칸이 아닌 곳(확인 창·메뉴)이면 None.

    fallback 은 선택자나 위젯. 렌더마다 부르므로 큰 화면에서는 위젯을 넘긴다 (선택자는 화면 전체를 훑는다).
    앱에 cursor_fallback 속성이 있으면 ImeInput 도 그것을 쓴다.
    """
    try:
        screen = app.screen
        stack = app.screen_stack
    except Exception:  # 화면이 없다 (시작 전·종료 중)
        return None
    focused = screen.focused
    if isinstance(focused, (Input, TextArea)):
        return hardware_cursor(focused)
    if fallback is None or not stack or screen is not stack[0]:
        return None
    if isinstance(fallback, Widget):
        widget = fallback
        if not widget.is_attached or widget.screen is not screen:
            return None
    else:
        try:
            widget = screen.query_one(fallback)
        except NoMatches:
            return None
    if isinstance(widget, (Input, TextArea)):
        return hardware_cursor(widget)
    return None


def sync_cursor(app: App, fallback: str | Widget | None = "#chat") -> bool:
    """렌더 직후(post_display_hook) 부른다. 하드웨어 커서가 목표와 다르면 고치고 그 한 칸을 다시 그리게 한다.

    Textual 은 화면을 쓸 때마다 마지막에 커서를 app.cursor_position 으로 옮기므로, 한 칸 refresh 로 다음 프레임에 반영된다.
    같으면 아무것도 하지 않는다 (무한 갱신 없음). 바꿨으면 True.
    """
    want = cursor_target(app, fallback)
    if want is None or want == app.cursor_position:
        return False
    app.cursor_position = want
    app.screen.refresh(Region(want.x, want.y, 1, 1))
    return True
