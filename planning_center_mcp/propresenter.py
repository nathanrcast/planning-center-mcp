"""Pull slide text out of ProPresenter 7 `.pro` files.

A `.pro` file is a protobuf document, but every slide's text is carried inside
it as an RTF blob. Reading the RTF blobs directly avoids compiling the
ProPresenter schema, which Renewed Vision does not publish.
"""

import re

# Bumped whenever extraction changes, so a sync re-reads files it already stored.
PARSER_VERSION = 3

_RTF_START = b"{\\rtf"
_SKIPPED_GROUP = re.compile(
    r"\\(?:\*|fonttbl|colortbl|stylesheet|listtable|listoverridetable|info|pntext)"
)
_TOKEN = re.compile(
    r"\\'([0-9a-fA-F]{2})"            # hex byte
    r"|\\([a-zA-Z]+)(-?\d+)?\s?"      # control word, its argument and delimiter
    r"|\\(\r\n|[\s\S])"               # control symbol
    r"|([{}])"
    r"|([^\\{}])"
)
_WORDS = {
    "par": "\n", "line": "\n", "tab": "\t",
    "lquote": "\u2018", "rquote": "\u2019",
    "ldblquote": "\u201c", "rdblquote": "\u201d",
    "emdash": "\u2014", "endash": "\u2013",
}
# A backslash before a line ending is how Cocoa RTF writes a line break
_SYMBOLS = {
    "\\": "\\", "{": "{", "}": "}", "~": " ", "_": "-",
    "\n": "\n", "\r": "\n", "\r\n": "\n",
}


def _rtf_blocks(data: bytes) -> list[bytes]:
    blocks, i = [], 0
    while True:
        i = data.find(_RTF_START, i)
        if i < 0:
            return blocks
        depth, j = 0, i
        while j < len(data):
            char = data[j:j + 1]
            if char == b"\\":
                j += 2
                continue
            if char == b"{":
                depth += 1
            elif char == b"}":
                depth -= 1
                if depth == 0:
                    blocks.append(data[i:j + 1])
                    break
            j += 1
        i = j + 1


def _drop_groups(text: str) -> str:
    """Remove font, colour and list tables, and every other `{\\*...}` destination.

    These nest — `{\\*\\listtable{\\list{\\listlevel...}}}` — so they are matched
    by counting braces rather than with a regex.
    """
    out, i = [], 0
    while i < len(text):
        char = text[i]
        if char == "\\" and i + 1 < len(text):
            out.append(text[i:i + 2])
            i += 2
            continue
        if char == "{" and _SKIPPED_GROUP.match(text, i + 1):
            depth, j = 0, i
            while j < len(text):
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "{":
                    depth += 1
                elif text[j] == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            i = j + 1
            continue
        out.append(char)
        i += 1
    return "".join(out)


def _rtf_to_text(rtf: bytes) -> str:
    text = _drop_groups(rtf.decode("latin-1"))
    out = []
    # \ucN is how many fallback characters follow each \u, scoped to its group
    uc_stack, uc, skip, unicode_char = [], 1, 0, ""
    for hex_byte, word, arg, symbol, brace, char in _TOKEN.findall(text):
        if skip:
            fallback = char == "?"
            if hex_byte:
                # With one fallback, a different character is real text that follows
                fallback = uc != 1 or bytes.fromhex(hex_byte).decode("cp1252", "ignore") in ("?", unicode_char)
            if fallback:
                skip -= 1
                continue
            skip = 0
        if brace == "{":
            uc_stack.append(uc)
        elif brace == "}":
            uc = uc_stack.pop() if uc_stack else uc
        elif hex_byte:
            out.append(bytes.fromhex(hex_byte).decode("cp1252", "ignore"))
        elif word == "u" and arg:
            unicode_char = chr(int(arg) % 65536)
            out.append(unicode_char)
            skip = uc
        elif word == "uc" and arg:
            uc = max(int(arg), 0)
        elif word:
            out.append(_WORDS.get(word, ""))
        elif symbol:
            out.append(_SYMBOLS.get(symbol, ""))
        else:
            out.append(char)
    # Characters outside the BMP arrive as two \u surrogates, which BSON rejects
    text = "".join(out).encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def lyrics_from_pro(data: bytes) -> str:
    """Slide text from a `.pro` file, one blank line between slides.

    Returns "" for a file with no text, such as an empty template.
    """
    seen, slides = set(), []
    for block in _rtf_blocks(data):
        text = _rtf_to_text(block)
        if text and text not in seen:
            seen.add(text)
            slides.append(text)
    return "\n\n".join(slides)
