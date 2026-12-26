export class ApiError extends Error {
  constructor(public status: number, public detail: string) {
    super(detail);
  }
  get sudoRequired() {
    return this.status === 403 && this.detail === "sudo_required";
  }
}

export const SIGNED_OUT_EVENT = "wharfline:signed-out";

/** While an Owner previews another member, the server shows that member's menus and builds. */
let viewAsEmail: string | null = null;
export function setViewAsHeader(email: string | null) {
  viewAsEmail = email;
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  // The server rejects writes without this header (CSRF): other sites cannot add it to a cross-site request.
  const headers: Record<string, string> = { "X-Requested-With": "wharfline" };
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (viewAsEmail) headers["X-View-As"] = viewAsEmail;
  const res = await fetch(`/api${path}`, {
    method,
    credentials: "include",
    headers,
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const j = await res.json();
      detail = typeof j.detail === "string" ? j.detail : "입력값을 확인해 주세요.";
    } catch {
      /* not JSON */
    }
    // Session ended (expired, logged out elsewhere, password changed): the app goes back to the login screen.
    if (res.status === 401 && detail === "login_required") window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
    throw new ApiError(res.status, detail);
  }
  return res.json() as Promise<T>;
}

export const api = {
  get: <T>(p: string) => request<T>("GET", p),
  post: <T>(p: string, b: unknown = {}) => request<T>("POST", p, b),
  put: <T>(p: string, b: unknown) => request<T>("PUT", p, b),
  patch: <T>(p: string, b: unknown) => request<T>("PATCH", p, b),
  del: <T>(p: string) => request<T>("DELETE", p),
};

export function errMsg(e: unknown): string {
  return e instanceof ApiError ? e.detail : "요청을 처리하지 못했어요. 잠시 뒤 다시 시도해 주세요.";
}

/** What follows "=" on a .env line, the way docker compose reads it (same rules as store.env_value on the server):
 *  a value in quotes ends at its closing quote (a \\" inside double quotes doesn't end it), and outside quotes " #"
 *  starts a comment. Quotes that don't make one such pair are taken off only when they open and close the value. */
export function envValue(raw: string): string {
  const v = raw.trim();
  if (v.startsWith("#") && /^\s/.test(raw)) return ""; // `A= # note`: nothing but a comment
  const q = v[0];
  if (q === "'" || q === '"') {
    let i = 1;
    while (i < v.length && v[i] !== q) i += q === '"' && v[i] === "\\" ? 2 : 1;
    const rest = v.slice(i + 1).trim();
    if (i < v.length && (!rest || rest.startsWith("#"))) return v.slice(1, i);
    if (v.length >= 2 && v.endsWith(q)) return v.slice(1, -1);
  }
  const c = v.search(/\s#/);
  return c >= 0 ? v.slice(0, c).trimEnd() : v;
}

/** (KEY, value) of one .env line; null for a comment, a blank line or a line without "=". */
export function envLine(raw: string): [string, string] | null {
  const l = raw.trim();
  if (!l || l.startsWith("#") || !l.includes("=")) return null;
  const i = l.indexOf("=");
  return [l.slice(0, i).replace(/^export\s+/, "").trim(), envValue(l.slice(i + 1))];
}

export function parseEnv(txt: string): [string, string][] {
  return txt.split(/\r?\n/).flatMap((l) => {
    const kv = envLine(l);
    return kv ? [kv] : [];
  });
}
