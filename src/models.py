"""SQLModel tables for webscope's single SQLite file (SQLModel used purely as an ORM).

Things worth knowing about SQLModel before editing this file:

  * `table=True` models do NOT validate on construction (a pydantic/SQLModel
    limitation). So every table model has `normalize()`, which checks AND cleans
    the instance in place, and a `before_flush` hook (bottom of this file) calls it
    for everything added/modified through a Session. The bulk paths in ops.py call
    it explicitly. DB-level CHECK/UNIQUE constraints are the last line of defence.
  * Type checkers see `Website.name` as `str`, so `Website.name == x` is flagged.
    Wrap columns in `col()` inside queries: `select(Website).where(col(Website.name) == x)`.
  * `id` is `int | None` (None until flushed). Use the `.pk` property where an int is needed.
  * JSON columns are plain TEXT-backed `sqlalchemy.JSON`. Assign a NEW list/dict instead of
    mutating in place (`site.subdomains = [*site.subdomains, h]`), otherwise the change is
    not detected.
  * No `from __future__ import annotations` here on purpose: SQLModel resolves
    annotations at class-creation time.

Deviations from the first SQL sketch (all deliberate, easy to revert):
  * pages.html (TEXT) -> pages.html_path. katana already stores every response on
    disk; duplicating bodies into sqlite would make the db huge at hundreds-of-sites
    scale. The path is relative to the website's crawl dir.
  * pages.raw_url is unique per website, not globally.
  * links: one row per *extracted struct* with a single `role` column instead of a JSON
    `roles` list. Role filters become indexed WHERE clauses (nav tree = role IN
    NAVIGATION_ROLES). The same <a> can appear once per role, so use
    COUNT(DISTINCT source_page_id) for degree metrics.
  * links gained target_host, is_internal, hreflang; the `class` column is `css_class`.
  * ON DELETE CASCADE everywhere: deleting a website is one DELETE.
"""

import datetime as dt
import enum
import json
import re
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy import JSON, CheckConstraint, Column, Engine, Index, UniqueConstraint, event
from sqlalchemy import URL as SAURL
from sqlalchemy.orm import declared_attr
from sqlmodel import Field, Session, SQLModel, create_engine

from . import katana, urls
from .errors import InvalidURL, ValidationError, WebscopeError

SCHEMA_VERSION = 1

