"""Run the fixture site: `uv run --project backend python -m fixture_site --port 8800`
from the repo root. External-link checks expect a second instance on --external-base
(default http://127.0.0.1:8801), e.g. `... -m fixture_site --port 8801`.
"""

import argparse

import uvicorn

from fixture_site.app import DEFAULT_EXTERNAL_BASE, create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Driftwatch fixture site")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8800)
    parser.add_argument("--crawl-delay", type=float, default=0, help="Crawl-delay advertised in robots.txt")
    parser.add_argument("--external-base", default=DEFAULT_EXTERNAL_BASE)
    parser.add_argument("--gen-pages", type=int, default=None, help="size of /gen/{n} (default FIXTURE_PAGES or 1000)")
    args = parser.parse_args()
    app = create_app(crawl_delay=args.crawl_delay, external_base=args.external_base, gen_pages=args.gen_pages)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
