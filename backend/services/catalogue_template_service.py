"""Portal Catalogue Template Inspector & Structure-Preserving Writer.

Inspects uploaded .xlsm / .xlsx / .csv marketplace templates (Nykaa, Myntra,
Flipkart, Ajio, etc.), extracts columns, mandatory highlights, and Excel
dropdown validations (including cross-sheet references like Nykaa's hidden
`mastersheet`), and writes filled rows while preserving 100% of the original
file's encoding, zip entries, VBA macros, styles, comments, and validations.
"""

import csv
import hashlib
import io
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as xml_escape
import xml.etree.ElementTree as ET

import openpyxl
from openpyxl.utils import get_column_letter, column_index_from_string


_NO_FILL_RGBS = {"", "00000000", "FFFFFFFF", "FFD9D9D9", "FFF2F2F2", "FFEFEFEF", "FFBFBFBF"}
_SPREADSHEET_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_PKG_REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"


def _detect_portal(sheet_names: List[str], headers: List[str], filename: str) -> str:
    fn = (filename or "").lower()
    s_lower = {s.lower() for s in sheet_names}
    h_lower = {str(h).strip().lower() for h in headers if h}

    if "nykaa" in fn or ("mastersheet" in s_lower and "instructions sheet" in s_lower) or (
        "vendor sku code" in h_lower and "brand  size" in h_lower
    ) or ("bis status" in h_lower and "responsible" not in fn and "responsibility criteria" in h_lower):
        return "nykaa"
    if "myntra" in fn or any(
        k in h_lower for k in ("style id", "styleid", "vendorarticlenumber", "stylegroupid", "prominent colour", "sellerskucode")
    ):
        return "myntra"
    if "flipkart" in fn or "seller sku id" in h_lower or "fsn" in h_lower:
        return "flipkart"
    if "ajio" in fn or "brandcolor" in h_lower or "brick" in h_lower:
        return "ajio"
    return "other"


def _is_mandatory_cell(cell, header_text: str) -> bool:
    ht = str(header_text or "").strip()
    if ht.startswith("*") or ht.endswith("*") or "(mandatory)" in ht.lower():
        return True
    try:
        fill = cell.fill
        if fill and fill.fill_type and fill.fill_type != "none":
            fg = str(getattr(fill.fgColor, "rgb", "") or "").upper()
            st = str(getattr(fill.start_color, "rgb", "") or "").upper()
            rgb = fg if fg and fg != "00000000" else st
            if rgb and rgb not in _NO_FILL_RGBS:
                # Yellow/amber/orange/rose mandatory fills (exclude neutral gray/blue banners)
                # e.g. FFFFFF66 (Nykaa mandatory yellow), FFFFFF00, FFFFCC00, FFFFE699, etc.
                if len(rgb) == 8:
                    r_v = int(rgb[2:4], 16)
                    g_v = int(rgb[4:6], 16)
                    b_v = int(rgb[6:8], 16)
                    if r_v >= 200 and (g_v >= 160 or b_v <= 140) and not (r_v == g_v == b_v):
                        return True
            if getattr(fill.fgColor, "type", None) == "theme":
                # Theme index 4+ often highlights mandatory headers when not neutral background
                theme_idx = getattr(fill.fgColor, "theme", None)
                if theme_idx in (4, 5, 7, 8):
                    return True
    except Exception:
        pass
    return False


def _parse_range_ref(formula: str, default_sheet: str) -> Optional[Tuple[str, str, int, str, int]]:
    """Parse Excel formula range like `mastersheet!$B$4:$B$11` or `'Sheet 2'!$A$1:$A$50`."""
    if not formula:
        return None
    f = str(formula).strip()
    if f.startswith("="):
        f = f[1:].strip()
    if "!" in f:
        sheet_part, ref_part = f.split("!", 1)
        sheet_part = sheet_part.strip().strip("'")
    else:
        sheet_part, ref_part = default_sheet, f
    m = re.match(r"^\$?([A-Z]{1,3})\$?(\d+):\$?([A-Z]{1,3})\$?(\d+)$", ref_part.strip())
    if not m:
        return None
    return sheet_part, m.group(1), int(m.group(2)), m.group(3), int(m.group(4))


