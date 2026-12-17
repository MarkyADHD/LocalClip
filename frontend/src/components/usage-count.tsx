"use client";

import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";

/** An on/off setting kept by the backend at `/api/<name>` ({enabled}); undefined while loading, null if it could not be read. */
function useSetting(name: string) {
  const [enabled, setEnabled] = useState<boolean | null | undefined>(undefined);
  useEffect(() => {
    // A setting that could not be read must not look switched off (Auto-blur is on unless turned off).
    fetch(`/api/${name}`, { cache: "no-store" })
      .then((response) => (response.ok ? response.json() : null))
      .then((data) => setEnabled(typeof data?.enabled === "boolean" ? data.enabled : null))
      .catch(() => setEnabled(null));
  }, [name]);
  const choose = (next: boolean) => {
    setEnabled(next);
    // A switch that did not save flips back, so it never shows a setting LocalClip is not using.
    fetch(`/api/${name}`, { method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: next }) })
      .then((response) => { if (!response.ok) throw new Error(); })
      .catch(() => { setEnabled(!next); toast.error("Could not save that setting. Is LocalClip still running?"); });
  };
  return [enabled, choose] as const;
}

function SettingSwitch({ name, label, hint }: { name: string; label: string; hint: string }) {
  const [enabled, choose] = useSetting(name);
  return (
    <div className="flex items-center justify-between gap-4">
      <div>
        <Label htmlFor={name} className="text-sm">{label}</Label>
        <p className="mt-1 text-xs text-muted-foreground">{hint}</p>
        {enabled === null && <p role="alert" className="mt-1 text-xs text-destructive">Could not read this setting. Is LocalClip still running? Reload the page to try again.</p>}
      </div>
      <Switch id={name} checked={enabled === true} disabled={enabled == null} onCheckedChange={choose} />
    </div>
  );
}

const WHAT_IS_SENT = "It adds 1 to a public counter once a month. No ID, nothing about you, your PC or your videos.";

/** Settings > Privacy. */
export const UsageCountSwitch = () => (
  <SettingSwitch name="usage-count" label="Count me as a LocalClip user" hint={WHAT_IS_SENT} />
);

/** Settings > Auto-blur. */
export const AutoBlurSwitch = () => (
  <SettingSwitch
    name="auto-blur"
    label="Blur vapes and nudity in new clips"
    hint="Looks for a vape in your hand and nudity in the game, on this PC, and blurs just that spot while it's on screen. Remove a wrong blur in the clip editor."
  />
);
