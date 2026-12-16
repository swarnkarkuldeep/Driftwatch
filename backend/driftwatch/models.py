import enum
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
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
