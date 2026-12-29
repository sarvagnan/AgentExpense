"""Read a PDF page's text as a person sees it.

A PDF can hold text that is never drawn. Scanners use it for the recognised words
of a scanned page, which is worth reading. Elsewhere it can contradict the page: one
bank stores wrong amounts under the printed ones.
"""

import pypdfium2 as pdfium

raw = pdfium.raw


def _box(item):
    """Bounds on the page; an object inside a form has them in the form's own units."""
    box, form = item.get_bounds(), item.container
    while form:
        box, form = form.get_matrix().on_rect(*box), form.container
    return box


def printed_textpage(page):
    """The page's text without words that are never drawn, except over a picture.

    This changes only the open page, not the file. Close other text pages first.
    """
    items = list(page.get_objects([raw.FPDF_PAGEOBJ_TEXT, raw.FPDF_PAGEOBJ_IMAGE]))
    hidden = [
        i
        for i in items
        if i.type == raw.FPDF_PAGEOBJ_TEXT
        and raw.FPDFTextObj_GetTextRenderMode(i) == raw.FPDF_TEXTRENDERMODE_INVISIBLE
    ]
    if hidden:
        pictures = [_box(i) for i in items if i.type == raw.FPDF_PAGEOBJ_IMAGE]
        for item in hidden:
            left, bottom, right, top = _box(item)
            x, y = (left + right) / 2, (bottom + top) / 2
            if not any(a <= x <= c and b <= y <= d for a, b, c, d in pictures):
                page.remove_obj(item)
                item.close()
    return page.get_textpage()
