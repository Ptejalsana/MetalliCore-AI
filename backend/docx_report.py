import io
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from docx import Document
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt, RGBColor


DEFAULT_METALLURGICAL_CLAUSES = [
    ("5.1", "Austenite grain size"),
    ("5.2", "Inclusion Rating"),
    ("5.3", "Microstructure"),
    ("5.4", "Freedom from defects"),
    ("5.5", "Depth of decarburization"),
    ("5.6", "Heat treatment condition as supplied"),
    ("5.7", "Surface condition as supplied"),
    ("5.8", "Test Certificate"),
]

CANONICAL_ELEMENTS = ["C", "Si", "Mn", "P", "S", "Cr", "Ni", "Mo", "Others"]


def _clean_cell_str(val: Any) -> str:
    """Strip any accidental raw HTML tags from cell text."""
    return re.sub(r"<[^>]+>", "", str(val or "")).strip()


def _dedupe_repeated_edition(text_val: str) -> str:
    """Collapse repeated edition tokens and duplicate standard designations (e.g. 'A 312/A 312M - 01a — ASTM A 312/A 312M — 01a')."""
    cleaned = " ".join((text_val or "").split()).strip()
    cleaned = re.sub(r"\b(\d{2,4}[a-z]?)(?:\s+\1)+\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\s*[-–—]\s*(?:ASTM\s+)?([A-Z]\s*\d+(?:/[A-Z]\s*\d+M?)?)\s*[-–—]\s*(\d{2,4}[a-z]?)\s*[-–—]\s*(?:ASTM\s+)?\1\s*[-–—]\s*\2",
        r" - \1 - \2",
        cleaned,
        flags=re.IGNORECASE,
    )
    seen_cores: List[str] = []
    kept_segs: List[str] = []
    for seg in [s.strip() for s in re.split(r"\s*[—–]\s*", cleaned) if s.strip()]:
        seg_no_astm = re.sub(r"\bASTM\b", "", seg, flags=re.IGNORECASE)
        core = re.sub(r"[^a-z0-9]+", "", seg_no_astm.lower())
        if core and any(core == prev or core in prev for prev in seen_cores):
            continue
        seen_cores.append(core)
        kept_segs.append(seg)
    return " — ".join(kept_segs) if kept_segs else cleaned


def _set_run_font(run, size_pt: int = 10, bold: bool = False, italic: bool = False) -> None:
    run.font.name = "Times New Roman"
    run.font.size = Pt(size_pt)
    run.bold = bold
    run.italic = italic
    run.font.color.rgb = RGBColor(0, 0, 0)
    rPr = run._r.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), "Times New Roman")
    rFonts.set(qn("w:hAnsi"), "Times New Roman")
    rFonts.set(qn("w:cs"), "Times New Roman")


def _apply_page_borders(section) -> None:
    sectPr = section._sectPr
    pgBorders = sectPr.find(qn("w:pgBorders"))
    if pgBorders is not None:
        sectPr.remove(pgBorders)
    pgBorders = parse_xml(
        f'<w:pgBorders {nsdecls("w")} w:offsetFrom="page">'
        '  <w:top w:val="double" w:sz="12" w:space="24" w:color="000000"/>'
        '  <w:left w:val="double" w:sz="12" w:space="24" w:color="000000"/>'
        '  <w:bottom w:val="double" w:sz="12" w:space="24" w:color="000000"/>'
        '  <w:right w:val="double" w:sz="12" w:space="24" w:color="000000"/>'
        "</w:pgBorders>"
    )
    sectPr.append(pgBorders)


def _apply_table_borders(table) -> None:
    tblPr = table._tbl.tblPr
    existing = tblPr.find(qn("w:tblBorders"))
    if existing is not None:
        tblPr.remove(existing)
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        '  <w:top w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '  <w:left w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '  <w:bottom w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '  <w:right w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '  <w:insideH w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        '  <w:insideV w:val="single" w:sz="4" w:space="0" w:color="000000"/>'
        "</w:tblBorders>"
    )
    tblPr.append(borders)


