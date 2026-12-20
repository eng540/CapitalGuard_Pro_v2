import { useSyncExternalStore } from "react";
import { onlineManager } from "@tanstack/react-query";

// Query fetchStatus can be idle when the network disappears after a successful read.
export function usePrivateReadOnline() {
  return useSyncExternalStore(listener => onlineManager.subscribe(listener), () => onlineManager.isOnline(), () => false);
}
