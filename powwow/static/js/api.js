// Storage helpers and the API client. Passes and the staff token live in
// localStorage on this device only; tokens are never printed in a QR code.

const PREFIX = 'pwh.';

export const store = {
  get(key, fallback = null) {
    try {
      const raw = localStorage.getItem(PREFIX + key);
      return raw === null ? fallback : JSON.parse(raw);
    } catch {
      return fallback;
    }
  },
  set(key, value) {
    try {
      localStorage.setItem(PREFIX + key, JSON.stringify(value));
    } catch {
      // Private mode or a full quota: keep working for this page only.
    }
  },
  del(key) {
    try {
      localStorage.removeItem(PREFIX + key);
    } catch {
      // Nothing to undo.
    }
  },
};

export class ApiError extends Error {
  constructor(payload, status) {
    super((payload && payload.message) || 'The request could not be completed.');
    this.name = 'ApiError';
    this.status = status;
    this.code = (payload && payload.code) || 'error';
    if (payload) {
      for (const [key, value] of Object.entries(payload)) {
        if (!(key in this)) this[key] = value;
      }
    }
  }
}

let staffToken = store.get('staff', null);

export const staffSignedIn = () => typeof staffToken === 'string' && staffToken.length > 0;

export function setStaffToken(token) {
  staffToken = token || null;
  if (staffToken) store.set('staff', staffToken);
  else store.del('staff');
}

export const getPass = () => store.get('pass', null);
export const setPass = (pass) => store.set('pass', pass);
export const clearPass = () => store.del('pass');
export const getCamp = () => store.get('camp', null);
export const setCamp = (code) => store.set('camp', code);
export const clearCamp = () => store.del('camp');
export const getVendor = () => store.get('vendor', null);
export const setVendor = (code) => store.set('vendor', code);
export const clearVendor = () => store.del('vendor');
export const getDrumGroup = () => store.get('drumGroup', null);
export const setDrumGroup = (code) => store.set('drumGroup', code);
export const clearDrumGroup = () => store.del('drumGroup');

// `token` authenticates a dancer's own pass; `staff` uses the device's staff
// sign-in. A request carries at most one of them.
export async function api(method, path, body, { staff = false, token = null } = {}) {
  const headers = {};
  const bearer = token || (staff ? staffToken : null);
  if (bearer) headers.Authorization = 'Bearer ' + bearer;
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  let res;
  try {
    res = await fetch('/api' + path, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      credentials: 'same-origin',
      cache: 'no-store',
    });
  } catch {
    throw new ApiError({ code: 'offline', message: 'No connection. Check your signal and try again.' }, 0);
  }
  let data = null;
  try {
    data = await res.json();
  } catch {
    // Non-JSON body: fall through to the generic error.
  }
  if (!res.ok) {
    if (res.status === 401 && staff && !token) setStaffToken(null);
    throw new ApiError(
      (data && data.error) || { code: 'http_' + res.status, message: 'The server could not handle that request.' },
      res.status
    );
  }
  return data;
}
