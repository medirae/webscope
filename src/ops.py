"""Write-side wrappers around the models: the functions the CLI / process step should call.

Conventions
  * every function takes the `Session` first; none of them commit. They `flush()` so ids and
    constraint errors surface immediately, and the caller decides the transaction boundary
    (see `session_scope` below: commit on success, roll back on any exception).
  * websites can be referenced by instance, id or name
  * everything is normalized/validated before it touches the db
  * multi-row writes are chunked bulk inserts
  * expected failures raise errors.WebscopeError subclasses
"""

from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, TypeVar

from sqlalchemy import Engine, delete, func, or_, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, select

from . import katana, urls
from .errors import AlreadyExists, InvalidURL, NotFound, ValidationError
from .models import (
    Link,
    LinkRole,
    Page,
    Resource,
    ResourceSource,
    Website,
    classify_extension,
    clean_text,
    utcnow,
)

CHUNK = 500  # rows per bulk insert (stays far below sqlite's variable limit)

# raw extractor struct key -> Link attribute
STRUCT_FIELDS = {
    "url": "href_raw",
    "text": "text",
    "rel": "rel",
    "class": "css_class",
    "id": "eid",
    "aria_label": "aria_label",
    "aria_current": "aria_current",
    "alt": "alt",
    "title": "title",
    "hreflang": "hreflang",
}
_LINK_TEXT_ATTRS = tuple(attr for key, attr in STRUCT_FIELDS.items() if key != "url")

T = TypeVar("T")


