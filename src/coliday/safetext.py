"""에이전트가 쓴 글을 화면에 그대로 보여 줄 때 터미널 제어 문자를 걸러 낸다.

rich.Text·Markdown 으로 그려도 Textual 은 일부 제어 문자(\\a \\b \\v \\f \\r)만 지운다. 나머지 ESC(\\x1b) 로 시작하는
CSI·OSC 시퀀스(화면 지우기 \\x1b[2J, 클립보드 쓰기 OSC 52 등), 8비트 C1 제어 문자(\\x9b = CSI), DEL, 글자 방향을
뒤집는 bidi 제어 문자는 그대로 터미널까지 나가 화면을 흐트러뜨리거나 보이는 글을 속일 수 있다.
"""

from __future__ import annotations

import re

__all__ = ["printable"]

ESC_MARK = "␛"  # ESC 는 지우지 않고 보이는 기호로 바꾼다: 뒤에 남는 '[2J' 같은 글이 왜 있는지 알 수 있게

# 줄바꿈(\n)·탭(\t)을 뺀 C0, DEL, C1, bidi 내장·재정의·격리(U+202A–202E, U+2066–2069), 방향 표시(LRM·RLM·ALM)
_CONTROLS = re.compile("[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f-\x9f‪-‮⁦-⁩‎‏؜]")


def printable(text: str | None) -> str:
    """화면에 안전하게 그릴 글. 줄바꿈과 탭은 남기고(\\r\\n·\\r 은 \\n 으로), ESC 는 ␛ 로, 그 밖의 제어 문자는 지운다."""
    if not text:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x1b", ESC_MARK)
    return _CONTROLS.sub("", text)
