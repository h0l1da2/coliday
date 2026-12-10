"""한글(두벌식) 자판 상태에서 누른 단축키를 영문 키로 알아보기.

Textual 은 kitty 키보드 프로토콜(disambiguate|report_all_keys|associated_text, alternate keys 없음)을 켠다.
이때 터미널은 한글 입력 상태의 Ctrl+N 을 `ESC[12636;5u`(ㅜ) 로 보내고, Textual 은 이것을 'ctrl+ㅜ' 로 읽어
Binding('ctrl+n') 과 맞지 않는다. 그래서 바인딩을 찾을 때만 두벌식 자모를 같은 자리의 QWERTY 키로 바꿔 한 번 더 찾는다.

- 이벤트(events.Key) 자체는 바꾸지 않는다: 입력칸·채팅 입력으로 들어가는 글자(event.character)는 그대로다.
- 수식키(ctrl/alt/shift/super/meta/hyper)가 붙은 자모 키는 언제나 바꿔 찾는다 (이런 키는 글자를 넣지 않는다).
- 수식키 없는 자모 키는 포커스가 글자 입력 위젯(Input/TextArea)이 아닐 때만 바꿔 찾는다 (확인 창의 ㅛ/ㅜ → y/n 등).
  입력칸에 포커스가 있으면 한글은 글자다: 절대 바꾸지 않는다.
- 수식키(ctrl/alt)와 함께 왔는데 ASCII 도, 매핑 표의 자모도 아닌 키(세벌식·다른 언어 자판)를 아무도 처리하지 못하면
  세션에 한 번 알린다.

Textual 의 비공개 API `App._check_bindings(key, priority)` 에 기대는 코드는 이 파일에만 둔다. 이 메서드는
priority 바인딩(앱→포커스 방향)과 일반 바인딩(포커스→화면→앱, 모달이면 모달까지) 모두가 지나는 단 한 곳이다.
Textual 을 올려 이 경로가 바뀌면 tests/test_layoutkeys.py 가 깨져 알려 준다 (pyproject 는 textual>=8,<9).
"""

from __future__ import annotations

from textual.app import App
from textual.keys import key_to_character
from textual.widgets import Input, TextArea

__all__ = ["DUBEOLSIK", "LayoutKeysMixin", "latin_key", "unrecognized_key", "UNRECOGNIZED_KEY_MESSAGE"]

# 두벌식 자모 → 같은 자리의 QWERTY 키. Shift 로 나오는 쌍자음·이중모음은 대문자(Textual 의 Shift+글자 표기: 'Q').
DUBEOLSIK: dict[str, str] = {
    "ㅂ": "q", "ㅈ": "w", "ㄷ": "e", "ㄱ": "r", "ㅅ": "t", "ㅛ": "y", "ㅕ": "u", "ㅑ": "i", "ㅐ": "o", "ㅔ": "p",
    "ㅁ": "a", "ㄴ": "s", "ㅇ": "d", "ㄹ": "f", "ㅎ": "g", "ㅗ": "h", "ㅓ": "j", "ㅏ": "k", "ㅣ": "l",
    "ㅋ": "z", "ㅌ": "x", "ㅊ": "c", "ㅍ": "v", "ㅠ": "b", "ㅜ": "n", "ㅡ": "m",
    "ㅃ": "Q", "ㅉ": "W", "ㄸ": "E", "ㄲ": "R", "ㅆ": "T", "ㅒ": "O", "ㅖ": "P",
}

UNRECOGNIZED_KEY_MESSAGE = (
    "한글(또는 다른 자판) 입력 상태에서 단축키 {key} 를 알아보지 못했습니다. "
    "영문 자판으로 바꾸거나 COLIDAY_KITTY_KEYS=0 으로 실행하세요."
)

