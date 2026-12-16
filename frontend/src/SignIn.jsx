import React, { useEffect, useRef, useState } from "react";
import { Button, Card, Heading, Text, Theme } from "@radix-ui/themes";
import { LightningBoltIcon } from "@radix-ui/react-icons";
import App from "./App.jsx";
import { jsonRequest, takeBrokerCallback } from "./session.js";


export default function SignedInApp() {
  const [session, setSession] = useState(null);
  const [loadError, setLoadError] = useState("");
  const [signingOut, setSigningOut] = useState(false);
  const callback = useRef(null);

  async function loadSession() {
    setLoadError("");
    try {
      setSession(await jsonRequest("/api/auth/session"));
    } catch (error) {
      setLoadError(error.message);
    }
  }

  useEffect(() => {
    const pending = takeBrokerCallback(window.location, window.history);
    if (pending) callback.current = pending;
    loadSession();
    const expired = () => {
      callback.current = null;
      setSession((current) => ({ ...current, user: null }));
      setLoadError("Your session ended. Sign in again to continue.");
    };
    window.addEventListener("tradehub:session-expired", expired);
    return () => window.removeEventListener("tradehub:session-expired", expired);
  }, []);

  async function logout() {
    setSigningOut(true);
    try {
      await jsonRequest("/api/auth/logout", { method: "POST" });
      callback.current = null;
      setSession((current) => ({ ...current, user: null }));
    } finally {
      setSigningOut(false);
    }
  }

  if (session?.legacy) return <App />;
  if (session?.user) {
    return <App key={session.user.id} user={session.user} callback={callback} logout={logout} signingOut={signingOut} />;
  }

  return (
    <AuthLayout>
      {session ? (
        <CredentialsForm session={session} onSignIn={(data) => {
          setLoadError("");
          setSession({ ...session, ...data });
        }} message={loadError} />
      ) : (
        <>
          <Heading size="7">TradeHub</Heading>
          <Text role="status">{loadError || "Checking your session…"}</Text>
          {loadError && <Button onClick={loadSession}>Try again</Button>}
        </>
      )}
    </AuthLayout>
  );
}


function AuthLayout({ children }) {
  return (
    <Theme appearance="dark" accentColor="green" grayColor="slate" radius="large">
      <main className="auth-page">
        <Card className="auth-card">
          <div className="auth-brand"><LightningBoltIcon width="18" height="18" /> TradeHub</div>
          {children}
        </Card>
      </main>
    </Theme>
  );
}


function CredentialsForm({ session, onSignIn, message }) {
  const [mode, setMode] = useState("login");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const registration = mode === "signup";

  async function submit(event) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const body = { email: form.get("email"), password: form.get("password") };
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const result = await jsonRequest("/api/auth/" + mode, { method: "POST", body });
      if (result.user) onSignIn(result);
      else {
        setNotice("Check your inbox to confirm your email, then sign in.");
        setMode("login");
      }
    } catch (requestError) {
      setError(requestError.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-panel">
      <div>
        <Heading size="7">{registration ? "Create an account" : "Sign in"}</Heading>
        <Text as="p" color="gray" size="2">Open your trading workspace and connect Robinhood Agentic.</Text>
      </div>
      <form className="auth-form" onSubmit={submit}>
        <label>Email<input autoComplete="email" type="email" name="email" required /></label>
        <label>Password<input autoComplete={registration ? "new-password" : "current-password"}
          type="password" name="password" minLength={registration ? 8 : 1} required key={mode} /></label>
        {(error || message) && <Text color="red" role="alert" size="2">{error || message}</Text>}
        {notice && <Text role="status" size="2">{notice}</Text>}
        {!session.configured && <Text role="status" size="2">TradeHub sign-in service is awaiting configuration.</Text>}
        <Button type="submit" size="3" disabled={busy || !session.configured}>
          {busy ? "Please wait…" : registration ? "Create account" : "Sign in"}
        </Button>
      </form>
      {session.allow_signup && (
        <Button variant="ghost" disabled={busy} onClick={() => {
          setMode(registration ? "login" : "signup");
          setError("");
          setNotice("");
        }}>
          {registration ? "Back to sign in" : "Create a TradeHub account"}
        </Button>
      )}
    </div>
  );
}
