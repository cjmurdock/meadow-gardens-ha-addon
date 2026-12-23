import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { apiRequest, queryClient } from "@/lib/queryClient";
import { Card, CardContent } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { useToast } from "@/hooks/use-toast";
import { useDefaultOptions } from "@/hooks/use-default-options";
import { BookingOptions, windowOk } from "@/components/booking-options";
import { Trash2 } from "lucide-react";
import type { RepeatRule } from "@shared/schema";

const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const WEEK = [1, 2, 3, 4, 5, 6, 0];
const dates = (n: number) => `${n} date${n === 1 ? "" : "s"}`;

export default function WeeklyPage() {
  const { toast } = useToast();
  const [days, setDays] = useState<number[]>([]);
  const [options, setOptions] = useDefaultOptions();
  const { data: rules } = useQuery<RepeatRule[]>({ queryKey: ["/api/rules"] });
  const taken = new Set(rules?.map((r) => r.weekday));

  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["/api/rules"] });
    queryClient.invalidateQueries({ queryKey: ["/api/queue"] });
  };
  const failed = (err: Error) => {
    refresh();
    toast({ title: "Something went wrong", description: err.message, variant: "destructive" });
  };
  const add = useMutation({
    mutationFn: async () => (await apiRequest("POST", "/api/rules", { ...options, weekdays: days })).json(),
    onSuccess: ({ added }: { added: number }) => {
      refresh();
      setDays([]);
      toast({ title: "Weekly repeat saved", description: `${dates(added)} added to the queue.` });
    },
    onError: failed,
  });
  const remove = useMutation({
    mutationFn: async (id: string) => (await apiRequest("DELETE", `/api/rules/${id}`)).json(),
    onSuccess: ({ removed }: { removed: number }) => {
      refresh();
      toast({ title: "Weekly repeat removed", description: `${dates(removed)} taken off the queue.` });
    },
    onError: failed,
  });

  return (
    <div className="p-4 md:p-6 max-w-2xl mx-auto space-y-6">
      <div>
        <h1 className="text-xl font-bold tracking-tight" data-testid="text-page-title">Weekly Repeats</h1>
        <p className="text-sm text-muted-foreground mt-0.5">
          Queues the same days every week, about four weeks ahead. To skip a week, cancel that date on the Dashboard.
        </p>
      </div>

      {rules && rules.length > 0 && (
        <div className="space-y-2">
          {rules.map((rule) => (
            <Card key={rule.id} data-testid={`card-rule-${rule.weekday}`}>
              <CardContent className="p-4 flex items-center justify-between gap-3">
                <div>
                  <div className="font-semibold text-sm">Every {DAYS[rule.weekday]}</div>
                  <div className="text-xs text-muted-foreground mt-0.5">
                    {rule.time_window_start} – {rule.time_window_end}, {rule.player_count} player{rule.player_count > 1 ? "s" : ""}
                    {rule.window_only && ", inside the window only"}
                    {!rule.watch && ", no watching"}
                  </div>
                </div>
                <Button size="icon" variant="ghost" aria-label={`Remove ${DAYS[rule.weekday]}`} disabled={remove.isPending}
                  onClick={() => {
                    if (window.confirm(`Stop repeating ${DAYS[rule.weekday]}? Its dates that haven't been booked yet leave the queue too.`)) remove.mutate(rule.id);
                  }}>
                  <Trash2 className="w-4 h-4" />
                </Button>
              </CardContent>
            </Card>
          ))}
        </div>
      )}

      <Card>
        <CardContent className="p-5 space-y-5">
          <div className="space-y-2">
            <span className="text-xs font-medium text-muted-foreground uppercase tracking-wider">Every</span>
            <div className="grid grid-cols-7 gap-1.5">
              {WEEK.map((d) => (
                <Button key={d} type="button" size="sm" className="px-0" disabled={taken.has(d)} aria-label={DAYS[d]}
                  aria-pressed={days.includes(d)} variant={days.includes(d) ? "default" : "outline"}
                  onClick={() => setDays(days.includes(d) ? days.filter((x) => x !== d) : [...days, d])}
                  data-testid={`button-day-${d}`}>
                  {DAYS[d].slice(0, 3)}
                </Button>
              ))}
            </div>
          </div>
          <BookingOptions value={options} onChange={setOptions} />
          <Button className="w-full" disabled={!days.length || !windowOk(options) || add.isPending}
            onClick={() => add.mutate()} data-testid="button-add-rule">
            {add.isPending ? "Saving..." : "Save Weekly Repeat"}
          </Button>
        </CardContent>
      </Card>
    </div>
  );
}
