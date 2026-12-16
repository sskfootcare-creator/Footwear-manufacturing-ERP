"""Portal Catalogue Auto-Mapper Service.

Maps ERP records (Style Master + Sample Specs + SKU Map + Material Master + Company Defaults)
into marketplace catalogue template columns (Nykaa, Myntra, Flipkart, Ajio, etc.),
strictly matching Excel dropdown `allowed_values` where defined and optionally using
Gemini AI to fill unseen custom columns or polish product copy.
"""

import json
import os
import re
from typing import Any, Dict, List, Optional, Tuple


# Standard UK footwear conversion chart (Women default, Men/Unisex adjusted in helper)
_UK_SIZE_CHART: Dict[str, Dict[str, Any]] = {
    "2":  {"eu": "35", "us_women": "4.5", "us_men": "3",    "cm": "21.3"},
    "3":  {"eu": "36", "us_women": "5.5", "us_men": "4",    "cm": "22.1"},
    "4":  {"eu": "37", "us_women": "6.5", "us_men": "5",    "cm": "22.9"},
    "5":  {"eu": "38", "us_women": "7.5", "us_men": "6",    "cm": "23.8"},
    "6":  {"eu": "39", "us_women": "8.5", "us_men": "7",    "cm": "24.6"},
    "7":  {"eu": "40", "us_women": "9.5", "us_men": "8",    "cm": "25.4"},
    "8":  {"eu": "41", "us_women": "10.5", "us_men": "9",   "cm": "26.2"},
    "9":  {"eu": "42", "us_women": "11.5", "us_men": "10",  "cm": "27.0"},
    "10": {"eu": "43", "us_women": "12.5", "us_men": "11",  "cm": "27.9"},
    "11": {"eu": "44", "us_women": "13.5", "us_men": "12",  "cm": "28.7"},
    "12": {"eu": "45", "us_women": "14.5", "us_men": "13",  "cm": "29.5"},
}
_EU_TO_UK: Dict[str, str] = {v["eu"]: uk for uk, v in _UK_SIZE_CHART.items()}


DEFAULT_COMPANY_CATALOGUE_DEFAULTS: Dict[str, Any] = {
    "brand_name": "SSK",
    "gender": "Women",
    "age_group": "Adult",
    "country_of_origin": "India",
    "manufacturer_name": "SSK Footcare",
    "manufacturer_address": "",
    "hsn_code": "64029990",
    "ships_in_days": "2",
    "multipack_set": "Singles",
    "net_qty": "1 Pair",
    "pack_contains": "1 Pair of Footwear",
    "occasion": "Casual",
    "season": "All Season",
    "care_instruction": "Wipe with a clean, dry cloth to remove dust. Do not wash or expose to direct heat.",
    "warranty": "No Warranty",
    "responsibility_criteria": "Not Applicable",
    "disclaimer": "Product colour may slightly vary due to photographic lighting or monitor settings.",
    "bis_status": "BIS Exempted",
    "bis_certificate_no": "",
    "closure": "Slip-On",
    "toe_shape": "Open Toe",
    "ankle_height": "Regular",
    "style_bucket": "Fashion",
    "collection_name": "",
    "heel_category": "Low",
    "default_mrp": "999",
    "mrp_markup_pct": 180,
}


