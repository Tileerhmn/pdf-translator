import io
import re
from dataclasses import dataclass
from typing import Dict, List, Tuple

import fitz  # PyMuPDF
import streamlit as st

import argostranslate.package
import argostranslate.translate


TARGET_FROM = "en"
TARGET_TO = "id"

DEFAULT_FONT_SIZE = 12.0  # <-- paksa mulai dari 12
MIN_FONT_SIZE = 5.5

_ws = re.compile(r"\s+")


# =========================
# Argos: auto install + cache translator
# =========================

def ensure_argos_en_id_available() -> bool:
    installed = argostranslate.translate.get_installed_languages()
    from_lang = next((l for l in installed if l.code == TARGET_FROM), None)
    to_lang = next((l for l in installed if l.code == TARGET_TO), None)
    if not from_lang or not to_lang:
        return False
    try:
        _ = from_lang.get_translation(to_lang)
        return True
    except Exception:
        return False


def install_argos_model_en_id() -> None:
    argostranslate.package.update_package_index()
    available = argostranslate.package.get_available_packages()

    pkg = next((p for p in available if p.from_code == TARGET_FROM and p.to_code == TARGET_TO), None)
    if pkg is None:
        raise RuntimeError("Paket model EN→ID tidak ditemukan di package index Argos.")

    download_path = pkg.download()
    argostranslate.package.install_from_path(download_path)


@st.cache_resource(show_spinner=False)
def get_argos_translator_auto_install():
    if not ensure_argos_en_id_available():
        install_argos_model_en_id()

    installed = argostranslate.translate.get_installed_languages()
    from_lang = next(l for l in installed if l.code == TARGET_FROM)
    to_lang = next(l for l in installed if l.code == TARGET_TO)
    return from_lang.get_translation(to_lang)


@st.cache_data(show_spinner=False)
def translate_text_argos(text: str) -> str:
    t = _ws.sub(" ", text).strip()
    if not t:
        return ""
    translator = get_argos_translator_auto_install()
    return translator.translate(t)


# =========================
# Span extraction (preserve color + bold/italic)
# =========================

@dataclass
class SpanItem:
    text: str
    bbox: fitz.Rect
    is_bold: bool
    is_italic: bool
    color: Tuple[float, float, float]  # 0..1 RGB


def is_probably_not_translatable(text: str) -> bool:
    t = text.strip()
    if not t:
        return True
    if len(t) <= 2 and not re.search(r"[A-Za-z]", t):
        return True
    if re.fullmatch(r"[\d\W]+", t):
        return True
    return False


def detect_style_from_fontname(fontname: str) -> Tuple[bool, bool]:
    fn = (fontname or "").lower()
    bold = ("bold" in fn) or ("black" in fn) or ("heavy" in fn)
    italic = ("italic" in fn) or ("oblique" in fn)
    return bold, italic


def pick_base14_font(is_bold: bool, is_italic: bool) -> str:
    # Base14 fonts (selalu ada)
    if is_bold and is_italic:
        return "Helvetica-BoldOblique"
    if is_bold:
        return "Helvetica-Bold"
    if is_italic:
        return "Helvetica-Oblique"
    return "Helvetica"


def int_to_rgb01(c: int) -> Tuple[float, float, float]:
    r = (c >> 16) & 255
    g = (c >> 8) & 255
    b = c & 255
    return (r / 255.0, g / 255.0, b / 255.0)


def extract_spans_with_bboxes(page: fitz.Page) -> List[SpanItem]:
    data = page.get_text("dict")
    out: List[SpanItem] = []

    for block in data.get("blocks", []):
        if block.get("type") != 0:
            continue

        for line in block.get("lines", []):
            for sp in line.get("spans", []):
                txt = sp.get("text", "")
                if txt is None:
                    continue

                raw = txt.strip()
                if is_probably_not_translatable(raw):
                    continue

                bbox = fitz.Rect(sp["bbox"])
                if bbox.get_area() < 20:
                    continue

                font = sp.get("font", "")
                is_bold, is_italic = detect_style_from_fontname(font)

                color_int = sp.get("color", 0)
                color = int_to_rgb01(color_int) if isinstance(color_int, int) else (0, 0, 0)

                out.append(SpanItem(text=raw, bbox=bbox, is_bold=is_bold, is_italic=is_italic, color=color))

    return out