def _expand_sqref_cols(sqref_str: str) -> List[str]:
    """Extract target column letters covered by an Excel sqref like 'B4:B10001' or 'B4:C100'."""
    cols: List[str] = []
    for part in str(sqref_str or "").split():
        part = part.strip()
        m_range = re.match(r"^\$?([A-Z]{1,3})\$?\d*:\$?([A-Z]{1,3})\$?\d*$", part)
        if m_range:
            c1 = column_index_from_string(m_range.group(1))
            c2 = column_index_from_string(m_range.group(2))
            for ci in range(min(c1, c2), max(c1, c2) + 1):
                cols.append(get_column_letter(ci))
            continue
        m_single = re.match(r"^\$?([A-Z]{1,3})\$?\d+$", part)
        if m_single:
            cols.append(m_single.group(1))
    return cols


def _extract_allowed_values(wb, ws, max_options: int = 500) -> Dict[str, List[str]]:
    """Map column letter -> list of valid dropdown values from sheet DataValidations."""
    col_options: Dict[str, List[str]] = {}
    try:
        dvs = ws.data_validations.dataValidation if ws.data_validations else []
    except Exception:
        dvs = []

    for dv in dvs:
        if getattr(dv, "type", None) != "list":
            continue
        formula1 = getattr(dv, "formula1", None)
        if not formula1:
            continue
        target_cols = _expand_sqref_cols(str(getattr(dv, "sqref", "") or ""))
        if not target_cols:
            continue

        values: List[str] = []
        f_str = str(formula1).strip()
        if f_str.startswith('"') and f_str.endswith('"'):
            values = [v.strip() for v in f_str[1:-1].split(",") if v.strip()]
        else:
            parsed = _parse_range_ref(f_str, ws.title)
            if parsed and parsed[0] in wb.sheetnames:
                ref_ws = wb[parsed[0]]
                c1 = column_index_from_string(parsed[1])
                r1 = parsed[2]
                c2 = column_index_from_string(parsed[3])
                r2 = min(parsed[4], ref_ws.max_row or parsed[4])
                seen = set()
                for rr in range(r1, r2 + 1):
                    for cc in range(c1, c2 + 1):
                        val = ref_ws.cell(rr, cc).value
                        if val is not None:
                            sval = str(val).strip()
                            if sval and sval not in seen:
                                seen.add(sval)
                                values.append(sval)
                                if len(values) >= max_options:
                                    break
                    if len(values) >= max_options:
                        break
            elif "," in f_str and "!" not in f_str:
                values = [v.strip() for v in f_str.split(",") if v.strip()]

        if values:
            for cl in target_cols:
                col_options[cl] = values

    return col_options


def _choose_target_sheet(wb) -> str:
    """Pick the primary visible catalogue sheet (skipping Instructions / hidden master sheets)."""
    visible_sheets = [
        name for name in wb.sheetnames
        if getattr(wb[name], "sheet_state", "visible") == "visible"
    ]
    if not visible_sheets:
        return wb.sheetnames[0]

    best_name = visible_sheets[0]
    best_score = -1.0
    for name in visible_sheets:
        ws = wb[name]
        lname = name.lower()
        score = float(ws.max_column or 0)
        try:
            score += len(ws.data_validations.dataValidation) * 15.0
        except Exception:
            pass
        if any(k in lname for k in ("instruction", "readme", "guide", "help", "note", "faq")):
            score -= 500.0
        if score > best_score:
            best_score = score
            best_name = name
    return best_name


