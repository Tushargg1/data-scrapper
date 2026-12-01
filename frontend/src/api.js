import { getApiBaseUrl } from "./config";

async function request(path, options = {}, retries = 1) {
  const base = getApiBaseUrl();
  const url = `${base}${path}`;
  const token = localStorage.getItem("admin_auth_token");
  const headers = {
    "Accept": "application/json",
    ...(token ? { "Authorization": `Bearer ${token}` } : {}),
    ...(options.headers || {})
  };

  if (options.body && typeof options.body === "object" && !(options.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    options.body = jsonSafeStringify(options.body);
  }

  for (let attempt = 0; attempt <= retries; attempt++) {
    try {
      const res = await fetch(url, { ...options, headers });
      if (!res.ok) {
        let errDetail = `HTTP ${res.status}`;
        try {
          const errJson = await res.json();
          errDetail = errJson.detail || errJson.error || errDetail;
        } catch (_) {}
        throw new Error(errDetail);
      }
      return await res.json();
    } catch (err) {
      const isNetworkError = (
        err.name === "TypeError" ||
        err.message?.includes("Failed to fetch") ||
        err.message?.includes("NetworkError") ||
        err.message?.includes("Load failed")
      );
      if (isNetworkError && attempt < retries) {
        console.info(`[API] Retrying ${url} (server waking up, attempt ${attempt + 1}/${retries})...`);
        await new Promise((resolve) => setTimeout(resolve, 2500));
        continue;
      }
      console.error(`API Error on ${url}:`, err);
      throw err;
    }
  }
}

function jsonSafeStringify(obj) {
  return JSON.stringify(obj);
}

// ── Health & Stats ──────────────────────────────────────────────────────────
export async function getRootInfo() {
  return request("/api/info");
}

export async function getGlobalStats() {
  return request("/api/stats", {
    headers: {}
  });
}

export async function getProfileStats(slug, apiKey) {
  return request(`/api/profiles/${slug}/stats`, {
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
}

// ── Profiles ────────────────────────────────────────────────────────────────
export async function getProfiles() {
  const res = await request("/api/profiles", {
    headers: {}
  });
  return res.profiles || [];
}

export async function createProfile(data) {
  return request("/api/profiles", {
    method: "POST",
    headers: {},
    body: data
  });
}

export async function deleteProfile(slug, deletePassword = "") {
  return request(`/api/profiles/${slug}?delete_password=${encodeURIComponent(deletePassword)}`, {
    method: "DELETE",
    headers: {
            ...(deletePassword ? { "X-Delete-Password": deletePassword } : {})
    }
  });
}

export async function clearProfileData(slug, apiKey, deletePassword = "") {
  return request(`/api/profiles/${slug}/data?delete_password=${encodeURIComponent(deletePassword)}`, {
    method: "DELETE",
    headers: {
      ...(apiKey ? { "X-API-Key": apiKey } : {}),
      ...(deletePassword ? { "X-Delete-Password": deletePassword } : {})
    }
  });
}


export async function getTemplates() {
  const res = await request("/api/profiles/templates", {
    headers: {}
  });
  return res.templates || {};
}

// ── Geo Reference ───────────────────────────────────────────────────────────
export async function getStates() {
  const res = await request("/api/states", {
    headers: {}
  });
  return res.all_states || [];
}

export async function getPincodes(state) {
  const res = await request(`/api/states/${encodeURIComponent(state)}/pincodes`, {
    headers: {}
  });
  return res.pincodes || [];
}

// ── Businesses / Leads ──────────────────────────────────────────────────────
export async function getBusinesses(slug, apiKey, params = {}) {
  const query = new URLSearchParams();
  if (params.state) query.append("state", params.state);
  if (params.pincode) query.append("pincode", params.pincode);
  if (params.niche) query.append("niche", params.niche);
  if (params.has_phone !== undefined && params.has_phone !== null) query.append("has_phone", params.has_phone);
  if (params.has_website !== undefined && params.has_website !== null) query.append("has_website", params.has_website);
  if (params.lead_status) query.append("lead_status", params.lead_status);
  if (params.is_sent !== undefined && params.is_sent !== null) query.append("is_sent", params.is_sent);
  query.append("page", params.page || 1);
  query.append("limit", params.limit || 50);

  return request(`/api/profiles/${slug}/businesses?${query.toString()}`, {
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
}

export async function updateLeadStatus(slug, businessId, status, notes, apiKey) {
  const query = new URLSearchParams();
  query.append("lead_status", status);
  if (notes !== undefined && notes !== null) query.append("notes", notes);

  return request(`/api/profiles/${slug}/businesses/${businessId}/status?${query.toString()}`, {
    method: "PATCH",
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
}

export async function bulkUpdateLeadStatus(slug, businessIds, status, notes = null, apiKey) {
  return request(`/api/profiles/${slug}/businesses/batch-status`, {
    method: "PATCH",
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) },
    body: {
      business_ids: businessIds,
      lead_status: status,
      notes: notes
    }
  });
}

// ── Scraping Engine ─────────────────────────────────────────────────────────
export async function getScraperSources() {
  return request("/api/scrape/sources");
}

export async function startScraping(data) {
  return request("/api/scrape/start", {
    method: "POST",
    body: data
  });
}

export async function getScrapeStatus() {
  return request("/api/scrape/status");
}

export async function stopScraping() {
  return request("/api/scrape/stop", {
    method: "POST"
  });
}

export async function getScrapeSession(slug, apiKey) {
  return request(`/api/profiles/${slug}/scrape/session`, {
    headers: apiKey ? { "X-API-Key": apiKey } : {}
  });
}

export async function resumeScrape(slug, apiKey) {
  return request(`/api/profiles/${slug}/scrape/resume`, {
    method: "POST",
    headers: apiKey ? { "X-API-Key": apiKey } : {}
  });
}


// ── Phone Enrichment ─────────────────────────────────────────────────────────
export async function startPhoneEnrichment(slug, apiKey, businessIds = null) {
  return request(`/api/profiles/${slug}/enrich-phones`, {
    method: "POST",
    headers: { "X-API-Key": apiKey },
    body: businessIds ? { business_ids: businessIds } : {}
  });
}

export async function getEnrichmentStatus(slug, apiKey) {
  return request(`/api/profiles/${slug}/enrich-phones/status`, {
    headers: { "X-API-Key": apiKey }
  });
}

export async function stopEnrichment(slug, apiKey) {
  return request(`/api/profiles/${slug}/enrich-phones/stop`, {
    method: "POST",
    headers: { "X-API-Key": apiKey }
  });
}

// ── Users & Approvals ───────────────────────────────────────────────────────
export async function getApiUsers(status) {
  const query = status ? `?status=${status}` : "";
  const res = await request(`/api/admin/users${query}`, {
    headers: {}
  });
  return res.users || [];
}

export async function updateUserStatus(userCode, status) {
  return request(`/api/admin/users/${userCode}/status`, {
    method: "PATCH",
    headers: {},
    body: { status }
  });
}

export async function getDeliveryHistory(limit = 1000) {
  const res = await request(`/api/admin/delivery-history?limit=${limit}`, {
    headers: {}
  });
  return res.history || [];
}

export async function registerUser(data) {
  return request("/api/users/register", {
    method: "POST",
    body: data
  });
}

export async function checkUserStatus(userCode) {
  return request(`/api/users/status/${userCode}`);
}

export async function fetchBatchDelivery(userCode) {
  return request("/api/data/batch", {
    headers: { "X-User-Code": userCode }
  });
}

// ── Job History ─────────────────────────────────────────────────────────────
export async function getJobHistory(slug, apiKey) {
  const res = await request(`/api/profiles/${slug}/jobs`, {
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
  return res.jobs || [];
}

export async function getProfileCoverage(slug, apiKey) {
  return request(`/api/profiles/${slug}/coverage`, {
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
}

export async function getPincodeStats(slug, apiKey) {
  return request(`/api/profiles/${slug}/pincode-stats`, {
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}) }
  });
}

export async function rescrapePin(slug, apiKey, pincode, maxScrolls = 3, source = "google_maps") {
  return request(`/api/profiles/${slug}/rescrape-pincode`, {
    method: "POST",
    headers: { ...(apiKey ? { "X-API-Key": apiKey } : {}), "Content-Type": "application/json" },
    body: JSON.stringify({ pincode, max_scrolls: maxScrolls, source })
  });
}

export function getExportCsvUrl(slug, apiKey, state, pincode, niche, isSent = null) {
  const base = getApiBaseUrl();
  const query = new URLSearchParams();
  if (state) query.append("state", state);
  if (pincode) query.append("pincode", pincode);
  if (niche) query.append("niche", niche);
  if (isSent !== null && isSent !== undefined) query.append("is_sent", isSent);
  return `${base}/api/profiles/${slug}/export/csv?${query.toString()}`;
}

export async function downloadExportCsv(slug, apiKey, state, pincode, niche, isSent = null) {
  const url = getExportCsvUrl(slug, apiKey, state, pincode, niche, isSent);
  const token = localStorage.getItem("admin_auth_token");
  const headers = {
    ...(token ? { "Authorization": `Bearer ${token}` } : {}),
    ...(apiKey ? { "X-API-Key": apiKey } : {})
  };
  const res = await fetch(url, { headers });
  if (!res.ok) {
    let errDetail = `HTTP ${res.status}`;
    try {
      const errJson = await res.json();
      errDetail = errJson.detail || errJson.error || errDetail;
    } catch {}
    throw new Error(errDetail);
  }
  const blob = await res.blob();
  const prefix = isSent === 0 ? "unsent_" : "";
  const targetPart = pincode || niche || "all";
  const filename = `${prefix}${slug}_${state || "all"}_${targetPart}.csv`.replace(/\s+/g, "_");
  const objectUrl = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = objectUrl;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(objectUrl);
}

// ── Admin Authentication ───────────────────────────────────────────────────
export async function loginUser(email, password) {
  return request("/api/auth/login", {
    method: "POST",
    body: { email, password }
  });
}

export async function registerPortalAccount({ name, email, password, requested_note }) {
  return request("/api/auth/register", {
    method: "POST",
    body: { name, email, password, requested_note }
  });
}

export async function getPortalUsers(status) {
  const q = status ? `?status=${encodeURIComponent(status)}` : "";
  const res = await request(`/api/admin/portal-users${q}`);
  return res.users || [];
}

export async function updatePortalUserAccess(userId, payload) {
  return request(`/api/admin/portal-users/${userId}/access`, {
    method: "PATCH",
    body: payload
  });
}

export async function deletePortalUserAccount(userId) {
  return request(`/api/admin/portal-users/${userId}`, {
    method: "DELETE"
  });
}

export async function verifyAdminToken(token) {
  return request("/api/auth/verify", {
    headers: {
      "Authorization": `Bearer ${token}`
    }
  });
}

