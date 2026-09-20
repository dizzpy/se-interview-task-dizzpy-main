import { ApiError, get } from "./api";

export type Me = {
  id: number;
  email: string;
  name: string | null;
  role: "admin" | "user";
};

let cached: Promise<Me> | null = null;

// one request per page load however many islands ask, the answer cannot change without a navigation
export function currentUser(): Promise<Me> {
  if (cached === null) cached = get<Me>("/auth/me");
  return cached;
}

// a 401 means the session is gone rather than that this page is broken, so it sends the browser to sign in
export async function requireUser(): Promise<Me | null> {
  try {
    return await currentUser();
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) {
      window.location.replace("/signin");
      return null;
    }
    throw error;
  }
}