def _detect_header_row(ws) -> Tuple[int, Optional[int], int]:
    """Return (header_row, section_row, data_start_row) in 1-based Excel row indices."""
    scan_max_r = min(120, ws.max_row or 1)
    scan_max_c = min(180, ws.max_column or 1)

    best_row = 1
    best_score = -1.0
    for r in range(1, scan_max_r + 1):
        non_empty = 0
        mandatory_hits = 0
        first_cell_val = str(ws.cell(r, 1).value or "").strip().lower()
        # Skip Myntra instruction specification header/rows that sit above the actual attribute columns
        if first_cell_val.startswith(("sellable unit information", "instructions", "business attributes-", "discoverability -", "sizing -", "imagery -", "bis attributes", "version :")):
            continue
        for c in range(1, scan_max_c + 1):
            cell = ws.cell(r, c)
            v = cell.value
            if v is not None and str(v).strip():
                non_empty += 1
                if _is_mandatory_cell(cell, str(v)):
                    mandatory_hits += 1
        score = non_empty + mandatory_hits * 2.5
        if non_empty >= 3 and score > best_score:
            best_score = score
            best_row = r

    # Check if the row immediately above header_row holds section banner labels (e.g. Nykaa Row 2 / Myntra Row 52)
    section_row = None
    if best_row > 1:
        above_vals = [ws.cell(best_row - 1, c).value for c in range(1, min(80, scan_max_c + 1))]
        above_non_empty = [str(v).strip() for v in above_vals if v is not None and str(v).strip()]
        if above_non_empty and any(
            k in " ".join(above_non_empty).lower()
            for k in ("attribute", "imagery", "detail", "business", "discoverability", "sizing")
        ):
            section_row = best_row - 1

    data_start_row = best_row + 1
    # Check if row right after header looks like a help/hint row or example row
    if data_start_row <= (ws.max_row or 0):
        row_vals = [ws.cell(data_start_row, c).value for c in range(1, min(15, scan_max_c + 1))]
        if any(v is not None and str(v).strip().lower().startswith(("e.g.", "example", "enter ", "select ")) for v in row_vals):
            data_start_row += 1

    return best_row, section_row, data_start_row


_MYNTRA_LOOKUP_NAME_MAP: Dict[str, str] = {
    "countryoforigin": "Country Of Origin",
    "countryoforigin2": "Country Of Origin2",
    "countryoforigin3": "Country Of Origin3",
    "countryoforigin4": "Country Of Origin4",
    "countryoforigin5": "Country Of Origin5",
    "sizeeuro_sizeflats": "EURO Size",
    "sizeage_sizeflats": "Kids Age-Group",
    "sizeuk_sizeflats": "UK Size",
    "sizeus_sizeflats": "US Size",
    "agegroup": "AgeGroup",
    "colour": "Prominent Colour",
    "colour1": "Second Prominent Colour",
    "colour2": "Third Prominent Colour",
    "fashiontype": "FashionType",
    "usage": "Usage",
    "year": "Year",
    "season": "season",
    "ailabel": "AI Label",
}


def _classify_myntra_attr_values(samples: List[str]) -> Optional[str]:
    """Infer target Myntra column name from bottom-of-sheet master option values."""
    s_set = {x.lower() for x in samples[:25]}
    if not s_set:
        return None
    if s_set & {"gladiators", "t-strap flats", "open toe flats", "mary janes", "mojaris", "mules"}:
        return "Type"
    if s_set & {"suede", "synthetic leather", "synthetic patent", "faux fur"} or ("leather" in s_set and "canvas" in s_set):
        return "Material"
    if s_set & {"lace-ups", "backstrap", "no back strap", "ankle loop", "slip-on"}:
        return "Fastening and Back Detail"
    if s_set & {"peep toe", "pointed toe", "round toe", "open toe", "square toe"}:
        return "Toe Shape"
    if s_set & {"high-top", "mid-top"}:
        return "Ankle Height"
    if s_set & {"tpu", "tpr", "neolite", "croslite", "phylon", "tunit", "pvc"}:
        return "Sole Material"
    if s_set & {"solid", "striped", "printed", "colourblocked"}:
        return "Pattern"
    if s_set & {"ethnic - embellished", "tassels", "bows", "sequinned"}:
        return "Ornamentation"
    if s_set & {"1 month", "2 months", "6 months", "1 year", "limited warranty"}:
        return "Warranty"
    if s_set & {"barbie", "dora", "minnie mouse", "peppa pig"}:
        return "Character"
    if s_set & {"pieces", "piece", "ml", "kg"}:
        return "Net Quantity Unit"
    if s_set & {"floral", "strappy", "slingback", "kolhapuri", "customisable"}:
        return "Main Trend"
    if s_set & {"work", "casual", "party", "ethnic"}:
        return "Occasion"
    if "regular" in s_set and len(s_set) <= 3:
        return "Sustainable"
    return None


