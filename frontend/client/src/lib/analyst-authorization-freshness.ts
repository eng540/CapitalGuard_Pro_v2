type AuthorizationQuery = {
  fetchStatus: "fetching" | "paused" | "idle";
  isFetchedAfterMount: boolean;
  isPending: boolean;
  isSuccess: boolean;
  isError: boolean;
};

/** Cached success is not a completed authorization for this view. In particular an
 * offline TanStack revalidation is paused with isFetching false and may have old data. */
export function hasFreshAnalystAuthorization(enabled: boolean, query: AuthorizationQuery): boolean {
  return enabled && query.fetchStatus === "idle" && query.isFetchedAfterMount
    && query.isSuccess && !query.isPending && !query.isError;
}
