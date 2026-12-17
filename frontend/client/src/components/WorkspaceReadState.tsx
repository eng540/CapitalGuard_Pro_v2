import React from "react";
import { Button } from "@/components/ui/button";

type Props = {
  state: "loading" | "empty";
  message: string;
  className?: string;
} | {
  state: "failure";
  message: string;
  onRetry?: () => void;
  className?: string;
};

export function WorkspaceReadState(props: Props) {
  const { state, message, className = "" } = props;
  const tone = state === "failure"
    ? "border-rose-400/25 bg-rose-400/5 text-rose-100"
    : "border-white/10 bg-card/70 text-muted-foreground";
  return <div className={`rounded-2xl border p-4 text-start text-sm leading-6 ${tone} ${className}`}>
    <p role={state === "failure" ? "alert" : "status"}>{message}</p>
    {state === "failure" && props.onRetry ? <Button type="button" variant="outline" size="sm" className="mt-3" onClick={props.onRetry}>إعادة القراءة</Button> : null}
  </div>;
}
