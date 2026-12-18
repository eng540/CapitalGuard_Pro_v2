import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import LiveSignalStatus from "./LiveSignalStatus";

let state: Record<string, unknown>;
const refetch = vi.fn();
vi.mock("@/lib/trpc", () => ({trpc:{capitalguard:{recommendations:{useQuery: () => ({...state,refetch})}}}}));

afterEach(() => { cleanup(); refetch.mockReset(); vi.unstubAllGlobals(); });

it("keeps loading, a failed read with cached empty data, and a genuinely empty result separate", () => {
  state = {isLoading:true, isFetching:true, fetchStatus:"fetching"};
  const view = render(<LiveSignalStatus/>);
  expect(screen.getByRole("status").textContent).toContain("جارٍ تحميل الإشارات المتتبعة");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.queryByText(/مراجعة كل 15 ثانية/)).toBeNull();

  state = {isError:true, fetchStatus:"idle", data:{items:[]}};
  view.rerender(<LiveSignalStatus/>);
  expect(screen.getByRole("alert").textContent).toContain("لا يمكن معرفة ما إذا كانت هناك إشارات جديدة");
  expect(screen.queryByText("لا توجد إشارات متتبعة في القراءة الحالية.")).toBeNull();
  expect(screen.queryByText(/مراجعة كل 15 ثانية/)).toBeNull();
  fireEvent.click(screen.getByRole("button", {name:"إعادة القراءة"}));
  expect(refetch.mock.calls).toEqual([[{cancelRefetch:false}]]);

  state = {...state, isFetching:true, fetchStatus:"fetching"};
  view.rerender(<LiveSignalStatus/>);
  expect(screen.getByRole("status").textContent).toContain("جارٍ تحميل الإشارات المتتبعة");
  expect(screen.queryByRole("button", {name:"إعادة القراءة"})).toBeNull();

  state = {fetchStatus:"idle", data:{items:[]}};
  view.rerender(<LiveSignalStatus/>);
  expect(screen.getByRole("status").textContent).toBe("لا توجد إشارات متتبعة في القراءة الحالية.");
  expect(screen.queryByRole("alert")).toBeNull();
  expect(screen.getByText(/مراجعة كل 15 ثانية/)).toBeTruthy();
});

it("does not notify from unavailable rows, but still notifies for a newly read signal", () => {
  const notification = vi.fn(function NotificationFixture() {});
  Object.assign(notification, {permission:"granted"});
  vi.stubGlobal("Notification", notification);
  state = {data:{items:[{public_ref:"PREVIOUS"}]}};
  const view = render(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
  const items = [{public_ref:"PREVIOUS"},{public_ref:"NEW"}];
  state = {isError:true, fetchStatus:"idle", data:{items}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
  expect(screen.getByRole("alert")).toBeTruthy();
  state = {data:{items}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).toHaveBeenCalledTimes(1);
  expect(notification.mock.lastCall).toEqual(["CapitalGuard · إشارة جديدة", {body:"1 إشارة جديدة متاحة للمراجعة."}]);
});

it("notifies once for the first tracked signal after a confirmed empty read", () => {
  const notification = vi.fn(function NotificationFixture() {});
  Object.assign(notification, {permission:"granted"});
  vi.stubGlobal("Notification", notification);
  state = {data:{items:[]}};
  const view = render(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
  const items = [{public_ref:"FIRST"}];
  state = {isError:true, fetchStatus:"idle", data:{items}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
  state = {data:{items}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification.mock.calls).toEqual([["CapitalGuard · إشارة جديدة", {body:"1 إشارة جديدة متاحة للمراجعة."}]]);
  state = {data:{items:[]}};
  view.rerender(<LiveSignalStatus/>);
  state = {data:{items:[...items]}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).toHaveBeenCalledTimes(1);
});

it("does not create a baseline from an unavailable empty result or alert without permission", () => {
  const notification = vi.fn(function NotificationFixture() {});
  Object.assign(notification, {permission:"default", requestPermission:vi.fn().mockResolvedValue("granted")});
  vi.stubGlobal("Notification", notification);
  state = {isError:true, fetchStatus:"idle", data:{items:[]}};
  const view = render(<LiveSignalStatus/>);
  state = {data:{items:[{public_ref:"INITIAL"}]}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
  state = {data:{items:[{public_ref:"INITIAL"}, {public_ref:"BEFORE_PERMISSION"}]}};
  view.rerender(<LiveSignalStatus/>);
  expect(notification).not.toHaveBeenCalled();
});
