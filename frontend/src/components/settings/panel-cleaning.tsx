"use client";

import { Sparkles, Trash2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";

import { ErrorState, LoadingBlock } from "@/components/state";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { type Plant, endpoints } from "@/lib/api";
import { shortDate } from "@/lib/format";
import { errorMessage, useApi } from "@/lib/use-api";

/** Days the panels were cleaned. The Kindle's health page compares output with the days since the
 * latest cleaning, so a cleaning that helps shows up as a jump in its chart. */
export function PanelCleaningCard({ plant }: { plant: Plant }) {
  const log = useApi(() => endpoints.panelCleanings(plant.id), [plant.id]);
  const canEdit = (plant.access_role ?? "owner") !== "viewer";
  const [day, setDay] = useState("");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    try {
      const row = await endpoints.logPanelCleaning(plant.id, day, note.trim());
      toast.success(`Panel cleaning logged for ${shortDate(row.cleaned_on)}`);
      setDay("");
      setNote("");
      await log.refetch();
    } catch (err) {
      toast.error(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: number) {
    try {
      await endpoints.deletePanelCleaning(plant.id, id);
      toast.success("Cleaning removed");
      await log.refetch();
    } catch (err) {
      toast.error(errorMessage(err));
    }
  }

  const items = log.data?.items ?? [];
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Panel cleaning</CardTitle>
        <CardDescription>
          Log the days the panels were cleaned. The Kindle&apos;s health page compares output per unit of sunshine with the
          days since the latest cleaning.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {canEdit && (
          <form onSubmit={save} className="flex flex-wrap items-end gap-2">
            <div className="space-y-1.5">
              <Label htmlFor="clean-day">Date</Label>
              <Input id="clean-day" type="date" value={day} onChange={(e) => setDay(e.target.value)} className="w-[160px]" />
            </div>
            <div className="min-w-[160px] flex-1 space-y-1.5">
              <Label htmlFor="clean-note">Note (optional)</Label>
              <Input id="clean-note" value={note} maxLength={200} onChange={(e) => setNote(e.target.value)} placeholder="e.g. washed with water" />
            </div>
            <Button type="submit" disabled={busy}>
              <Sparkles className="h-4 w-4" /> {busy ? "Saving…" : "Log panel cleaning"}
            </Button>
          </form>
        )}
        {canEdit && <p className="text-xs text-muted-foreground">Leave the date empty for today.</p>}
        {log.loading && !log.data ? (
          <LoadingBlock lines={2} />
        ) : log.error ? (
          <ErrorState message={log.error} onRetry={log.refetch} />
        ) : (
          <ul className="divide-y rounded-md border text-sm">
            {items.map((c) => (
              <li key={c.id} className="flex items-center gap-2 px-3 py-2">
                <span className="w-16 font-medium">{shortDate(c.cleaned_on)}</span>
                <span className="min-w-0 flex-1 truncate text-muted-foreground">{c.note ?? ""}</span>
                {canEdit && (
                  <Button size="icon" variant="ghost" aria-label={`Remove cleaning of ${shortDate(c.cleaned_on)}`} onClick={() => remove(c.id)}>
                    <Trash2 className="h-4 w-4" />
                  </Button>
                )}
              </li>
            ))}
            {items.length === 0 && <li className="px-3 py-2 text-muted-foreground">No cleaning logged yet.</li>}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
