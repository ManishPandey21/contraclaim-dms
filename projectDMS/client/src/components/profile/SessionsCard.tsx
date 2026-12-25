import { useCallback, useEffect, useState } from "react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { useToast } from "@/hooks/use-toast";
import api, { type MySession } from "@/services/enhanced-api";
import { sessionMode } from "@/services/session-manager";

const when = (value: string): string => {
  // The server sends UTC without a zone marker.
  const date = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(value) ? value : `${value}Z`);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
};

/**
 * Where the signed-in person is signed in, with a way to end each session.
 * Renders nothing while the server runs the earlier sign-in scheme, which
 * keeps no list of sessions.
 */
const SessionsCard = () => {
  const { toast } = useToast();
  const [sessions, setSessions] = useState<MySession[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  const load = useCallback(async () => {
    try {
      setSessions(await api.listMySessions());
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, []);

  useEffect(() => {
    let live = true;
    void sessionMode().then((mode) => {
      if (live && mode === "renewable") void load();
    });
    return () => {
      live = false;
    };
  }, [load]);

  const run = async (action: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await action();
      toast({ title: done });
      await load();
    } catch (error: any) {
      toast({
        variant: "destructive",
        title: "Error",
        description: error?.message || "That could not be done just now.",
      });
    } finally {
      setBusy(false);
    }
  };

  if (sessions === null && !failed) return null;
  const active = (sessions || []).filter((session) => session.active);
  const others = active.filter((session) => !session.current);

  return (
    <Card className="mt-6" data-testid="sessions-card">
      <CardHeader>
        <CardTitle>Where you are signed in</CardTitle>
        <CardDescription>
          Each browser you sign in on is listed here. End any you do not recognise, then change your password.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {failed ? <p className="text-sm text-destructive">The list could not be loaded.</p> : null}
        {active.map((session) => (
          <div
            key={session.session_id}
            className="flex flex-wrap items-center justify-between gap-3 rounded-md border p-3"
          >
            <div className="min-w-0 text-sm">
              <div className="flex items-center gap-2 font-medium">
                <span>Signed in {when(session.created_at)}</span>
                {session.current ? <Badge variant="secondary">This browser</Badge> : null}
              </div>
              <div className="text-muted-foreground">
                Last active {when(session.last_activity_at)}
                {session.ip_last ? ` · ${session.ip_last}` : ""}
              </div>
            </div>
            {session.current ? null : (
              <Button
                variant="outline"
                size="sm"
                disabled={busy}
                onClick={() => run(() => api.endMySession(session.session_id), "Session ended")}
              >
                End session
              </Button>
            )}
          </div>
        ))}
      </CardContent>
      {others.length > 0 ? (
        <CardFooter>
          <Button
            variant="outline"
            disabled={busy}
            onClick={() => run(() => api.endMyOtherSessions(), "Signed out everywhere else")}
          >
            Sign out everywhere else
          </Button>
        </CardFooter>
      ) : null}
    </Card>
  );
};

export default SessionsCard;
