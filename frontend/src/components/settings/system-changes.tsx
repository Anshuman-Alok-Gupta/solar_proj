"use client";

import { Plus, Trash2 } from "lucide-react";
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

/** Changes to the system ("Shadow MPPT on", "Inverter firmware updated"). The Kindle's Explore day
 * view lists them under "Events this week" with the output before and after. */
export function SystemChangesCard({ plant }: { plant: Plant }) {
  const log = useApi(() => endpoints.plantEvents(plant.id), [plant.id]);
  const canEdit = (plant.access_role ?? "owner") !== "viewer";
  const [day, setDay] = useState("");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!text.trim()) return;
    setBusy(true);
    try {
      const row = await endpoints.logPlantEvent(plant.id, text.trim(), day);
      toast.success(`Logged for ${shortDate(row.happened_on)}`);
      setDay("");
      setText("");
      await log.refetch();
    } catch (err) {
      toast.error(errorMessage(err));
    } finally {
      setBusy(false);
    }
  }

  async function remove(id: number) {
    try {
      await endpoints.deletePlantEvent(plant.id, id);
      toast.success("Change removed");
      await log.refetch();
    } catch (err) {
      toast.error(errorMessage(err));
    }
  }

  const items = log.data?.items ?? [];
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">System changes</CardTitle>
        <CardDescription>
          Note changes to the system, e.g. &ldquo;Shadow MPPT on&rdquo;. The Kindle&apos;s day view lists them with the output
          on the clear days before and after.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {canEdit && (
          <form onSubmit={save} className="flex flex-wrap items-end gap-2">
            <div className="space-y-1.5">
              <Label htmlFor="change-day">Date</Label>
              <Input id="change-day" type="date" value={day} onChange={(e) => setDay(e.target.value)} className="w-[160px]" />
            </div>
            <div className="min-w-[160px] flex-1 space-y-1.5">
              <Label htmlFor="change-text">What changed</Label>
              <Input id="change-text" value={text} maxLength={120} onChange={(e) => setText(e.target.value)} placeholder="e.g. Shadow MPPT on" />
            </div>
            <Button type="submit" disabled={busy || !text.trim()}>
              <Plus className="h-4 w-4" /> {busy ? "Saving…" : "Log change"}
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
                <span className="w-16 font-medium">{shortDate(c.happened_on)}</span>
                <span className="min-w-0 flex-1 truncate">{c.text}</span>
                {canEdit && (
                  <Button size="icon" variant="ghost" aria-label={`Remove "${c.text}" (${shortDate(c.happened_on)})`} onClick={() => remove(c.id)}>
                    <Trash2 className="h-4 w-4" />
                  </Button>
                )}
              </li>
            ))}
            {items.length === 0 && <li className="px-3 py-2 text-muted-foreground">No changes logged yet.</li>}
          </ul>
        )}
      </CardContent>
    </Card>
  );
}