_SYNONYM_CANDIDATES: Dict[str, List[str]] = {
    "tpr": ["rubber", "tpr", "synthetic"],
    "thermoplastic rubber": ["rubber", "tpr", "synthetic"],
    "neolite": ["resin sheet", "resin", "rubber", "synthetic"],
    "resin": ["resin", "resin sheet", "synthetic"],
    "resin sheet": ["resin sheet", "resin", "rubber"],
    "pu": ["pu", "synthetic", "faux leather", "polyurethane"],
    "pvc": ["pvc", "synthetic"],
    "eva": ["eva", "rubber", "synthetic"],
    "rexin": ["faux leather", "synthetic", "pu", "leatherette"],
    "faux leather": ["faux leather", "synthetic leather", "pu", "synthetic"],
    "synthetic leather": ["faux leather", "synthetic", "pu"],
    "canvas": ["canvas", "fabric", "textile"],
    "jute": ["jute", "fabric", "textile"],
    "leather": ["leather", "genuine leather"],
    "memory foam": ["memory foam", "padded", "comfort", "foam"],
    "eva4mm": ["eva", "padded", "comfort", "foam"],
    "eva 4mm": ["eva", "padded", "comfort", "foam"],
    "flat": ["flats", "flat", "none", "low"],
    "flats": ["flats", "flat", "sandals", "slippers"],
    "heel": ["heels", "sandals", "block", "wedge"],
    "heels": ["heels", "sandals", "block", "wedge"],
    "block": ["block", "heels"],
    "wedge": ["wedge", "wedges"],
    "women": ["adults-women", "women", "female", "ladies"],
    "men": ["adults-men", "men", "male"],
    "unisex": ["adults-unisex", "unisex"],
    "girls": ["kids-girls", "girls", "kids", "women"],
    "boys": ["kids-boys", "boys", "kids", "men"],
    "sandals": ["open toe flats", "t-strap flats", "sandals", "flats"],
    "slip-on": ["slip-on", "no back strap", "backstrap", "buckle"],
    "open toe": ["open toe", "round toe", "peep toe"],
    "1 pair": ["1", "piece", "pieces", "1n"],
    "no warranty": ["na", "no warranty"],
    "casual": ["casual", "work", "daily"],
    "all season": ["summer", "spring", "core", "all season"],
    "singles": ["singles", "single", "pack of 1", "1"],
    "bis exempted": ["bis exempted", "exempted", "no", "not applicable"],
    "bis compliant": ["bis compliant", "compliant", "yes"],
}


def _norm_header(h: str) -> str:
    s = str(h or "")
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)
    s = re.sub(r"(SKU)([A-Z][a-z])", r"\1 \2", s)
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _clean_size(sz: Any) -> str:
    s = str(sz or "").strip().upper()
    m = re.search(r"(\d+(?:\.\d+)?)", s)
    return m.group(1) if m else s


def _color_code_token(color: str) -> str:
    c = re.sub(r"[^A-Za-z0-9]+", "", str(color or "STD")).upper()
    return (c[:4] or "STD")


def match_allowed_value(candidate: Any, allowed_values: List[str]) -> Optional[str]:
    """Match a candidate ERP value against an Excel column's dropdown allowed_values."""
    if not allowed_values:
        return str(candidate) if candidate not in (None, "") else ""
    if candidate is None:
        return None
    raw = str(candidate).strip()
    if not raw:
        return None

    low_map = {str(v).strip().lower(): str(v).strip() for v in allowed_values if str(v).strip()}
    if raw.lower() in low_map:
        return low_map[raw.lower()]

    # Try stripping/adding UK prefix for size columns
    num_match = re.match(r"^(?:uk\s*)?(\d+(?:\.\d+)?)$", raw, re.I)
    if num_match:
        num = num_match.group(1)
        for fmt in (f"UK {num}", f"UK{num}", num, f"{num} UK", f"EU {num}", f"US {num}"):
            if fmt.lower() in low_map:
                return low_map[fmt.lower()]

    # Try synonyms
    synonyms = list(_SYNONYM_CANDIDATES.get(raw.lower(), []))
    for token in re.split(r"[\s/,+-]+", raw.lower()):
        if token in _SYNONYM_CANDIDATES:
            synonyms.extend(_SYNONYM_CANDIDATES[token])
    for syn in synonyms:
        if syn.lower() in low_map:
            return low_map[syn.lower()]

    # Try clean substring / token overlap
    raw_low = raw.lower()
    raw_tokens = set(re.findall(r"[a-z0-9]+", raw_low))
    best_opt = None
    best_score = 0
    for opt_low, opt_orig in low_map.items():
        if raw_low == opt_low:
            return opt_orig
        score = 0
        if raw_low in opt_low or opt_low in raw_low:
            score += 3
        opt_tokens = set(re.findall(r"[a-z0-9]+", opt_low))
        overlap = len(raw_tokens & opt_tokens)
        score += overlap * 2
        # Bonus when synonyms match words inside opt_low
        for syn in synonyms:
            if syn.lower() == opt_low or syn.lower() in opt_tokens:
                score += 4
        if score > best_score:
            best_score = score
            best_opt = opt_orig

    return best_opt if best_score >= 2 else None