# =========================
# BBox helpers + merge redaction
# =========================

def pad_bbox(b: fitz.Rect, page_rect: fitz.Rect, pad: float = 0.8) -> fitz.Rect:
    r = fitz.Rect(b.x0 - pad, b.y0 - pad, b.x1 + pad, b.y1 + pad)
    r.x0 = max(page_rect.x0, r.x0)
    r.y0 = max(page_rect.y0, r.y0)
    r.x1 = min(page_rect.x1, r.x1)
    r.y1 = min(page_rect.y1, r.y1)
    return r


def merge_rects(rects: List[fitz.Rect], gap: float = 1.2) -> List[fitz.Rect]:
    if not rects:
        return []
    rects_sorted = sorted(rects, key=lambda r: (r.y0, r.x0))
    merged: List[fitz.Rect] = [rects_sorted[0]]

    for r in rects_sorted[1:]:
        last = merged[-1]
        last_exp = fitz.Rect(last.x0 - gap, last.y0 - gap, last.x1 + gap, last.y1 + gap)
        if last_exp.intersects(r) or last_exp.contains(r) or r.contains(last_exp):
            merged[-1] = last | r
        else:
            merged.append(r)
    return merged


# =========================
# Alignment helper (JUSTIFY)
# =========================

def get_align_value(justify: bool) -> int:
    if not justify:
        return getattr(fitz, "TEXT_ALIGN_LEFT", 0)
    if hasattr(fitz, "TEXT_ALIGN_JUSTIFY"):
        return getattr(fitz, "TEXT_ALIGN_JUSTIFY")
    return 3  # fallback justify


# =========================
# Insert translated text (font size fixed at 12, shrink if needed)
# =========================

def insert_translated_text(
    page: fitz.Page,
    bbox: fitz.Rect,
    translated: str,
    is_bold: bool,
    is_italic: bool,
    color: Tuple[float, float, float],
    align_value: int,
    fast_mode: bool = True,
):
    fontname = pick_base14_font(is_bold, is_italic)

    # Start exactly at 12
    fs = DEFAULT_FONT_SIZE

    # Shrink attempts (lebih sedikit = lebih cepat)
    tries = 6 if fast_mode else 12
    step = 1.2 if fast_mode else 0.8

    for _ in range(tries):
        try:
            rc = page.insert_textbox(
                bbox,
                translated,
                fontsize=fs,
                fontname=fontname,
                color=color,
                align=align_value,
            )
        except Exception:
            rc = page.insert_textbox(
                bbox,
                translated,
                fontsize=fs,
                fontname="Helvetica",
                color=color,
                align=align_value,
            )

        if rc >= 0:
            return

        fs -= step
        if fs < MIN_FONT_SIZE:
            break

    # last attempt
    try:
        page.insert_textbox(
            bbox,
            translated,
            fontsize=MIN_FONT_SIZE,
            fontname=fontname,
            color=color,
            align=align_value,
        )
    except Exception:
        page.insert_textbox(
            bbox,
            translated,
            fontsize=MIN_FONT_SIZE,
            fontname="Helvetica",
            color=color,
            align=align_value,
        )


# =========================
# Main PDF translation
# =========================

def translate_pdf_preserve_layout(
    pdf_bytes: bytes,
    erase_original: bool = True,
    pad: float = 0.8,
    fast_mode: bool = True,
    justify: bool = True,
) -> bytes:
    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    total = doc.page_count

    prog = st.progress(0.0)
    status = st.empty()

    align_value = get_align_value(justify)

    for i in range(total):
        page = doc.load_page(i)
        status.write(f"Menerjemahkan halaman {i+1}/{total} ...")

        spans = extract_spans_with_bboxes(page)
        page_rect = page.rect

        # Dedupe translation per page
        unique_map: Dict[str, str] = {}
        for sp in spans:
            if sp.text not in unique_map:
                unique_map[sp.text] = translate_text_argos(sp.text)

        tasks: List[Tuple[fitz.Rect, str, bool, bool, Tuple[float, float, float]]] = []
        rects_for_redact: List[fitz.Rect] = []

        for sp in spans:
            tr = unique_map.get(sp.text, "")
            if not tr.strip():
                continue
            rb = pad_bbox(sp.bbox, page_rect, pad=pad)
            tasks.append((rb, tr, sp.is_bold, sp.is_italic, sp.color))
            rects_for_redact.append(rb)

        # Redact original (merge for speed)
        if erase_original and rects_for_redact:
            merged = merge_rects(rects_for_redact, gap=1.2 if fast_mode else 0.8)
            for rb in merged:
                page.add_redact_annot(rb, fill=(1, 1, 1))
            page.apply_redactions()

        # Insert translated spans (font size fixed at 12)
        for (rb, tr, b, it, col) in tasks:
            insert_translated_text(
                page=page,
                bbox=rb,
                translated=tr,
                is_bold=b,
                is_italic=it,
                color=col,
                align_value=align_value,
                fast_mode=fast_mode,
            )

        prog.progress((i + 1) / total)

    out = io.BytesIO()
    doc.save(out, garbage=4, deflate=True)
    doc.close()
    out.seek(0)
    return out.read()


