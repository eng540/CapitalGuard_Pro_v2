import { Toaster } from "@/components/ui/sonner";
import { TooltipProvider } from "@/components/ui/tooltip";
import NotFound from "@/pages/NotFound";
import { Route, Switch } from "wouter";
import ErrorBoundary from "./components/ErrorBoundary";
import TmaBridge from "./components/TmaBridge";
import { ThemeProvider } from "./contexts/ThemeContext";
import Home from "./pages/Home";
import Workspace from "./pages/Workspace";
import Recommendations from "./pages/Recommendations";
import Historical from "./pages/Historical";
import Admin from "./pages/Admin";
import SmartDropzone from "./pages/SmartDropzone";
import AnalystWorkspace from "./pages/AnalystWorkspace";
import { WorkspaceAccess } from "./components/WorkspaceAccess";

function Router() {
  // make sure to consider if you need authentication for certain routes
  return (
    <Switch>
      <Route path={"/"} component={Home} />
      <Route path="/app"><WorkspaceAccess destination="positions"><Workspace /></WorkspaceAccess></Route>
      <Route path="/radar"><WorkspaceAccess destination="audit"><SmartDropzone /></WorkspaceAccess></Route>
      <Route path="/portfolio"><WorkspaceAccess destination="positions"><Workspace /></WorkspaceAccess></Route>
      <Route path="/studio"><WorkspaceAccess destination="create"><AnalystWorkspace /></WorkspaceAccess></Route>
      <Route path="/recommendations"><WorkspaceAccess destination="positions"><Recommendations /></WorkspaceAccess></Route>
      <Route path="/analyst/workspace"><WorkspaceAccess destination="create"><AnalystWorkspace /></WorkspaceAccess></Route>
      <Route path="/historical"><WorkspaceAccess destination="audit"><Historical /></WorkspaceAccess></Route>
      <Route path="/admin"><WorkspaceAccess destination="operations"><Admin /></WorkspaceAccess></Route>
      <Route path="/smart"><WorkspaceAccess destination="audit"><SmartDropzone /></WorkspaceAccess></Route>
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
          <Router />
        </TooltipProvider>
      </ThemeProvider>
    </ErrorBoundary>
  );
}

export default App;