def _extract_material_from_style(
    style: Dict[str, Any],
    sample: Optional[Dict[str, Any]],
    materials_by_id: Dict[str, Dict[str, Any]],
    role: str,  # "upper" | "sole" | "insole"
) -> str:
    """Resolve human-readable material type/name for Upper, Sole, or Insole."""
    # Check sample first since it has rich category/spec info
    if sample:
        if role == "upper":
            uspec = sample.get("upper_spec") or {}
            mid = uspec.get("material_id") or uspec.get("sandwich_layer1_id")
            if mid and str(mid) in materials_by_id:
                mat = materials_by_id[str(mid)]
                return str(mat.get("category") or mat.get("name") or "")
            if uspec.get("material_name"):
                return str(uspec["material_name"])
        elif role == "sole":
            sspec = sample.get("sole_spec") or {}
            mid = sspec.get("sole_material_id") or sspec.get("material_id")
            if mid and str(mid) in materials_by_id:
                mat = materials_by_id[str(mid)]
                return str(mat.get("category") or mat.get("name") or "")
            if sspec.get("sole_material_name"):
                return str(sspec["sole_material_name"])
        elif role == "insole":
            ispec = sample.get("insole_spec") or {}
            for key in ("cushion_material_id", "socks_material_id", "insole_board_material_id"):
                mid = ispec.get(key)
                if mid and str(mid) in materials_by_id:
                    mat = materials_by_id[str(mid)]
                    return str(mat.get("category") or mat.get("name") or mat.get("sub_category") or "")
            if ispec.get("socks_material_name") or ispec.get("cushion_material_name"):
                return str(ispec.get("socks_material_name") or ispec.get("cushion_material_name") or "")

    # Fallback to style BOM items
    for line in style.get("bom") or []:
        if not isinstance(line, dict):
            continue
        comp = str(line.get("component") or line.get("section") or "").lower()
        mat_name = str(line.get("material_name") or "")
        mid = str(line.get("material_id") or "")
        mat_doc = materials_by_id.get(mid) or {}
        cat_or_name = str(mat_doc.get("category") or mat_name)
        if role == "upper" and ("upper" in comp or "main" in comp or "vamp" in comp):
            return cat_or_name
        if role == "sole" and ("sole" in comp or "outsole" in comp):
            return cat_or_name
        if role == "insole" and ("insole" in comp or "cushion" in comp or "socks" in comp):
            return cat_or_name
    return ""


def _compute_style_mrp(style: Dict[str, Any], defaults: Dict[str, Any]) -> str:
    """Resolve selling price / MRP from style fields or BOM cost markup."""
    for key in ("mrp", "selling_price", "price", "retail_price"):
        val = style.get(key)
        if val not in (None, "", 0, "0"):
            try:
                return str(int(round(float(val))))
            except Exception:
                pass
    # Estimate from BOM + labor if available
    bom_cost = 0.0
    for b in style.get("bom") or []:
        if isinstance(b, dict):
            bom_cost += float(b.get("cost_per_pair") or b.get("total_cost") or 0)
    labor_cost = 0.0
    for l in style.get("labor") or []:
        if isinstance(l, dict):
            labor_cost += float(l.get("rate") or l.get("cost") or 0)
    base_cost = bom_cost + labor_cost + float(style.get("packing_cost") or 0) + float(style.get("outside_labour") or 0)
    if base_cost > 0:
        markup = float(defaults.get("mrp_markup_pct") or 180)
        mrp = round((base_cost * (1 + markup / 100.0)) / 50.0) * 50 - 1
        return str(max(299, int(mrp)))
    return str(defaults.get("default_mrp") or "999")


def _collect_image_urls(style: Dict[str, Any], sample: Optional[Dict[str, Any]], color: str) -> List[str]:
    """Collect distinct image URLs for a style+color, preferring actual sample / main style images."""
    urls: List[str] = []
    seen = set()

    def _add(u: Any):
        s = str(u or "").strip()
        if s and s not in seen:
            seen.add(s)
            urls.append(s)

    # Check color-specific image overrides on style if present
    c_low = (color or "").strip().lower()
    for ov in style.get("color_material_overrides") or []:
        if isinstance(ov, dict) and str(ov.get("color") or "").strip().lower() == c_low:
            _add(ov.get("image_url"))
            for extra in ov.get("images") or []:
                _add(extra)

    _add(style.get("image_display_url"))
    _add(style.get("image_url"))
    if sample:
        _add(sample.get("actual_sample_photo_url"))
        for p in sample.get("photos") or []:
            if isinstance(p, dict):
                _add(p.get("url") or p.get("image_url"))
            elif isinstance(p, str):
                _add(p)
    return urls