def _inspect_csv_rows(all_rows: List[List[str]]) -> Tuple[int, Optional[int], int, Dict[str, bool], Dict[str, List[str]]]:
    """Detect real header row, instruction mandatory flags, and bottom master lookup options in a CSV."""
    scan_limit = min(len(all_rows), 150)
    mandatory_map: Dict[str, bool] = {}

    # 1. Parse instruction specification table if present (Myntra col1=Requirement Level, col2=Attribute Field Name)
    for r in all_rows[:scan_limit]:
        if len(r) >= 3:
            req = str(r[1] or "").strip().lower()
            attr = str(r[2] or "").strip()
            if req in ("mandatory", "optional", "required") and attr:
                mandatory_map[attr.lower()] = req in ("mandatory", "required")

    # 2. Pick main column header row (highest count of distinct header names, skipping instruction/version rows)
    header_idx = 0
    best_score = -1
    for i, r in enumerate(all_rows[:scan_limit]):
        c0 = str(r[0] or "").strip().lower() if r else ""
        if c0.startswith(("sellable unit information", "instructions", "business attributes-", "discoverability -", "sizing -", "imagery -", "bis attributes", "version :")):
            continue
        non_empty = [str(c).strip() for c in r if str(c).strip()]
        if not non_empty:
            continue
        # Banner rows typically have only 3-5 group headings across 70 columns; header row has many
        score = len(non_empty)
        if any(str(c).strip() in ("styleId", "styleGroupId", "vendorSkuCode", "vendorArticleNumber", "Vendor SKU Code", "Brand Size", "Product Name") for c in r):
            score += 100
        if score > best_score and (len(non_empty) >= 2 or i == 0):
            best_score = score
            header_idx = i

    section_row: Optional[int] = None
    if header_idx > 0:
        above = [str(c).strip() for c in all_rows[header_idx - 1] if str(c).strip()]
        if above and any(k in " ".join(above).lower() for k in ("attribute", "imagery", "business", "discoverability", "sizing")):
            section_row = header_idx  # 1-based row number

    # 3. Extract bottom master lookup options (Myntra puts dropdown tables after the blank data rows)
    allowed_by_header: Dict[str, List[str]] = {}
    headers_set = {str(h).strip(): str(h).strip() for h in (all_rows[header_idx] if header_idx < len(all_rows) else []) if str(h).strip()}
    headers_lower_map = {h.lower(): h for h in headers_set}

    for r_idx in range(header_idx + 1, len(all_rows)):
        row = all_rows[r_idx]
        non_empty = [str(c).strip() for c in row if str(c).strip()]
        if len(non_empty) >= 5 and (
            any(x in non_empty for x in ("CountryOfOrigin", "AgeGroup", "Colour", "sizeeuro_sizeflats", "sizeuk_sizeflats"))
            or sum(1 for x in non_empty if x.startswith("AttributesValueId")) >= 2
        ):
            # Found lookup table header row at r_idx; collect column values below
            for c_idx, tok in enumerate(row):
                key = str(tok or "").strip()
                if not key:
                    continue
                vals: List[str] = []
                seen_v = set()
                for vr in all_rows[r_idx + 1:]:
                    v = str(vr[c_idx] if c_idx < len(vr) else "").strip()
                    if v and v not in seen_v:
                        seen_v.add(v)
                        vals.append(v)
                if not vals:
                    continue
                target_hdr = None
                mapped = _MYNTRA_LOOKUP_NAME_MAP.get(key.lower())
                if mapped and mapped.lower() in headers_lower_map:
                    target_hdr = headers_lower_map[mapped.lower()]
                elif key.lower() in headers_lower_map:
                    target_hdr = headers_lower_map[key.lower()]
                elif key.lower().startswith("attributesvalueid"):
                    inferred = _classify_myntra_attr_values(vals)
                    if inferred and inferred.lower() in headers_lower_map:
                        target_hdr = headers_lower_map[inferred.lower()]
                if target_hdr and target_hdr not in allowed_by_header:
                    allowed_by_header[target_hdr] = vals[:500]
            break

    return header_idx + 1, section_row, header_idx + 2, mandatory_map, allowed_by_header


