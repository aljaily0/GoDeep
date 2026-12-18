import { EnterpriseFrame } from "../enterprise/_shell/EnterpriseFrame";

// Same AURORA shell as /enterprise; the route itself is unchanged.
export default function Layout({ children }: { children: React.ReactNode }) {
  return <EnterpriseFrame>{children}</EnterpriseFrame>;
}
