import { useId, type ComponentProps } from "react";

type ActionProps =
  | (ComponentProps<"button"> & { href?: never })
  | (ComponentProps<"a"> & { href: string });

/** A button or link with one line saying what it does. In a list, one line above the rows can
 * say it for all of them; `quiet` then keeps each button's own line for screen readers only. */
export function EffectAction({
  effect,
  quiet,
  ...props
}: ActionProps & { effect?: string; quiet?: boolean }) {
  const id = useId();
  const description =
    [props["aria-describedby"], effect && id].filter(Boolean).join(" ") || undefined;
  return (
    <span className="effect-action">
      {props.href !== undefined ? (
        <a {...props} aria-describedby={description} />
      ) : (
        <button type="button" {...props} aria-describedby={description} />
      )}
      {effect && (
        <small className={quiet ? "sr-only" : "live-hint"} id={id}>
          {effect}
        </small>
      )}
    </span>
  );
}