PRAGMAS = {
    "journal_mode": "WAL",
    "foreign_keys": "ON",  # sqlite ignores ON DELETE CASCADE without this
    "synchronous": "NORMAL",
    "busy_timeout": "5000",
    "cache_size": "-64000",  # 64 MB
    "temp_store": "MEMORY",
}


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp. Recent SQLModel versions reject naive datetimes; they are
    stored as UTC in sqlite and come back aware."""
    return datetime.now(dt.timezone.utc).replace(microsecond=0)


# --------------------------------------------------------------------------- enums


class LinkRole(enum.StrEnum):
    """One value per raw struct emitted by the html extractor."""

    LINK = "link"
    AREA_LINK = "area_link"
    NEXT_PREVIOUS_LINK = "next_previous_link"
    CURRENT_PAGE_LINK = "current_page_link"
    BREADCRUMB_LINK = "breadcrumb_link"
    SIDEBAR_LINK = "sidebar_link"
    TOC_LINK = "toc_link"
    MENU_LINK = "menu_link"
    TREE_LINK = "tree_link"
    PAGINATION_LINK = "pagination_link"
    CANONICAL = "canonical"
    ALTERNATE_PAGE = "alternate_page"
    NEXT_PAGE = "next_page"
    PREVIOUS_PAGE = "previous_page"
    DATA_HREF_LINK = "data_href_link"
    DATA_URL_LINK = "data_url_link"
    DATA_LINK_LINK = "data_link_link"


# structure 6: navigation tree
NAVIGATION_ROLES = frozenset(
    {
        LinkRole.BREADCRUMB_LINK,
        LinkRole.SIDEBAR_LINK,
        LinkRole.TOC_LINK,
        LinkRole.MENU_LINK,
        LinkRole.TREE_LINK,
        LinkRole.PAGINATION_LINK,
        LinkRole.NEXT_PREVIOUS_LINK,
        LinkRole.CURRENT_PAGE_LINK,
    }
)
# structure 7: page relationship index
RELATION_ROLES = frozenset(
    {
        LinkRole.CANONICAL,
        LinkRole.ALTERNATE_PAGE,
        LinkRole.NEXT_PAGE,
        LinkRole.PREVIOUS_PAGE,
        LinkRole.NEXT_PREVIOUS_LINK,
    }
)


class ResourceClass(enum.StrEnum):
    IMAGE = "image"
    SCRIPT = "script"
    STYLE = "style"
    FONT = "font"
    DOCUMENT = "document"
    ARCHIVE = "archive"
    AUDIO = "audio"
    VIDEO = "video"
    DATA = "data"
    OTHER = "other"


_EXTENSION_CLASSES: dict[ResourceClass, str] = {
    ResourceClass.IMAGE: "png jpg jpeg gif svg webp ico avif bmp tiff",
    ResourceClass.SCRIPT: "js mjs cjs",
    ResourceClass.STYLE: "css scss less",
    ResourceClass.FONT: "woff woff2 ttf otf eot",
    ResourceClass.DOCUMENT: "pdf doc docx ppt pptx xls xlsx odt ods odp epub rtf",
    ResourceClass.ARCHIVE: "zip tar gz tgz bz2 xz 7z rar whl jar deb rpm dmg exe msi apk",
    ResourceClass.AUDIO: "mp3 wav ogg flac m4a",
    ResourceClass.VIDEO: "mp4 webm mov mkv avi",
    ResourceClass.DATA: "json jsonl ndjson xml csv tsv yaml yml map wasm",
}
EXTENSION_TO_CLASS: dict[str, ResourceClass] = {
    ext: cls for cls, exts in _EXTENSION_CLASSES.items() for ext in exts.split()
}


def classify_extension(extension: str | None) -> ResourceClass | None:
    """None means 'looks like a page' (html/htm/php/no extension/unknown)."""
    return EXTENSION_TO_CLASS.get((extension or "").lower().lstrip("."))


# --------------------------------------------------------------------------- helpers

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,62}$")


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValidationError(message)


def clean_text(value: Any, limit: int = 1000) -> str | None:
    """Collapse whitespace, join list values (BeautifulSoup gives lists for class/rel)."""
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        value = " ".join(str(v) for v in value)
    text = " ".join(str(value).split())
    return text[:limit] or None


def clean_hosts(values: Any) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        raise ValidationError("subdomains must be a list of hostnames, not a string")
    try:
        return sorted({urls.clean_host(v) for v in values})
    except InvalidURL as exc:
        raise ValidationError(str(exc)) from exc


# --------------------------------------------------------------------------- models


class Base(SQLModel):
    """Common base (not a table). Subclasses override normalize()."""

    @declared_attr.directive
    @classmethod
    def __tablename__(cls) -> str:  # pyright: ignore[reportIncompatibleVariableOverride]
        """Website -> websites, ResourceSource -> resource_sources."""
        return re.sub(r"(?<!^)(?=[A-Z])", "_", cls.__name__).lower() + "s"

    def normalize(self) -> None:
        """Check + clean in place; raise ValidationError on bad data."""


class Website(Base, table=True):
    """One crawled website. `name` doubles as the crawl directory name."""

    __table_args__ = (
        CheckConstraint("json_valid(subdomains)", name="ck_websites_subdomains_json"),
        CheckConstraint("json_valid(katana_args)", name="ck_websites_katana_args_json"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)

    name: str = Field(unique=True)
    root_url: str = Field(unique=True)
    # Extra FULL hostnames (e.g. "api.example.com") that count as internal besides
    # root_url's host. Only feeds links.is_internal; it does not change what katana crawls.
    subdomains: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    crawled: bool = False
    crawled_at: datetime | None = None
    # dict[flag, True | "value" | False]; see katana.py
    katana_args: dict[str, bool | str] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))

    @property
    def pk(self) -> int:
        assert self.id is not None, "website has not been flushed yet"
        return self.id

    @property
    def host(self) -> str:
        return urls.url_host(self.root_url)

    @property
    def hosts(self) -> frozenset[str]:
        """Hosts considered internal: root host, its www./non-www. twin, listed subdomains."""
        host = self.host
        twin = host.removeprefix("www.") if host.startswith("www.") else f"www.{host}"
        return frozenset({host, twin, *self.subdomains})

    def crawl_dir(self, crawls_dir: Path) -> Path:
        return Path(crawls_dir) / self.name

    def normalize(self) -> None:
        name = str(self.name or "").strip().lower()
        _require(
            bool(_NAME_RE.match(name)),
            f"invalid website name {self.name!r}: use a-z 0-9 . _ - (max 63, must start alphanumeric); "
            "it is used as a directory name",
        )
        self.name = name
        try:
            self.root_url = urls.clean_root_url(self.root_url)
        except InvalidURL as exc:
            raise ValidationError(str(exc)) from exc
        root_host = urls.url_host(self.root_url)
        self.subdomains = [h for h in clean_hosts(self.subdomains) if h != root_host]
        self.katana_args = katana.normalize_args(self.katana_args)
        self.crawled = bool(self.crawled)
        if self.crawled and self.crawled_at is None:
            self.crawled_at = utcnow()
        _require(self.crawled or self.crawled_at is None, "crawled_at is set but crawled is false")


class Page(Base, table=True):
    """One fetched html document."""

    __table_args__ = (
        UniqueConstraint("website_id", "raw_url", name="uq_pages_website_raw_url"),
        Index("ix_pages_website_url", "website_id", "url"),
        CheckConstraint("json_valid(http_response)", name="ck_pages_http_response_json"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)

    website_id: int = Field(foreign_key="websites.id", ondelete="CASCADE")
    url: str  # normalized (see urls.normalize_url)
    raw_url: str  # exactly as katana reported it
    html_path: str | None = None  # relative to the website's crawl dir
    http_response: dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))

    @property
    def pk(self) -> int:
        assert self.id is not None, "page has not been flushed yet"
        return self.id

    def normalize(self) -> None:
        _require(bool(str(self.raw_url or "").strip()), "page raw_url is required")
        self.raw_url = str(self.raw_url).strip()
        try:
            self.url = urls.normalize_url(self.url or self.raw_url)
        except InvalidURL as exc:
            raise ValidationError(str(exc)) from exc
        if self.html_path is not None:
            path = PurePosixPath(str(self.html_path).replace("\\", "/"))
            _require(
                not path.is_absolute() and ".." not in path.parts,
                f"html_path must be relative to the crawl dir: {self.html_path!r}",
            )
            self.html_path = path.as_posix()
        if self.http_response is None:
            self.http_response = {}
        _require(isinstance(self.http_response, dict), "http_response must be a dict")
        try:
            json.dumps(self.http_response)
        except (TypeError, ValueError) as exc:
            raise ValidationError(f"http_response is not JSON-serializable: {exc}") from exc


_ROLE_CHECK = "role IN (%s)" % ", ".join(f"'{r.value}'" for r in LinkRole)
_LINK_TEXT_FIELDS = (
    "href_raw", "text", "rel", "css_class", "eid",
    "aria_label", "aria_current", "alt", "title", "hreflang",
)  # fmt: skip


class Link(Base, table=True):
    """One extracted struct occurrence (link / nav link / canonical / data-href / ...)."""

    __table_args__ = (
        CheckConstraint(_ROLE_CHECK, name="ck_links_role"),
        Index("ix_links_website_role", "website_id", "role"),
        Index("ix_links_website_target_url", "website_id", "target_url"),
        Index("ix_links_website_target_host", "website_id", "target_host"),
    )

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)

    website_id: int = Field(foreign_key="websites.id", ondelete="CASCADE")
    source_page_id: int = Field(foreign_key="pages.id", ondelete="CASCADE", index=True)
    role: str  # a LinkRole value

    target_url: str  # resolved against the source page + normalized
    target_host: str
    is_internal: bool = False  # target_host in website.hosts

    href_raw: str | None = None  # the attribute value as written in the html
    text: str | None = None
    rel: str | None = None
    css_class: str | None = None
    eid: str | None = None  # element id
    aria_label: str | None = None
    aria_current: str | None = None
    alt: str | None = None
    title: str | None = None
    hreflang: str | None = None

    def normalize(self) -> None:
        try:
            self.role = LinkRole(self.role).value
        except ValueError:
            raise ValidationError(f"unknown link role {self.role!r}") from None
        try:
            self.target_url = urls.normalize_url(self.target_url)
        except InvalidURL as exc:
            raise ValidationError(str(exc)) from exc
        self.target_host = urls.url_host(self.target_url)
        for name in _LINK_TEXT_FIELDS:
            setattr(self, name, clean_text(getattr(self, name)))


class Resource(Base, table=True):
    """A non-page file url (asset, download, data file)."""

    __table_args__ = (UniqueConstraint("website_id", "url", name="uq_resources_website_url"),)

    id: int | None = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=utcnow)

    website_id: int = Field(foreign_key="websites.id", ondelete="CASCADE")
    url: str
    extension: str | None = None
    classification: str | None = None  # a ResourceClass value
    http_status: int | None = None
    content_type: str | None = None
    content_length: int | None = None
    last_modified: str | None = None

    @property
    def pk(self) -> int:
        assert self.id is not None, "resource has not been flushed yet"
        return self.id

    def normalize(self) -> None:
        try:
            self.url = urls.normalize_url(self.url)
        except InvalidURL as exc:
            raise ValidationError(str(exc)) from exc
        ext = (self.extension or urls.url_extension(self.url) or "").lower().lstrip(".")
        self.extension = ext or None
        if self.classification is None:
            guess = classify_extension(self.extension)
            self.classification = guess.value if guess else None
        else:
            try:
                self.classification = ResourceClass(self.classification).value
            except ValueError:
                raise ValidationError(f"unknown resource classification {self.classification!r}") from None
        if self.http_status is not None:
            _require(100 <= self.http_status <= 599, f"http_status out of range: {self.http_status}")
        if self.content_length is not None:
            _require(self.content_length >= 0, "content_length must be >= 0")
        self.content_type = clean_text(self.content_type, 255)
        self.last_modified = clean_text(self.last_modified, 64)


class ResourceSource(Base, table=True):
    """Many-to-many: which pages reference which resources."""


    resource_id: int = Field(foreign_key="resources.id", ondelete="CASCADE", primary_key=True)
    page_id: int = Field(foreign_key="pages.id", ondelete="CASCADE", primary_key=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)


# --------------------------------------------------------------------------- validation hook


@event.listens_for(Session, "before_flush")
def _normalize_before_flush(session: Session, flush_context: Any, instances: Any) -> None:
    """Every row added or modified through a Session is checked + cleaned right before it is written."""
    for obj in (*session.new, *session.dirty):
        if isinstance(obj, Base):
            obj.normalize()


# --------------------------------------------------------------------------- engine


def make_engine(path: Path | str, *, echo: bool = False) -> Engine:
    """SQLite engine with webscope's pragmas applied to every connection."""
    engine = create_engine(SAURL.create("sqlite", database=str(path)), echo=echo)

    @event.listens_for(engine, "connect")
    def _set_pragmas(dbapi_connection: Any, connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        for key, value in PRAGMAS.items():
            cursor.execute(f"PRAGMA {key}={value}")
        cursor.close()

    return engine


def init_db(path: Path | str, *, create: bool = True) -> Engine:
    """Create (or open) the database and return an engine.

    The schema version lives in `PRAGMA user_version`. There are no migrations yet;
    a mismatch raises instead of silently running against an old layout.
    """
    path = Path(path)
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    elif not path.exists():
        raise WebscopeError(f"database not found: {path} (run `webscope init`)")
    engine = make_engine(path)
    with engine.connect() as conn:
        version = conn.exec_driver_sql("PRAGMA user_version").scalar_one()
    if version not in (0, SCHEMA_VERSION):
        engine.dispose()
        raise WebscopeError(f"{path} has schema version {version}, this build expects {SCHEMA_VERSION}")
    if create:
        SQLModel.metadata.create_all(engine)
        if version == 0:
            with engine.connect() as conn:
                conn.exec_driver_sql(f"PRAGMA user_version={SCHEMA_VERSION}")
    return engine