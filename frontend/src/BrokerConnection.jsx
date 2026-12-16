import React, { useEffect, useRef, useState } from "react";
import { Badge, Button, Card, Flex, Heading, Text } from "@radix-ui/themes";
import { jsonRequest } from "./session.js";

const endpoint = "/api/robinhood/connection";

export default function BrokerConnection({ callback, refresh }) {
  const [connection, setConnection] = useState(null);
  const [accounts, setAccounts] = useState([]);
  const [authorization, setAuthorization] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [syncState, setSyncState] = useState("");
  const callbackStarted = useRef(false);

  async function synced() {
    const result = await jsonRequest("/api/robinhood/sync", { method: "POST" });
    setSyncState(result.connection_state || "");
    await refresh(true);
  }

  async function perform(operation) {
    setBusy(true);
    setError("");
    try {
      await operation();
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setBusy(false);
    }
  }

  async function finish(callbackUrl) {
    const result = await jsonRequest(endpoint + "/complete", { method: "POST", body: { callback_url: callbackUrl } });
    setAuthorization("");
    if (result.accounts) {
      setAccounts(result.accounts);
    } else {
      setConnection({ connected: true, available: true });
      await synced();
    }
  }

  useEffect(() => {
    if (callbackStarted.current) return;
    callbackStarted.current = true;
    const pending = callback.current;
    callback.current = null;
    perform(async () => {
      const linked = await jsonRequest(endpoint);
      setConnection(linked);
      setAccounts(linked.accounts || []);
      if (pending) await finish(pending);
      else if (linked.connected && linked.available) await synced();
    });
  }, []);

  function connect() {
    return perform(async () => {
      setAccounts([]);
      const result = await jsonRequest(endpoint + "/start", { method: "POST" });
      if (result.manual_callback) setAuthorization(result.authorization_url);
      else window.location.assign(result.authorization_url);
    });
  }

  return (
    <Card className="large-card broker-card">
      <Flex justify="between" align="start" gap="4" wrap="wrap">
        <div>
          <Flex gap="2" align="center" wrap="wrap">
            <Heading size="4">Robinhood Agentic</Heading>
            <Badge color={connection?.connected ? "green" : "gray"}>
              {connection?.connected ? "Linked" : "Disconnected"}
            </Badge>
          </Flex>
          <Text as="p" size="2" color="gray">
            {connection?.connected ? "Sync your portfolio and positions." : "Link your dedicated Agentic account to see your portfolio and run scans."}
          </Text>
        </div>
        <Flex gap="2" wrap="wrap">
          {connection?.connected && (
            <>
              <Button variant="soft" disabled={busy || !connection.available} onClick={() => perform(synced)}>Sync</Button>
              <Button variant="ghost" color="gray" disabled={busy} onClick={() => perform(async () => {
                await jsonRequest(endpoint, { method: "DELETE" });
                setConnection({ ...connection, connected: false });
                setAuthorization("");
                setSyncState("");
                await refresh(true);
              })}>Disconnect</Button>
            </>
          )}
          {connection?.available && (
            <Button disabled={busy} onClick={connect}>{connection.connected ? "Reconnect" : "Connect Robinhood"}</Button>
          )}
        </Flex>
      </Flex>
      {connection && !connection.available && <Text as="p" size="2" color="gray">Robinhood linking is unavailable in this environment.</Text>}
      {error && <Text color="red" role="alert" as="p" size="2">{error}</Text>}
      {syncState === "authentication_required" && (
        <Text color="amber" role="status" as="p" size="2">Robinhood needs a new authorization. Reconnect to continue.</Text>
      )}
      {accounts.length > 0 && (
        <form className="callback-form" onSubmit={(event) => {
          event.preventDefault();
          const id = new FormData(event.currentTarget).get("account");
          perform(async () => {
            await jsonRequest(endpoint + "/select", { method: "POST", body: { id } });
            setAccounts([]);
            setConnection({ connected: true, available: true });
            await synced();
          });
        }}>
          <label>Agentic brokerage account
            <select name="account" required defaultValue="">
              <option value="" disabled>Choose an account</option>
              {accounts.map((account) => <option key={account.id} value={account.id}>{account.label}</option>)}
            </select>
          </label>
          <Button type="submit" disabled={busy}>Connect this account</Button>
        </form>
      )}
      {authorization && (
        <form className="callback-form" onSubmit={(event) => {
          event.preventDefault();
          const callbackUrl = new FormData(event.currentTarget).get("callback");
          perform(() => finish(callbackUrl));
        }}>
          <a href={authorization} target="_blank" rel="noopener noreferrer">Authorize in Robinhood</a>
          <label>Robinhood callback URL
            <input type="url" name="callback" placeholder="Paste the URL from your browser’s address bar" required />
          </label>
          <Button type="submit" disabled={busy}>Finish connection</Button>
        </form>
      )}
    </Card>
  );
}
