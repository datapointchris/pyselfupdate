"""Text from outside this package, made safe to print to a terminal.

A commit subject, a release tag and a failing command's stderr are all written
by someone else. A terminal acts on the escape sequences in what it prints, so
such text could set the clipboard, retitle the window or hide the lines around
it. Every print in this package strips its text here. The values a caller gets
back, such as `changelog`'s subjects, stay as they were written.
"""

from __future__ import annotations

import re

# OSC up to its BEL or ST, CSI to its final byte, any other ESC sequence, then
# each remaining C0 or C1 character but newline and tab.
CONTROL_SEQUENCE = re.compile(
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]'
)


def strip_control_sequences(text: str) -> str:
    """The text with nothing left in it that a terminal would act on, beyond newline and tab."""
    return CONTROL_SEQUENCE.sub('', text)
