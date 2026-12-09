import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";

import { AccountCard, inviteLink } from "@/components/settings/account-sharing";
import { PanelCleaningCard } from "@/components/settings/panel-cleaning";
import { SystemChangesCard } from "@/components/settings/system-changes";
import { EmptyState, ErrorState, SourceBadge } from "@/components/state";
import { type Plant, endpoints } from "@/lib/api";

describe("state components", () => {
  it("ErrorState announces the error and retries", async () => {
    const retry = vi.fn();
    render(<ErrorState message="Backend is waking up" onRetry={retry} />);
    expect(screen.getByRole("alert")).toHaveTextContent("Backend is waking up");
    await userEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(retry).toHaveBeenCalledOnce();
  });

  it("EmptyState shows title, description and action", () => {
    render(<EmptyState title="No saved reports yet" description="Pick a period" action={<button>Go</button>} />);
    expect(screen.getByText("No saved reports yet")).toBeInTheDocument();
    expect(screen.getByText("Pick a period")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Go" })).toBeInTheDocument();
  });

  it("SourceBadge labels provenance and hides when unknown", () => {
    const { container, rerender } = render(<SourceBadge source={null} />);
    expect(container).toBeEmptyDOMElement();
    rerender(<SourceBadge source="synthetic" />);
    expect(screen.getByText(/synthetic|demo/i)).toBeInTheDocument();
  });
});

describe("sharing & account", () => {
  it("builds invite links on the current origin and encodes the token", () => {
    expect(inviteLink("a b", "https://solar.example.app/")).toBe("https://solar.example.app/invite/a%20b");
  });

  it("AccountCard blocks mismatched passwords and submits matching ones", async () => {
    const change = vi.spyOn(endpoints, "changePassword").mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<AccountCard />);
    await user.type(screen.getByLabelText("Current password"), "old-password");
    await user.type(screen.getByLabelText("New password"), "new-password-1");
    await user.type(screen.getByLabelText("Confirm new password"), "new-password-2");
    expect(screen.getByRole("alert")).toHaveTextContent("do not match");
    expect(screen.getByRole("button", { name: "Change password" })).toBeDisabled();

    await user.clear(screen.getByLabelText("Confirm new password"));
    await user.type(screen.getByLabelText("Confirm new password"), "new-password-1");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(change).toHaveBeenCalledWith("old-password", "new-password-1");
  });
});

describe("panel cleaning log", () => {
  const plant = { id: 7, name: "Roof", access_role: "owner" } as unknown as Plant;

  it("logs a cleaning (empty date = today) and lists the log", async () => {
    vi.spyOn(endpoints, "panelCleanings").mockResolvedValue({ plant_id: 7, items: [{ id: 1, cleaned_on: "2026-11-02", note: "washed", created_at: "" }] });
    const log = vi.spyOn(endpoints, "logPanelCleaning").mockResolvedValue({ id: 2, cleaned_on: "2026-12-04", note: null, created_at: "" });
    const user = userEvent.setup();
    render(<PanelCleaningCard plant={plant} />);
    expect(await screen.findByText("2 Nov")).toBeInTheDocument();
    expect(screen.getByText("washed")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /log panel cleaning/i }));
    expect(log).toHaveBeenCalledWith(7, "", "");
  });

  it("is read-only for viewers", async () => {
    vi.spyOn(endpoints, "panelCleanings").mockResolvedValue({ plant_id: 7, items: [] });
    render(<PanelCleaningCard plant={{ ...plant, access_role: "viewer" } as Plant} />);
    expect(await screen.findByText("No cleaning logged yet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /log panel cleaning/i })).not.toBeInTheDocument();
  });
});

describe("system changes log", () => {
  const plant = { id: 7, name: "Roof", access_role: "editor" } as unknown as Plant;

  it("logs a change (empty date = today), needs some text, and removes one", async () => {
    vi.spyOn(endpoints, "plantEvents").mockResolvedValue({ plant_id: 7, items: [{ id: 3, happened_on: "2026-12-07", text: "Shadow MPPT on", created_at: "" }] });
    const log = vi.spyOn(endpoints, "logPlantEvent").mockResolvedValue({ id: 4, happened_on: "2026-12-10", text: "Firmware updated", created_at: "" });
    const del = vi.spyOn(endpoints, "deletePlantEvent").mockResolvedValue(undefined);
    const user = userEvent.setup();
    render(<SystemChangesCard plant={plant} />);
    expect(await screen.findByText("Shadow MPPT on")).toBeInTheDocument();
    expect(screen.getByText("7 Dec")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /log change/i })).toBeDisabled();
    await user.type(screen.getByLabelText("What changed"), "  Firmware updated ");
    await user.click(screen.getByRole("button", { name: /log change/i }));
    expect(log).toHaveBeenCalledWith(7, "Firmware updated", "");
    await user.click(screen.getByRole("button", { name: /remove "shadow mppt on"/i }));
    expect(del).toHaveBeenCalledWith(7, 3);
  });

  it("is read-only for viewers", async () => {
    vi.spyOn(endpoints, "plantEvents").mockResolvedValue({ plant_id: 7, items: [] });
    render(<SystemChangesCard plant={{ ...plant, access_role: "viewer" } as Plant} />);
    expect(await screen.findByText("No changes logged yet.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /log change/i })).not.toBeInTheDocument();
  });
});
