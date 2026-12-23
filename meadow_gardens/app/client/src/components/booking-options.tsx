import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";

export interface Options {
  time_window_start: string;
  time_window_end: string;
  player_count: number;
  window_only: boolean;
  watch: boolean;
}

export const windowOk = (o: Options) =>
  Boolean(o.time_window_start && o.time_window_end && o.time_window_start < o.time_window_end);

const heading = "text-xs font-medium text-muted-foreground uppercase tracking-wider";

/** Time window, players and what to do when the window is full. Used for one date and for weekly repeats. */
export function BookingOptions({ value, onChange, released = false }: {
  value: Options;
  onChange: (value: Options) => void;
  /** The 7 PM release has passed, so only openings inside the window can be booked. */
  released?: boolean;
}) {
  const set = (change: Partial<Options>) => onChange({ ...value, ...change });
  return (
    <div className="space-y-5">
      <div className="space-y-2">
        <span className={heading}>Time window</span>
        <div className="flex items-center gap-2">
          <Input type="time" aria-label="Earliest time" value={value.time_window_start}
            onChange={(e) => set({ time_window_start: e.target.value })} data-testid="input-time-start" />
          <span className="text-muted-foreground text-sm">to</span>
          <Input type="time" aria-label="Latest time" value={value.time_window_end}
            onChange={(e) => set({ time_window_end: e.target.value })} data-testid="input-time-end" />
        </div>
        {!windowOk(value) && <p className="text-xs text-red-500">The window must end after it starts.</p>}
      </div>

      <div className="space-y-2">
        <span className={heading}>Players</span>
        <div className="flex gap-2">
          {[1, 2, 3, 4].map((n) => (
            <Button key={n} type="button" size="sm" className="flex-1" aria-pressed={value.player_count === n}
              variant={value.player_count === n ? "default" : "outline"}
              onClick={() => set({ player_count: n })} data-testid={`button-player-${n}`}>
              {n}
            </Button>
          ))}
        </div>
      </div>

      {!released && (
        <div className="space-y-3">
          <Label className="flex items-start justify-between gap-4 font-normal">
            <span>
              <span className="text-sm">Only book inside the window</span>
              <span className="block text-xs text-muted-foreground mt-0.5">Off: if it's full, take the nearest time.</span>
            </span>
            <Switch checked={value.window_only} onCheckedChange={(on) => set({ window_only: on })} data-testid="switch-window-only" />
          </Label>
          <Label className="flex items-start justify-between gap-4 font-normal">
            <span>
              <span className="text-sm">Keep watching after 7 PM</span>
              <span className="block text-xs text-muted-foreground mt-0.5">
                Books an opening in the window if 7 PM fails. If you got a time outside it, alerts you to a better one.
              </span>
            </span>
            <Switch checked={value.watch} onCheckedChange={(on) => set({ watch: on })} data-testid="switch-watch" />
          </Label>
        </div>
      )}
    </div>
  );
}