# =========================
# Streamlit UI
# =========================

st.set_page_config(page_title="PDF Translator EN→ID (Font 12 + Justify)", layout="centered")
st.title("📄 EN → 🇮🇩 PDF Translator (Font Size 12 + Justify)")

st.write(
    "Upload PDF berbahasa Inggris (text-based, boleh ada gambar). "
    "Aplikasi menerjemahkan **semua halaman otomatis**, dengan **font size default 12** dan opsi justify."
)

with st.expander("🔧 Auto-setup model Argos EN→ID", expanded=True):
    st.caption(
        "Saat deploy, app akan mencoba **auto-install** model EN→ID kalau belum ada. "
        "Butuh internet saat pertama kali install."
    )
    try:
        with st.spinner("Menyiapkan model EN→ID..."):
            _ = get_argos_translator_auto_install()
        st.success("✅ Model EN→ID siap.")
    except Exception as e:
        st.error(f"❌ Gagal menyiapkan model EN→ID: {e}")
        st.info(
            "Kalau server deploy tidak boleh download saat runtime, install model saat build/CI. "
            "Command build ada di bawah file ini."
        )

st.divider()

uploaded_pdf = st.file_uploader("Upload PDF (English)", type=["pdf"])

if uploaded_pdf:
    with st.expander("⚙️ Pengaturan", expanded=True):
        erase_original = st.checkbox("Hapus teks Inggris pakai redaction (recommended)", value=True)
        justify = st.checkbox("Justify (rata kiri-kanan) (recommended)", value=True)
        fast_mode = st.checkbox("Mode cepat (recommended)", value=True)

        st.caption("Font size selalu mulai dari 12. Kalau teks kepanjangan, otomatis di-shrink agar muat bbox.")
        st.caption("Mode cepat mempercepat proses dengan merge redaction & shrink font lebih hemat.")
        st.caption(
            "Kalau background halaman bukan putih (ada warna/texture), redaction bisa terlihat kotak putih. "
            "Kalau mengganggu, matikan redaction (tapi teks bisa numpuk)."
        )

    if st.button("🚀 Translate & Generate PDF"):
        try:
            with st.spinner("Memproses PDF..."):
                pdf_bytes = uploaded_pdf.read()
                out_pdf = translate_pdf_preserve_layout(
                    pdf_bytes=pdf_bytes,
                    erase_original=erase_original,
                    pad=0.8,
                    fast_mode=fast_mode,
                    justify=justify,
                )

            st.success("✅ Selesai! PDF terjemahan siap di-download.")
            st.download_button(
                "⬇️ Download PDF Terjemahan",
                data=out_pdf,
                file_name=f"translated_{uploaded_pdf.name}",
                mime="application/pdf",
            )
        except Exception as e:
            st.error(f"Terjadi error saat translate: {e}")
            st.info(
                "Kalau PDF hasil scan (gambar), teksnya tidak bisa diekstrak tanpa OCR. "
                "Kalau PDF text-based tapi error, kirim stack trace lengkapnya."
            )


# =========================
# DEPLOY NOTE (install model at build time)
# =========================
# Untuk deploy yang stabil (tanpa download saat runtime), jalankan ini di build step:
#
# python -c "import argostranslate.package as p; p.update_package_index(); pkgs=p.get_available_packages(); pkg=[x for x in pkgs if x.from_code=='en' and x.to_code=='id'][0]; path=pkg.download(); p.install_from_path(path)"
#