def _set_cell_padding(cell, top: int = 60, bottom: int = 60, left: int = 90, right: int = 90) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    existing = tcPr.find(qn("w:tcMar"))
    if existing is not None:
        tcPr.remove(existing)
    tcMar = parse_xml(
        f'<w:tcMar {nsdecls("w")}>'
        f'  <w:top w:w="{top}" w:type="dxa"/>'
        f'  <w:left w:w="{left}" w:type="dxa"/>'
        f'  <w:bottom w:w="{bottom}" w:type="dxa"/>'
        f'  <w:right w:w="{right}" w:type="dxa"/>'
        "</w:tcMar>"
    )
    tcPr.append(tcMar)


def _set_col_widths(table, widths_inches: List[float]) -> None:
    table.autofit = False
    tblGrid = table._tbl.tblGrid
    if tblGrid is not None:
        for gridCol in list(tblGrid):
            tblGrid.remove(gridCol)
        for w in widths_inches:
            gc = OxmlElement("w:gridCol")
            gc.set(qn("w:w"), str(int(w * 1440)))
            tblGrid.append(gc)

    for row in table.rows:
        for idx, w in enumerate(widths_inches):
            if idx < len(row.cells):
                row.cells[idx].width = Inches(w)


def _prevent_row_split(row) -> None:
    trPr = row._tr.get_or_add_trPr()
    if trPr.find(qn("w:cantSplit")) is None:
        trPr.append(OxmlElement("w:cantSplit"))


def _set_cell_text(
    cell,
    text_val: str,
    align: WD_ALIGN_PARAGRAPH = WD_ALIGN_PARAGRAPH.LEFT,
    bold: bool = False,
    size_pt: int = 10,
) -> None:
    cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
    _set_cell_padding(cell)
    p = cell.paragraphs[0]
    p.alignment = align
    p.paragraph_format.space_before = Pt(1)
    p.paragraph_format.space_after = Pt(1)
    run = p.add_run(_clean_cell_str(text_val))
    _set_run_font(run, size_pt=size_pt, bold=bold)


def _add_field(paragraph, field_name: str, size_pt: int = 9) -> None:
    run_begin = paragraph.add_run()
    _set_run_font(run_begin, size_pt=size_pt)
    fld_begin = OxmlElement("w:fldChar")
    fld_begin.set(qn("w:fldCharType"), "begin")
    run_begin._r.append(fld_begin)

    run_instr = paragraph.add_run()
    _set_run_font(run_instr, size_pt=size_pt)
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = f" {field_name} "
    run_instr._r.append(instr)

    run_sep = paragraph.add_run()
    _set_run_font(run_sep, size_pt=size_pt)
    fld_sep = OxmlElement("w:fldChar")
    fld_sep.set(qn("w:fldCharType"), "separate")
    run_sep._r.append(fld_sep)

    run_val = paragraph.add_run("1")
    _set_run_font(run_val, size_pt=size_pt)

    run_end = paragraph.add_run()
    _set_run_font(run_end, size_pt=size_pt)
    fld_end = OxmlElement("w:fldChar")
    fld_end.set(qn("w:fldCharType"), "end")
    run_end._r.append(fld_end)


def _add_section_heading(doc: Document, title: str) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_before = Pt(10)
    p.paragraph_format.space_after = Pt(4)
    p.paragraph_format.keep_with_next = True
    run = p.add_run(title)
    _set_run_font(run, size_pt=11, bold=True)


