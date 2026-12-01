import { NavLink, Outlet, ScrollRestoration, Link, useLocation, useNavigation, useRouteError } from "react-router-dom";
import { cx } from "./lib";
import { Notices } from "./ui";

function Mark() {
  // A wide frame with a tall one cut out of it: what the app does.
  return (
    <svg className="mark" viewBox="0 0 32 32" aria-hidden>
      <rect className="mark-wide" x="2" y="9" width="28" height="15" rx="2" />
      <rect className="mark-tall" x="10.5" y="3" width="12" height="27" rx="2.5" />
    </svg>
  );
}

export function Shell() {
  const loading = useNavigation().state === "loading";
  const { pathname } = useLocation();
  const inProjects = pathname === "/" || pathname.startsWith("/projects");
  return (
    <>
      <a className="skip" href="#main">Skip to content</a>
      <header className="masthead">
        <Link to="/" viewTransition className="brand"><Mark />ClipMaster</Link>
        <nav aria-label="Main">
          <NavLink to="/" viewTransition className={cx("tab", inProjects && "on")}>Projects{inProjects && <span className="tab-line" />}</NavLink>
          <NavLink to="/uploads" viewTransition className={({ isActive }) => cx("tab", isActive && "on")}>
            {({ isActive }) => <>Uploads{isActive && <span className="tab-line" />}</>}
          </NavLink>
          <NavLink to="/setup" viewTransition className={({ isActive }) => cx("tab", isActive && "on")}>
            {({ isActive }) => <>Setup{isActive && <span className="tab-line" />}</>}
          </NavLink>
        </nav>
        <span className="masthead-note">Runs on this Mac</span>
        <span className={cx("loading-line", loading && "on")} />
      </header>
      <main id="main"><Outlet /></main>
      <ScrollRestoration />
      <Notices />
    </>
  );
}

export function Broken() {
  const error = useRouteError() as Error;
  return (
    <div className="page broken">
      <h1>That didn't open</h1>
      <p>{error?.message ?? "Something went wrong."}</p>
      <Link to="/" viewTransition className="btn btn-solid">Back to projects</Link>
    </div>
  );
}
