import React, {
  useState,
  useRef,
  useEffect,
  createContext,
  useContext,
} from 'react';
import Image from 'next/image';
import { useRouter } from 'next/router';

import Link from 'next/link';
import {
  ChipIcon,
  ServerIcon,
  BriefcaseIcon,
  ExternalLinkIcon,
  GitHubIcon,
  SlackIcon,
  CommentFeedbackIcon,
  BookDocIcon,
  UsersIcon,
  StarIcon,
  VolumeIcon,
  KeyIcon,
  ShieldIcon,
  PieChartIcon,
  RepeatIcon,
} from '@/components/elements/icons';
import { Settings, User, Clock, FileCode, Activity } from 'lucide-react';

// Badge text for non-admin roles in the user menu.
const ROLE_LABELS = { user: 'User', viewer: 'Viewer' };

// Map icon names to icon components for plugin nav links
const ICON_MAP = {
  key: KeyIcon,
  shield: ShieldIcon,
  server: ServerIcon,
  briefcase: BriefcaseIcon,
  chip: ChipIcon,
  book: BookDocIcon,
  users: UsersIcon,
  volume: VolumeIcon,
  clock: Clock,
  filecode: FileCode,
  repeat: RepeatIcon,
  piechart: PieChartIcon,
  activity: Activity,
};
import { BASE_PATH, ENDPOINT } from '@/data/connectors/constants';
import { getDashboardConfig } from '@/data/connectors/dashboard_config';
import { getUserRole } from '@/data/connectors/client';
import { CustomTooltip } from '@/components/utils';
import { useMobile } from '@/hooks/useMobile';
import { UpgradeHint } from '@/components/elements/version-display';
import { useGroupedNavLinks, usePluginRoutes } from '@/plugins/PluginProvider';
import { PluginSlot } from '@/plugins/PluginSlot';
import { ThemeMenu, ThemeToggle } from '@/components/elements/ThemeToggle';
import { THEME_DARK, useTheme } from '@/hooks/useTheme';

// Create a context for sidebar state management
const SidebarContext = createContext(null);

export function SidebarProvider({ children }) {
  const [isSidebarOpen, setIsSidebarOpen] = useState(true);
  const [isMobileSidebarOpen, setIsMobileSidebarOpen] = useState(false);
  const [userEmail, setUserEmail] = useState(null);
  const [userRole, setUserRole] = useState(null);
  // Server-side flag (rbac.restrict_config_to_admins, default true) surfaced
  // via /api/health, so the config UI can be hidden for non-admins. Default to
  // restricted before /api/health resolves.
  const [restrictConfigToAdmins, setRestrictConfigToAdmins] = useState(true);

  const toggleSidebar = () => {
    setIsSidebarOpen((prev) => !prev);
  };

  const toggleMobileSidebar = () => {
    setIsMobileSidebarOpen((prev) => !prev);
  };

  // Guard window access so the component doesn't throw during Next.js SSR/SSG
  // (window is undefined on the server).
  const baseUrl = typeof window !== 'undefined' ? window.location.origin : '';
  const fullEndpoint = `${baseUrl}${ENDPOINT}`;
  useEffect(() => {
    // Fetch user info from health endpoint
    fetch(`${fullEndpoint}/api/health`)
      .then((res) => res.json())
      .then((data) => {
        setRestrictConfigToAdmins(!!data.restrict_config_to_admins);
        if (data.user && data.user.name) {
          setUserEmail(data.user.name);
        }

        // Always resolve the role from /users/role rather than inferring it
        // from the presence of a user in /api/health. Routed through the
        // shared getUserRole() cache in client.js, so the sidebar joins the
        // page's single /users/role request instead of sending its own.
        // getUserRole never rejects: a failed lookup resolves the anonymous
        // sentinel, whose empty role falls back to the regular 'user' role
        // below, so admin-gated views (e.g. the Config page) never hang
        // waiting on a null role.
        getUserRole().then((roleData) => {
          setUserRole(roleData.role || 'user');
        });
      })
      .catch((error) => {
        console.error('Error fetching user data:', error);
        // User-data fetch failed entirely; resolve the role to the
        // regular 'user' role so admin-gated views don't hang on null.
        setUserRole('user');
      });
  }, [fullEndpoint]);

  return (
    <SidebarContext.Provider
      value={{
        isSidebarOpen,
        toggleSidebar,
        isMobileSidebarOpen,
        toggleMobileSidebar,
        userEmail,
        userRole,
        restrictConfigToAdmins,
      }}
    >
      {children}
    </SidebarContext.Provider>
  );
}