def _build_docx_document(
    report_data: Dict[str, Any],
    file_name: str = "Specification.pdf",
    document_id: Optional[int] = None,
    page_count: Optional[int] = None,
) -> Document:
    """Build the CMTI Material Specification Document matching the reference A4 layout."""
    doc = Document()

    normal_style = doc.styles["Normal"]
    normal_style.font.name = "Times New Roman"
    normal_style.font.size = Pt(10)

    section = doc.sections[0]
    section.page_width = Inches(8.27)
    section.page_height = Inches(11.69)
    section.top_margin = Inches(0.65)
    section.bottom_margin = Inches(0.65)
    section.left_margin = Inches(0.75)
    section.right_margin = Inches(0.75)
    _apply_page_borders(section)

    # Running header & footer
    header = section.header
    hp = header.paragraphs[0]
    hp.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    h_run = hp.add_run(f"Source Document: {file_name}")
    _set_run_font(h_run, size_pt=9, italic=True)

    footer = section.footer
    fp = footer.paragraphs[0]
    fp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    f_r1 = fp.add_run("Page ")
    _set_run_font(f_r1, size_pt=9)
    _add_field(fp, "PAGE", size_pt=9)
    f_r2 = fp.add_run(" of ")
    _set_run_font(f_r2, size_pt=9)
    _add_field(fp, "NUMPAGES", size_pt=9)

    standard_code = _dedupe_repeated_edition(
        _clean_cell_str(
            report_data.get("standard_code")
            or report_data.get("material_code")
            or "Not specified in source document"
        ).replace("|", " ")
    )
    colour_val = _clean_cell_str(report_data.get("colour") or report_data.get("colour_code") or "—") or "—"
    scope_desc = _clean_cell_str(report_data.get("scope_description") or "")
    pages_analyzed = report_data.get("pages_analyzed") or []

    # 1. SCOPE:
    _add_section_heading(doc, "1. SCOPE:")
    if scope_desc:
        p_scope = doc.add_paragraph()
        p_scope.paragraph_format.space_before = Pt(0)
        p_scope.paragraph_format.space_after = Pt(6)
        run_scope = p_scope.add_run(scope_desc)
        _set_run_font(run_scope, size_pt=10)

    raw_hdr_specs = report_data.get("header_equivalents") or report_data.get("equivalent_header_specs") or []
    header_specs = raw_hdr_specs[:5]

    scope_widths = [1.35, 1.08, 1.08, 1.08, 1.08, 1.08]
    scope_tbl = doc.add_table(rows=4, cols=6)
    scope_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _apply_table_borders(scope_tbl)
    _set_col_widths(scope_tbl, scope_widths)
    for r in scope_tbl.rows:
        _prevent_row_split(r)

    # Row 0: Code (merged across 5 data columns)
    _set_cell_text(scope_tbl.cell(0, 0), "Code", align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
    merged_code = scope_tbl.cell(0, 1).merge(scope_tbl.cell(0, 5))
    _set_cell_text(
        merged_code,
        standard_code,
        align=WD_ALIGN_PARAGRAPH.CENTER,
        bold=True,
        size_pt=10,
    )

    # Row 1: Colour (merged across 5 data columns)
    _set_cell_text(scope_tbl.cell(1, 0), "Colour", align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
    merged_colour = scope_tbl.cell(1, 1).merge(scope_tbl.cell(1, 5))
    _set_cell_text(merged_colour, colour_val, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)

    # Row 2 & 3: Equivalent Spec. & As Per Standard
    _set_cell_text(scope_tbl.cell(2, 0), "Equivalent Spec.", align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
    _set_cell_text(scope_tbl.cell(3, 0), "As Per Standard", align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
    for col_idx in range(5):
        spec_obj = header_specs[col_idx] if col_idx < len(header_specs) else {}
        spec_txt = _clean_cell_str(spec_obj.get("spec") or spec_obj.get("spec_code") or "")
        std_txt = _clean_cell_str(spec_obj.get("standard") or "")
        _set_cell_text(scope_tbl.cell(2, col_idx + 1), spec_txt, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=9)
        _set_cell_text(scope_tbl.cell(3, col_idx + 1), std_txt, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=9)

    # 2. SPECIFICATIONS: (10-column chemical matrix, widths [1.15] + [0.622]*9)
    _add_section_heading(doc, "2. SPECIFICATIONS:")
    chem_input: List[Dict[str, Any]] = report_data.get("chemical_composition") or []
    chem_by_elem = {
        _clean_cell_str(item.get("element")).lower(): item
        for item in chem_input
        if item.get("element")
    }

    chem_widths = [1.15] + [0.622] * 9
    chem_tbl = doc.add_table(rows=3, cols=10)
    chem_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _apply_table_borders(chem_tbl)
    _set_col_widths(chem_tbl, chem_widths)
    for r in chem_tbl.rows:
        _prevent_row_split(r)

    _set_cell_text(chem_tbl.cell(0, 0), "Elements", align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
    _set_cell_text(chem_tbl.cell(1, 0), "Minimum", align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)
    _set_cell_text(chem_tbl.cell(2, 0), "Maximum", align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)

    for idx, elem in enumerate(CANONICAL_ELEMENTS, start=1):
        hit = chem_by_elem.get(elem.lower(), {})
        mn = _clean_cell_str(hit.get("min_val") or "—") or "—"
        mx = _clean_cell_str(hit.get("max_val") or "—") or "—"
        _set_cell_text(chem_tbl.cell(0, idx), elem, align=WD_ALIGN_PARAGRAPH.CENTER, bold=True, size_pt=10)
        _set_cell_text(chem_tbl.cell(1, idx), mn, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=9)
        _set_cell_text(chem_tbl.cell(2, idx), mx, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=9)

    # 3. CHEMICAL COMPOSITION:
    _add_section_heading(doc, "3. CHEMICAL COMPOSITION:")
    std_desig = _dedupe_repeated_edition(_clean_cell_str(report_data.get("standard_designation") or ""))
    grade_only = _dedupe_repeated_edition(_clean_cell_str(report_data.get("selected_grade_label") or ""))
    if not std_desig:
        m_std = re.search(r"(ASTM\s+[A-Z]\s*\d+(?:/[A-Z]\s*\d+M?)?(?:\s*[-–]\s*\d+[a-z]?)?)", standard_code, re.IGNORECASE)
        if m_std:
            std_desig = _dedupe_repeated_edition(m_std.group(1).strip())
        else:
            raw_fn = file_name.replace(".pdf", "")
            raw_fn = re.sub(r";[A-Za-z0-9_]+$", "", raw_fn).replace("_", "/").strip(" /-_")
            std_desig = _dedupe_repeated_edition(raw_fn) or "the source standard"
    if not grade_only:
        grade_only = standard_code
        if std_desig and std_desig in grade_only:
            grade_only = grade_only.replace(std_desig, "")
            grade_only = re.sub(r"\s*[—–-]+\s*", " ", grade_only)
            grade_only = _dedupe_repeated_edition(grade_only) or standard_code

    has_chem_values = any(
        (_clean_cell_str(item.get("min_val") or "—") not in {"", "-", "—", "–"})
        or (_clean_cell_str(item.get("max_val") or "—") not in {"", "-", "—", "–"})
        for item in chem_input
    )
    footnote = _clean_cell_str(report_data.get("composition_footnote") or "").replace("|", " ")
    if footnote and "6.1.1.1" not in footnote:
        chem_note_text = (
            f"* {footnote} (Reference: {std_desig}). However, when steels are procured as per other equivalent "
            "specifications given above, the chemical composition should be as per the respective standards."
        )
    elif not has_chem_values:
        chem_note_text = (
            f"* Chemical composition limits are not specified in {std_desig} for {grade_only} "
            "(source document provides mechanical/experimental property data only)."
        )
    else:
        chem_note_text = (
            f"* Chemical composition indicated here is as per the values given in {std_desig} for {grade_only}. "
            "However, when steels are procured as per other equivalent specifications given above, the chemical "
            "composition should be as per the respective standards."
        )
    p_chem = doc.add_paragraph()
    p_chem.paragraph_format.space_before = Pt(2)
    p_chem.paragraph_format.space_after = Pt(6)
    run_chem = p_chem.add_run(chem_note_text)
    _set_run_font(run_chem, size_pt=10)

    # 4. MECHANICAL PROPERTIES: (3-column table, widths [3.45, 1.05, 2.25])
    _add_section_heading(doc, "4. MECHANICAL PROPERTIES:")
    mech_rows: List[Dict[str, Any]] = report_data.get("mechanical_properties") or []
    mech_widths = [3.45, 1.05, 2.25]
    if mech_rows:
        total_mech_rows = sum(
            2 if (_clean_cell_str(m.get("min_val")) not in {"", "-", "—", "–"} and _clean_cell_str(m.get("max_val")) not in {"", "-", "—", "–"})
            else 1
            for m in mech_rows
        )
        mech_tbl = doc.add_table(rows=total_mech_rows, cols=3)
        mech_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _apply_table_borders(mech_tbl)
        _set_col_widths(mech_tbl, mech_widths)

        cur_r = 0
        for item in mech_rows:
            prop_name = _clean_cell_str(item.get("property_name") or item.get("parameter") or "")
            unit = _clean_cell_str(item.get("unit") or "")
            min_raw = _clean_cell_str(item.get("min_val") or "")
            max_raw = _clean_cell_str(item.get("max_val") or "")
            has_min = min_raw not in {"", "-", "—", "–"}
            has_max = max_raw not in {"", "-", "—", "–"}

            min_display = f"{min_raw} {unit}".strip() if has_min else "—"
            max_display = f"{max_raw} {unit}".strip() if has_max else "—"

            if has_min and has_max:
                _prevent_row_split(mech_tbl.rows[cur_r])
                _prevent_row_split(mech_tbl.rows[cur_r + 1])
                merged_prop = mech_tbl.cell(cur_r, 0).merge(mech_tbl.cell(cur_r + 1, 0))
                _set_cell_text(merged_prop, prop_name, align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)
                _set_cell_text(mech_tbl.cell(cur_r, 1), "Min:", align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                _set_cell_text(mech_tbl.cell(cur_r, 2), min_display, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                _set_cell_text(mech_tbl.cell(cur_r + 1, 1), "Max:", align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                _set_cell_text(mech_tbl.cell(cur_r + 1, 2), max_display, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                cur_r += 2
            else:
                _prevent_row_split(mech_tbl.rows[cur_r])
                _set_cell_text(mech_tbl.cell(cur_r, 0), prop_name, align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)
                if has_max and not has_min:
                    _set_cell_text(mech_tbl.cell(cur_r, 1), "Max:", align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                    _set_cell_text(mech_tbl.cell(cur_r, 2), max_display, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                else:
                    _set_cell_text(mech_tbl.cell(cur_r, 1), "Min:", align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                    _set_cell_text(mech_tbl.cell(cur_r, 2), min_display, align=WD_ALIGN_PARAGRAPH.CENTER, size_pt=10)
                cur_r += 1
    else:
        empty_mech_tbl = doc.add_table(rows=1, cols=3)
        empty_mech_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _apply_table_borders(empty_mech_tbl)
        _set_col_widths(empty_mech_tbl, mech_widths)
        merged_empty = empty_mech_tbl.cell(0, 0).merge(empty_mech_tbl.cell(0, 2))
        _set_cell_text(
            merged_empty,
            "No mechanical property limits specified in source document.",
            align=WD_ALIGN_PARAGRAPH.LEFT,
            size_pt=10,
        )

    # 5. METALLURGICAL PROPERTIES: (2-column table, widths [2.05, 4.70])
    _add_section_heading(doc, "5. METALLURGICAL PROPERTIES:")
    met_items: List[Dict[str, Any]] = report_data.get("metallurgical_properties") or []
    by_clause: Dict[str, Dict[str, Any]] = {}
    for m in met_items:
        raw_clause = _clean_cell_str(m.get("clause") or "")
        raw_param = _clean_cell_str(m.get("parameter") or "")
        match = re.match(r"^(5\.[1-8])(?:\b|[:.\-])", raw_clause) or re.match(
            r"^(5\.[1-8])(?:\b|[:.\-])", raw_param
        )
        if not match:
            continue
        clause_key = match.group(1)
        req_val = _clean_cell_str(m.get("requirement") or "")
        existing = by_clause.get(clause_key)
        if existing is None:
            by_clause[clause_key] = m
        else:
            existing_req = _clean_cell_str(existing.get("requirement") or "").lower()
            if (not existing_req or existing_req.startswith("not specified in source document")) and (
                req_val and not req_val.lower().startswith("not specified in source document")
            ):
                by_clause[clause_key] = m

    met_rows_to_render = []
    for clause_num, default_param in DEFAULT_METALLURGICAL_CLAUSES:
        matched = by_clause.get(clause_num)
        if matched:
            raw_param = _clean_cell_str(matched.get("parameter") or "")
            clean_param = re.sub(r"^5\.[1-8]\s*[:.\-]?\s*", "", raw_param)
            clean_param = re.sub(r"not specified in source document\.?", "", clean_param, flags=re.IGNORECASE).strip(" :-–—")
            if not clean_param:
                clean_param = default_param
            req = _clean_cell_str(matched.get("requirement") or "") or "Not specified in source document."
            met_rows_to_render.append((f"{clause_num} {clean_param}", req))
        else:
            met_rows_to_render.append((f"{clause_num} {default_param}", "Not specified in source document."))

    met_widths = [2.05, 4.70]
    met_tbl = doc.add_table(rows=len(met_rows_to_render), cols=2)
    met_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    _apply_table_borders(met_tbl)
    _set_col_widths(met_tbl, met_widths)

    for idx, (label, req_text) in enumerate(met_rows_to_render):
        _prevent_row_split(met_tbl.rows[idx])
        _set_cell_text(met_tbl.cell(idx, 0), label, align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)
        _set_cell_text(met_tbl.cell(idx, 1), req_text, align=WD_ALIGN_PARAGRAPH.LEFT, size_pt=10)

    # 6. EQUIVALENT SPECIFICATIONS: (3-column bordered table, widths [1.55, 2.45, 2.75] = 6.75 in)
    _add_section_heading(doc, "6. EQUIVALENT SPECIFICATIONS:")
    raw_eq_rows: List[Dict[str, Any]] = report_data.get("equivalent_specifications") or []
    # Exclude unverified web-enriched rows from Section 6 unless verified in source PDF
    eq_rows = [
        item for item in raw_eq_rows
        if "web" not in str(item.get("verification_status") or "").lower()
    ]
    eq_widths = [1.55, 2.45, 2.75]
    if eq_rows:
        eq_tbl = doc.add_table(rows=len(eq_rows) + 1, cols=3)
        eq_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _apply_table_borders(eq_tbl)
        _set_col_widths(eq_tbl, eq_widths)
        _prevent_row_split(eq_tbl.rows[0])

        for col_i, hdr_lbl in enumerate(("Country", "Standard Body", "Equivalent Grade")):
            c_hdr = eq_tbl.cell(0, col_i)
            _set_cell_text(c_hdr, hdr_lbl, align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=10)
            _set_cell_padding(c_hdr, top=75, bottom=75, left=110, right=110)

        for idx, item in enumerate(eq_rows, start=1):
            _prevent_row_split(eq_tbl.rows[idx])
            grade_val = _clean_cell_str(item.get("equivalent_grade") or item.get("grade") or "—")
            vals = (
                _clean_cell_str(item.get("country") or "—"),
                _clean_cell_str(item.get("standard_body") or "—"),
                grade_val,
            )
            for col_i, val_txt in enumerate(vals):
                cell = eq_tbl.cell(idx, col_i)
                _set_cell_text(cell, val_txt, align=WD_ALIGN_PARAGRAPH.LEFT, size_pt=10)
                _set_cell_padding(cell, top=75, bottom=75, left=110, right=110)
                cell.paragraphs[0].paragraph_format.space_before = Pt(2)
                cell.paragraphs[0].paragraph_format.space_after = Pt(2)
    else:
        empty_eq_tbl = doc.add_table(rows=1, cols=3)
        empty_eq_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _apply_table_borders(empty_eq_tbl)
        _set_col_widths(empty_eq_tbl, eq_widths)
        merged_eq = empty_eq_tbl.cell(0, 0).merge(empty_eq_tbl.cell(0, 2))
        _set_cell_text(
            merged_eq,
            "No equivalent specifications listed in source document.",
            align=WD_ALIGN_PARAGRAPH.LEFT,
            size_pt=10,
        )

    # Appendix: Source Verification Summary (no trailing blank page break)
    pages_str = ", ".join(str(p) for p in pages_analyzed) if pages_analyzed else "N/A"
    p_app_hdr = doc.add_paragraph()
    p_app_hdr.paragraph_format.space_before = Pt(10)
    p_app_hdr.paragraph_format.space_after = Pt(3)
    r_app_title = p_app_hdr.add_run("APPENDIX: SOURCE VERIFICATION SUMMARY")
    _set_run_font(r_app_title, size_pt=10, bold=True)

    p_app = doc.add_paragraph()
    p_app.paragraph_format.space_before = Pt(0)
    p_app.paragraph_format.space_after = Pt(4)
    r_app_lbl = p_app.add_run("Verified Source Document: ")
    _set_run_font(r_app_lbl, size_pt=9, bold=True)
    doc_meta = f" (ID: {document_id}, {page_count or '?'} pages)" if document_id is not None else ""
    r_app_val = p_app.add_run(f"{file_name}{doc_meta}  |  Pages Analyzed: {pages_str}")
    _set_run_font(r_app_val, size_pt=9)

    ver_rows: List[tuple[str, str, str]] = []
    for c_item in (report_data.get("chemical_composition") or [])[:1]:
        pg = int(c_item.get("source_page") or 0)
        st = str(c_item.get("verification_status") or "")
        if pg > 0 and st == "Verified":
            ver_rows.append(("Section 2: Chemical Composition", f"Grade {grade_only}", f"Verified (PDF Page {pg})"))
    for m_item in report_data.get("mechanical_properties") or []:
        pg = int(m_item.get("source_page") or 0)
        st = str(m_item.get("verification_status") or "")
        if pg > 0 and st == "Verified":
            ver_rows.append(("Section 4: Mechanical Properties", _clean_cell_str(m_item.get("property_name") or ""), f"Verified (PDF Page {pg})"))
    for met_item in report_data.get("metallurgical_properties") or []:
        req_t = _clean_cell_str(met_item.get("requirement") or "")
        pg = int(met_item.get("source_page") or 0)
        st = str(met_item.get("verification_status") or "")
        if req_t and not req_t.lower().startswith("not specified") and pg > 0 and st == "Verified":
            ver_rows.append(("Section 5: Metallurgical Properties", f"{met_item.get('clause', '')} {met_item.get('parameter', '')}".strip(), f"Verified (PDF Page {pg})"))
    for eq_item in eq_rows:
        eq_status = str(eq_item.get("verification_status") or "")
        eq_pg = int(eq_item.get("source_page") or 0)
        eq_lbl = f"{_clean_cell_str(eq_item.get('standard_body') or '')} {_clean_cell_str(eq_item.get('equivalent_grade') or eq_item.get('grade') or '')}".strip()
        if eq_pg > 0 and eq_status == "Verified":
            ver_rows.append(("Section 6: Equivalent Specifications", eq_lbl, f"Verified (PDF Page {eq_pg})"))

    if ver_rows:
        app_tbl = doc.add_table(rows=len(ver_rows) + 1, cols=3)
        app_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        _apply_table_borders(app_tbl)
        _set_col_widths(app_tbl, [2.15, 2.55, 2.05])
        _prevent_row_split(app_tbl.rows[0])
        _set_cell_text(app_tbl.cell(0, 0), "Section", align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=9)
        _set_cell_text(app_tbl.cell(0, 1), "Item", align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=9)
        _set_cell_text(app_tbl.cell(0, 2), "Verification Status", align=WD_ALIGN_PARAGRAPH.LEFT, bold=True, size_pt=9)
        for idx, (sec_s, item_s, st_s) in enumerate(ver_rows, start=1):
            _prevent_row_split(app_tbl.rows[idx])
            _set_cell_text(app_tbl.cell(idx, 0), sec_s, size_pt=8)
            _set_cell_text(app_tbl.cell(idx, 1), item_s, size_pt=8)
            _set_cell_text(app_tbl.cell(idx, 2), st_s, size_pt=8)

    return doc


def generate_spec_docx(
    report_data: Dict[str, Any],
    output_path: Union[str, Path],
    file_name: Optional[str] = None,
) -> Path:
    """Generate and save a CMTI Material Specification .docx file to output_path."""
    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    resolved_name = file_name or report_data.get("file_name") or out.name
    doc = _build_docx_document(report_data, file_name=resolved_name)
    doc.save(str(out))
    return out


def build_cmti_spec_docx(
    file_name: str,
    document_id: int,
    page_count: Optional[int],
    report_data: Dict[str, Any],
) -> io.BytesIO:
    """Build a CMTI-formatted Material Specification .docx stream for FastAPI StreamingResponse."""
    doc = _build_docx_document(
        report_data,
        file_name=file_name,
        document_id=document_id,
        page_count=page_count,
    )
    buffer = io.BytesIO()
    doc.save(buffer)
    buffer.seek(0)
    return buffer
