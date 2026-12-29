"""PDF text that the page never draws, on invented pages."""

import io
from pathlib import Path
import tempfile
import unittest

import pypdfium2 as pdfium
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
    NumberObject,
)

import statements as _statements  # noqa: F401 - sets the import path of the readers
from agent import prepare
from pdf_text import printed_textpage
from statement_fixtures import TEXT
from statement_pdf import extract_text, parse_pdf
from statement_reading import extract

DRAWN, INVISIBLE = 0, 3
PICTURE = "q 1000 0 0 800 0 0 cm /Picture Do Q\n"


def words(mode, x, y, text):
    return f"BT {mode} Tr /F1 9 Tf {x} {y} Td ({text}) Tj ET\n"


def names(**values):
    return DictionaryObject({NameObject("/" + k): v for k, v in values.items()})


def page_pdf(content, form=""):
    """One page; `/Form Do` draws `form` moved by 40 points."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=1000, height=800)
    font = names(
        Type=NameObject("/Font"),
        Subtype=NameObject("/Type1"),
        BaseFont=NameObject("/Courier"),
    )
    picture, drawing, stream = (DecodedStreamObject() for _ in range(3))
    picture.set_data(b"\xff")
    picture.update(
        names(
            Type=NameObject("/XObject"),
            Subtype=NameObject("/Image"),
            Width=NumberObject(1),
            Height=NumberObject(1),
            ColorSpace=NameObject("/DeviceGray"),
            BitsPerComponent=NumberObject(8),
        )
    )
    drawing.set_data(form.encode("ascii"))
    drawing.update(
        names(
            Type=NameObject("/XObject"),
            Subtype=NameObject("/Form"),
            BBox=ArrayObject(NumberObject(n) for n in (0, 0, 2000, 2000)),
            Matrix=ArrayObject(FloatObject(n) for n in (1, 0, 0, 1, 40, 40)),
            Resources=names(Font=names(F1=font)),
        )
    )
    stream.set_data(content.encode("ascii"))
    page[NameObject("/Resources")] = names(
        Font=names(F1=font),
        XObject=names(
            Picture=writer._add_object(picture), Form=writer._add_object(drawing)
        ),
    )
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def statement_with_decoys():
    content = ""
    for index, line in enumerate(TEXT.splitlines()):
        y = 770 - 14 * index
        content += words(DRAWN, 20, y, line)
        content += words(INVISIBLE, 20, y, line.replace("120.00", "999.00"))
    return page_pdf(content)


class PrintedText(unittest.TestCase):
    def text(self, data):
        with pdfium.PdfDocument(data) as pdf:
            page = pdf[0]
            before = page.render().to_pil().tobytes()
            textpage = printed_textpage(page)
            try:
                found = textpage.get_text_range()
            finally:
                textpage.close()
            self.assertEqual(page.render().to_pil().tobytes(), before)
            page.close()
        return found

    def test_undrawn_text_is_left_out(self):
        page = words(DRAWN, 20, 100, "Total 10.00") + words(
            INVISIBLE, 20, 100, "Total 99.00"
        )
        self.assertEqual(self.text(page_pdf(page)), "Total 10.00")

    def test_words_over_a_scanned_picture_are_kept(self):
        page = PICTURE + words(INVISIBLE, 20, 100, "Total 5.00")
        self.assertEqual(
            self.text(page_pdf(page + words(DRAWN, 20, 20, "Scanned"))),
            "Total 5.00\r\nScanned",
        )

    def test_a_form_is_placed_on_the_page_before_comparing_with_pictures(self):
        # The form's own units put both words outside the picture's corner.
        corner = "q 300 0 0 300 0 0 cm /Picture Do Q\nq .5 0 0 .5 0 0 cm /Form Do Q\n"
        form = words(INVISIBLE, 400, 400, "Inside") + words(
            INVISIBLE, 900, 900, "Outside"
        )
        self.assertEqual(self.text(page_pdf(corner, form)), "Inside")

    def test_every_reader_of_a_statement_ignores_wrong_hidden_amounts(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "Statement.pdf"
            path.write_bytes(statement_with_decoys())
            work = Path(folder) / "work"
            work.mkdir()
            self.assertEqual(parse_pdf(path)["purchasesCharges"], "120.00")
            texts = [
                extract_text(path),
                prepare(path, work, 1)[1],
                "\n".join(extract(path, work)["units"].values()),
            ]
        for found in texts:
            self.assertIn("120.00", found)
            self.assertNotIn("999.00", found)


if __name__ == "__main__":
    unittest.main()
