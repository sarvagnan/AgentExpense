import type { AriaAttributes } from "react";
import { AccountPicker, type CreatedAccount } from "../account-picker";

export function AccountField(props: {
  value: string;
  readOnly?: boolean;
  onChange: (account: string, detail?: CreatedAccount) => void;
  attributes?: AriaAttributes;
  /** Offers only accounts the ledger already has. */
  existing?: boolean;
  label?: string;
  only?: "category" | "payment";
  hint?: string;
}) {
  return <AccountPicker {...props} />;
}
