"""Детерминированная проверка контейнера EPUB; не снимает защиту."""
from __future__ import annotations

import posixpath
import zipfile
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree as ET

from wikicore.base.errors import OpError

DRM_MARKERS = ("META-INF/rights.xml", "META-INF/license.lcpl", "META-INF/sinf.xml")
MAX_XML_BYTES = 8 * 1024 * 1024
MAX_UNPACKED_BYTES = 512 * 1024 * 1024
MAX_MEMBERS = 20000
FONT_TYPES = {"application/vnd.ms-opentype", "application/font-sfnt", "application/font-woff",
              "application/x-font-ttf", "application/x-font-opentype", "font/otf", "font/ttf",
              "font/woff", "font/woff2"}
FONT_ALGORITHMS = {"http://www.idpf.org/2008/embedding",
                   "http://ns.adobe.com/pdf/enc#RC"}


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def member_path(base, href):
    url = urlsplit(href)
    if url.scheme or url.netloc:
        raise OpError("path_forbidden", "внешний путь внутри EPUB", href)
    path = unquote(url.path)
    if "\\" in path or path.startswith("/") or "\x00" in path:
        raise OpError("path_forbidden", "небезопасный путь внутри EPUB", href)
    result = posixpath.normpath(posixpath.join(base, path))
    if result == ".." or result.startswith("../") or ":" in result:
        raise OpError("path_forbidden", "небезопасный путь внутри EPUB", href)
    return result


def read_xml(archive, name):
    info = archive.getinfo(name)
    if info.file_size > MAX_XML_BYTES:
        raise OpError("limit_exceeded", "XML EPUB превышает предел", name)
    data = archive.read(name)
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise OpError("unsupported_format", "DTD и сущности в служебном XML EPUB запрещены", name)
    return ET.fromstring(data)


def inspect_epub(path):
    """Возвращает структуру и причину нечитаемости, без извлечения ZIP на диск."""
    try:
        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            if len(names) > MAX_MEMBERS or sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
                raise OpError("limit_exceeded", "EPUB превышает предел распакованного контейнера")
            if len(names) != len(set(names)):
                raise OpError("unsupported_format", "повторяющиеся имена в EPUB")
            for info in infos:
                member_path("", info.filename)
                if info.flag_bits & 1:
                    return {"status": "unreadable", "reason": "шифрование ZIP-контейнера"}
            for marker in DRM_MARKERS:
                if marker in names:
                    return {"status": "unreadable", "reason": f"обнаружен {marker}"}
            container = read_xml(archive, "META-INF/container.xml")
            roots = [n.attrib["full-path"] for n in container.iter()
                     if local_name(n.tag) == "rootfile" and n.attrib.get("full-path")]
            if not roots:
                raise OpError("unsupported_format", "EPUB не содержит rootfile")
            opf_path = member_path("", roots[0])
            opf = read_xml(archive, opf_path)
            base = posixpath.dirname(opf_path)
            manifest = {}
            for node in opf.iter():
                if local_name(node.tag) == "item" and "id" in node.attrib:
                    manifest[node.attrib["id"]] = {
                        "path": member_path(base, node.attrib["href"]),
                        "media_type": node.attrib.get("media-type", ""),
                        "properties": node.attrib.get("properties", "").split()}
            media_types = {v["path"]: v["media_type"] for v in manifest.values()}
            encrypted_fonts = []
            if "META-INF/encryption.xml" in names:
                tree = read_xml(archive, "META-INF/encryption.xml")
                for node in tree.iter():
                    if local_name(node.tag) != "EncryptedData":
                        continue
                    algorithms = [n.attrib.get("Algorithm", "") for n in node.iter()
                                  if local_name(n.tag) == "EncryptionMethod"]
                    refs = [n.attrib.get("URI", "") for n in node.iter()
                            if local_name(n.tag) == "CipherReference"]
                    if not refs:
                        return {"status": "unreadable", "reason": "шифрование без пути ресурса"}
                    for ref in refs:
                        target = member_path("", ref)
                        if media_types.get(target) in FONT_TYPES and algorithms and all(
                                a in FONT_ALGORITHMS for a in algorithms):
                            encrypted_fonts.append(target)
                        else:
                            return {"status": "unreadable",
                                    "reason": f"шифрование контентного или неизвестного ресурса: {target}"}
            spine = [n.attrib.get("idref") for n in opf.iter()
                     if local_name(n.tag) == "itemref"]
            chapters = [manifest[i] for i in spine if i in manifest]
            if not chapters:
                raise OpError("unsupported_format", "EPUB без читаемой структуры spine")
            def values(tag):
                return ["".join(n.itertext()).strip() for n in opf.iter()
                        if local_name(n.tag) == tag]
            return {"status": "readable", "opf_path": opf_path, "manifest": manifest,
                    "chapters": chapters, "title": values("title"),
                    "authors": values("creator"), "encrypted_fonts": encrypted_fonts}
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:
        raise OpError("unsupported_format", f"повреждённый EPUB: {type(exc).__name__}") from exc
