import { useEffect, useState } from "react";

// Hash routes, so the built app is plain static files any server can host:
//   #/                       overview
//   #/sites/2                site detail
//   #/sites/2/page?url=...   page detail
export type Route =
  | { name: "overview" }
  | { name: "site"; siteId: number }
  | { name: "page"; siteId: number; url: string };

export function parseRoute(hash: string): Route {
  const [path, query = ""] = hash.replace(/^#/, "").split("?");
  const parts = path.split("/").filter(Boolean);
  if (parts[0] === "sites" && /^\d+$/.test(parts[1] ?? "")) {
    const siteId = Number(parts[1]);
    const url = new URLSearchParams(query).get("url");
    if (parts[2] === "page" && url) return { name: "page", siteId, url };
    return { name: "site", siteId };
  }
  return { name: "overview" };
}

export const hrefs = {
  overview: () => "#/",
  site: (id: number) => `#/sites/${id}`,
  page: (siteId: number, url: string) => `#/sites/${siteId}/page?url=${encodeURIComponent(url)}`,
};

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseRoute(window.location.hash));
  useEffect(() => {
    const onChange = () => { setRoute(parseRoute(window.location.hash)); window.scrollTo(0, 0); };
    window.addEventListener("hashchange", onChange);
    return () => window.removeEventListener("hashchange", onChange);
  }, []);
  return route;
}