def _resolve_field_value(
    header: str,
    allowed_values: List[str],
    ctx: Dict[str, Any],
) -> Tuple[str, str]:
    """Resolve `(value, source_tag)` for one template column header."""
    nh = _norm_header(header)
    style = ctx["style"]
    sample = ctx["sample"]
    defaults = ctx["defaults"]
    color = ctx["color"]
    size_num = ctx["size_num"]
    size_chart = ctx["size_chart"]
    sku_doc = ctx["sku_doc"]
    portal = ctx["portal"]

    gender_val = str(defaults.get("gender") or "Women")
    is_men = gender_val.lower() in ("men", "male", "boys")
    us_size = size_chart.get("us_men" if is_men else "us_women", size_num)
    eu_size = size_chart.get("eu", "")
    cm_len = size_chart.get("cm", "")

    def _pick(
        raw_val: Any,
        fallback_raw: Any = None,
        src: str = "erp",
        allow_raw_fallback: bool = False,
    ) -> Tuple[str, str]:
        for cand in (raw_val, fallback_raw):
            if cand in (None, ""):
                continue
            if allowed_values:
                matched = match_allowed_value(cand, allowed_values)
                if matched is not None:
                    return matched, src
            else:
                return str(cand), src
        if allow_raw_fallback and raw_val not in (None, ""):
            return str(raw_val), src
        return "", "missing"

    # 1. SKUs / Style Identifiers / Barcode / EAN (Myntra & Nykaa)
    if nh == "style group id":
        return str(ctx["group_index"]), "style_color_group"

    if nh == "vendor article number":
        van = f"{ctx['style_code']}-{_color_code_token(color)}"
        return van[:40], "style_color"

    if nh == "vendor article name":
        vname = f"{ctx['style_name']} {color}".strip()
        return vname[:40], "style_color"

    if nh == "color variant group id":
        return "", "optional"

    if any(k in nh for k in ("vendor sku", "seller sku", "sku code", "sku id")) or nh == "skucode":
        mapped_sku = (sku_doc or {}).get("sku") or (sku_doc or {}).get("marketplace_sku")
        sku_size = eu_size or size_num
        gen_sku = mapped_sku or f"{ctx['style_code']}-{_color_code_token(color)}-{sku_size}"
        return gen_sku, ("sku_map" if mapped_sku else "generated_sku")

    if "style code" in nh or nh == "style id" or "design code" in nh or "model details" in nh:
        if "model" in nh:
            return f"{ctx['style_name']} ({ctx['style_code']})", "style"
        if nh == "style id":
            # Portal generates styleId automatically after upload
            return "", "portal_generated"
        return ctx["style_code"], "style"

    if "ean" in nh or "upc" in nh or "gtin" in nh or "barcode" in nh:
        ean = (sku_doc or {}).get("ean") or (sku_doc or {}).get("ean_code") or ""
        return (str(ean), "sku_map") if ean else ("", "missing")

    # 2. Brand / Title / Description
    if nh in ("brand", "brand name") or "brand name" in nh:
        return _pick(defaults.get("brand_name") or "SSK", src="default", allow_raw_fallback=True)

    if nh in ("product name", "title", "product title", "item name", "product display name", "list view name"):
        ft = str(style.get("category") or ctx["footwear_label"]).strip()
        brand = str(defaults.get("brand_name") or "SSK").strip()
        title = f"{brand} {gender_val} {color} {ctx['style_name']} {ft}".strip()
        title = re.sub(r"\s+", " ", title)
        return title, "style"

    if "material care description" in nh or "care instruction" in nh:
        care = str(defaults.get("care_instruction") or "Synthetic, Wipe with dry cloth").strip()
        upper_m = ctx["upper_material"] or "Synthetic"
        if "material care" in nh:
            return f"{upper_m}; {care}", "default"
        return care, "default"

    if "size and fit description" in nh:
        return f"Standard UK fit; Foot Length {cm_len or '23'} cm", "size_chart"

    if "description" in nh or nh in ("product details", "style note"):
        desc = str(style.get("description") or "").strip()
        if not desc:
            upper_m = ctx["upper_material"] or "premium upper"
            sole_m = ctx["sole_material"] or "durable sole"
            insole_m = ctx["insole_material"] or "cushioned footbed"
            desc = (
                f"Crafted by {defaults.get('manufacturer_name') or 'SSK Footcare'}, "
                f"the {ctx['style_name']} {ctx['footwear_label'].lower()} features a comfortable {insole_m} "
                f"insole, {upper_m} upper, and {sole_m} outsole for everyday wear."
            )
        return desc, "style"

    # 3. Color
    if "brand colour" in nh or "brand color" in nh:
        return color, "style_color"
    if nh in ("color", "colour", "base colour", "primary colour", "primary color", "prominent colour", "prominent color", "shade"):
        return _pick(color, fallback_raw=color, src="style_color")

    # 4. Sizing (brand size vs UK vs US vs EU vs Foot Length CM)
    if "brand size" in nh or nh == "size":
        return _pick(size_num, fallback_raw=f"UK {size_num}", src="size_matrix")
    if "uk size" in nh or nh == "uk":
        return _pick(size_num, fallback_raw=f"UK {size_num}", src="size_matrix")
    if "us size" in nh or nh == "us":
        return _pick(us_size, fallback_raw=f"US {us_size}", src="size_chart")
    if "eu size" in nh or "euro size" in nh or nh == "eu":
        return _pick(eu_size, fallback_raw=f"EU {eu_size}", src="size_chart")
    if "foot length" in nh:
        return _pick(cm_len, fallback_raw=f"{cm_len} cm", src="size_chart")

    # 5. Pricing
    if nh in ("price", "mrp", "max retail price", "maximum retail price", "selling price", "isp"):
        return ctx["mrp"], "style_costing"

    # 6. Gender & Age
    if "gender" in nh:
        return _pick(gender_val, src="default")
    if nh == "age" or nh == "age group":
        return _pick(f"Adults-{gender_val}", fallback_raw=defaults.get("age_group") or "Adult", src="default")

    # 7. Footwear Type / Material / Sole / Insole / Heel / Closure / Toe Shape
    if nh == "type" or "type of footwear" in nh or "article type" in nh or "sub category" in nh or "footwear type" in nh:
        ft_cand = str(style.get("category") or ctx["footwear_label"])
        return _pick(ft_cand, fallback_raw=("Heels" if style.get("footwear_type") == "heel" else "Open Toe Flats"), src="style")

    if "sole material" in nh or "outsole material" in nh:
        return _pick(ctx["sole_material"], fallback_raw="Synthetic", src="bom")

    if nh in ("insole", "insole material", "sock material"):
        return _pick(ctx["insole_material"], fallback_raw="Padded", src="bom")

    if nh in ("material", "upper material", "outer material", "surface material"):
        return _pick(ctx["upper_material"], fallback_raw="Synthetic", src="bom")

    if "heel type" in nh:
        if style.get("footwear_type") == "flat":
            return _pick("Flat", fallback_raw="Block", src="style")
        return _pick(ctx["heel_type"] or "Block", fallback_raw="Block", src="style")

    if "heel category" in nh:
        if style.get("footwear_type") == "flat":
            return _pick("None", fallback_raw="Low", src="style")
        return _pick(defaults.get("heel_category") or "Mid", fallback_raw="Low", src="default")

    if "heel height" in nh:
        hh = ""
        if sample and (sample.get("sole_spec") or {}).get("heel_height"):
            hh = str((sample.get("sole_spec") or {}).get("heel_height"))
        elif style.get("footwear_type") == "flat":
            hh = "Flat (0 - 1 inch)"
        else:
            hh = "Mid (1.5 - 2.5 inches)"
        return _pick(hh, fallback_raw="Flat", src="style")

    if "closure" in nh or "fastening" in nh:
        return _pick(defaults.get("closure") or "Slip-On", fallback_raw="Slip-On", src="default")

    if "toe shape" in nh:
        return _pick(defaults.get("toe_shape") or "Open Toe", fallback_raw="Round Toe", src="default")

    if "ankle height" in nh:
        return _pick(defaults.get("ankle_height") or "Regular", fallback_raw="Regular", src="default")

    if "style bucket" in nh:
        return _pick(defaults.get("style_bucket") or "Fashion", fallback_raw="Casual", src="default")

    # 8. Origin / Manufacturer / Tax / Logistics / Compliance
    if nh == "country of origin":
        return _pick(defaults.get("country_of_origin") or "India", src="default")
    if "manufacturer name and address" in nh or "packer name and address" in nh:
        m_name = str(defaults.get("manufacturer_name") or "SSK Footcare").strip()
        m_addr = str(defaults.get("manufacturer_address") or "").strip()
        combined = f"{m_name}, {m_addr}".strip(", ") if m_addr else m_name
        return combined, "default"
    if "manufacturer name" in nh:
        return str(defaults.get("manufacturer_name") or "SSK Footcare"), "default"
    if "manufacturer address" in nh:
        return str(defaults.get("manufacturer_address") or ""), "default"
    if "hsn" in nh:
        return str(defaults.get("hsn_code") or "64029990"), "default"
    if "ships in" in nh or "dispatch" in nh:
        return _pick(defaults.get("ships_in_days") or "2", src="default")
    if "multipack" in nh:
        return _pick(defaults.get("multipack_set") or "Singles", fallback_raw="1", src="default")
    if nh == "net quantity unit":
        return _pick("Piece", fallback_raw="Pieces", src="default", allow_raw_fallback=True)
    if nh == "net quantity" or "net qty" in nh:
        return _pick("1", fallback_raw=defaults.get("net_qty") or "1 Pair", src="default", allow_raw_fallback=True)
    if "pack contains" in nh:
        return str(defaults.get("pack_contains") or "1 Pair of Footwear"), "default"
    if "occasion" in nh or nh == "usage":
        return _pick(defaults.get("occasion") or "Casual", fallback_raw="Casual", src="default", allow_raw_fallback=True)
    if nh == "fashion type":
        return _pick("Fashion", fallback_raw="Core", src="default")
    if nh == "pattern":
        return _pick("Solid", src="default")
    if nh == "sustainable":
        return _pick("Regular", src="default")
    if nh == "year":
        return _pick("2026", fallback_raw="2025", src="default", allow_raw_fallback=True)
    if "season" in nh:
        return _pick(defaults.get("season") or "Summer", fallback_raw="CORE", src="default", allow_raw_fallback=True)
    if "warranty" in nh:
        return _pick(defaults.get("warranty") or "No Warranty", fallback_raw="NA", src="default")
    if "responsibility" in nh:
        return _pick(defaults.get("responsibility_criteria") or "Not Applicable", src="default")
    if "disclaimer" in nh:
        return str(defaults.get("disclaimer") or ""), "default"
    if "collection name" in nh or "collection shop" in nh:
        return _pick(defaults.get("collection_name") or "", src="default")
    if "bis status" in nh:
        return _pick(defaults.get("bis_status") or "BIS Exempted", src="default")
    if "bis cert" in nh:
        return str(defaults.get("bis_certificate_no") or ""), "default"

    # 9. Imagery (Front, Side, Back, Detail Angle, Look Shot Image, Additional Image 1..8)
    imgs = ctx["images"]
    if "front image" in nh or nh in ("image 1", "main image", "primary image", "image url"):
        return (imgs[0], "image") if len(imgs) >= 1 else ("", "missing")
    if "side image" in nh:
        img_s = imgs[1] if len(imgs) >= 2 else (imgs[0] if imgs else "")
        return (img_s, "image") if img_s else ("", "missing")
    if "back image" in nh or nh == "image 2":
        img_b = imgs[1] if len(imgs) >= 2 else (imgs[0] if imgs else "")
        return (img_b, "image") if img_b else ("", "missing")
    if "detail angle" in nh:
        return (imgs[3], "image") if len(imgs) >= 4 else ("", "optional")
    if "look shot" in nh:
        return (imgs[4], "image") if len(imgs) >= 5 else ("", "optional")
    m_add = re.search(r"additional image\s*(\d+)", nh) or re.search(r"image\s*(\d+)", nh)
    if m_add:
        idx = int(m_add.group(1))
        # Front = 0, Back = 1, Additional Image 1 = 2, ...
        img_pos = idx + 1 if "additional" in nh else idx - 1
        if 0 <= img_pos < len(imgs):
            return imgs[img_pos], "image"
        return "", "optional"

    return "", "unmapped"