def _chunks(items: Sequence[T], size: int) -> Iterator[Sequence[T]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


@contextmanager
def session_scope(engine: Engine) -> Iterator[Session]:
    """`with session_scope(engine) as s:` -> commit on success, rollback on any exception.

    expire_on_commit=False keeps instances readable after the commit (handy for printing).
    """
    with Session(engine, expire_on_commit=False) as session:
        try:
            yield session
            session.commit()
        except BaseException:
            session.rollback()
            raise


# --------------------------------------------------------------------------- websites

WebsiteRef = Website | int | str


def get_website(session: Session, ref: WebsiteRef) -> Website:
    if isinstance(ref, Website):
        return ref
    if isinstance(ref, int):
        site = session.exec(select(Website).where(col(Website.id) == ref)).first()
    else:
        site = session.exec(select(Website).where(col(Website.name) == ref.strip().lower())).first()
    if site is None:
        raise NotFound(f"no such website: {ref!r}")
    return site


def list_websites(session: Session) -> list[Website]:
    return list(session.exec(select(Website).order_by(col(Website.name))))


def add_website(
    session: Session,
    name: str,
    root_url: str,
    *,
    subdomains: Iterable[str] = (),
    katana_args: Mapping[str, Any] | None = None,
) -> Website:
    site = Website(name=name, root_url=root_url, subdomains=list(subdomains), katana_args=katana.normalize_args(katana_args))
    site.normalize()
    clash = session.exec(
        select(Website).where(or_(col(Website.name) == site.name, col(Website.root_url) == site.root_url))
    ).first()
    if clash is not None:
        raise AlreadyExists(f"a website with name {site.name!r} or root url {site.root_url!r} already exists")
    session.add(site)
    try:
        session.flush()
    except IntegrityError as exc:
        raise AlreadyExists(f"cannot add website {site.name!r}: {exc.orig}") from exc
    return site


_UPDATABLE = frozenset({"name", "root_url", "subdomains", "katana_args", "crawled", "crawled_at"})


def update_website(session: Session, ref: WebsiteRef, **changes: Any) -> Website:
    """Update whitelisted fields. Re-derives links.is_internal if the host set changed."""
    unknown = set(changes) - _UPDATABLE
    if unknown:
        raise ValidationError(f"cannot update: {', '.join(sorted(unknown))}")
    site = get_website(session, ref)
    hosts_before = site.hosts
    for key, value in changes.items():
        setattr(site, key, value)
    site.normalize()
    try:
        session.flush()
    except IntegrityError as exc:
        raise AlreadyExists(f"name or root url already used by another website: {exc.orig}") from exc
    if site.hosts != hosts_before:
        refresh_internal_flags(session, site)
    return site


def set_katana_args(
    session: Session, ref: WebsiteRef, args: Mapping[str, Any], *, replace: bool = False
) -> Website:
    """Merge (default) or replace the stored katana flags. A False value removes a flag."""
    site = get_website(session, ref)
    new = katana.normalize_args(args)
    merged = new if replace else katana.merge(site.katana_args, new)
    return update_website(session, site, katana_args=merged)


def mark_crawled(session: Session, ref: WebsiteRef, crawled: bool = True) -> Website:
    return update_website(session, ref, crawled=crawled, crawled_at=utcnow() if crawled else None)


def delete_website(session: Session, ref: WebsiteRef) -> None:
    """Delete the website; pages, links and resources go with it (ON DELETE CASCADE).

    Only touches the db. Removing the crawl directory is the caller's job (do it after commit).
    """
    site = get_website(session, ref)
    session.delete(site)
    session.flush()


def refresh_internal_flags(session: Session, ref: WebsiteRef) -> None:
    """Recompute links.is_internal after the website's host set changed."""
    site = get_website(session, ref)
    session.exec(
        update(Link)
        .where(col(Link.website_id) == site.pk)
        .values(is_internal=col(Link.target_host).in_(sorted(site.hosts)))
    )


# --------------------------------------------------------------------------- pages


def get_page(session: Session, ref: Page | int) -> Page:
    if isinstance(ref, Page):
        return ref
    page = session.get(Page, ref)
    if page is None:
        raise NotFound(f"no such page: {ref!r}")
    return page


def upsert_page(
    session: Session,
    website: WebsiteRef,
    raw_url: str,
    *,
    html_path: str | None = None,
    http_response: Mapping[str, Any] | None = None,
) -> Page:
    """Insert, or update in place when (website, raw_url) already exists (only the provided
    html_path / http_response are overwritten). Page ids stay stable, so links /
    resource_sources referencing the page survive a re-crawl."""
    site = get_website(session, website)
    page = Page(website_id=site.pk, url="", raw_url=raw_url, html_path=html_path, http_response=dict(http_response or {}))
    page.normalize()
    stmt = sqlite_insert(Page).values(
        website_id=site.pk,
        url=page.url,
        raw_url=page.raw_url,
        html_path=page.html_path,
        http_response=page.http_response,
        created_at=utcnow(),
    )
    set_: dict[str, Any] = {"url": stmt.excluded.url}  # on conflict, only overwrite what was provided
    if html_path is not None:
        set_["html_path"] = stmt.excluded.html_path
    if http_response is not None:
        set_["http_response"] = stmt.excluded.http_response
    session.exec(stmt.on_conflict_do_update(index_elements=["website_id", "raw_url"], set_=set_))
    return session.exec(
        select(Page)
        .where(col(Page.website_id) == site.pk, col(Page.raw_url) == page.raw_url)
        .execution_options(populate_existing=True)
    ).one()


def delete_page(session: Session, ref: Page | int) -> None:
    session.delete(get_page(session, ref))
    session.flush()


# --------------------------------------------------------------------------- resources


def get_resource(session: Session, website: WebsiteRef, url: str) -> Resource:
    site = get_website(session, website)
    try:
        normalized = urls.normalize_url(url)
    except InvalidURL as exc:
        raise ValidationError(str(exc)) from exc
    res = session.exec(
        select(Resource).where(col(Resource.website_id) == site.pk, col(Resource.url) == normalized)
    ).first()
    if res is None:
        raise NotFound(f"no such resource: {url!r}")
    return res


def upsert_resource(
    session: Session,
    website: WebsiteRef,
    url: str,
    *,
    extension: str | None = None,
    classification: str | None = None,
    http_status: int | None = None,
    content_type: str | None = None,
    content_length: int | None = None,
    last_modified: str | None = None,
) -> Resource:
    """Insert a resource; on conflict only the metadata that was actually provided is overwritten."""
    site = get_website(session, website)
    res = Resource(
        website_id=site.pk,
        url=url,
        extension=extension,
        classification=classification,
        http_status=http_status,
        content_type=content_type,
        content_length=content_length,
        last_modified=last_modified,
    )
    res.normalize()
    values: dict[str, Any] = {
        "extension": res.extension,
        "classification": res.classification,
        "http_status": res.http_status,
        "content_type": res.content_type,
        "content_length": res.content_length,
        "last_modified": res.last_modified,
    }
    stmt = sqlite_insert(Resource).values(website_id=site.pk, url=res.url, created_at=utcnow(), **values)
    provided = {k: v for k, v in values.items() if v is not None}
    if provided:
        stmt = stmt.on_conflict_do_update(index_elements=["website_id", "url"], set_=provided)
    else:
        stmt = stmt.on_conflict_do_nothing(index_elements=["website_id", "url"])
    session.exec(stmt)
    return session.exec(
        select(Resource)
        .where(col(Resource.website_id) == site.pk, col(Resource.url) == res.url)
        .execution_options(populate_existing=True)
    ).one()


def link_resource_source(session: Session, resource: Resource, page: Page | int) -> None:
    pg = get_page(session, page)
    if resource.website_id != pg.website_id:
        raise ValidationError("resource and page belong to different websites")
    session.exec(
        sqlite_insert(ResourceSource)
        .values(resource_id=resource.pk, page_id=pg.pk, created_at=utcnow())
        .on_conflict_do_nothing()
    )


def delete_resource(session: Session, ref: Resource | int) -> None:
    res = ref if isinstance(ref, Resource) else session.get(Resource, ref)
    if res is None:
        raise NotFound(f"no such resource: {ref!r}")
    session.delete(res)
    session.flush()


# --------------------------------------------------------------------------- ingest


@dataclass
class IngestResult:
    links: int = 0
    skipped: int = 0  # non-http(s), empty or '#' hrefs
    resources: int = 0


def _link_row(
    site: Website, page: Page, role: LinkRole, item: Mapping[str, Any], hosts: frozenset[str]
) -> dict[str, Any] | None:
    unknown = set(item) - set(STRUCT_FIELDS)
    if unknown:
        raise ValidationError(f"{role.value}: unknown struct keys {sorted(unknown)}")
    raw = item.get("url")
    if raw is None or str(raw).strip() in ("", "#"):
        return None
    try:
        target = urls.normalize_url(str(raw), base=page.url)
    except InvalidURL:
        return None  # mailto:, javascript:, tel:, data:, malformed
    host = urls.url_host(target)
    row: dict[str, Any] = {
        "website_id": site.pk,
        "source_page_id": page.pk,
        "role": role.value,
        "target_url": target,
        "target_host": host,
        "is_internal": host in hosts,
        "created_at": utcnow(),
    }
    for attr in _LINK_TEXT_ATTRS:
        row[attr] = None
    for key, attr in STRUCT_FIELDS.items():
        row[attr] = clean_text(item.get(key))
    return row


def ingest_extracted(
    session: Session,
    page: Page | int,
    extracted: Mapping[str, Iterable[Mapping[str, Any]]],
    *,
    replace: bool = True,
    register_resources: bool = True,
) -> IngestResult:
    """Store everything the html extractor produced for ONE page.

    `extracted` maps struct name -> list of raw structs, exactly as your script emits them:

        {"link": [{"text": ..., "url": ..., "rel": ..., "class": ..., "id": ..., "aria_label": ...}],
         "breadcrumb_link": [...], "canonical": [{"url": ..., "rel": ...}], ...}

    With replace=True (default) the page's previous links/resource refs are dropped first, so
    re-processing a page is idempotent. Targets whose extension classifies as a non-page file
    (.css, .pdf, .zip, ...) are additionally registered as resources + resource_sources.
    """
    pg = get_page(session, page)
    site = get_website(session, pg.website_id)
    hosts = site.hosts
    result = IngestResult()

    rows: list[dict[str, Any]] = []
    for role_name, items in extracted.items():
        try:
            role = LinkRole(role_name)
        except ValueError:
            raise ValidationError(f"unknown struct name {role_name!r}") from None
        for item in items or ():
            row = _link_row(site, pg, role, item, hosts)
            if row is None:
                result.skipped += 1
            else:
                rows.append(row)

    if replace:
        session.exec(delete(Link).where(col(Link.source_page_id) == pg.pk))
        session.exec(delete(ResourceSource).where(col(ResourceSource.page_id) == pg.pk))
    for batch in _chunks(rows, CHUNK):
        session.exec(sqlite_insert(Link), params=list(batch))  # type: ignore[call-overload]
    result.links = len(rows)

    if register_resources:
        seen: set[str] = set()
        for row in rows:
            target: str = row["target_url"]
            if target in seen:
                continue
            seen.add(target)
            if classify_extension(urls.url_extension(target)) is None:
                continue
            res = upsert_resource(session, site, target)
            link_resource_source(session, res, pg)
            result.resources += 1
    return result


# --------------------------------------------------------------------------- stats (read helpers for CLI)


def website_counts(session: Session) -> dict[int, dict[str, int]]:
    """{website_id: {"pages": n, "links": n, "resources": n}} in three grouped queries."""
    out: dict[int, dict[str, int]] = defaultdict(lambda: {"pages": 0, "links": 0, "resources": 0})
    for key, column in (
        ("pages", col(Page.website_id)),
        ("links", col(Link.website_id)),
        ("resources", col(Resource.website_id)),
    ):
        for website_id, n in session.exec(select(column, func.count()).group_by(column)):
            out[website_id][key] = n
    return out


def link_role_counts(session: Session, ref: WebsiteRef) -> dict[str, int]:
    site = get_website(session, ref)
    n = func.count()
    rows = session.exec(
        select(col(Link.role), n).where(col(Link.website_id) == site.pk).group_by(col(Link.role)).order_by(n.desc())
    )
    return {role: count for role, count in rows}