// Hook to use the sidebar context
export function useSidebar() {
  const context = useContext(SidebarContext);
  if (!context) {
    throw new Error('useSidebar must be used within a SidebarProvider');
  }
  return context;
}

export function SideBar({ highlighted = 'clusters' }) {
  const { isSidebarOpen, toggleSidebar } = useSidebar();
  const isMobile = useMobile();
  const sidebarRef = useRef(null);

  // Common link style
  const linkStyle = (isHighlighted) => `
        flex items-center space-x-2
        ${isHighlighted ? 'text-blue-fg font-semibold bg-blue-tint' : 'text-content'}
        relative z-10 py-2 px-4 rounded-sm
        hover:bg-surface-muted hover:text-blue-fg-strong transition-colors
        cursor-pointer w-full
    `;

  return (
    <div
      ref={sidebarRef}
      className={`fixed top-14 left-0 flex flex-col w-64 bg-surface border-r border-line h-[calc(100vh-56px)] z-20 transform transition-transform duration-300 ease-in-out ${isSidebarOpen ? 'translate-x-0' : '-translate-x-full'}`}
      style={{ pointerEvents: 'auto' }}
    >
      <nav className="flex-1 overflow-y-auto py-2 mt-2">
        <div className="mt-2">
          <div className="px-4 mb-2 text-xs font-medium text-content-tertiary uppercase tracking-wider">
            Workloads
          </div>
          <div className="px-2">
            <Link
              href="/clusters"
              className={linkStyle(highlighted === 'clusters')}
              prefetch={false}
            >
              <ServerIcon className="w-5 h-5 min-w-5" />
              <span>Clusters</span>
            </Link>
            <Link
              href="/jobs"
              className={linkStyle(highlighted === 'jobs')}
              prefetch={false}
            >
              <BriefcaseIcon className="w-5 h-5 min-w-5" />
              <span>Jobs</span>
            </Link>
          </div>
        </div>
      </nav>
    </div>
  );
}

