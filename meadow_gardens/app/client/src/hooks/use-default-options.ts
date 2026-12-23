import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import type { AppSetting } from "@shared/schema";
import type { Options } from "@/components/booking-options";

/** Form state that starts from the saved booking defaults. */
export function useDefaultOptions() {
  const [options, setOptions] = useState<Options>({
    time_window_start: "12:00", time_window_end: "14:00", player_count: 2, window_only: false, watch: true,
  });
  const loaded = useRef(false);
  const { data } = useQuery<AppSetting[]>({ queryKey: ["/api/settings"] });

  useEffect(() => {
    if (!data || loaded.current) return;
    loaded.current = true;
    const saved = Object.fromEntries(data.map((s) => [s.key, s.value]));
    setOptions((o) => ({
      ...o,
      time_window_start: saved.default_time_start || o.time_window_start,
      time_window_end: saved.default_time_end || o.time_window_end,
      player_count: Number(saved.default_player_count) || o.player_count,
    }));
  }, [data]);

  return [options, setOptions] as const;
}
