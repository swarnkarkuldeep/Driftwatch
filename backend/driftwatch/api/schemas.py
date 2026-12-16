"""Request bodies. Responses are plain dicts built from SQL rows (routes.py):
the dashboard reads them, and a second set of models would only restate the queries."""

from pydantic import BaseModel, Field

MIN_INTERVAL_HOURS = 1 / 60  # one minute: the scheduler checks every 30 s, so anything shorter is meaningless


class SiteCreate(BaseModel):
    url: str = Field(max_length=2000)
    name: str | None = Field(default=None, max_length=200)
    interval_hours: float = Field(default=24, ge=MIN_INTERVAL_HOURS)
    enabled: bool = True


class SiteUpdate(BaseModel):
    """Only the fields sent are changed."""

    name: str | None = Field(default=None, max_length=200)
    interval_hours: float | None = Field(default=None, ge=MIN_INTERVAL_HOURS)
    enabled: bool | None = None
