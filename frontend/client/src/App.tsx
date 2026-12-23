import React, { lazy, Suspense } from "react";
import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import NotFound from "@/pages/NotFound";
import { Redirect, Route, Switch } from "wouter";
import ErrorBoundary from "./components/ErrorBoundary";
import TmaBridge from "./components/TmaBridge";
import { ThemeProvider } from "./contexts/ThemeContext";
import Home from "./pages/Home";
import { WorkspaceAccess } from "./components/WorkspaceAccess";
import { workspaceAliases } from "./lib/workspace-navigation";
import { workspacePaths } from "@shared/workspace-access";

const Workspace = lazy(() => import("./pages/Workspace"));
const Recommendations = lazy(() => import("./pages/Recommendations"));
const Historical = lazy(() => import("./pages/Historical"));
const SignalDiscovery = lazy(() => import("./pages/SignalDiscovery"));
const RiskStudio = lazy(() => import("./pages/RiskStudio"));
const Admin = lazy(() => import("./pages/Admin"));
const AnalystWorkspace = lazy(() => import("./pages/AnalystWorkspace"));
const Record = lazy(() => import("./pages/Record"));

const Analysts = lazy(() => import("./pages/Analysts"));
const AnalystDossier = lazy(() => import("./pages/AnalystDossier"));
const AnalystProof = lazy(() => import("./pages/AnalystDossier").then(page => ({default: page.AnalystProof})));

function WorkspaceAlias({ to }: { to: string }) {
  const suffix = typeof window === "undefined" ? "" : `${window.location.search}${window.location.hash}`;
  return <Redirect to={`${to}${suffix}`} replace />;
}

function Router() {
  return (
    <Switch>
      <Route path={"/"} component={Home} />
      {workspaceAliases.map(([from, to]) => <Route key={from} path={from}><WorkspaceAlias to={to} /></Route>)}
      <Route path={workspacePaths.positions}><WorkspaceAccess destination="positions"><Workspace /></WorkspaceAccess></Route>
      <Route path="/recommendations"><WorkspaceAccess destination="positions"><Recommendations /></WorkspaceAccess></Route>
      <Route path={workspacePaths.create}><WorkspaceAccess destination="create"><AnalystWorkspace /></WorkspaceAccess></Route>
      <Route path={workspacePaths.audit}><WorkspaceAccess destination="audit"><Historical /></WorkspaceAccess></Route>
      <Route path="/signal-discovery"><WorkspaceAccess destination="positions"><SignalDiscovery /></WorkspaceAccess></Route>
      <Route path={workspacePaths.analysts}><WorkspaceAccess destination="analysts"><Analysts /></WorkspaceAccess></Route>
      <Route path={`${workspacePaths.analysts}/:code/proof/:ref`}><WorkspaceAccess destination="analysts"><AnalystProof /></WorkspaceAccess></Route>
      <Route path={`${workspacePaths.analysts}/:code`}><WorkspaceAccess destination="analysts"><AnalystDossier /></WorkspaceAccess></Route>
      <Route path={workspacePaths.risk}><WorkspaceAccess destination="risk"><RiskStudio /></WorkspaceAccess></Route>
      <Route path={workspacePaths.operations}><WorkspaceAccess destination="operations"><Admin /></WorkspaceAccess></Route>
      <Route path="/record/:ref"><Record /></Route>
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
          <Toaster />
          <TmaBridge><Suspense fallback={<main dir="rtl" role="status" className="p-6">جارٍ تحميل الصفحة…</main>}><Router /></Suspense></TmaBridge>
        </TooltipProvider>
      </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
