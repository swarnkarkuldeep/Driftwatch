import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DeleteSiteDialog } from "./DeleteSiteDialog";

const site = { id: 3, name: "example.com", url: "https://example.com/", interval_hours: 24, enabled: true };
let fetchMock: ReturnType<typeof vi.fn>;

beforeEach(() => {
  fetchMock = vi.fn();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

function open(props: Partial<Parameters<typeof DeleteSiteDialog>[0]> = {}) {
  const onClose = vi.fn();
  const onDeleted = vi.fn();
  render(<DeleteSiteDialog site={site} open onClose={onClose} onDeleted={onDeleted} {...props} />);
  return { onClose, onDeleted };
}

describe("DeleteSiteDialog", () => {
  it("says the crawl history and findings go too", () => {
    open();
    expect(screen.getByText(/all of its crawl history and findings/)).toBeTruthy();
  });

  it("warns that a running crawl is stopped", () => {
    open({ crawling: true });
    expect(screen.getByText(/crawl that is running now is stopped/)).toBeTruthy();
  });

  it("cancel deletes nothing", () => {
    const { onClose, onDeleted } = open();
    fireEvent.click(screen.getByText("Cancel"));
    expect(fetchMock).not.toHaveBeenCalled();
    expect(onClose).toHaveBeenCalled();
    expect(onDeleted).not.toHaveBeenCalled();
  });

  it("confirm sends DELETE, then reports the site deleted", async () => {
    fetchMock.mockResolvedValue(new Response(null, { status: 204 }));
    const { onDeleted } = open();
    fireEvent.click(screen.getByText("Delete site"));
    await waitFor(() => expect(onDeleted).toHaveBeenCalledWith(3));
    expect(fetchMock).toHaveBeenCalledWith("/api/sites/3", expect.objectContaining({ method: "DELETE" }));
  });

  it("shows the error and keeps the site when the delete fails", async () => {
    fetchMock.mockResolvedValue(new Response(JSON.stringify({ detail: "no site 3" }), { status: 404 }));
    const { onDeleted } = open();
    fireEvent.click(screen.getByText("Delete site"));
    await waitFor(() => expect(screen.getByText("no site 3")).toBeTruthy());
    expect(onDeleted).not.toHaveBeenCalled();
  });
});
