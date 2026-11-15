import logging
import os
import os.path
import posixpath
import re
import zipfile
from typing import List, Dict
from typing import Union, TypeVar
from urllib.parse import unquote, urldefrag

import lxml.etree
import lxml.html
from lxml.html import HtmlElement
from mutagen.easyid3 import EasyID3
from rapidfuzz import fuzz

from .general import diff_text_file
from .utils import _match_value_to_rule

logger = logging.getLogger("desktopenv.metric.others")


def process_epub(filename: str) -> List[str]:
    file_list: List[str] = []

    base_dir: str = filename + ".dir"
    os.makedirs(base_dir, exist_ok=True)

    try:
        with zipfile.ZipFile(filename, "r") as z_f:
            # Get list of all files in the zip archive
            zip_file_list = z_f.namelist()

            # Process toc.ncx if it exists
            if "toc.ncx" in zip_file_list:
                with (
                    z_f.open("toc.ncx") as in_f,
                    open(os.path.join(base_dir, "toc.ncx"), "w") as out_f,
                ):
                    contents: str = in_f.read().decode()
                    contents = contents.splitlines()
                    for l in contents:
                        if "navPoint" not in l:
                            out_f.write(l + "\n")
                file_list.append(os.path.join(base_dir, "toc.ncx"))
            else:
                logger.debug("toc.ncx not found in epub file: %s", filename)

            # Process content.opf if it exists
            if "content.opf" in zip_file_list:
                with (
                    z_f.open("content.opf") as in_f,
                    open(os.path.join(base_dir, "content.opf"), "w") as out_f,
                ):
                    contents: str = in_f.read().decode()
                    contents = contents.splitlines()
                    for l in contents:
                        if "dc:identifier" not in l:
                            out_f.write(l + "\n")
                file_list.append(os.path.join(base_dir, "content.opf"))
            else:
                logger.debug("content.opf not found in epub file: %s", filename)
            for f_n in z_f.namelist():
                if f_n.endswith(".html"):
                    with (
                        z_f.open(f_n) as in_f,
                        open(os.path.join(base_dir, f_n), "w") as out_f,
                    ):
                        html: HtmlElement = lxml.html.fromstring(
                            "".join(
                                filter(
                                    lambda ch: ch != "\n" and ch != "\r",
                                    in_f.read().decode(),
                                )
                            ).encode()
                        )
                        out_f.write(
                            lxml.html.tostring(
                                html, pretty_print=True, encoding="unicode"
                            )
                        )
                    file_list.append(os.path.join(base_dir, f_n))
        logger.debug("%s: %s", filename, file_list)
        return list(sorted(file_list))
    except zipfile.BadZipFile:
        return []


def compare_epub(result: str, expected: str):
    """Returns 1.0 if EPUBs match; (0.0, details) when result is None or score is 0."""
    if result is None:
        return (0.0, "No result EPUB path provided.")
    result_files: List[str] = process_epub(result)
    expected_files: List[str] = process_epub(expected)
    metric: float = 0.0
    for f1, f2 in zip(result_files, expected_files):
        current_metric: float = diff_text_file(f1, f2)
        logger.debug("%s vs %s: %f", f1, f2, current_metric)
        metric += current_metric
    if len(result_files) > 0:
        metric /= len(result_files)
    if metric >= 1.0:
        return 1.0
    if metric == 0.0:
        return (0.0, "EPUB content did not match expected (0% similarity).")
    return metric


V = TypeVar("Value")


def check_mp3_meta(result: str, meta: Dict[str, Dict[str, Union[str, V]]]):
    """Returns 1.0 if all metadata rules match; (0.0, details) on failure."""
    if result is None:
        return (0.0, "No result file path provided.")
    id3_dict = EasyID3(result)
    for k, r in meta.items():
        value = id3_dict.get(k, "")
        if isinstance(value, list):
            value = ",".join(value)
        logger.debug("%s.%s: %s", result, k, value)
        if not _match_value_to_rule(value, r):
            return (
                0.0,
                f"MP3 metadata mismatch for key {k}: got {value!r}, expected to match rule {r}.",
            )
    return 1.0


_EPUB_WHITESPACE = re.compile(r"\s+")