def _detect_csv_meta(file_bytes: bytes) -> Tuple[str, str, str]:
    """Detect exact encoding (preserving BOM if present), delimiter, and newline."""
    if file_bytes.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    else:
        encoding = "utf-8"
        for enc in ("utf-8", "cp1252", "latin-1"):
            try:
                file_bytes.decode(enc)
                encoding = enc
                break
            except UnicodeDecodeError:
                continue

    text = file_bytes.decode(encoding, errors="replace")
    newline = "\r\n" if "\r\n" in text else "\n"
    first_lines = "\n".join(text.splitlines()[:5])
    delimiter = ","
    if "\t" in first_lines and first_lines.count("\t") >= first_lines.count(","):
        delimiter = "\t"
    elif ";" in first_lines and first_lines.count(";") > first_lines.count(","):
        delimiter = ";"
    return encoding, delimiter, newline


def inspect_catalogue_file(file_bytes: bytes, filename: str) -> Dict[str, Any]:
    """Inspect an uploaded .xlsm / .xlsx / .csv catalogue template without modifying it."""
    ext = (filename.rsplit(".", 1)[-1] if "." in (filename or "") else "").lower()

    if ext == "csv":
        encoding, delimiter, newline = _detect_csv_meta(file_bytes)
        text = file_bytes.decode(encoding, errors="replace")
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        all_rows = list(reader)
        header_row_1b, section_row, data_start_row, mandatory_map, allowed_by_header = _inspect_csv_rows(all_rows)
        header_list = all_rows[header_row_1b - 1] if (header_row_1b - 1) < len(all_rows) else []
        banner_list = all_rows[section_row - 1] if section_row and (section_row - 1) < len(all_rows) else []

        columns = []
        raw_headers = []
        cur_section = ""
        for idx, raw_h in enumerate(header_list, start=1):
            if banner_list and (idx - 1) < len(banner_list):
                sec_v = str(banner_list[idx - 1] or "").strip()
                if sec_v:
                    cur_section = sec_v
            h = str(raw_h or "").strip()
            if not h:
                continue
            raw_headers.append(h)
            opts = allowed_by_header.get(h, [])
            is_mand = bool(mandatory_map.get(h.lower(), h.startswith("*") or h.endswith("*")))
            columns.append({
                "col_idx": idx,
                "col_letter": get_column_letter(idx),
                "header": h,
                "section_group": cur_section,
                "is_mandatory": is_mand,
                "allowed_values": opts,
                "has_dropdown": len(opts) > 0,
            })
        portal = _detect_portal([], raw_headers, filename)
        sig_src = f"csv|{portal}|{'|'.join(h.lower() for h in raw_headers)}"
        return {
            "file_ext": "csv",
            "filename": filename,
            "portal": portal,
            "sheet_name": "CSV",
            "sheet_names": ["CSV"],
            "header_row": header_row_1b,
            "section_row": section_row,
            "data_start_row": data_start_row,
            "columns": columns,
            "mandatory_count": sum(1 for c in columns if c["is_mandatory"]),
            "dropdown_count": sum(1 for c in columns if c["has_dropdown"]),
            "csv_meta": {"encoding": encoding, "delimiter": delimiter, "newline": newline},
            "template_hash": hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:16],
        }

    if ext not in ("xlsx", "xlsm"):
        raise ValueError("Unsupported catalogue template format. Please upload .xlsm, .xlsx, or .csv.")

    is_xlsm = ext == "xlsm"
    wb = openpyxl.load_workbook(io.BytesIO(file_bytes), keep_vba=is_xlsm, data_only=True)
    sheet_name = _choose_target_sheet(wb)
    ws = wb[sheet_name]

    header_row, section_row, data_start_row = _detect_header_row(ws)
    col_options = _extract_allowed_values(wb, ws)

    max_col = ws.max_column or 1
    columns: List[Dict[str, Any]] = []
    cur_section = ""
    raw_headers: List[str] = []

    for c in range(1, max_col + 1):
        if section_row:
            sec_val = ws.cell(section_row, c).value
            if sec_val is not None and str(sec_val).strip():
                cur_section = str(sec_val).strip()

        h_cell = ws.cell(header_row, c)
        h_val = str(h_cell.value).strip() if h_cell.value is not None else ""
        if not h_val:
            continue
        raw_headers.append(h_val)
        col_letter = get_column_letter(c)
        opts = col_options.get(col_letter, [])
        columns.append({
            "col_idx": c,
            "col_letter": col_letter,
            "header": h_val,
            "section_group": cur_section,
            "is_mandatory": _is_mandatory_cell(h_cell, h_val),
            "allowed_values": opts,
            "has_dropdown": len(opts) > 0,
        })

    portal = _detect_portal(wb.sheetnames, raw_headers, filename)
    sig_src = f"{ext}|{portal}|{sheet_name}|{'|'.join(h.lower() for h in raw_headers)}"

    return {
        "file_ext": ext,
        "filename": filename,
        "portal": portal,
        "sheet_name": sheet_name,
        "sheet_names": list(wb.sheetnames),
        "header_row": header_row,
        "section_row": section_row,
        "data_start_row": data_start_row,
        "columns": columns,
        "mandatory_count": sum(1 for c in columns if c["is_mandatory"]),
        "dropdown_count": sum(1 for c in columns if c["has_dropdown"]),
        "template_hash": hashlib.sha256(sig_src.encode("utf-8")).hexdigest()[:16],
    }


