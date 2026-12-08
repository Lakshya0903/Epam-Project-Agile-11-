// ============================================================
// FarmCart API Configuration
// ============================================================

// API base resolution:
//   - Optional explicit override via window.FARMCART_API_BASE
//   - Local file:// fallback -> http://localhost:8000
//   - Hosted or local HTTP/HTTPS -> same-origin window.location.origin
const API_BASE =
  typeof window.FARMCART_API_BASE === "string" && window.FARMCART_API_BASE.trim()
    ? window.FARMCART_API_BASE.trim().replace(/\/+$/, "")
    : window.location.protocol === "file:" || !window.location.hostname
      ? "http://localhost:8000"
      : window.location.origin;


// ============================================================
// Authentication / Session Management
// ============================================================

const Auth = {

  // Get the currently stored JWT token (with backward compatibility)
  getToken() {
    return localStorage.getItem("farmcart_token") || localStorage.getItem("f2m_token");
  },


  // Save login session
  setSession(token, user) {
    localStorage.setItem("farmcart_token", token);
    localStorage.setItem("farmcart_user", JSON.stringify(user));
    // Backward compatibility fallback
    localStorage.setItem("f2m_token", token);
    localStorage.setItem("f2m_user", JSON.stringify(user));
  },


  // Get currently logged-in user
  getUser() {
    const raw = localStorage.getItem("farmcart_user") || localStorage.getItem("f2m_user");

    if (!raw) {
      return null;
    }

    try {
      return JSON.parse(raw);
    } catch (error) {
      console.error("Could not read stored user:", error);
      return null;
    }
  },


  // Log out the current user
  logout() {
    localStorage.removeItem("farmcart_token");
    localStorage.removeItem("farmcart_user");
    localStorage.removeItem("f2m_token");
    localStorage.removeItem("f2m_user");

    window.location.href = "index.html";
  },


  // Require login before accessing a protected page
  requireLogin() {
    if (!this.getToken()) {
      window.location.href = "index.html";
    }
  }
};


// ============================================================
// API Request Helper
// ============================================================

async function apiRequest(
  path,
  {
    method = "GET",
    body = null,
    form = false,
    auth = true
  } = {}
) {

  const headers = {};


  // ----------------------------------------------------------
  // Add authentication token when required
  // ----------------------------------------------------------

  if (auth) {
    const token = Auth.getToken();

    if (token) {
      headers["Authorization"] = `Bearer ${token}`;
    }
  }


  // ----------------------------------------------------------
  // Prepare request body
  // ----------------------------------------------------------

  let payload = undefined;

  if (body !== null) {
    if (typeof FormData !== "undefined" && body instanceof FormData) {
      // Used for file uploads (e.g., dispute evidence)
      payload = body;
      // Note: do not set Content-Type header so browser sets multipart/form-data boundary
    } else if (form) {
      // Used by /auth/login
      payload = new URLSearchParams(body);
      headers["Content-Type"] =
        "application/x-www-form-urlencoded";
    } else {
      // Used by JSON API endpoints
      payload = JSON.stringify(body);
      headers["Content-Type"] =
        "application/json";
    }
  }


  // ----------------------------------------------------------
  // Send request
  // ----------------------------------------------------------

  let res;

  try {

    res = await fetch(
      `${API_BASE}${path}`,
      {
        method,
        headers,
        body: payload
      }
    );

  } catch (error) {

    console.error("API connection error:", error);

    throw new Error(
      "Could not connect to the FarmCart backend."
    );
  }


  // ----------------------------------------------------------
  // Read response
  // ----------------------------------------------------------

  const contentType =
    res.headers.get("content-type") || "";

  const isJson =
    contentType.includes("application/json");

  const data =
    isJson
      ? await res.json()
      : null;


  // ----------------------------------------------------------
  // Handle HTTP errors
  // ----------------------------------------------------------

  if (!res.ok) {

    const message =
      data?.detail ||
      data?.message ||
      `Request failed (${res.status})`;

    throw new Error(
      typeof message === "string"
        ? message
        : JSON.stringify(message)
    );
  }


  // ----------------------------------------------------------
  // Return successful response
  // ----------------------------------------------------------

  return data;
}