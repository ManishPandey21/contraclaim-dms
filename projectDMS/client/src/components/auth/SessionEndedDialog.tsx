import { FormEvent, useCallback, useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { clearSession } from "@/services/auth";
import { lastKnownUser, loginWithPassword } from "@/services/session-api";
import {
  SESSION_ENDED_EVENT,
  type SessionEndedDetail,
  sessionSignedOut,
} from "@/services/session-manager";

/** Ends that a password cannot undo from here. */
const NO_QUICK_SIGN_IN = new Set(["account_inactive"]);

/**
 * Shown over the page when the server ends a renewable session.
 *
 * The page underneath is left exactly as it was, so a half-written letter or
 * form is still there once the person has signed in again. Signing in as
 * someone else reloads the app instead: that page was not theirs.
 */
const SessionEndedDialog = () => {
  const navigate = useNavigate();
  const [ended, setEnded] = useState<SessionEndedDetail | null>(null);
  const [password, setPassword] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [account, setAccount] = useState<{ id?: string; email?: string }>({});

  useEffect(() => {
    const onEnded = (event: Event) => {
      if (window.location.pathname === "/login") return;
      // Nobody was signed in on this page: there is nothing to resume.
      const user = lastKnownUser();
      if (!user?.email) return;
      setAccount(user);
      setPassword("");
      setError("");
      setEnded((event as CustomEvent<SessionEndedDetail>).detail);
    };
    window.addEventListener(SESSION_ENDED_EVENT, onEnded);
    return () => window.removeEventListener(SESSION_ENDED_EVENT, onEnded);
  }, []);

  const leave = useCallback(() => {
    setEnded(null);
    sessionSignedOut();
    clearSession();
    navigate("/login", { replace: true });
  }, [navigate]);

  const submit = useCallback(
    async (event: FormEvent) => {
      event.preventDefault();
      const email = account.email;
      if (!email || !password || busy) return;
      setBusy(true);
      setError("");
      try {
        const result = await loginWithPassword({ email, password });
        const sameUser = !account.id || !result.user?.id || result.user.id === account.id;
        if (!sameUser) {
          window.location.assign("/overview");
          return;
        }
        setEnded(null);
        setPassword("");
        window.dispatchEvent(new Event("auth-state-changed"));
      } catch (failure: unknown) {
        const status = (failure as { response?: { status?: number } })?.response?.status;
        if (status === 401) setError("That password is not correct.");
        else if (status === 429) setError("Too many attempts. Please wait a moment and try again.");
        else setError("Could not sign in just now. Please try again.");
      } finally {
        setBusy(false);
      }
    },
    [account, busy, password]
  );

  if (!ended) return null;
  const quickSignIn = !NO_QUICK_SIGN_IN.has(ended.code);

  return (
    <Dialog open onOpenChange={() => undefined}>
      <DialogContent
        className="sm:max-w-md"
        onEscapeKeyDown={(event) => event.preventDefault()}
        onPointerDownOutside={(event) => event.preventDefault()}
        onInteractOutside={(event) => event.preventDefault()}
        data-testid="session-ended-dialog"
      >
        <DialogHeader>
          <DialogTitle>You have been signed out</DialogTitle>
          <DialogDescription>
            {ended.message}
            {quickSignIn ? " Sign in again to carry on. Nothing on this page has been lost." : ""}
          </DialogDescription>
        </DialogHeader>
        {quickSignIn ? (
          <form onSubmit={submit} className="space-y-3">
            <p className="text-sm text-muted-foreground">
              Signing in as <span className="font-medium text-foreground">{account.email}</span>
            </p>
            <div className="space-y-1.5">
              <Label htmlFor="session-ended-password">Password</Label>
              <Input
                id="session-ended-password"
                type="password"
                autoComplete="current-password"
                autoFocus
                value={password}
                onChange={(event) => setPassword(event.target.value)}
              />
            </div>
            {error ? (
              <p role="alert" className="text-sm text-destructive">
                {error}
              </p>
            ) : null}
            <DialogFooter className="gap-2 sm:gap-0">
              <Button type="button" variant="outline" onClick={leave}>
                Go to the sign-in page
              </Button>
              <Button type="submit" disabled={busy || !password}>
                {busy ? "Signing in..." : "Sign in"}
              </Button>
            </DialogFooter>
          </form>
        ) : (
          <DialogFooter>
            <Button type="button" onClick={leave}>
              Go to the sign-in page
            </Button>
          </DialogFooter>
        )}
      </DialogContent>
    </Dialog>
  );
};

export default SessionEndedDialog;