def _normalize_epub_text(value: str) -> str:
    return _EPUB_WHITESPACE.sub(" ", value or "").strip().casefold()


def _normalize_epub_key(value: str) -> str:
    return re.sub(r"[^0-9a-z]+", "", (value or "").casefold())


def _parse_epub_semantics(path: str):
    """Parse EPUB metadata, spine text, and TOC without extracting files."""
    if not path:
        return None
    try:
        archive = zipfile.ZipFile(path, "r")
    except (OSError, zipfile.BadZipFile):
        return None

    xml_parser = lxml.etree.XMLParser(resolve_entities=False, no_network=True)
    with archive:
        archive_names = set(archive.namelist())

        def read(name):
            try:
                return archive.read(name)
            except (KeyError, OSError, RuntimeError, ValueError, zipfile.BadZipFile):
                return None

        opf_name = None
        container_xml = read("META-INF/container.xml")
        if container_xml:
            try:
                container = lxml.etree.fromstring(container_xml, parser=xml_parser)
                rootfiles = container.xpath("//*[local-name()='rootfile']/@full-path")
                if rootfiles:
                    opf_name = unquote(urldefrag(rootfiles[0]).url)
            except (lxml.etree.XMLSyntaxError, ValueError):
                pass
        if not opf_name or opf_name not in archive_names:
            candidates = sorted(
                name for name in archive_names if name.casefold().endswith(".opf")
            )
            opf_name = candidates[0] if candidates else None
        if not opf_name:
            return None

        opf_xml = read(opf_name)
        if opf_xml is None:
            return None
        try:
            opf = lxml.etree.fromstring(opf_xml, parser=xml_parser)
        except lxml.etree.XMLSyntaxError:
            return None
        opf_dir = posixpath.dirname(opf_name)

        def resolve(href):
            clean_href = unquote(urldefrag(str(href or "")).url)
            resolved = posixpath.normpath(posixpath.join(opf_dir, clean_href))
            return resolved.lstrip("/")

        titles = opf.xpath(
            "//*[local-name()='metadata']/*[local-name()='title']/text()"
        )
        title = titles[0].strip() if titles else ""

        manifest = {}
        for item in opf.xpath("//*[local-name()='manifest']/*[local-name()='item']"):
            item_id = item.get("id", "")
            if not item_id:
                continue
            manifest[item_id] = {
                "href": item.get("href", ""),
                "media_type": item.get("media-type", ""),
                "properties": set((item.get("properties", "") or "").split()),
            }

        spine_hrefs = []
        for itemref in opf.xpath("//*[local-name()='spine']/*[local-name()='itemref']"):
            item = manifest.get(itemref.get("idref", ""))
            if item and "nav" not in item["properties"]:
                spine_hrefs.append(resolve(item["href"]))

        def document_text(name):
            raw = read(name)
            if not raw:
                return ""
            try:
                root = lxml.html.fromstring(raw)
                for hidden in root.xpath(
                    "//*[local-name()='script' or local-name()='style']"
                ):
                    hidden.drop_tree()
                return _normalize_epub_text(root.text_content())
            except (ValueError, lxml.etree.ParserError):
                return ""

        documents = [
            {"href": href, "text": document_text(href)} for href in spine_hrefs
        ]

        toc = []
        ncx_names = [
            resolve(item["href"])
            for item in manifest.values()
            if item["media_type"] == "application/x-dtbncx+xml"
        ]
        ncx_names.extend(
            name
            for name in sorted(archive_names)
            if name.casefold().endswith(".ncx") and name not in ncx_names
        )
        for ncx_name in ncx_names:
            ncx_xml = read(ncx_name)
            if not ncx_xml:
                continue
            try:
                ncx = lxml.etree.fromstring(ncx_xml, parser=xml_parser)
                toc = [
                    _normalize_epub_text(text)
                    for text in ncx.xpath(
                        "//*[local-name()='navPoint']//*[local-name()='text']/text()"
                    )
                    if _normalize_epub_text(text)
                ]
            except lxml.etree.XMLSyntaxError:
                pass
            if toc:
                break

        if not toc:
            nav_items = [
                item for item in manifest.values() if "nav" in item["properties"]
            ]
            for nav_item in nav_items:
                nav_xml = read(resolve(nav_item["href"]))
                if not nav_xml:
                    continue
                try:
                    nav = lxml.html.fromstring(nav_xml)
                    anchors = nav.xpath(
                        "//*[local-name()='nav' and "
                        "(@*[local-name()='type']='toc' or @role='doc-toc')]"
                        "//*[local-name()='a']"
                    )
                    toc = [
                        _normalize_epub_text(anchor.text_content())
                        for anchor in anchors
                        if _normalize_epub_text(anchor.text_content())
                    ]
                except (ValueError, lxml.etree.ParserError):
                    pass
                if toc:
                    break

    return {"title": title, "documents": documents, "toc": toc}


