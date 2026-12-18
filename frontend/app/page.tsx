"use client";
import { useState } from "react";
import { SignIn } from "./_auth/SignIn";
import OpsHome from "./_ops/OpsHome";
import { EnterpriseFrame } from "./enterprise/_shell/EnterpriseFrame";

/**
 * "/" is two things on the same route: the sign-in screen (no session) and the classic operations workspace (session),
 * the latter inside the AURORA shell. Signing in remounts the frame so the session is read from the saved keys.
 */
export default function Home() {
  const [epoch, setEpoch] = useState(0);
  return (
    <EnterpriseFrame key={epoch} anonFallback={<SignIn onSignedIn={() => setEpoch((n) => n + 1)} />}>
      <OpsHome />
    </EnterpriseFrame>
  );
}
