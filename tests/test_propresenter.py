import bson
import pytest

from planning_center_mcp.propresenter import lyrics_from_pro

RTF_HEAD = (
    rb"{\rtf0\ansi\ansicpg1252{\fonttbl\f0\fnil Futura-Medium;}"
    rb"{\colortbl;\red255\green255\blue255;}{\*\listtable}\uc1\pard\fs48 "
)


def _pro(*slides: bytes) -> bytes:
    """A protobuf-ish blob with RTF blocks embedded, as ProPresenter writes them."""
    out = b"\n&\x08\x02\x12\x0f"
    for slide in slides:
        out += b"\x12\x08" + RTF_HEAD + slide + b"}" + b"\x18\x01"
    return out


class TestLyricsFromPro:
    def test_extracts_slide_text_in_order(self):
        text = lyrics_from_pro(_pro(rb"Come now is the time", rb"to worship"))
        assert text == "Come now is the time\n\nto worship"

    def test_par_breaks_lines_but_pard_does_not(self):
        text = lyrics_from_pro(_pro(rb"One day every tongue\par\pard\fs48 Will confess"))
        assert text == "One day every tongue\nWill confess"

    def test_decodes_unicode_and_hex_escapes(self):
        text = lyrics_from_pro(_pro(rb"Alegr\'eda \u237 \u8217 s"))
        assert text == "Alegría í’s"  # RTF eats one space after a control word

    def test_dedupes_repeated_slides(self):
        text = lyrics_from_pro(_pro(rb"Hallelujah", rb"Hallelujah", rb"Amen"))
        assert text == "Hallelujah\n\nAmen"

    def test_empty_template_yields_empty_string(self):
        assert lyrics_from_pro(_pro(rb"")) == ""

    def test_strips_nested_list_tables(self):
        nested = (rb"{\rtf0\ansi{\fonttbl\f0\fnil Futura;}"
                  rb"{\*\listtable{\list\listid1{\listlevel\levelnfc23{\leveltext \'01\'b7;}}}}"
                  rb"\uc1\pard\fs48 Dance the steps of joyful Zion}")
        assert lyrics_from_pro(b"\x12\x08" + nested) == "Dance the steps of joyful Zion"

    def test_file_without_rtf_yields_empty_string(self):
        assert lyrics_from_pro(b"\n&\x08\x02no rtf here") == ""

    def test_joins_surrogate_pairs_so_the_text_encodes(self):
        text = lyrics_from_pro(_pro(rb"joy \u-10179?\u-8704? now"))
        assert text == "joy \U0001f600 now"
        bson.encode({"text": text})

    def test_maps_character_words(self):
        text = lyrics_from_pro(_pro(rb"\ldblquote don\rquote t\rdblquote\tab \lquote a\emdash b\endash c"))
        assert text == "\u201cdon\u2019t\u201d\t\u2018a\u2014b\u2013c"

    def test_drops_the_fallback_after_a_unicode_escape(self):
        assert lyrics_from_pro(_pro(rb"don\u8217\'92t why\u233 ?")) == "don\u2019t why\u00e9"
        assert lyrics_from_pro(_pro(rb"\uc0 caf\u233 ?")) == "caf\u00e9?"
        assert lyrics_from_pro(_pro(rb"{\uc2 \u8217\'81\'66}s \u8217\'92s")) == "\u2019s \u2019s"

    def test_backslash_newline_breaks_the_line(self):
        assert lyrics_from_pro(_pro(b"Amazing grace\\\nhow sweet")) == "Amazing grace\nhow sweet"

    def test_keeps_an_accented_letter_that_is_not_the_fallback(self):
        assert lyrics_from_pro(_pro(rb"l\u8217 \'e9glise caf\u233 \'e9")) == "l\u2019\u00e9glise caf\u00e9"

    @pytest.mark.parametrize("code_page, slide, expected", [
        (b"1251", rb"\u1071\'df \'ef", "\u042f \u043f"),
        (b"1252", rb"\u1071\'df", "\u042f"),
        (b"1250", rb"\u345\'f8\'9a", "\u0159\u0161"),
        (b"932", rb"\uc2\u26085\'93\'fa \'96\'7b", "\u65e5 \u672c"),
        (b"932", rb"\uc2\u26085\'93A!", "\u65e5!"),
    ])
    def test_reads_fallbacks_by_code_page_and_skip_count(self, code_page, slide, expected):
        head = RTF_HEAD.replace(b"ansicpg1252", b"ansicpg" + code_page)
        assert lyrics_from_pro(head + slide + b"}") == expected