def _find_sheet_xml_path(zf: zipfile.ZipFile, sheet_name: str) -> str:
    """Resolve the exact zip entry path (e.g. 'xl/worksheets/sheet2.xml') for `sheet_name`."""
    wb_xml = zf.read("xl/workbook.xml")
    wb_root = ET.fromstring(wb_xml)
    rid = None
    for elem in wb_root.iter():
        if elem.tag.endswith("}sheet") or elem.tag == "sheet":
            if elem.attrib.get("name") == sheet_name:
                rid = elem.attrib.get(f"{{{_REL_NS}}}id") or elem.attrib.get("r:id")
                break
    if not rid:
        raise ValueError(f"Sheet '{sheet_name}' not found inside workbook XML.")

    rels_xml = zf.read("xl/_rels/workbook.xml.rels")
    rels_root = ET.fromstring(rels_xml)
    target = None
    for rel in rels_root.iter():
        if rel.tag.endswith("}Relationship") or rel.tag == "Relationship":
            if rel.attrib.get("Id") == rid:
                target = rel.attrib.get("Target", "")
                break
    if not target:
        raise ValueError(f"Relationship '{rid}' for sheet '{sheet_name}' not found.")

    target_clean = target.lstrip("/")
    if not target_clean.startswith("xl/"):
        target_clean = f"xl/{target_clean}"
    return target_clean


def _extract_xml_encoding(xml_bytes: bytes) -> str:
    head = xml_bytes[:200].decode("ascii", errors="ignore")
    m = re.search(r'encoding=["\']([^"\']+)["\']', head, re.IGNORECASE)
    return m.group(1) if m else "utf-8"


def _extract_row_styles_from_sheet_xml(sheet_xml: str, ref_row: int) -> Dict[str, str]:
    """Capture any existing cell style attributes (`s="..."`) from template `ref_row`."""
    styles: Dict[str, str] = {}
    row_pat = re.compile(rf'<row\b[^>]*\br="{ref_row}"[^>]*>(.*?)</row>', re.DOTALL)
    m = row_pat.search(sheet_xml)
    if not m:
        return styles
    for cm in re.finditer(r'<c\b[^>]*\br="([A-Z]{1,3})' + str(ref_row) + r'"[^>]*>', m.group(1)):
        tag = cm.group(0)
        sm = re.search(r'\bs="(\d+)"', tag)
        if sm:
            styles[cm.group(1)] = sm.group(1)
    return styles


