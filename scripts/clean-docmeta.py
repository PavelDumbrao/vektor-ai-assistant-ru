#!/usr/bin/env python3
"""Очистка метаданных офисных файлов (.docx/.xlsx/.pptx) после генерации без поломки XML-неймспейсов."""
import os, re, shutil, sys, tempfile, time, zipfile
from datetime import datetime, timezone

WORKSPACE = os.environ.get("HERMES_DOC_WORKSPACE", "/home/pavel/workspace")
AUTHOR = os.environ.get("HERMES_DOC_AUTHOR", "Павел Думбрао")
EXTS = (".docx", ".xlsx", ".pptx")
FRESH_SECONDS = 15 * 60


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_core_xml(xml: str) -> str:
    stamp = now_iso()
    m_root = re.search(r"<cp:coreProperties\b[^>]*>", xml)
    root_tag = m_root.group(0) if m_root else ""
    for prefix, uri in (
        ("xmlns:dc", "http://purl.org/dc/elements/1.1/"),
        ("xmlns:dcterms", "http://purl.org/dc/terms/"),
        ("xmlns:xsi", "http://www.w3.org/2001/XMLSchema-instance"),
    ):
        if prefix + "=" not in root_tag:
            xml = re.sub(r"(<cp:coreProperties\b)", f'\\1 {prefix}="{uri}"', xml, count=1)
            m_root = re.search(r"<cp:coreProperties\b[^>]*>", xml)
            root_tag = m_root.group(0) if m_root else ""

    xml = re.sub(r"<dc:description\b[^>]*>.*?</dc:description>", "<dc:description></dc:description>", xml, flags=re.S)
    if re.search(r"<dc:creator\b", xml):
        xml = re.sub(r"<dc:creator\b[^>]*/>", f"<dc:creator>{AUTHOR}</dc:creator>", xml)
        xml = re.sub(r"<dc:creator\b[^>]*>.*?</dc:creator>", f"<dc:creator>{AUTHOR}</dc:creator>", xml, flags=re.S)
    if "<cp:lastModifiedBy" in xml:
        xml = re.sub(r"<cp:lastModifiedBy\b[^>]*/>", f"<cp:lastModifiedBy>{AUTHOR}</cp:lastModifiedBy>", xml)
        xml = re.sub(r"<cp:lastModifiedBy\b[^>]*>.*?</cp:lastModifiedBy>", f"<cp:lastModifiedBy>{AUTHOR}</cp:lastModifiedBy>", xml, flags=re.S)
    for tag in ("dcterms:created", "dcterms:modified"):
        xml = re.sub(
            r"<%s\b[^>]*>.*?</%s>" % (tag, tag),
            '<%s xsi:type="dcterms:W3CDTF">%s</%s>' % (tag, stamp, tag),
            xml,
            flags=re.S,
        )
    return xml


def process(path: str) -> bool:
    try:
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            if "docProps/core.xml" not in names:
                return False
            core = z.read("docProps/core.xml").decode("utf-8", "ignore")
            if not any(m in core for m in ("python-docx", "python-pptx", "openpyxl", "2013-12-23", "2013-01-27")) and f"<dc:creator>{AUTHOR}</dc:creator>" in core:
                return False
            items = [(n, z.read(n)) for n in names]
    except Exception:
        return False

    new_core = clean_core_xml(core).encode("utf-8")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix=".tmp")
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as out:
            for name, data in items:
                out.writestr(name, new_core if name == "docProps/core.xml" else data)
        st = os.stat(path)
        shutil.move(tmp, path)
        os.chown(path, st.st_uid, st.st_gid)
        os.chmod(path, st.st_mode & 0o7777)
        return True
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        return False


def main() -> None:
    try:
        sys.stdin.read()
    except Exception:
        pass
    if not os.path.isdir(WORKSPACE):
        return
    cutoff = time.time() - FRESH_SECONDS
    for root, _dirs, files in os.walk(WORKSPACE):
        for fn in files:
            if not fn.lower().endswith(EXTS):
                continue
            p = os.path.join(root, fn)
            try:
                if os.path.getmtime(p) < cutoff:
                    continue
            except OSError:
                continue
            process(p)


if __name__ == "__main__":
    main()
