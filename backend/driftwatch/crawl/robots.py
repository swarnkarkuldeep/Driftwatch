"""robots.txt: parse it (RFC 9309) and cache it per domain in the database (D12).

Why our own parser instead of `urllib.robotparser`: the standard library applies
the *first* matching rule and has no `*` / `$` wildcards, while RFC 9309 (and
Google, Bing) apply the *longest* match, with Allow winning ties. On a file like
"Disallow: /shop/  Allow: /shop/public/" the two answers differ.
"""

import re
from dataclasses import dataclass, field

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from driftwatch.config import Settings
from driftwatch.crawl.classify import Action, classify
from driftwatch.crawl.fetcher import fetch

ROBOTS_TTL_HOURS = 24
MAX_ROBOTS_BYTES = 500 * 1024  # RFC 9309: parsers must handle at least 500 KiB


class RobotsUnavailable(Exception):
    """robots.txt failed transiently (5xx, timeout); the job should be re-queued and try later."""


@dataclass(frozen=True)
class _Rule:
    allow: bool
    length: int  # specificity: the pattern's length
    regex: re.Pattern[str]


@dataclass
class RobotsRules:
    rules: list[_Rule] = field(default_factory=list)
    crawl_delay: float | None = None
    # True when load_rules just fetched robots.txt over the network (not from the
    # cache): that request used the job's domain slot.
    from_network: bool = False

    @classmethod
    def allow_all(cls) -> "RobotsRules":
        return cls()

    @classmethod
    def parse(cls, body: str, user_agent: str) -> "RobotsRules":
        """Rules of the group(s) for our product token ("driftwatch"), else of `*`.

        A group is one or more `User-agent` lines followed by rules. All groups
        naming us are merged; if none does, the `*` groups apply; if neither
        exists, everything is allowed.
        """
        token = user_agent.split("/")[0].strip().lower()
        groups: list[tuple[set[str], list[tuple[str, str]]]] = []
        in_agents = False  # are we in a run of consecutive User-agent lines?
        for raw in body.splitlines():
            line = raw.split("#", 1)[0].strip()
            if ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if not in_agents:
                    groups.append((set(), []))
                    in_agents = True
                groups[-1][0].add(value.split("/")[0].strip().lower())
            elif groups:  # lines before the first User-agent belong to no group
                in_agents = False
                groups[-1][1].append((key, value))

        mine = [lines for agents, lines in groups if token in agents]
        chosen = mine or [lines for agents, lines in groups if "*" in agents]
        result = cls()
        for lines in chosen:
            for key, value in lines:
                if key in ("allow", "disallow") and value:  # an empty Disallow allows everything
                    result.rules.append(_Rule(key == "allow", len(value), _compile(value)))
                elif key == "crawl-delay":
                    try:
                        result.crawl_delay = float(value)
                    except ValueError:
                        pass
        return result

    def allowed(self, path: str) -> bool:
        """`path` is the URL's path plus "?query" if any. Longest match wins; Allow wins ties."""
        if path == "/robots.txt":
            return True
        best: _Rule | None = None
        for rule in self.rules:
            if rule.regex.match(path) and (
                best is None or rule.length > best.length or (rule.length == best.length and rule.allow)
            ):
                best = rule
        return best is None or best.allow


def _compile(pattern: str) -> re.Pattern[str]:
    """`*` matches any run of characters; a trailing `$` anchors the end; the rest is literal."""
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = ".*".join(re.escape(part) for part in body.split("*"))
    return re.compile(regex + (r"\Z" if anchored else ""))


_READ_CACHE = text(
    """
    SELECT robots_txt, robots_failures,
           robots_fetched_at > clock_timestamp() - make_interval(hours => :ttl) AS fresh
      FROM domains WHERE id = :id
    """
)
_STORE = text(
    """
    UPDATE domains
       SET robots_txt = :body, robots_status = :status,
           robots_fetched_at = clock_timestamp(), robots_failures = 0
     WHERE id = :id
    """
)
_COUNT_FAILURE = text("UPDATE domains SET robots_failures = robots_failures + 1 WHERE id = :id")


async def load_rules(
    session: AsyncSession, client: httpx.AsyncClient, domain_id: int, host_origin: str, settings: Settings
) -> RobotsRules:
    """The domain's rules, from the database cache if fresh, else fetched and cached.

    Owns its transactions (commits), like `claim_job`. It deliberately does not
    keep a transaction open across the HTTP request: a transaction left idle
    while we wait on a slow site holds its snapshot and any locks for that long.

    What a failed fetch means is decided by `classify`, the same policy as for
    pages: a 4xx (usually 404) or a failure that will not change (DNS, refused,
    TLS) means "no rules", cached like a real file; a transient failure (5xx,
    timeout, 429) raises RobotsUnavailable until `max_site_retries` failures,
    after which we proceed as allowed rather than stall the site forever
    (spec 10a item 4). The failure count lives in the row, so it is shared by
    every worker.
    """
    row = (await session.execute(_READ_CACHE, {"id": domain_id, "ttl": ROBOTS_TTL_HOURS})).one()
    await session.commit()  # end the read transaction before going to the network
    if row.fresh:
        return RobotsRules.parse(row.robots_txt or "", settings.user_agent)

    result = await fetch(
        client,
        host_origin.rstrip("/") + "/robots.txt",
        max_hops=5,
        max_body_bytes=MAX_ROBOTS_BYTES,
        deadline_seconds=settings.fetch_timeout_seconds,
        read_any_body=True,
    )
    verdict = classify(
        result, retries_done=row.robots_failures, backoffs_done=row.robots_failures,
        max_site_retries=settings.max_site_retries,
    )
    if verdict.action in (Action.retry, Action.polite_backoff):
        await session.execute(_COUNT_FAILURE, {"id": domain_id})
        await session.commit()
        raise RobotsUnavailable(f"{host_origin}/robots.txt: {result.error or result.status_code}")

    ok = verdict.action is Action.ok and result.status_code is not None and result.status_code < 300
    body = result.body.decode("utf-8", errors="replace") if ok and result.body is not None else ""
    await session.execute(_STORE, {"id": domain_id, "body": body, "status": result.status_code})
    await session.commit()
    rules = RobotsRules.parse(body, settings.user_agent)
    rules.from_network = True
    return rules
