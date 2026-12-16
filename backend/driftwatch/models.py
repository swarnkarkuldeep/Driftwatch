import enum
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    Computed,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class JobKind(enum.StrEnum):
    page = "page"
    external = "external"


class JobStatus(enum.StrEnum):
    pending = "pending"
    running = "running"
    done = "done"
    failed = "failed"  # the site failed (a finding), terminal
    dead = "dead"  # infrastructure kept failing, dead-lettered, terminal
    skipped = "skipped"  # robots.txt or the page cap, terminal


class CrawlStatus(enum.StrEnum):
    running = "running"
    finished = "finished"
    failed = "failed"


def _enum(cls: type[enum.Enum]) -> Enum:
    # Stored as plain VARCHAR holding the value ("pending"), not a Postgres ENUM type:
    # adding a value later is then a code change, not an ALTER TYPE migration.
    return Enum(cls, native_enum=False, length=20, values_callable=lambda e: [m.value for m in e])


class Site(Base):
    __tablename__ = "sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str] = mapped_column(Text)
    name: Mapped[str] = mapped_column(String(200))
    interval_seconds: Mapped[int] = mapped_column(Integer)
    enabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Crawl(Base):
    __tablename__ = "crawls"
    __table_args__ = (
        # At most one running crawl per site. This is how "no duplicate crawls" is
        # enforced: the database refuses the second insert, whoever tries it.
        Index(
            "uq_crawls_one_running_per_site",
            "site_id",
            unique=True,
            postgresql_where=text("status = 'running'"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    status: Mapped[CrawlStatus] = mapped_column(_enum(CrawlStatus))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # True once admission refused a URL because the crawl hit max_pages. A capped
    # crawl did not see the whole site, so comparison must not treat pages it
    # never reached as fixed (spec 5.9).
    capped: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    # Hosts (host:port) counted as this crawl's own site: the seed's, plus the
    # one the seed redirects to, if different (apex -> www). Links to any other
    # netloc are external: checked once, never crawled (D15).
    internal_netlocs: Mapped[list[str]] = mapped_column(ARRAY(Text), server_default=text("'{}'"))
    health_score: Mapped[int | None] = mapped_column(Integer)  # 0-100, set when the crawl finishes (D22)


class Domain(Base):
    __tablename__ = "domains"

    id: Mapped[int] = mapped_column(primary_key=True)
    host: Mapped[str] = mapped_column(String(255), unique=True)
    # The rate limiter: a worker may fetch from this domain only once now() has
    # passed this timestamp, and claiming a job pushes it forward by delay_seconds.
    next_allowed_fetch_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    delay_seconds: Mapped[float] = mapped_column(Float, server_default=text("1.0"))

    # robots.txt cache (crawl/robots.py). robots_fetched_at is NULL until a usable
    # answer is cached; robots_failures counts consecutive transient failures.
    robots_txt: Mapped[str | None] = mapped_column(Text)
    robots_fetched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    robots_status: Mapped[int | None] = mapped_column(Integer)
    robots_failures: Mapped[int] = mapped_column(Integer, server_default=text("0"))

    # Response-time baseline for slow-response back-off (crawl/politeness.py):
    # an exponentially weighted moving average and how many samples it has seen.
    avg_response_ms: Mapped[float | None] = mapped_column(Float)
    response_samples: Mapped[int] = mapped_column(Integer, server_default=text("0"))


class Job(Base):
    """One URL to fetch within one crawl. The table is both the queue and the dedup set."""

    __tablename__ = "jobs"
    __table_args__ = (
        UniqueConstraint("crawl_id", "normalized_url", name="uq_jobs_crawl_url"),
        # The claim query's lookup: due pending jobs of one domain.
        Index(
            "ix_jobs_pending_by_domain",
            "domain_id",
            "available_at",
            postgresql_where=text("status = 'pending'"),
        ),
        # The reaper's lookup: running jobs whose lease may have expired.
        Index(
            "ix_jobs_running_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'running'"),
        ),
        # Completion checks and progress counts per crawl.
        Index("ix_jobs_crawl_status", "crawl_id", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id", ondelete="CASCADE"))
    domain_id: Mapped[int] = mapped_column(ForeignKey("domains.id"))
    url: Mapped[str] = mapped_column(Text)
    normalized_url: Mapped[str] = mapped_column(Text)
    path_key: Mapped[str] = mapped_column(Text)  # host + path, no query; for trap detection
    kind: Mapped[JobKind] = mapped_column(_enum(JobKind))
    depth: Mapped[int] = mapped_column(Integer)
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus), server_default=JobStatus.pending.value
    )
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    worker_id: Mapped[str | None] = mapped_column(String(100))
    infra_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    site_attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PageResult(Base):
    """What one fetch found: one row per finished job (D14).

    Written in the same transaction that completes the job, so a fenced-out
    worker (D5) can never write one. Usually the row's `url` is the job's URL.
    A redirect whose target was new to the crawl gets two rows: the source
    (status, chain, no page content) and the target, a job created already
    `done`, holding the page content (D15). The parsed fields are NULL when
    nothing was parsed: not HTML, an external link, or a failed fetch.
    """

    __tablename__ = "page_results"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    job_id: Mapped[int] = mapped_column(ForeignKey("jobs.id", ondelete="CASCADE"), unique=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(Text)
    final_url: Mapped[str] = mapped_column(Text)
    kind: Mapped[JobKind] = mapped_column(_enum(JobKind))
    outcome: Mapped[str] = mapped_column(String(20))  # ok | intermittent | broken | skipped
    error: Mapped[str | None] = mapped_column(String(30))  # a FetchError value, or "robots"
    status_code: Mapped[int | None] = mapped_column(Integer)
    response_ms: Mapped[float | None] = mapped_column(Float)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(Text)
    chain: Mapped[list] = mapped_column(JSONB, server_default=text("'[]'"))  # [{"url", "status"}]

    title: Mapped[str | None] = mapped_column(Text)
    meta_description: Mapped[str | None] = mapped_column(Text)
    h1_count: Mapped[int | None] = mapped_column(Integer)
    images_missing_alt: Mapped[list | None] = mapped_column(JSONB)
    robots_meta: Mapped[str | None] = mapped_column(Text)
    canonical: Mapped[str | None] = mapped_column(Text)
    links: Mapped[list | None] = mapped_column(JSONB)  # outgoing <a href> targets, normalized
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# md5 of the identity, so the unique index stays small however long a title or
# URL is (a btree entry cannot exceed about 2.7 kB). chr(10) separates the parts,
# so ("ab", "c") and ("a", "bc") hash differently.
FINDING_IDENTITY_SQL = "md5(type || chr(10) || page_url || chr(10) || detail_key)"


class Finding(Base):
    """A named problem found by one crawl (D17).

    Identity is (page_url, type, detail_key), spec 5.9: the same three values in
    two crawls are the same problem, which is how Phase 8 tells new, ongoing and
    fixed apart. `identity` is a hash of them, kept by Postgres (a generated
    column), unique per crawl: recording a crawl's findings twice adds nothing.
    """

    __tablename__ = "findings"
    __table_args__ = (UniqueConstraint("crawl_id", "identity", name="uq_findings_crawl_identity"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id", ondelete="CASCADE"))
    page_url: Mapped[str] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(40))
    detail_key: Mapped[str] = mapped_column(Text, server_default=text("''"))
    detail: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'"))
    identity: Mapped[str] = mapped_column(String(32), Computed(FINDING_IDENTITY_SQL, persisted=True))
    # new | ongoing | fixed | unverified, set by the comparison with the previous
    # crawl (D21); NULL until then. fixed and unverified rows are carried forward
    # from the previous crawl.
    status: Mapped[str | None] = mapped_column(String(12))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SslCheck(Base):
    """One certificate check per HTTPS host per crawl (D20). The row is inserted
    first, as the claim; `checked_at` is set when the handshake is done, and
    `not_after` stays NULL if it failed."""

    __tablename__ = "ssl_checks"
    __table_args__ = (UniqueConstraint("crawl_id", "host", name="uq_ssl_checks_crawl_host"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id", ondelete="CASCADE"))
    host: Mapped[str] = mapped_column(Text)  # netloc: host, or host:port
    not_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ContentSnapshot(Base):
    """A page's normalized main text, stored only when it differs from the page's
    previous snapshot (D19). `diff` is the line diff against that previous one,
    NULL for a page's first snapshot. The text is also what a later full-text
    search index would be built from."""

    __tablename__ = "content_snapshots"
    __table_args__ = (Index("ix_content_snapshots_site_url", "site_id", "url", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("sites.id", ondelete="CASCADE"))
    crawl_id: Mapped[int] = mapped_column(ForeignKey("crawls.id", ondelete="CASCADE"), index=True)
    url: Mapped[str] = mapped_column(Text)
    content_hash: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    diff: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
