import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import Landing, { connectionLabel } from "./Landing";

describe("TradeHub landing", () => {
  it("does not imply connection or safety settings before API data arrives", () => {
    const html = renderToStaticMarkup(<Landing onNavigate={() => {}} />);
    expect(html).toContain("Connection unverified");
    expect(html).toContain("Unverified");
    expect(html).not.toContain("Live configured");
    expect(html).not.toContain("$25,432");
  });

  it("reports actual broker and risk modes without including raw account identifiers", () => {
    const html = renderToStaticMarkup(<Landing summary={{
      robinhood_connection_state: "connected", trading_mode: "dry_run",
      risk_capital_mode: "simulation", require_approval: true,
      agentic_account_number: "PRIVATE-ACCOUNT-123", buying_power: 25432.18
    }} scannerStatus={{ status: "deep_scanning" }} opportunityCount={7} onNavigate={() => {}} />);
    for (const label of ["Connected", "Dry run", "Simulation", "Required", "deep scanning", "Saved opportunities"]) {
      expect(html).toContain(label);
    }
    expect(html).not.toContain("PRIVATE-ACCOUNT-123");
    expect(html).not.toContain("25432");
  });

  it("distinguishes configured, degraded, and unauthorized connections", () => {
    expect(connectionLabel({ robinhood_connection_state: "configured" })).toBe("Configured — not verified");
    expect(connectionLabel({ robinhood_connection_state: "degraded" })).toBe("Degraded");
    expect(connectionLabel({ robinhood_connection_state: "authentication_required" })).toBe("Authorization required");
  });
});