def _format_cell_xml(col_letter: str, row_num: int, val: Any, style_id: Optional[str]) -> str:
    ref = f"{col_letter}{row_num}"
    s_attr = f' s="{style_id}"' if style_id else ""

    if isinstance(val, bool):
        return f'<c r="{ref}"{s_attr} t="b"><v>{1 if val else 0}</v></c>'
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f'<c r="{ref}"{s_attr}><v>{val}</v></c>'

    text = str(val)
    # Preserve pure numeric values formatted cleanly unless leading zero (like ZIP/cert/EAN)
    if re.fullmatch(r"-?(?:0|[1-9]\d*)(?:\.\d+)?", text) and len(text) <= 11:
        return f'<c r="{ref}"{s_attr}><v>{text}</v></c>'

    # Clean invalid XML control chars and preserve leading/trailing whitespace accurately
    cleaned = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", "", text)
    escaped = xml_escape(cleaned)
    preserve = ' xml:space="preserve"' if (cleaned.startswith(" ") or cleaned.endswith(" ") or "\n" in cleaned) else ""
    return f'<c r="{ref}"{s_attr} t="inlineStr"><is><t{preserve}>{escaped}</t></is></c>'


def _patch_sheet_xml_preserving_structure(
    sheet_xml: str,
    data_start_row: int,
    columns: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
) -> str:
    """Surgically update only `<sheetData>` rows >= data_start_row and `<dimension>` ref."""
    col_by_header = {c["header"]: c["col_letter"] for c in columns if c.get("header")}
    col_by_letter = {c["col_letter"]: c for c in columns}
    template_styles = _extract_row_styles_from_sheet_xml(sheet_xml, data_start_row)

    # Locate <sheetData>...</sheetData> or <sheetData/>
    sd_open = re.search(r"<sheetData\b[^>]*>", sheet_xml)
    sd_self = re.search(r"<sheetData\s*/>", sheet_xml)

    if sd_self:
        prefix = sheet_xml[: sd_self.start()]
        existing_rows_xml = ""
        suffix = sheet_xml[sd_self.end() :]
        sd_start_tag = "<sheetData>"
    elif sd_open:
        sd_close_idx = sheet_xml.find("</sheetData>", sd_open.end())
        if sd_close_idx == -1:
            raise ValueError("Malformed worksheet XML: missing </sheetData>.")
        prefix = sheet_xml[: sd_open.start()]
        sd_start_tag = sd_open.group(0)
        existing_rows_xml = sheet_xml[sd_open.end() : sd_close_idx]
        suffix = sheet_xml[sd_close_idx + len("</sheetData>") :]
    else:
        raise ValueError("Malformed worksheet XML: missing <sheetData>.")

    # Preserve all existing rows strictly BEFORE data_start_row verbatim
    kept_rows_parts: List[str] = []
    if existing_rows_xml:
        for rm in re.finditer(r"<row\b[^>]*\br=\"(\d+)\"[^>]*?(?:/>|>.*?</row>)", existing_rows_xml, re.DOTALL):
            r_num = int(rm.group(1))
            if r_num < data_start_row:
                kept_rows_parts.append(rm.group(0))

    # Build new filled rows starting at data_start_row
    new_rows_parts: List[str] = []
    max_written_row = data_start_row - 1
    max_col_idx = max([c["col_idx"] for c in columns] or [1])

    for idx, row_obj in enumerate(rows):
        r_num = data_start_row + idx
        cells_map: Dict[int, str] = {}

        # Support row keys keyed either by column header or by col_letter
        for k, raw_val in (row_obj or {}).items():
            if raw_val is None or str(raw_val).strip() == "":
                continue
            cl = None
            if k in col_by_letter:
                cl = k
            elif k in col_by_header:
                cl = col_by_header[k]
            if not cl:
                continue
            c_idx = column_index_from_string(cl)
            max_col_idx = max(max_col_idx, c_idx)
            cells_map[c_idx] = _format_cell_xml(cl, r_num, raw_val, template_styles.get(cl))

        if cells_map:
            sorted_cells = "".join(cells_map[ci] for ci in sorted(cells_map.keys()))
            new_rows_parts.append(f'<row r="{r_num}">{sorted_cells}</row>')
            max_written_row = r_num

    rebuilt_sheet_data = f"{sd_start_tag}{''.join(kept_rows_parts)}{''.join(new_rows_parts)}</sheetData>"

    # Update <dimension ref="A1:BD..." /> in prefix cleanly without touching any other element
    last_col_letter = get_column_letter(max_col_idx)
    if max_written_row >= 1:
        prefix = re.sub(
            r'(<dimension\b[^>]*\bref="[A-Z]+\d+:)[A-Z]+\d+(")',
            rf"\g<1>{last_col_letter}{max_written_row}\2",
            prefix,
            count=1,
        )

    return f"{prefix}{rebuilt_sheet_data}{suffix}"


