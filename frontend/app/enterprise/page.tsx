"use client";
import { CommandCenter } from "./_command/CommandCenter";
import { useSession } from "./_lib/session";

export default function CommandCenterPage() {
  const { orgId } = useSession();
  // Keyed by organisation: nothing loaded for one tenant is ever shown under another.
  return <CommandCenter key={orgId ?? "none"} />;
}