export function TopBar() {
  const router = useRouter();
  const isMobile = useMobile();
  const { resolvedTheme } = useTheme();
  const {
    userEmail,
    userRole,
    restrictConfigToAdmins,
    isMobileSidebarOpen,
    toggleMobileSidebar,
  } = useSidebar();
  // Who can actually read the config: admins always; a 'user' only when the
  // server hasn't restricted it. Viewers never can (config is not on the
  // viewer allowlist), so the entry point is hidden for them too.
  const showConfigLink =
    userRole === 'admin' || (userRole === 'user' && !restrictConfigToAdmins);
  // The theme lives in the user menu. Servers without sign-in have no user
  // menu, so they keep the top-bar theme button. userRole is set once the
  // user lookup finishes, which keeps the button from flashing on load.
  const showNavThemeMenu = userRole !== null && !userEmail;
  // Wait for the server setting so hidden links never flash on load.
  const [showDefaultLinks, setShowDefaultLinks] = useState(false);
  useEffect(() => {
    getDashboardConfig().then(({ hideDefaultLinks }) => {
      setShowDefaultLinks(!hideDefaultLinks);
    });
  }, []);

  const [isDropdownOpen, setIsDropdownOpen] = useState(false);
  const [openNavDropdown, setOpenNavDropdown] = useState(null);
  const { ungrouped, groups } = useGroupedNavLinks();
  const pluginRoutes = usePluginRoutes();

  const dropdownRef = useRef(null);
  const mobileNavRef = useRef(null);
  const navDropdownRef = useRef(null);

  useEffect(() => {
    function handleClickOutside(event) {
      if (dropdownRef.current && !dropdownRef.current.contains(event.target)) {
        setIsDropdownOpen(false);
      }
      if (
        mobileNavRef.current &&
        !mobileNavRef.current.contains(event.target) &&
        !event.target.closest('.mobile-menu-button')
      ) {
        // Close mobile sidebar if clicking outside and not on the hamburger button
        if (isMobileSidebarOpen) {
          toggleMobileSidebar();
        }
      }
      // Handle navigation dropdown menu clicks outside
      if (
        navDropdownRef.current &&
        !navDropdownRef.current.contains(event.target)
      ) {
        setOpenNavDropdown(null);
      }
    }
    // Bind the event listener
    document.addEventListener('mousedown', handleClickOutside);
    return () => {
      // Unbind the event listener on clean up
      document.removeEventListener('mousedown', handleClickOutside);
    };
  }, [dropdownRef, isMobileSidebarOpen, toggleMobileSidebar]);

  // Function to get user initial
  const getUserInitial = (email) => {
    if (!email) return '?';

    // If it's an email, get the first letter of the username part
    if (email.includes('@')) {
      return email.split('@')[0].charAt(0).toUpperCase();
    }

    // If it's just a name, get the first letter
    return email.charAt(0).toUpperCase();
  };

  // Function to determine if a path is active
  const isActivePath = (path) => {
    // Special case: highlight workspaces for both /workspaces and /workspace paths
    const builtInMatch =
      path === '/workspaces'
        ? router.pathname.startsWith('/workspaces') ||
          router.pathname.startsWith('/workspace')
        : router.pathname.startsWith(path);
    if (builtInMatch) {
      return true;
    }
    // Plugin routes are served by a catch-all page, so router.pathname is
    // '/[...path]' for all of them. A plugin route may declare the nav link
    // it belongs under via `navHref`; match those against the real URL.
    const currentPath = router.asPath.split(/[?#]/)[0];
    return pluginRoutes.some(
      (route) =>
        route.navHref === path &&
        (currentPath === route.path || currentPath.startsWith(`${route.path}/`))
    );
  };

  // Modify the getLinkClasses function to handle mobile styles
  const getLinkClasses = (path) => {
    const isActive = isActivePath(path);
    const baseClasses = isActive
      ? 'border-transparent text-blue-fg'
      : 'border-transparent hover:text-blue-fg';

    return `inline-flex items-center border-b-2 ${baseClasses} ${
      isMobile ? 'px-2 py-1' : 'px-1 pt-1 space-x-2'
    }`;
  };

  const getMobileLinkClasses = (path, forceInactive = false) => {
    const isActive = !forceInactive && isActivePath(path);
    return `flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
      isActive
        ? 'bg-blue-tint text-blue-fg'
        : 'text-content hover:bg-surface-muted hover:text-blue-fg'
    }`;
  };

  const renderPluginIcon = (icon, className) => {
    // Handle React elements directly (allows plugins to provide their own icons)
    if (React.isValidElement(icon)) {
      return React.cloneElement(icon, {
        className: [icon.props?.className, className].filter(Boolean).join(' '),
      });
    }
    // Handle string names via ICON_MAP (backward compatible)
    const IconComponent = ICON_MAP[icon];
    if (IconComponent) {
      return React.createElement(IconComponent, { className });
    }
    return icon;
  };

  const renderNavLabel = (link) => (
    <>
      {link.icon && (
        <span className="text-base leading-none mr-1" aria-hidden="true">
          {renderPluginIcon(link.icon, 'w-4 h-4')}
        </span>
      )}
      <span className="inline-flex items-center gap-1">
        <span>{link.label}</span>
        {link.badge && (
          <span className="text-[10px] uppercase tracking-wide bg-blue-tint-strong text-blue-fg-strong px-1.5 py-0.5 rounded-full">
            {link.badge}
          </span>
        )}
      </span>
    </>
  );

  const resolvePluginHref = (href) => {
    if (typeof href !== 'string') {
      return href;
    }
    const route = pluginRoutes.find((entry) => entry.path === href);
    if (!route || !route.path.startsWith('/plugins')) {
      return href;
    }
    const slugSegments = route.path
      .replace(/^\/+/, '')
      .split('/')
      .slice(1)
      .filter(Boolean);
    return {
      pathname: '/plugins/[...slug]',
      query: slugSegments.length ? { slug: slugSegments } : {},
    };
  };

  const renderDesktopPluginNavLink = (link) => {
    if (link.external) {
      return (
        <a
          key={link.id}
          href={link.href}
          target={link.target}
          rel={link.rel}
          className="inline-flex items-center border-b-2 border-transparent px-1 pt-1 space-x-2 text-content hover:text-blue-fg"
        >
          {renderNavLabel(link)}
        </a>
      );
    }

    return (
      <Link
        key={link.id}
        href={resolvePluginHref(link.href)}
        className={getLinkClasses(link.href)}
        prefetch={false}
      >
        {renderNavLabel(link)}
      </Link>
    );
  };

  const renderMobilePluginNavLink = (link) => {
    const content = (
      <>
        {link.icon && (
          <span className="text-base leading-none mr-2" aria-hidden="true">
            {renderPluginIcon(link.icon, 'w-5 h-5')}
          </span>
        )}
        <span className="flex items-center gap-2">
          <span>{link.label}</span>
          {link.badge && (
            <span className="text-[10px] uppercase tracking-wide bg-blue-tint-strong text-blue-fg-strong px-1.5 py-0.5 rounded-full">
              {link.badge}
            </span>
          )}
        </span>
      </>
    );

    if (link.external) {
      return (
        <a
          key={link.id}
          href={link.href}
          target={link.target}
          rel={link.rel}
          className={getMobileLinkClasses(link.href, true)}
          onClick={toggleMobileSidebar}
        >
          {content}
        </a>
      );
    }

    return (
      <Link
        key={link.id}
        href={resolvePluginHref(link.href)}
        className={getMobileLinkClasses(link.href)}
        onClick={toggleMobileSidebar}
        prefetch={false}
      >
        {content}
      </Link>
    );
  };

  // Render desktop dropdown menu for grouped plugins
  const renderDesktopDropdownMenu = (groupName, links) => {
    const isOpen = openNavDropdown === groupName;

    return (
      <div className="relative" key={groupName} ref={navDropdownRef}>
        <button
          onClick={() => setOpenNavDropdown(isOpen ? null : groupName)}
          className={`inline-flex items-center align-middle border-b-2 px-1 pt-1 space-x-1 ${
            isOpen
              ? 'text-blue-fg border-blue-solid'
              : 'border-transparent text-content hover:text-blue-fg'
          }`}
        >
          <span>{groupName}</span>
          <svg
            className={`w-4 h-4 transition-transform ${isOpen ? 'rotate-180' : ''}`}
            fill="currentColor"
            viewBox="0 0 20 20"
          >
            <path
              fillRule="evenodd"
              d="M5.293 7.293a1 1 0 011.414 0L10 10.586l3.293-3.293a1 1 0 111.414 1.414l-4 4a1 1 0 01-1.414 0l-4-4a1 1 0 010-1.414z"
              clipRule="evenodd"
            />
          </svg>
        </button>

        {isOpen && (
          <div className="absolute top-full left-0 mt-1 min-w-[8rem] bg-surface rounded-md shadow-lg border border-line z-50">
            <div className="py-1">
              {links.map((link) => (
                <Link
                  key={link.id}
                  href={resolvePluginHref(link.href)}
                  className="block px-4 py-2 text-sm text-content hover:bg-surface-muted transition-colors"
                  onClick={() => setOpenNavDropdown(null)}
                  prefetch={false}
                >
                  <div className="flex items-center gap-2">
                    {link.icon && (
                      <span className="text-base leading-none">
                        {renderPluginIcon(link.icon, 'w-4 h-4')}
                      </span>
                    )}
                    <span>{link.label}</span>
                  </div>
                </Link>
              ))}
            </div>
          </div>
        )}
      </div>
    );
  };

  return (
    <>
      <div className="fixed top-0 left-0 right-0 bg-surface-nav z-30 h-14 px-4 border-b border-line shadow-sm">
        <div className="flex items-center justify-between h-full">
          {/* Left side - Logo and mobile hamburger */}
          <div className="flex items-center space-x-4 mr-4 md:mr-6">
            {/* Mobile hamburger menu button */}
            {isMobile && (
              <button
                onClick={toggleMobileSidebar}
                className="mobile-menu-button p-2 rounded-md text-content-secondary hover:text-blue-fg hover:bg-surface-muted transition-colors"
                aria-label="Toggle mobile menu"
              >
                <svg
                  className="w-5 h-5"
                  fill="none"
                  stroke="currentColor"
                  viewBox="0 0 24 24"
                >
                  <path
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    strokeWidth={2}
                    d={
                      isMobileSidebarOpen
                        ? 'M6 18L18 6M6 6l12 12'
                        : 'M4 6h16M4 12h16M4 18h16'
                    }
                  />
                </svg>
              </button>
            )}

            <Link
              href="/"
              className="flex items-center px-1 h-full"
              prefetch={false}
            >
              <div className={`h-20 w-20 flex items-center justify-center`}>
                <Image
                  src={`${BASE_PATH}/${resolvedTheme === THEME_DARK ? 'skypilot-dark' : 'skypilot'}.svg`}
                  alt="SkyPilot Logo"
                  width={80}
                  height={80}
                  priority
                  className="w-full h-full object-contain"
                />
              </div>
            </Link>
          </div>

          {/* Desktop Navigation links */}
          {!isMobile && (
            <div className="flex items-center space-x-2 md:space-x-4 mr-6">
              <Link
                href="/clusters"
                className={getLinkClasses('/clusters')}
                prefetch={false}
              >
                <ServerIcon className="w-4 h-4" />
                <span>Clusters</span>
              </Link>

              <Link
                href="/jobs"
                className={getLinkClasses('/jobs')}
                prefetch={false}
              >
                <BriefcaseIcon className="w-4 h-4" />
                <span>Jobs</span>
              </Link>

              <Link
                href="/volumes"
                className={getLinkClasses('/volumes')}
                prefetch={false}
              >
                <VolumeIcon className="w-4 h-4" />
                <span>Volumes</span>
              </Link>

              <div className="border-l border-line h-6 mx-1"></div>

              <Link
                href="/recipes"
                className={getLinkClasses('/recipes')}
                prefetch={false}
              >
                <FileCode className="w-4 h-4" />
                <span>Recipes</span>
              </Link>

              <Link
                href="/infra"
                className={getLinkClasses('/infra')}
                prefetch={false}
              >
                <ChipIcon className="w-4 h-4" />
                <span>Infra</span>
              </Link>

              <Link
                href="/workspaces"
                className={getLinkClasses('/workspaces')}
                prefetch={false}
              >
                <BookDocIcon className="w-4 h-4" />
                <span>Workspaces</span>
              </Link>

              <Link
                href="/users"
                className={getLinkClasses('/users')}
                prefetch={false}
              >
                <UsersIcon className="w-4 h-4" />
                <span>Users</span>
              </Link>
            </div>
          )}

          {/* External links and user profile - only show on desktop, mobile uses sidebar */}
          <div className="flex items-center space-x-1 ml-auto">
            {!isMobile && (
              <>
                {/* Ungrouped plugin links - positioned on the right */}
                {ungrouped.map((link) => renderDesktopPluginNavLink(link))}

                {/* Grouped dropdown menus - positioned on the right */}
                {Object.entries(groups).map(([groupName, links]) =>
                  renderDesktopDropdownMenu(groupName, links)
                )}

                {showDefaultLinks && (
                  <>
                    <CustomTooltip
                      content="Documentation"
                      className="text-sm text-muted-foreground"
                    >
                      <a
                        href="https://docs.skypilot.co/en/latest/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center align-middle border-b-2 border-transparent px-1 pt-1 space-x-1 text-content-secondary hover:text-blue-fg transition-colors duration-150 cursor-pointer"
                        title="Docs"
                      >
                        <span className="leading-none">Docs</span>
                        <ExternalLinkIcon className="w-3.5 h-3.5" />
                      </a>
                    </CustomTooltip>

                    <CustomTooltip
                      content="GitHub Repository"
                      className="text-sm text-muted-foreground"
                    >
                      <a
                        href="https://github.com/skypilot-org/skypilot"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center justify-center align-middle p-2 rounded-full text-content-secondary hover:bg-surface-muted transition-colors duration-150 cursor-pointer"
                        title="GitHub"
                      >
                        <GitHubIcon className="w-5 h-5" />
                      </a>
                    </CustomTooltip>

                    <CustomTooltip
                      content="Join Slack"
                      className="text-sm text-muted-foreground"
                    >
                      <a
                        href="https://slack.skypilot.co/"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center justify-center align-middle p-2 rounded-full text-content-secondary hover:bg-surface-muted transition-colors duration-150 cursor-pointer"
                        title="Slack"
                      >
                        <SlackIcon className="w-5 h-5" />
                      </a>
                    </CustomTooltip>

                    <CustomTooltip
                      content="Leave Feedback"
                      className="text-sm text-muted-foreground"
                    >
                      <a
                        href="https://github.com/skypilot-org/skypilot/issues/new"
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex items-center justify-center align-middle p-2 rounded-full text-content-secondary hover:bg-surface-muted transition-colors duration-150 cursor-pointer"
                        title="Leave Feedback"
                      >
                        <CommentFeedbackIcon className="w-5 h-5" />
                      </a>
                    </CustomTooltip>
                  </>
                )}

                {showNavThemeMenu && <ThemeMenu />}

                <div className="border-l border-line h-6"></div>

                {/* Version Display */}
                <UpgradeHint />

                {/* Config button: hidden for non-admins when the server
                    restricts config to admins (it exposes secrets). */}
                {showConfigLink && (
                  <CustomTooltip
                    content="Configuration"
                    className="text-sm text-muted-foreground"
                  >
                    <Link
                      href="/settings"
                      className={`inline-flex items-center justify-center p-2 rounded-full transition-colors duration-150 cursor-pointer ${
                        isActivePath('/settings')
                          ? 'text-blue-fg hover:bg-surface-muted'
                          : 'text-content-secondary hover:bg-surface-muted'
                      }`}
                      title="Configuration"
                      prefetch={false}
                    >
                      <Settings className="w-5 h-5" />
                    </Link>
                  </CustomTooltip>
                )}
              </>
            )}

            {isMobile && showNavThemeMenu && <ThemeMenu />}

            {/* User Profile Icon and Dropdown */}
            {userEmail && (
              <div className="relative" ref={dropdownRef}>
                <button
                  onClick={() => setIsDropdownOpen(!isDropdownOpen)}
                  className="inline-flex items-center justify-center rounded-full transition-colors duration-150 cursor-pointer hover:ring-2 hover:ring-blue-line"
                  title="User Profile"
                >
                  <div
                    className={`${isMobile ? 'w-6 h-6 text-xs' : 'w-7 h-7 text-sm'} bg-blue-solid text-white rounded-full flex items-center justify-center font-medium hover:bg-blue-solid-hover transition-colors`}
                  >
                    {getUserInitial(userEmail)}
                  </div>
                </button>

                {isDropdownOpen && (
                  <div className="absolute right-0 mt-2 w-48 bg-surface rounded-md shadow-lg z-50 border border-line">
                    {(() => {
                      let displayName = userEmail;
                      let emailToDisplay = null;
                      if (userEmail && userEmail.includes('@')) {
                        displayName = userEmail.split('@')[0];
                        emailToDisplay = userEmail;
                      }
                      return (
                        <>
                          <div className="px-4 pt-2 pb-1 text-sm font-medium text-content-strong">
                            {displayName}
                          </div>
                          {emailToDisplay && (
                            <div className="px-4 pt-0 pb-1 text-xs text-content-tertiary">
                              {emailToDisplay}
                            </div>
                          )}
                          {userRole && (
                            <div className="px-4 pt-0 pb-2 text-xs">
                              {userRole === 'admin' ? (
                                <span className="inline-flex items-center text-blue-fg">
                                  <StarIcon className="w-3 h-3 mr-1" />
                                  Admin
                                </span>
                              ) : (
                                <span className="inline-flex items-center text-content-secondary">
                                  <User className="w-3 h-3 mr-1" />
                                  {ROLE_LABELS[userRole] || userRole}
                                </span>
                              )}
                            </div>
                          )}
                        </>
                      );
                    })()}
                    <div className="border-t border-line mx-1 my-1"></div>
                    <div className="flex items-center justify-between gap-2 px-4 py-2 text-sm text-content">
                      <span>Theme</span>
                      <ThemeToggle />
                    </div>
                    <PluginSlot
                      name="user-menu"
                      wrapperClassName="contents"
                      context={{
                        closeDropdown: () => setIsDropdownOpen(false),
                      }}
                      prefix={
                        <div className="border-t border-line mx-1 my-1"></div>
                      }
                    />
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>

      {/* Mobile Navigation Sidebar */}
      {isMobile && (
        <>
          {/* Backdrop */}
          {isMobileSidebarOpen && (
            <div
              className="fixed top-14 left-0 right-0 bottom-0 bg-black bg-opacity-50 z-40"
              onClick={toggleMobileSidebar}
            />
          )}

          {/* Mobile Sidebar */}
          <div
            ref={mobileNavRef}
            className={`fixed top-14 left-0 h-[calc(100vh-56px)] w-64 bg-surface border-r border-line shadow-lg z-50 transform transition-transform duration-300 ease-in-out ${
              isMobileSidebarOpen ? 'translate-x-0' : '-translate-x-full'
            }`}
          >
            <nav className="flex-1 overflow-y-auto py-6">
              <div className="px-4 space-y-1">
                <Link
                  href="/clusters"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/clusters')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <ServerIcon className="w-5 h-5 mr-3" />
                  Clusters
                </Link>

                <Link
                  href="/jobs"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/jobs')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <BriefcaseIcon className="w-5 h-5 mr-3" />
                  Jobs
                </Link>

                <Link
                  href="/volumes"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/volumes')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <VolumeIcon className="w-5 h-5 mr-3" />
                  Volumes
                </Link>

                <div className="border-t border-line my-4"></div>

                <Link
                  href="/recipes"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/recipes')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <FileCode className="w-5 h-5 mr-3" />
                  Recipes
                </Link>

                <Link
                  href="/infra"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/infra')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <ChipIcon className="w-5 h-5 mr-3" />
                  Infra
                </Link>

                <Link
                  href="/workspaces"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/workspaces')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <BookDocIcon className="w-5 h-5 mr-3" />
                  Workspaces
                </Link>

                <Link
                  href="/users"
                  className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                    isActivePath('/users')
                      ? 'bg-blue-tint text-blue-fg'
                      : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                  }`}
                  onClick={toggleMobileSidebar}
                  prefetch={false}
                >
                  <UsersIcon className="w-5 h-5 mr-3" />
                  Users
                </Link>

                <div className="border-t border-line my-4"></div>

                {/* Ungrouped plugins */}
                {ungrouped.map((link) => renderMobilePluginNavLink(link))}

                {/* Grouped plugins (displayed flat on mobile) */}
                {Object.entries(groups).map(([groupName, links]) => (
                  <div key={groupName}>
                    <div className="px-4 py-2 text-xs font-semibold text-content-tertiary uppercase tracking-wider">
                      {groupName}
                    </div>
                    {links.map((link) => renderMobilePluginNavLink(link))}
                  </div>
                ))}

                {(ungrouped.length > 0 || Object.keys(groups).length > 0) && (
                  <div className="border-t border-line my-4"></div>
                )}

                {showDefaultLinks && (
                  <>
                    <a
                      href="https://docs.skypilot.co/en/latest/"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="flex items-center px-4 py-3 text-sm font-medium text-content hover:bg-surface-muted hover:text-blue-fg rounded-md transition-colors"
                      onClick={toggleMobileSidebar}
                    >
                      <ExternalLinkIcon className="w-5 h-5 mr-3" />
                      Documentation
                    </a>

                    <a
                      href="https://github.com/skypilot-org/skypilot"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="flex items-center px-4 py-3 text-sm font-medium text-content hover:bg-surface-muted hover:text-blue-fg rounded-md transition-colors"
                      onClick={toggleMobileSidebar}
                    >
                      <GitHubIcon className="w-5 h-5 mr-3" />
                      GitHub
                    </a>

                    <a
                      href="https://slack.skypilot.co/"
                      target="_blank"
                      rel="noopener noreferrer"
                      className="flex items-center px-4 py-3 text-sm font-medium text-content hover:bg-surface-muted hover:text-blue-fg rounded-md transition-colors"
                      onClick={toggleMobileSidebar}
                    >
                      <SlackIcon className="w-5 h-5 mr-3" />
                      Slack
                    </a>
                  </>
                )}

                {/* Config link: hidden for non-admins when the server
                    restricts config to admins (it exposes secrets). */}
                {showConfigLink && (
                  <Link
                    href="/settings"
                    className={`flex items-center px-4 py-3 text-sm font-medium rounded-md transition-colors ${
                      isActivePath('/settings')
                        ? 'bg-blue-tint text-blue-fg'
                        : 'text-content hover:bg-surface-muted hover:text-blue-fg'
                    }`}
                    onClick={toggleMobileSidebar}
                    prefetch={false}
                  >
                    <Settings className="w-5 h-5 mr-3" />
                    Configuration
                  </Link>
                )}
              </div>
            </nav>
          </div>
        </>
      )}
    </>
  );
}
