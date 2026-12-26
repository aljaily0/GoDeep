"use client";
import { Button } from "../_design-system/components/Button";
import { Icon } from "../_design-system/components/Icon";
import { useSession } from "../enterprise/_lib/session";

/** Shown when some memberships are suspended: says so, names the company that will be entered, and waits for the user. */
export function SkippedMemberships({ skipped, company, onContinue }: { skipped: number; company: string; onContinue: () => void }) {
  const { t } = useSession();
  return (
    <>
      <div className="sgn-warn" role="status">
        <Icon name="alert" size={18} />
        <div><strong>{t("GV_auth_skippedT")}</strong><p>{t("GV_auth_skippedB", { n: skipped, name: company })}</p></div>
      </div>
      <Button variant="primary" className="sgn-submit" autoFocus onClick={onContinue}>{t("GV_auth_continue")}</Button>
    </>
  );
}
