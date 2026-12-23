import {useId,type ReactNode} from "react";
import {UiIcon} from "./UiIcon";

export function ReviewPopover({label,icon,children}:{label:string;icon:"info"|"settings";children:ReactNode}) {
  const id=useId();
  return <>
    <button type="button" popoverTarget={id} aria-label={label} title={label}><UiIcon name={icon}/></button>
    <div id={id} popover="auto" className="review-flyout" role="group" aria-label={label}>
      {children}
    </div>
  </>;
}
