from functools import lru_cache

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    # The repo-root .env (shared with docker compose) and backend/.env; later wins.
    model_config = SettingsConfigDict(env_file=("../.env", ".env"), extra="ignore")

    database_url: str = "postgresql+asyncpg://driftwatch:driftwatch@localhost:5433/driftwatch"

    # Queue lease: a claimed job is "owned" until lease_expires_at. The worker
    # extends it every heartbeat_seconds; if it dies, the lease runs out and the
    # reaper gives the job to someone else.
    # Floats so tests can use sub-second leases; production values are whole seconds.
    lease_seconds: float = 120
    heartbeat_seconds: float = 15
    max_infra_attempts: int = 3

    # Fetching: one attempt is bounded by fetch_timeout_seconds; site failures
    # such as timeouts are retried max_site_retries times with doubling backoff.
    fetch_timeout_seconds: float = 15
    max_site_retries: int = 2
    retry_backoff_base_seconds: float = 1

    user_agent: str = "Driftwatch/0.1 (website monitor; student project)"
    max_body_bytes: int = 5_000_000  # HTML bodies past this are not read or parsed

    # Politeness (DESIGN D12): the minimum gap between two requests to one
    # domain. robots.txt Crawl-delay can raise it, never lower it.
    default_domain_delay: float = 1.0

    # How often each worker process looks for sites due a crawl (D23).
    scheduler_interval_seconds: float = 30
    # How often the SSE stream re-reads a crawl's progress from the database (D24).
    sse_interval_seconds: float = 1.0
    # Finished crawls kept per site; older ones are deleted by the maintenance loop (D30).
    # At least 2: the comparison needs the previous crawl.
    keep_last_n_crawls_per_site: int = Field(default=10, ge=2)

    # Crawl-trap limits (DESIGN D10). Each bounds how many URLs one crawl can
    # generate, whatever the site does.
    max_depth: int = 10  # link hops from the seed
    max_url_length: int = 2000
    max_pages: int = 500  # jobs per crawl
    max_query_variants: int = 20  # distinct query strings per path

    @property
    def max_fetch_budget_seconds(self) -> float:
        """Worst-case wall time for one job's fetching, retries and backoff included."""
        attempts = self.max_site_retries + 1
        backoff = self.retry_backoff_base_seconds * (2**self.max_site_retries - 1)
        return attempts * self.fetch_timeout_seconds + backoff

    @model_validator(mode="after")
    def _check_lease_rule(self) -> "Settings":
        # The lease rule (DESIGN D5): a slow but healthy fetch must never look
        # like a dead worker, so the lease must comfortably exceed the fetch budget.
        if self.lease_seconds < 2 * self.max_fetch_budget_seconds:
            raise ValueError(
                f"lease_seconds ({self.lease_seconds}) must be at least 2x the max fetch "
                f"budget ({self.max_fetch_budget_seconds}s)"
            )
        # A worker must get several heartbeat chances before its lease expires.
        if self.heartbeat_seconds >= self.lease_seconds / 2:
            raise ValueError("heartbeat_seconds must be less than half of lease_seconds")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
