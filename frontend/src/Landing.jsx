import React from "react";

const features = [
  ["positions", "↗", "Long-term stocks", "Monitor synchronized equity positions and account exposure."],
  ["opportunities", "◇", "Options strategies", "Analyze option candidates, liquidity and defined risk."],
  ["approvals", "⚡", "Trade review", "Review risk-approved proposals before any execution."],
  ["marketScanner", "◎", "Daily market scans", "Discover opportunities and inspect persisted scan results."]
];

export function connectionLabel(summary) {
  const state = summary?.robinhood_connection_state;
  const labels = {
    connected: "Connected",
    degraded: "Degraded",
    authentication_required: "Authorization required",
    error: "Connection error",
    configured: "Configured — not verified",
    disabled: "Not connected"
  };
  return labels[state] || "Connection unverified";
}

export default function Landing({ summary, scannerStatus, opportunityCount = 0, onNavigate }) {
  const connected = summary?.robinhood_connection_state === "connected";
  const mode = summary?.trading_mode === "dry_run" ? "Dry run" : summary?.trading_mode === "live" ? "Live configured" : "Unverified";
  const capital = summary?.risk_capital_mode === "simulation" ? "Simulation" : summary?.risk_capital_mode === "live_account" ? "Live account" : "Unverified";
  const approval = summary?.require_approval === true ? "Required" : summary?.require_approval === false ? "Not required by configuration" : "Unverified";
  return (
    <div className="cv-site">
      <header className="cv-header cv-shell">
        <a className="cv-logo" href="#top" aria-label="TradeHub home"><span className="cv-bars" aria-hidden="true"><i/><i/><i/></span>TradeHub</a>
        <nav aria-label="Platform navigation">
          <button onClick={() => onNavigate("overview")}>Platform</button>
          <button onClick={() => onNavigate("marketScanner")}>Scans</button>
          <button onClick={() => onNavigate("risk")}>Risk tools</button>
          <button onClick={() => onNavigate("settings")}>Connection</button>
        </nav>
        <button className="cv-button" onClick={() => onNavigate("overview")}>Open workspace <span aria-hidden="true">↗</span></button>
      </header>
      <main id="top">
        <section className="cv-hero cv-shell">
          <div>
            <span className="cv-kicker"><span aria-hidden="true">●</span> Robinhood Trading MCP workspace</span>
            <h1>Trade with a clearer view of the market.</h1>
            <p>One workspace for portfolio tracking, options analysis, market scans and risk-aware trade review. Discover opportunities, understand the risk, and stay in control.</p>
            <div className="cv-actions">
              <button className="cv-button" onClick={() => onNavigate("overview")}>Explore the platform <span aria-hidden="true">↗</span></button>
              <button className="cv-button cv-outline" onClick={() => onNavigate("marketScanner")}>View market scanner</button>
            </div>
            <div className="cv-tags">Portfolio tracking <span>•</span> Daily scans <span>•</span> Risk controls</div>
          </div>
          <div className="cv-preview">
            <div className="cv-panel-title"><span>TradeHub workspace</span><span className={connected ? "cv-state cv-connected" : "cv-state"}>{connectionLabel(summary)}</span></div>
            <div className="cv-preview-grid">
              <div className="cv-panel">
                <small>Market scanner</small>
                <h2>{scannerStatus?.status ? String(scannerStatus.status).replaceAll("_", " ") : "Not yet verified"}</h2>
                <p>Persisted scan status</p>
                <div className="cv-scan-path" aria-label="Discovery, prefilter, deep scan, review">
                  {["Discover", "Prefilter", "Deep scan", "Review"].map(step => <span key={step}>{step}</span>)}
                </div>
                <div className="cv-panel-title"><small>Saved opportunities</small><strong>{scannerStatus ? opportunityCount : "—"}</strong></div>
                <button className="cv-text-button" onClick={() => onNavigate("marketScanner")}>Open scanner ↗</button>
              </div>
              <div className="cv-panel">
                <small>Execution controls</small>
                <dl className="cv-facts"><dt>Trading mode</dt><dd>{mode}</dd><dt>Risk capital</dt><dd>{capital}</dd><dt>Approval</dt><dd>{approval}</dd></dl>
                <button className="cv-text-button" onClick={() => onNavigate("risk")}>Review limits ↗</button>
              </div>
            </div>
            <div className="cv-panel-foot">Status from TradeHub's API · no illustrative quotes or balances</div>
          </div>
        </section>
        <section className="cv-feature-band">
          <div className="cv-shell cv-features">{features.map(([section, mark, title, body]) => <button key={section} onClick={() => onNavigate(section)}><span className="cv-feature-icon" aria-hidden="true">{mark}</span><strong>{title}</strong><span>{body}</span></button>)}</div>
        </section>
        <section className="cv-section cv-shell">
          <div className="cv-intro"><span className="cv-kicker">Your trading workspace</span><h2>One workspace.<br/>Different ways to trade.</h2><p>Access the existing portfolio, options scanner, strategy lab and approval tools without leaving TradeHub.</p></div>
          <div className="cv-workspace-grid">
            {features.map(([section, mark, title, body]) => <article className="cv-panel" key={section}><span className="cv-feature-icon" aria-hidden="true">{mark}</span><h3>{title}</h3><p>{body}</p><button className="cv-text-button" onClick={() => onNavigate(section)}>Open workspace ↗</button></article>)}
          </div>
        </section>
        <section className="cv-section cv-shell cv-split">
          <div className="cv-intro"><span className="cv-kicker">A repeatable process</span><h2>Start each session with a signal, not a guess.</h2><p>Scans are informational. Assess each setup against your plan and the configured risk limits.</p><button className="cv-button" onClick={() => onNavigate("marketScanner")}>Explore scans ↗</button></div>
          <div className="cv-panel cv-workflow"><h3>Your trading workflow</h3>{[["Scan","Discover market candidates."],["Review","Inspect liquidity, strategy and risk."],["Decide","Review and approve eligible proposals."],["Track","Monitor positions and audit events."]].map(([label, body], i) => <div key={label}><span>{i+1}</span><div><strong>{label}</strong><p>{body}</p></div></div>)}</div>
        </section>
        <section className="cv-section cv-shell">
          <div className="cv-connection cv-panel">
            <div><span className="cv-kicker">Broker connection</span><h2>Robinhood Trading MCP</h2><p>Connect a dedicated Agentic account through the official server-side OAuth flow. Credentials remain on the host, not in the browser.</p><button className="cv-button cv-outline" onClick={() => onNavigate("settings")}>View connection details ↗</button></div>
            <dl className="cv-facts"><dt>Connection</dt><dd>{connectionLabel(summary)}</dd><dt>Account data</dt><dd>Positions and balances</dd><dt>Market data</dt><dd>Quotes and option chains</dd><dt>Order workflow</dt><dd>Risk gate and approval</dd></dl>
          </div>
        </section>
        <section className="cv-cta cv-shell"><div><h2>Build a trading routine you can trust.</h2><p>Scan for setups, check the risk, and review your proposals.</p></div><button className="cv-button" onClick={() => onNavigate("overview")}>Explore the platform ↗</button></section>
      </main>
      <footer className="cv-shell cv-footer"><strong>TradeHub</strong><span>Trading involves risk. Status is not a guarantee of execution or performance.</span><button onClick={() => onNavigate("settings")}>Broker setup</button></footer>
    </div>
  );
}