def compare_epub_semantic(result: str, expected: str, **options) -> float:
    """Compare EPUB semantics while tolerating internal layout differences."""
    if not result or not expected:
        return 0.0
    actual = _parse_epub_semantics(result)
    gold = _parse_epub_semantics(expected)
    if gold is None:
        logger.error("compare_epub_semantic: gold EPUB is unparseable: %s", expected)
        return 0.0
    if actual is None:
        logger.info("compare_epub_semantic: result EPUB is unparseable: %s", result)
        return 0.0

    gold_chapters = [
        document["text"]
        for document in gold["documents"]
        if len(document["text"]) >= 50
    ]
    result_documents = [
        document["text"] for document in actual["documents"] if document["text"]
    ]
    if not gold_chapters:
        logger.error("compare_epub_semantic: gold has no substantial spine text")
        return 0.0

    structure_score = float(bool(result_documents))
    if gold["title"]:
        if actual["title"]:
            actual_title = _normalize_epub_key(actual["title"])
            gold_title = _normalize_epub_key(gold["title"])
            title_score = fuzz.ratio(actual_title, gold_title) / 100.0
        else:
            title_score = float(bool(options.get("allow_missing_title", False)))
    else:
        title_score = 1.0

    used_result_indexes = set()
    body_similarities = []
    matched_indexes = []
    for gold_chapter in gold_chapters:
        best_index = -1
        best_similarity = 0.0
        for index, result_document in enumerate(result_documents):
            if index in used_result_indexes:
                continue
            similarity = fuzz.ratio(gold_chapter, result_document) / 100.0
            if similarity > best_similarity:
                best_index = index
                best_similarity = similarity
        body_similarities.append(best_similarity)
        if best_index >= 0:
            used_result_indexes.add(best_index)
            matched_indexes.append(best_index)

    body_score = sum(body_similarities) / len(body_similarities)
    order_score = float(
        len(matched_indexes) == len(gold_chapters)
        and matched_indexes == sorted(matched_indexes)
    )
    gates_pass = (
        all(similarity >= 0.5 for similarity in body_similarities) and body_score >= 0.6
    )

    if not gates_pass:
        gold_concat = " ".join(gold_chapters)
        result_concat = " ".join(result_documents)
        concat_similarity = fuzz.ratio(gold_concat, result_concat) / 100.0
        if concat_similarity >= 0.95:
            body_score = concat_similarity
            order_score = 1.0
            gates_pass = True

    if gold["toc"]:
        toc_score = (
            fuzz.ratio(" | ".join(actual["toc"]), " | ".join(gold["toc"])) / 100.0
        )
    else:
        toc_score = 1.0

    score = (
        0.05 * structure_score
        + 0.10 * title_score
        + 0.20 * order_score
        + 0.60 * body_score
        + 0.05 * toc_score
    )
    score = max(0.0, min(1.0, score))
    logger.info(
        "compare_epub_semantic %s: structure=%.2f title=%.2f order=%.2f "
        "body=%.3f toc=%.2f score=%.3f gates_pass=%s",
        result,
        structure_score,
        title_score,
        order_score,
        body_score,
        toc_score,
        score,
        gates_pass,
    )
    if options.get("raw_score", False):
        return score
    if not gates_pass:
        return 0.0
    try:
        pass_threshold = float(options.get("pass_threshold", 0.85))
    except (TypeError, ValueError):
        return 0.0
    if not 0.0 <= pass_threshold <= 1.0:
        return 0.0
    return float(score >= pass_threshold)