def generate_catalogue_rows(
    template_meta: Dict[str, Any],
    styles_data: List[Dict[str, Any]],
    company_defaults: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build matrix rows `(Style x Color x Size)` mapped onto template columns.

    `styles_data` items contain:
      - `style`: dict from db.styles
      - `sample`: optional dict from db.samples
      - `materials_by_id`: dict[mat_id -> dict]
      - `sku_docs`: list of db.sku_map docs for this style
      - `colors`: list[str]
      - `sizes`: list[str]
      - `mrp_override`: optional str/float
    """
    defaults = {**DEFAULT_COMPANY_CATALOGUE_DEFAULTS, **(company_defaults or {})}
    columns = template_meta.get("columns") or []
    portal = template_meta.get("portal") or "other"

    rows: List[Dict[str, Any]] = []
    cell_sources: List[Dict[str, str]] = []
    group_counter = 0

    for entry in styles_data:
        style = entry["style"]
        sample = entry.get("sample")
        materials_by_id = entry.get("materials_by_id") or {}
        sku_docs = entry.get("sku_docs") or []

        style_code = str(style.get("code") or "").strip()
        style_name = str(style.get("name") or style_code).strip()
        footwear_type = str(style.get("footwear_type") or "flat").lower()
        footwear_label = "Heels" if footwear_type == "heel" else "Sandals"
        if "sandal" in str(style.get("category") or "").lower():
            footwear_label = "Sandals"

        upper_mat = _extract_material_from_style(style, sample, materials_by_id, "upper")
        sole_mat = _extract_material_from_style(style, sample, materials_by_id, "sole")
        insole_mat = _extract_material_from_style(style, sample, materials_by_id, "insole")
        heel_type = ""
        if sample and isinstance(sample.get("sole_spec"), dict):
            heel_type = str(sample["sole_spec"].get("heel_type") or "")

        mrp_val = str(entry.get("mrp_override") or _compute_style_mrp(style, defaults))
        colors = [str(c).strip() for c in (entry.get("colors") or []) if str(c).strip()] or ["Black"]
        sizes = [_clean_size(s) for s in (entry.get("sizes") or []) if _clean_size(s)] or ["3", "4", "5", "6", "7", "8"]
        sizes.sort(key=lambda s: float(_EU_TO_UK.get(s, s)) if re.match(r"^\d+(?:\.\d+)?$", str(_EU_TO_UK.get(s, s))) else 999.0)

        # Index sku_docs by (color_lower, clean_size)
        sku_lookup: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for sd in sku_docs:
            c_k = str(sd.get("color") or "").strip().lower()
            s_k = _clean_size(sd.get("size"))
            if s_k:
                sku_lookup[(c_k, s_k)] = sd

        for color in colors:
            group_counter += 1
            imgs = _collect_image_urls(style, sample, color)
            for raw_sz in sizes:
                uk_sz = _EU_TO_UK.get(raw_sz, raw_sz)
                size_chart = _UK_SIZE_CHART.get(uk_sz, {"eu": raw_sz, "us_women": "", "us_men": "", "cm": ""})
                eu_sz = str(size_chart.get("eu") or raw_sz)
                sku_doc = (
                    sku_lookup.get((color.lower(), uk_sz))
                    or sku_lookup.get((color.lower(), eu_sz))
                    or sku_lookup.get(("", uk_sz))
                    or sku_lookup.get(("", eu_sz))
                )
                ctx = {
                    "group_index": group_counter,
                    "style": style,
                    "style_code": style_code,
                    "style_name": style_name,
                    "footwear_label": footwear_label,
                    "sample": sample,
                    "defaults": defaults,
                    "color": color,
                    "size_num": uk_sz,
                    "size_chart": size_chart,
                    "sku_doc": sku_doc,
                    "portal": portal,
                    "upper_material": upper_mat,
                    "sole_material": sole_mat,
                    "insole_material": insole_mat,
                    "heel_type": heel_type,
                    "mrp": mrp_val,
                    "images": imgs,
                }

                row_obj: Dict[str, Any] = {}
                src_obj: Dict[str, str] = {}
                for col in columns:
                    h = col["header"]
                    val, src = _resolve_field_value(h, col.get("allowed_values") or [], ctx)
                    row_obj[h] = val
                    src_obj[h] = src

                rows.append(row_obj)
                cell_sources.append(src_obj)

    # Mandatory gap summary
    mandatory_cols = [c["header"] for c in columns if c.get("is_mandatory")]
    missing_mandatory_cells = 0
    for r in rows:
        for mh in mandatory_cols:
            if not str(r.get(mh) or "").strip():
                missing_mandatory_cells += 1

    return {
        "rows": rows,
        "cell_sources": cell_sources,
        "mandatory_columns": mandatory_cols,
        "missing_mandatory_cells": missing_mandatory_cells,
        "total_rows": len(rows),
    }


async def enrich_rows_with_gemini(
    columns: List[Dict[str, Any]],
    rows: List[Dict[str, Any]],
    style_context: List[Dict[str, Any]],
    portal: str,
) -> Dict[str, Any]:
    """Optional Gemini AI helper to fill unmapped headers & suggest values respecting dropdown constraints."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key or not rows:
        return {"applied": False, "reason": "GEMINI_API_KEY not configured or empty rows", "rows": rows}

    unmapped_cols = [
        {
            "header": c["header"],
            "is_mandatory": bool(c.get("is_mandatory")),
            "allowed_values": (c.get("allowed_values") or [])[:40],
        }
        for c in columns
        if all(not str(r.get(c["header"]) or "").strip() for r in rows)
    ]
    if not unmapped_cols:
        return {"applied": False, "reason": "All columns already mapped", "rows": rows}

    # Summarize styles briefly to keep prompt small and fast
    style_briefs = [
        {
            "code": s["style"].get("code"),
            "name": s["style"].get("name"),
            "category": s["style"].get("category"),
            "footwear_type": s["style"].get("footwear_type"),
            "description": s["style"].get("description"),
        }
        for s in style_context[:10]
    ]

    prompt = (
        f"You are filling an e-commerce footwear catalogue spreadsheet for portal '{portal}'.\n"
        f"For the empty columns listed below, propose appropriate default values per style_code.\n"
        f"STRICT RULE: If a column has non-empty `allowed_values`, you MUST pick EXACTLY one string from `allowed_values`.\n"
        f"Leave image URLs, EAN codes, and BIS certificates blank (`\"\"`) if unknown.\n"
        f"Return ONLY valid JSON: {{\"by_style\": {{\"<style_code>\": {{\"<header>\": \"<value>\"}}}}}}\n\n"
        f"Styles: {json.dumps(style_briefs)}\n"
        f"Empty Columns: {json.dumps(unmapped_cols)}"
    )

    try:
        from google import genai
        client = genai.Client(api_key=api_key)
        model_name = os.environ.get("GEMINI_MODEL", "gemini-3.6-flash")
        response = client.models.generate_content(model=model_name, contents=prompt)
        raw_txt = (response.text or "").strip()
        raw_txt = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_txt, flags=re.I | re.S).strip()
        parsed = json.loads(raw_txt)
        by_style = parsed.get("by_style") if isinstance(parsed, dict) else {}
        if not isinstance(by_style, dict):
            return {"applied": False, "reason": "Unexpected AI JSON structure", "rows": rows}

        allowed_by_header = {c["header"]: (c.get("allowed_values") or []) for c in columns}
        updated = 0
        for row in rows:
            # Find style code in row
            sc = ""
            for k, v in row.items():
                if "style code" in _norm_header(k) or "style id" in _norm_header(k):
                    sc = str(v or "").strip()
                    break
            suggestions = by_style.get(sc) or (next(iter(by_style.values())) if len(by_style) == 1 else {})
            if not isinstance(suggestions, dict):
                continue
            for hdr, suggested in suggestions.items():
                if hdr not in row or str(row[hdr] or "").strip():
                    continue
                if suggested in (None, ""):
                    continue
                allowed = allowed_by_header.get(hdr) or []
                if allowed:
                    matched = match_allowed_value(suggested, allowed)
                    if matched is None:
                        continue
                    row[hdr] = matched
                else:
                    row[hdr] = str(suggested)
                updated += 1
        return {"applied": True, "cells_filled": updated, "rows": rows}
    except Exception as e:
        return {"applied": False, "reason": str(e), "rows": rows}
