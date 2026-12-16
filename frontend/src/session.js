export async function apiFetch(path, options) {
  const response = await fetch(path, options);
  if (response.status === 401 && !path.startsWith("/api/auth/")) {
    window.dispatchEvent(new Event("tradehub:session-expired"));
  }
  return response;
}

export async function jsonRequest(path, { method = "GET", body } = {}) {
  const options = { method };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const response = await apiFetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(typeof data.detail === "string" ? data.detail : "The request could not be completed.");
  }
  return data;
}

export function takeBrokerCallback(location, history) {
  if (location.pathname !== "/robinhood/callback") return null;
  const callback = location.href;
  history.replaceState(null, "", "/");
  return callback;
}