# 글자를 넣지 않는 수식키 (shift 는 Textual 이 글자가 없을 때만 키 이름에 붙인다)
_MODIFIERS = frozenset({"shift", "ctrl", "alt", "super", "hyper", "meta"})
# 이 수식키와 함께 온 비ASCII 키만 '알아보지 못한 단축키'로 본다
_SHORTCUT_MODIFIERS = frozenset({"ctrl", "alt"})


def _split(key: str) -> tuple[list[str], str]:
    """'ctrl+shift+ㅂ' → (['ctrl', 'shift'], 'ㅂ'). '+' 자체는 Textual 에서 'plus' 라 이름에 섞이지 않는다."""
    *mods, name = key.split("+")
    return mods, name


def latin_key(key: str, text_input_focused: bool = False) -> str | None:
    """두벌식 자모 키를 같은 자리의 영문 키로. 바꿀 것이 없거나 바꾸면 안 되면 None.

    - 'ctrl+ㅜ' → 'ctrl+n', 'alt+ctrl+ㅂ' → 'alt+ctrl+q'
    - 쌍자음·이중모음은 Shift 로 본다: 'ctrl+ㅃ' → 'ctrl+shift+q', 수식키 없는 'ㅃ' → 'Q'
    - 수식키 없는 자모는 text_input_focused 이면 바꾸지 않는다 (입력칸에 들어가는 글자다).
    """
    mods, name = _split(key)
    latin = DUBEOLSIK.get(name)
    if latin is None or any(mod not in _MODIFIERS for mod in mods):
        return None
    if not mods:
        return None if text_input_focused else latin
    tokens = set(mods)
    if latin.isupper():
        tokens.add("shift")
        latin = latin.lower()
    return "+".join(sorted(tokens) + [latin])  # Textual 은 수식키를 알파벳 순으로 붙인다


def unrecognized_key(key: str) -> bool:
    """Ctrl/Alt 와 함께 온 비ASCII 키인데 두벌식 매핑 표에 없는가 (세벌식·다른 언어 자판 등)."""
    mods, name = _split(key)
    if not _SHORTCUT_MODIFIERS.intersection(mods) or name in DUBEOLSIK:
        return False
    character = key_to_character(name)  # 'ж' → 'ж', 'middle_dot' → '·', 'f1'·'home' → None
    return character is not None and not character.isascii()


def _text_input_focused(app: App) -> bool:
    try:
        focused = app.focused
    except Exception:  # 화면이 없다 (시작 전·종료 중)
        return False
    return isinstance(focused, (Input, TextArea))


class LayoutKeysMixin:
    """App 에 섞는다 (class MyApp(LayoutKeysMixin, App)). 바인딩을 찾는 단 한 곳에서 자모 키를 영문 키로 한 번 더 찾는다.

    원래 키로 먼저 찾으므로 영문 자판의 동작은 그대로이고, 한글 자모로 직접 건 바인딩이 있으면 그것이 먼저다.
    """

    _unrecognized_key_warned = False

    async def _check_bindings(self, key: str, priority: bool = False) -> bool:
        app: App = self  # type: ignore[assignment]
        if await super()._check_bindings(key, priority):  # type: ignore[misc]
            return True
        alias = latin_key(key, _text_input_focused(app))
        if alias is not None and await super()._check_bindings(alias, priority):  # type: ignore[misc]
            return True
        # 일반(priority 아님) 단계는 포커스 위젯·화면이 키를 처리하지 못하고 앱까지 올라왔을 때 돈다: 이때만 알린다.
        if not priority and alias is None and unrecognized_key(key):
            self._warn_unrecognized_key(key)
        return False

    def _warn_unrecognized_key(self, key: str) -> None:
        if self._unrecognized_key_warned:
            return  # 세션에 한 번만: 누를 때마다 알림이 쌓이면 입력을 가린다
        self._unrecognized_key_warned = True
        app: App = self  # type: ignore[assignment]
        app.notify(UNRECOGNIZED_KEY_MESSAGE.format(key=key), severity="warning", timeout=10, markup=False)
