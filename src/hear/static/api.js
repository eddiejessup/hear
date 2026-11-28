let authPromptInFlight = false;

function cookieSecurityAttrs() {
  const secureFlag = location.protocol === "https:" ? "; Secure" : "";
  return `path=/; SameSite=Strict${secureFlag}`;
}

export function sanitizeProfileId(raw) {
  if (!raw) return "";
  return String(raw)
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "")
    .slice(0, 48);
}

export function syncTokenCookie(token) {
  if (!token) return;
  document.cookie = `hear_token=${encodeURIComponent(token)}; max-age=31536000; ${cookieSecurityAttrs()}`;
}

export function syncClientIdCookie(clientId) {
  if (!clientId) return;
  document.cookie = `hear_client_id=${encodeURIComponent(clientId)}; max-age=31536000; ${cookieSecurityAttrs()}`;
}

export function syncProfileCookie(profileId) {
  const clean = sanitizeProfileId(profileId);
  if (clean) {
    document.cookie = `hear_profile=${encodeURIComponent(clean)}; max-age=31536000; ${cookieSecurityAttrs()}`;
  } else {
    document.cookie = `hear_profile=; max-age=0; ${cookieSecurityAttrs()}`;
  }
}

export function getAuthToken() {
  return localStorage.getItem("hear_token") || "";
}

export function getClientId() {
  let cid = localStorage.getItem("hear_client_id");
  if (!cid) {
    cid =
      typeof crypto !== "undefined" && crypto.randomUUID
        ? crypto.randomUUID().slice(0, 12)
        : Math.random().toString(36).slice(2, 14);
    localStorage.setItem("hear_client_id", cid);
  }
  syncClientIdCookie(cid);
  return cid;
}

export function getActiveProfile() {
  const clean = sanitizeProfileId(localStorage.getItem("hear_profile") || "");
  syncProfileCookie(clean);
  return clean;
}

export function setActiveProfile(profileId) {
  const clean = sanitizeProfileId(profileId);
  if (clean) {
    localStorage.setItem("hear_profile", clean);
  } else {
    localStorage.removeItem("hear_profile");
  }
  syncProfileCookie(clean);
  return clean;
}

export function getAutoTriggerEnabled() {
  return localStorage.getItem("hear_auto_trigger") === "true";
}

export function setAutoTriggerEnabled(enabled) {
  localStorage.setItem("hear_auto_trigger", enabled ? "true" : "false");
}

export async function apiFetch(url, options = {}) {
  const token = getAuthToken();
  if (token) syncTokenCookie(token);

  const headers = { ...(options.headers || {}), "x-hear-client-id": getClientId() };
  const profile = getActiveProfile();
  if (profile) headers["x-hear-profile"] = profile;
  if (token) headers["x-hear-token"] = token;

  let res = await fetch(url, { ...options, headers });
  if (res.status === 401 && !authPromptInFlight) {
    authPromptInFlight = true;
    try {
      const entered = prompt("Enter Hear access token (HEAR_AUTH_TOKEN):")?.trim() || "";
      if (entered) {
        localStorage.setItem("hear_token", entered);
        syncTokenCookie(entered);
        headers["x-hear-token"] = entered;
        res = await fetch(url, { ...options, headers });
      }
    } finally {
      authPromptInFlight = false;
    }
  }
  return res;
}
