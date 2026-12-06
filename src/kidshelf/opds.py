"""OPDS 1.2 (Atom) feed building, shaped for KOReader's catalog browser.

KOReader specifics (plugins/opds.koplugin/opdsbrowser.lua, 2026):
  - rel="http://opds-spec.org/acquisition/borrow" shows a *disabled* Borrow
    button, so borrowing uses a plain acquisition link that serves an .acsm.
  - The download button's file type comes from the href suffix (".acsm"),
    which acsm.koplugin registers; `title` is the button text.
  - Entries with an atom+xml subsection link open as a sub-feed. We use those
    for confirm steps (hold, return) because every click is a GET.
  - Feeds are only cached when ETag/Last-Modified are sent, and we send neither.
"""

from __future__ import annotations

import html
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

ATOM = "http://www.w3.org/2005/Atom"
OPDS = "http://opds-spec.org/2010/catalog"
DC = "http://purl.org/dc/terms/"
ET.register_namespace("", ATOM)
ET.register_namespace("opds", OPDS)
ET.register_namespace("dc", DC)

NAV_TYPE = "application/atom+xml;profile=opds-catalog;kind=navigation"
ACQ_TYPE = "application/atom+xml;profile=opds-catalog;kind=acquisition"
ACSM_TYPE = "application/vnd.adobe.adept+xml"
ACQUISITION = "http://opds-spec.org/acquisition"
THUMBNAIL = "http://opds-spec.org/image/thumbnail"
IMAGE = "http://opds-spec.org/image"


def plain(text: str, limit: int = 600) -> str:
    """Strip OverDrive's HTML descriptions down to readable text."""
    text = re.sub(r"<br\s*/?>|</p>", "\n", text or "", flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"[ \t]+", " ", text).strip()
    return text if len(text) <= limit else text[: limit - 1].rsplit(" ", 1)[0] + "…"


@dataclass
class Link:
    href: str
    rel: str
    type: str
    title: str | None = None


@dataclass
class Entry:
    id: str
    title: str
    content: str = ""
    author: str | None = None
    links: list[Link] = field(default_factory=list)

    def nav(self, href: str) -> "Entry":
        self.links.append(Link(href, "subsection", NAV_TYPE))
        return self

    def acsm(self, href: str, button: str) -> "Entry":
        self.links.append(Link(href, ACQUISITION, ACSM_TYPE, button))
        return self

    def cover(self, url: str | None) -> "Entry":
        if url:
            self.links.append(Link(url, THUMBNAIL, "image/jpeg"))
            self.links.append(Link(url, IMAGE, "image/jpeg"))
        return self


@dataclass
class Feed:
    id: str
    title: str
    self_href: str
    kind: str = "navigation"  # or "acquisition"
    entries: list[Entry] = field(default_factory=list)
    next_href: str | None = None
    start_href: str = "/opds"
    search_href: str | None = "/opds/opensearch.xml"

    def add(self, entry: Entry) -> Entry:
        self.entries.append(entry)
        return entry

    def render(self) -> bytes:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ftype = NAV_TYPE if self.kind == "navigation" else ACQ_TYPE
        feed = ET.Element(f"{{{ATOM}}}feed")
        ET.SubElement(feed, f"{{{ATOM}}}id").text = self.id
        ET.SubElement(feed, f"{{{ATOM}}}title").text = self.title
        ET.SubElement(feed, f"{{{ATOM}}}updated").text = now
        author = ET.SubElement(feed, f"{{{ATOM}}}author")
        ET.SubElement(author, f"{{{ATOM}}}name").text = "kidshelf"
        links = [Link(self.self_href, "self", ftype), Link(self.start_href, "start", NAV_TYPE)]
        if self.search_href:
            links.append(Link(self.search_href, "search", "application/opensearchdescription+xml"))
        if self.next_href:
            links.append(Link(self.next_href, "next", ftype))
        for ln in links:
            _link(feed, ln)
        for e in self.entries:
            el = ET.SubElement(feed, f"{{{ATOM}}}entry")
            ET.SubElement(el, f"{{{ATOM}}}id").text = e.id
            ET.SubElement(el, f"{{{ATOM}}}title").text = e.title
            ET.SubElement(el, f"{{{ATOM}}}updated").text = now
            if e.author:
                a = ET.SubElement(el, f"{{{ATOM}}}author")
                ET.SubElement(a, f"{{{ATOM}}}name").text = e.author
            if e.content:
                c = ET.SubElement(el, f"{{{ATOM}}}content", type="text")
                c.text = e.content
            for ln in e.links:
                _link(el, ln)
        return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(feed, encoding="utf-8")


def _link(parent: ET.Element, ln: Link) -> None:
    attrs = {"rel": ln.rel, "href": ln.href, "type": ln.type}
    if ln.title:
        attrs["title"] = ln.title
    ET.SubElement(parent, f"{{{ATOM}}}link", attrs)


def message_feed(self_href: str, title: str, message: str, back: list[tuple[str, str]]) -> Feed:
    """A feed that just says something, with a few places to go next."""
    feed = Feed(f"urn:kidshelf:msg:{uuid.uuid4()}", title, self_href)
    feed.add(Entry(f"urn:kidshelf:msg:{uuid.uuid4()}:text", message))
    for label, href in back:
        feed.add(Entry(f"urn:kidshelf:nav:{href}", label).nav(href))
    return feed


OPENSEARCH = """<?xml version="1.0" encoding="UTF-8"?>
<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">
  <ShortName>kidshelf</ShortName>
  <Description>Search the library</Description>
  <InputEncoding>UTF-8</InputEncoding>
  <OutputEncoding>UTF-8</OutputEncoding>
  <Url type="application/atom+xml;profile=opds-catalog;kind=acquisition"
       template="/opds/search?q={searchTerms}"/>
</OpenSearchDescription>
"""