def fill_catalogue_file(
    template_bytes: bytes,
    filename: str,
    sheet_name: str,
    data_start_row: int,
    columns: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
    csv_meta: Optional[Dict[str, str]] = None,
) -> bytes:
    """Write filled rows into the uploaded template while preserving encoding and structure byte-for-byte."""
    ext = (filename.rsplit(".", 1)[-1] if "." in (filename or "") else "").lower()

    if ext == "csv":
        meta = csv_meta or {}
        encoding = meta.get("encoding") or "utf-8"
        delimiter = meta.get("delimiter") or ","
        newline = meta.get("newline") or "\r\n"
        text = template_bytes.decode(encoding, errors="replace")
        existing_lines = text.splitlines()

        start_idx = max(1, data_start_row - 1)
        prefix_lines = existing_lines[:start_idx]
        after_lines = existing_lines[start_idx:]

        # Preserve any trailing master lookup lines (e.g. Myntra bottom dropdown block)
        # while overwriting only the consecutive blank placeholder rows right after headers
        col_count = max([c["col_idx"] for c in columns], default=len(columns))
        empty_slot_count = 0
        for line in after_lines:
            stripped = line.replace(delimiter, "").strip()
            if stripped == "":
                empty_slot_count += 1
            else:
                break
        trailing_lines = after_lines[empty_slot_count:]

        # Build formatted CSV lines matching original column width
        col_by_idx = {c["col_idx"]: c for c in columns}
        out_buf = io.StringIO()
        writer = csv.writer(out_buf, delimiter=delimiter, lineterminator=newline)
        for row_obj in rows:
            out_row = []
            for ci in range(1, col_count + 1):
                cdef = col_by_idx.get(ci)
                if cdef:
                    val = row_obj.get(cdef["header"], row_obj.get(cdef["col_letter"], ""))
                    out_row.append("" if val is None else val)
                else:
                    out_row.append("")
            writer.writerow(out_row)

        filled_block_lines = out_buf.getvalue().splitlines()
        remaining_empty = after_lines[len(rows):empty_slot_count] if len(rows) < empty_slot_count else []

        final_lines = prefix_lines + filled_block_lines + remaining_empty + trailing_lines
        had_trailing_nl = text.endswith("\n") or text.endswith("\r")
        joined = newline.join(final_lines) + (newline if had_trailing_nl or final_lines else "")
        return joined.encode(encoding)

    if ext not in ("xlsx", "xlsm"):
        raise ValueError("Unsupported catalogue template format.")

    in_zip_buf = io.BytesIO(template_bytes)
    out_zip_buf = io.BytesIO()

    with zipfile.ZipFile(in_zip_buf, "r") as zin:
        target_xml_path = _find_sheet_xml_path(zin, sheet_name)
        sheet_raw = zin.read(target_xml_path)
        xml_enc = _extract_xml_encoding(sheet_raw)
        sheet_str = sheet_raw.decode(xml_enc)
        patched_str = _patch_sheet_xml_preserving_structure(
            sheet_xml=sheet_str,
            data_start_row=data_start_row,
            columns=columns,
            rows=rows,
        )
        patched_bytes = patched_str.encode(xml_enc)

        # Copy every zip entry in exact original order; only target worksheet XML is replaced
        with zipfile.ZipFile(out_zip_buf, "w") as zout:
            for item in zin.infolist():
                new_info = zipfile.ZipInfo(filename=item.filename, date_time=item.date_time)
                new_info.compress_type = item.compress_type
                new_info.external_attr = item.external_attr
                new_info.create_system = item.create_system
                if item.filename == target_xml_path:
                    zout.writestr(new_info, patched_bytes)
                else:
                    zout.writestr(new_info, zin.read(item.filename))

    return out_zip_buf.getvalue()
