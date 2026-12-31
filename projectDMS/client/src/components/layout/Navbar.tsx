import React from "react";
import { Search, HelpCircle, LogOut } from "lucide-react";
import { Button } from "@/components/ui/button";
import NotificationCenter from "@/components/NotificationCenter";
import { useAuth } from "@/hooks/use-auth";
import TenantScopeBar from "./TenantScopeBar";

/** `compact` is for working screens that need the height: the same bar with less padding. */
const Navbar = ({ compact = false }: { compact?: boolean }) => {
  const { logout } = useAuth();

  const handleLogout = () => {
    logout();
  };

  return (
    <header
      data-compact={compact || undefined}
      className={`bg-white border-b border-gray-200 ${compact ? "py-1 px-4" : "py-3 px-6"}`}
    >
      <div className={`flex items-center justify-between ${compact ? "flex-nowrap gap-x-3" : "flex-wrap gap-3 xl:flex-nowrap"}`}>
        <TenantScopeBar />

        {/* From a laptop width up the bar is one row whatever is selected: the selectors give
            way (TenantScopeBar) instead of the search field dropping to a second row. */}
        <div className={`ml-auto flex items-center ${compact ? "shrink-0 gap-1" : "flex-wrap gap-2 sm:gap-4 xl:shrink-0 xl:flex-nowrap"}`}>
          {/* On a compact bar the search field gives way before the bar wraps onto a second row. */}
          <div className={`relative min-w-56 flex-1 sm:flex-none ${compact ? "hidden 2xl:block" : ""}`}>
            <div className="absolute inset-y-0 left-0 pl-3 flex items-center pointer-events-none">
              <Search size={18} className="text-gray-400" />
            </div>
            <input
              type="search"
              placeholder="Search..."
              aria-label="Global search"
              className={`w-full ${compact ? "py-1.5" : "py-2"} pl-10 pr-4 bg-gray-100 rounded-md border border-gray-200 focus:outline-none focus:ring-2 focus:ring-docsumo-blue/40 sm:w-64 text-sm`}
            />
          </div>
          <NotificationCenter />

          <Button variant="ghost" size="icon" aria-label="Help">
            <HelpCircle size={20} />
          </Button>
          <Button
            variant="ghost"
            size="icon"
            aria-label="Log out"
            onClick={handleLogout}
          >
            <LogOut size={20} />
          </Button>
        </div>
      </div>
    </header>
  );
};

export default Navbar;
