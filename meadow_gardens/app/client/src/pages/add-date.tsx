import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { apiRequest, queryClient } from "@/lib/queryClient";
import { useLocation } from "wouter";
import { Calendar } from "@/components/ui/calendar";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { useToast } from "@/hooks/use-toast";
import { useDefaultOptions } from "@/hooks/use-default-options";
import { BookingOptions, windowOk } from "@/components/booking-options";
import { format } from "date-fns";
import type { BookingQueue } from "@shared/schema";
import { bcLabel, missedRelease, releaseAt, watchUntil } from "@shared/schedule";

export default function AddDatePage() {
  const [selectedDate, setSelectedDate] = useState<Date | undefined>(undefined);
  const [options, setOptions] = useDefaultOptions();
  const [notes, setNotes] = useState("");
  const [, navigate] = useLocation();
  const { toast } = useToast();

  const { data: queue } = useQuery<BookingQueue[]>({ queryKey: ["/api/queue"] });
  const queued = new Set(queue?.map((b) => b.play_date));

  const playDate = selectedDate && format(selectedDate, "yyyy-MM-dd");
  const released = Boolean(playDate && missedRelease(playDate));

  const addMutation = useMutation({
    mutationFn: () => apiRequest("POST", "/api/queue", { ...options, play_date: playDate, notes: notes.trim() || null }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["/api/queue"] });
      queryClient.invalidateQueries({ queryKey: ["/api/history"] });
      toast({ title: released ? "Watching for openings" : "Date added to queue" });
      navigate("/dashboard");
    },
    onError: (err: Error) => toast({ title: "Date not added", description: err.message, variant: "destructive" }),
  });

  const isDateDisabled = (date: Date) => {
    const day = format(date, "yyyy-MM-dd");
    return queued.has(day) || new Date() >= watchUntil(day);
  };

  return (
    <div className="p-4 md:p-6 max-w-2xl mx-auto space-y-6">
      <div>
        <h1 className="text-xl font-bold tracking-tight" data-testid="text-page-title">Add Date</h1>
        <p className="text-sm text-muted-foreground mt-0.5">Schedule a new tee time booking</p>
      </div>

      <div className="grid md:grid-cols-2 gap-6 items-start">
        <Card>
          <CardContent className="p-4 flex justify-center">
            <Calendar mode="single" fromMonth={new Date()} selected={selectedDate} onSelect={setSelectedDate} disabled={isDateDisabled}
              data-testid="calendar-picker" />
          </CardContent>
        </Card>

        <div className="space-y-5">
          {selectedDate && playDate && (
            <div className="p-3 rounded-lg bg-primary/5 border border-primary/10" data-testid="text-selected-date">
              <div className="font-semibold text-sm">{format(selectedDate, "EEEE, MMMM d, yyyy")}</div>
              <div className="text-xs text-muted-foreground mt-1">
                {released
                  ? `Already open on Chronogolf. Books a time in your window now if there is one, and keeps watching until ${bcLabel(watchUntil(playDate))} at 6 PM.`
                  : `Books ${bcLabel(releaseAt(playDate))} at 7 PM`}
              </div>
            </div>
          )}

          <BookingOptions value={options} onChange={setOptions} released={released} />

          <div className="space-y-2">
            <label htmlFor="notes" className="text-xs font-medium text-muted-foreground uppercase tracking-wider">
              Notes (optional)
            </label>
            <Textarea id="notes" placeholder="Only you see these" value={notes} rows={2}
              onChange={(e) => setNotes(e.target.value)} data-testid="input-notes" />
          </div>

          <Button className="w-full" onClick={() => addMutation.mutate()} data-testid="button-add-to-queue"
            disabled={!selectedDate || isDateDisabled(selectedDate) || !windowOk(options) || addMutation.isPending}>
            {addMutation.isPending ? "Adding..." : released ? "Watch for Openings" : "Add to Queue"}
          </Button>
        </div>
      </div>
    </div>
  );
}
