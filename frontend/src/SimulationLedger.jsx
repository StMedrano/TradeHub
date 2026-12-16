import React, { useEffect, useState } from "react";
import { Button, Card, Flex, Heading, Text } from "@radix-ui/themes";
import { jsonRequest } from "./session.js";

export default function SimulationLedger({ actor, refresh }) {
  const [ledger, setLedger] = useState(null);
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);

  useEffect(() => {
    let active = true;
    jsonRequest("/api/simulation/positions")
      .then((data) => { if (active) setLedger(data); })
      .catch((failure) => { if (active) setError(failure.message); });
    return () => { active = false; };
  }, []);

  async function update(path, body) {
    setPending(true);
    setError("");
    try {
      await jsonRequest(path, { method: "POST", body: { ...body, actor } });
      setLedger(await jsonRequest("/api/simulation/positions"));
      await refresh(true);
    } catch (failure) {
      setError(failure.message);
    } finally {
      setPending(false);
    }
  }

  return (
    <Card className="large-card">
      <Heading size="4">Simulation ledger</Heading>
      <Text as="p" size="2" color="gray">Practice fills and closes using virtual capital.</Text>
      {error && <Text as="p" color="red" role="alert">{error}</Text>}
      {ledger && (
        <Flex direction="column" gap="3">
          {ledger.fillable.map((proposal) => (
            <Flex key={proposal.id} justify="between" align="center" wrap="wrap" gap="2">
              <Text>{proposal.underlying} · {proposal.strategy.replaceAll("_", " ")} · {proposal.contracts} contracts</Text>
              <Button disabled={pending} onClick={() => update(
                "/api/simulation/proposals/" + encodeURIComponent(proposal.id) + "/fill", {},
              )}>Simulate fill</Button>
            </Flex>
          ))}
          {ledger.positions.map((position) => (
            <div key={position.id} className="simulation-entry">
              <Text weight="medium">{position.underlying} · {position.strategy.replaceAll("_", " ")}</Text>
              <Text size="2" color="gray" as="p">
                {position.contracts} contracts · {position.status} · ${position.entry_credit} entry credit
                {position.realized_pnl !== null && ` · $${position.realized_pnl} realized P&L`}
              </Text>
              {position.status === "open" && (
                <form className="simulation-close" onSubmit={(event) => {
                  event.preventDefault();
                  const exit_debit = new FormData(event.currentTarget).get("exit_debit");
                  update("/api/simulation/positions/" + encodeURIComponent(position.id) + "/close", { exit_debit });
                }}>
                  <label>Exit debit (USD)
                    <input name="exit_debit" type="number" min="0" step="0.01" required />
                  </label>
                  <Button type="submit" disabled={pending}>Simulate close</Button>
                </form>
              )}
            </div>
          ))}
          {!ledger.fillable.length && !ledger.positions.length && (
            <Text size="2" color="gray">Approved candidates and simulated positions will appear here.</Text>
          )}
        </Flex>
      )}
    </Card>
  );
}
