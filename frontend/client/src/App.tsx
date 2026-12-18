import React, { lazy, Suspense } from "react";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import NotFound from "@/pages/NotFound";
import { Redirect, Route, Switch, useSearch } from "wouter";
import ErrorBoundary from "./components/ErrorBoundary";
import TmaBridge from "./components/TmaBridge";
import { ThemeProvider } from "./contexts/ThemeContext";
import Home from "./pages/Home";
import { WorkspaceAccess } from "./components/WorkspaceAccess";

const Workspace = lazy(() => import("./pages/Workspace"));
const Recommendations = lazy(() => import("./pages/Recommendations"));
const Historical = lazy(() => import("./pages/Historical"));
const SignalDiscovery = lazy(() => import("./pages/SignalDiscovery"));
const RiskStudio = lazy(() => import("./pages/RiskStudio"));
const Admin = lazy(() => import("./pages/Admin"));
const AnalystWorkspace = lazy(() => import("./pages/AnalystWorkspace"));

const Analysts = lazy(() => import("./pages/Analysts"));
const AnalystDossier = lazy(() => import("./pages/AnalystDossier"));
const AnalystProof = lazy(() => import("./pages/AnalystDossier").then(page => ({default: page.AnalystProof})));

function HistoricalAlias() {
  const query = useSearch();
  const hash = typeof window === "undefined" ? "" : window.location.hash;
  return <Redirect to={`/historical${query ? `?${query}` : ""}${hash}`} replace />;
}

function Router() {
  return (
    <Switch>
      <Route path={"/"} component={Home} />
      <Route path="/app"><WorkspaceAccess destination="positions"><Workspace /></WorkspaceAccess></Route>
      <Route path="/radar" component={HistoricalAlias} />
      <Route path="/portfolio"><WorkspaceAccess destination="positions"><Workspace /></WorkspaceAccess></Route>
      <Route path="/studio"><WorkspaceAccess destination="create"><AnalystWorkspace /></WorkspaceAccess></Route>
      <Route path="/recommendations"><WorkspaceAccess destination="positions"><Recommendations /></WorkspaceAccess></Route>
      <Route path="/analyst/workspace"><WorkspaceAccess destination="create"><AnalystWorkspace /></WorkspaceAccess></Route>
      <Route path="/historical"><WorkspaceAccess destination="audit"><Historical /></WorkspaceAccess></Route>
      <Route path="/signal-discovery"><WorkspaceAccess destination="positions"><SignalDiscovery /></WorkspaceAccess></Route>
      <Route path="/analysts"><WorkspaceAccess destination="positions"><Analysts /></WorkspaceAccess></Route>
      <Route path="/analysts/:code/proof/:ref"><WorkspaceAccess destination="positions"><AnalystProof /></WorkspaceAccess></Route>
      <Route path="/analysts/:code"><WorkspaceAccess destination="positions"><AnalystDossier /></WorkspaceAccess></Route>
      <Route path="/risk-studio"><WorkspaceAccess destination="risk"><RiskStudio /></WorkspaceAccess></Route>
      <Route path="/admin"><WorkspaceAccess destination="operations"><Admin /></WorkspaceAccess></Route>
      <Route path="/smart" component={HistoricalAlias} />
      <Route path={"/404"} component={NotFound} />
      {/* Final fallback route */}
      <Route component={NotFound} />
    </Switch>
  );
}

// NOTE: About Theme
// - First choose a default theme according to your design style (dark or light bg), than change color palette in index.css
//   to keep consistent foreground/background color across components
// - If you want to make theme switchable, pass `switchable` ThemeProvider and use `useTheme` hook

function App() {
  return (
    <ErrorBoundary>
      <ThemeProvider
        defaultTheme="dark"
        // switchable
      >
        <TooltipProvider>
          <TmaBridge />
          <Toaster />
          <Suspense fallback={<main dir="rtl" role="status" className="p-6">جارٍ تحميل الصفحة…</main>}><Router /></Suspense>
        </TooltipProvider>
      </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
