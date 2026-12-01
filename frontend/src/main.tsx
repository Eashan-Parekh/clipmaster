import "@fontsource-variable/archivo/wdth.css";
import "@fontsource/ibm-plex-mono/400.css";
import "@fontsource/ibm-plex-mono/500.css";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { createBrowserRouter, RouterProvider } from "react-router-dom";
import { api } from "./api";
import { Broken, Shell } from "./Shell";
import { Projects } from "./pages/Projects";
import { Project } from "./pages/Project";
import { Setup } from "./pages/Setup";
import { loadUploads, Uploads } from "./pages/Uploads";
import "./styles/base.css";
import "./styles/pages.css";
import "./styles/project.css";
import "./styles/uploads.css";
import "./styles/motion.css";

// Each page's data is loaded before the page changes, so the transition has something real to move to.
const router = createBrowserRouter([
  {
    element: <Shell />,
    hydrateFallbackElement: <div className="boot">Opening ClipMaster…</div>,
    children: [
      {
        errorElement: <Broken />,
        children: [
          { index: true, loader: () => api.jobs(), element: <Projects /> },
          { path: "projects/:id", loader: ({ params }) => api.job(params.id ?? ""), element: <Project /> },
          { path: "uploads", loader: loadUploads, element: <Uploads /> },
          { path: "setup", loader: () => api.status(), element: <Setup /> },
          { path: "*", loader: () => { throw new Error("There's no page at this address."); }, element: null },
        ],
      },
    ],
  },
]);

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <RouterProvider router={router} />
  </StrictMode>,
);
