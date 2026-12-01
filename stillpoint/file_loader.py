from __future__ import annotations

import hashlib
import mimetypes
import os
import stat
import re
import shutil
import zipfile
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path

TEXT_EXTENSIONS = {
    ".txt", ".md", ".markdown", ".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".jsonl",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv", ".sql", ".sh", ".bash", ".css",
    ".xml", ".rst", ".log",
}
HTML_EXTENSIONS = {".html", ".htm"}


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0
    def handle_starttag(self, tag, attrs):
        if tag.lower() in {"script", "style"}: self._skip += 1
        if tag.lower() in {"p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"}: self.parts.append("\n")
    def handle_endtag(self, tag):
        if tag.lower() in {"script", "style"} and self._skip: self._skip -= 1
        if tag.lower() in {"p", "div", "li", "h1", "h2", "h3", "h4", "tr"}: self.parts.append("\n")
    def handle_data(self, data):
        if not self._skip: self.parts.append(data)
    def text(self):
        raw="".join(self.parts)
        lines=[re.sub(r"\s+", " ", line).strip() for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def sha256(path):
    h=hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""):h.update(chunk)
    return h.hexdigest()


def _safe_name(name):return re.sub(r"[^A-Za-z0-9._-]+","_",name)[:120] or "attachment"


def import_attachment(source,managed_root,task_id,allowed_roots=None):
    src=Path(source).expanduser().resolve()
    roots=[Path(r).expanduser().resolve() for r in (allowed_roots or [])]
    if roots and not any(src==r or r in src.parents for r in roots):
        raise PermissionError(f"attachment path is outside allowed import roots: {src}")
    if not src.exists() or not src.is_file():raise FileNotFoundError(str(src))
    digest=sha256(src);target_dir=Path(managed_root).resolve()/task_id;target_dir.mkdir(parents=True,exist_ok=True);target=target_dir/f"{digest[:16]}_{_safe_name(src.name)}"
    if not target.exists():shutil.copy2(src,target)
    return read_attachment(target)|{"original_name":src.name,"path":str(target)}


def _docx_text(p: Path) -> str:
    try:
        with zipfile.ZipFile(p) as z: xml=z.read("word/document.xml")
        root=ET.fromstring(xml)
        paras=[]
        for para in root.iter():
            if para.tag.endswith('}p'):
                text="".join(t.text or "" for t in para.iter() if t.tag.endswith('}t')).strip()
                if text: paras.append(text)
        return "\n".join(paras)
    except Exception as exc:
        raise ValueError(f"invalid DOCX: {p.name}") from exc


def read_attachment(path,max_chars=200000):
    p=Path(path).expanduser().resolve()
    if not p.exists() or not p.is_file():raise FileNotFoundError(str(p))
    data=p.read_bytes();digest=hashlib.sha256(data).hexdigest();suffix=p.suffix.lower()
    if suffix==".docx":
        text=_docx_text(p)
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    elif suffix in HTML_EXTENSIONS:
        parser=_HTMLText();parser.feed(data.decode("utf-8",errors="replace"));text=parser.text();media_type="text/html"
    elif suffix==".pdf":
        raise ValueError("PDF ingestion is not supported by this runtime")
    elif suffix in TEXT_EXTENSIONS or (mimetypes.guess_type(p.name)[0] or "").startswith("text/"):
        if b"\x00" in data[:8192]: raise ValueError(f"binary file is not supported as text: {p.name}")
        text=data.decode("utf-8",errors="replace");media_type=mimetypes.guess_type(p.name)[0] or "text/plain"
    else:
        raise ValueError(f"unsupported attachment type: {p.suffix or 'no extension'}")
    truncated=len(text)>max_chars
    return {"path":str(p),"name":p.name,"sha256":digest,"text":text[:max_chars],"truncated":"true" if truncated else "false","media_type":media_type,"size_bytes":len(data)}


# ---------- hash-pinned evidence ingest ----------
# A caller may hand Core a data file from an explicit path outside the import
# roots only by pinning its exact bytes (sha256). The bytes that were hashed are
# the bytes stored under Core's state/managed_files custody. Evidence is data:
# it is never executed, and it grants no action, approval or warrant authority.
EVIDENCE_EXTENSIONS = frozenset({".json", ".jsonl", ".txt", ".md"})
MAX_EVIDENCE_BYTES = 16 * 1024 * 1024
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


class EvidenceCustodyError(ValueError):
    """Evidence was refused: unpinned, mismatched, unsafe path, type or size."""


def read_pinned_evidence(source, expected_sha256):
    expected = str(expected_sha256 or "").strip().lower()
    if not _SHA256_HEX.match(expected):
        raise EvidenceCustodyError("evidence requires an exact lowercase sha256 pin")
    path = Path(source)
    if not path.is_absolute():
        raise EvidenceCustodyError("evidence path must be absolute")
    if path.suffix.lower() not in EVIDENCE_EXTENSIONS:
        raise EvidenceCustodyError(f"evidence type not admitted: {path.suffix or 'no extension'}")
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise EvidenceCustodyError("evidence path is not readable") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise EvidenceCustodyError("evidence must be a regular file, not a symlink")
    if st.st_size > MAX_EVIDENCE_BYTES:
        raise EvidenceCustodyError("evidence exceeds the size limit")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise EvidenceCustodyError("evidence path could not be opened safely") from exc
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(MAX_EVIDENCE_BYTES + 1)
    if len(data) > MAX_EVIDENCE_BYTES:
        raise EvidenceCustodyError("evidence exceeds the size limit")
    if b"\x00" in data[:8192]:
        raise EvidenceCustodyError("binary evidence is not admitted")
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise EvidenceCustodyError("evidence sha256 does not match its pin")
    return {"data": data, "name": path.name, "sha256": actual}


def store_pinned_evidence(evidence, managed_root, task_id):
    data = evidence["data"]
    digest = evidence["sha256"]
    target_dir = Path(managed_root).resolve() / task_id
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{digest[:16]}_{_safe_name(evidence['name'])}"
    try:
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except FileExistsError:
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise EvidenceCustodyError("managed evidence path already holds different bytes")
    else:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    item = read_attachment(target)
    if item["sha256"] != digest:
        raise EvidenceCustodyError("stored evidence does not match its pin")
    return item | {"original_name": evidence["name"], "path": str(target), "custody": "sha256-pinned-explicit-path"}
